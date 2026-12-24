import io as _io
import json

import pytest

from geventhttpclient import BasicAuth
from geventhttpclient import httpx as _httpx
from geventhttpclient.header import Headers
from geventhttpclient.requests import RequestsResponse, Session
from geventhttpclient.response import HTTPResponse
from tests.common import HTTPBIN_HOST
from tests.common import header_echo_server as _header_echo_server


@pytest.mark.network
def test_no_form_encode_header():
    url = f"https://{HTTPBIN_HOST}/headers"
    hdrs = Headers(Session().get(url).json()["headers"])
    print(hdrs)
    assert "content-type" not in hdrs
    assert "content-length" not in hdrs


def _response_with_body(body: bytes, headers: bytes = b"") -> RequestsResponse:
    """A response with extra headers and a real body; ``read`` is then mocked
    to drain that buffer.

    The parser the rest of the tests use has ``Content-Length: 0`` and never
    bothers with ``read``; the streaming tests here need a real body and a way
    to consume it byte by byte.
    """
    response = HTTPResponse()
    response.feed(
        b"HTTP/1.1 200 OK\r\n"
        + headers
        + b"Content-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
    )
    for byte in body:
        response.feed(bytes([byte]))
    wrapped = RequestsResponse(response)
    buf = bytearray(body)

    def fake_read(n: int | None = None) -> bytes:
        if n is None:
            chunk = bytes(buf)
            del buf[:]
            return chunk
        chunk = bytes(buf[:n])
        del buf[:n]
        return chunk

    wrapped._response.read = fake_read  # type: ignore[attr-defined]
    # the parser-only response has no socket-backed release(); useragent's
    # content cache calls release() on the wrapped response, so stub it
    wrapped._response.release = lambda: None  # type: ignore[attr-defined]
    return wrapped


def _response(raw: bytes) -> RequestsResponse:
    """The bytes of a response, through the parser, no socket involved."""
    response = HTTPResponse()
    response.feed(raw)
    return RequestsResponse(response)


def test_is_redirect_only_for_codes_the_client_follows():
    """Only 301, 302, 303, 307 and 308 are redirects, not the whole 3xx block."""
    status_line = b"HTTP/1.1 %d X\r\nLocation: /next\r\nContent-Length: 0\r\n\r\n"
    found = {code: _response(status_line % code).is_redirect for code in range(300, 310)}
    assert found == {
        300: False,
        301: True,
        302: True,
        303: True,
        304: False,  # may name a Location, but nothing moved
        305: False,
        306: False,
        307: True,
        308: True,
        309: False,
    }


def test_is_redirect_needs_a_location_header():
    assert not _response(b"HTTP/1.1 302 X\r\nContent-Length: 0\r\n\r\n").is_redirect


def test_ok_is_true_for_statuses_below_400():
    assert _response(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n").ok
    assert _response(b"HTTP/1.1 302 X\r\nLocation: /x\r\nContent-Length: 0\r\n\r\n").ok
    assert not _response(b"HTTP/1.1 404 X\r\nContent-Length: 0\r\n\r\n").ok


def test_reason_comes_from_the_status_line():
    response = _response(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
    assert response.reason == "Not Found"


def test_bool_follows_own_ok():
    """``bool(response)`` is True for any status below 400, False otherwise."""
    ok = _response(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    assert bool(ok) is True
    assert (not ok) is False
    bad = _response(b"HTTP/1.1 503 X\r\nContent-Length: 0\r\n\r\n")
    assert bool(bad) is False
    redirect = _response(b"HTTP/1.1 304 X\r\nContent-Length: 0\r\n\r\n")
    assert bool(redirect) is True


def test_close_releases_the_connection():
    """``close`` is the requests-style alias that delegates to ``release``."""
    response = _response(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    calls: list[int] = []
    response._response.release = lambda: calls.append(1)  # type: ignore[attr-defined]
    response.close()
    response.close()
    assert calls == [1, 1]


def test_is_permanent_redirect_only_for_301_and_308():
    """301 and 308 are permanent; 302 and 307 are temporary; no Location, no redirect."""
    line = b"HTTP/1.1 %d X\r\nLocation: /next\r\nContent-Length: 0\r\n\r\n"
    assert _response(line % 301).is_permanent_redirect
    assert _response(line % 308).is_permanent_redirect
    assert not _response(line % 302).is_permanent_redirect
    assert not _response(line % 307).is_permanent_redirect
    assert not _response(b"HTTP/1.1 301 X\r\nContent-Length: 0\r\n\r\n").is_permanent_redirect


def test_encoding_comes_from_content_type():
    response = _response(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: 0\r\n\r\n"
    )
    assert response.encoding == "utf-8"
    response = _response(
        b'HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset="ISO-8859-1"\r\nContent-Length: 0\r\n\r\n'
    )
    assert response.encoding == "iso-8859-1"
    response = _response(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 0\r\n\r\n"
    )
    assert response.encoding is None
    response = _response(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    assert response.encoding is None


def test_links_parses_an_rfc_5988_header():
    raw = (
        b"HTTP/1.1 200 OK\r\n"
        b'Link: <https://example.com/page/2>; rel="next", '
        b'<https://example.com/page/9>; rel="last"; title="Last Page"\r\n'
        b"Content-Length: 0\r\n\r\n"
    )
    links = _response(raw).links
    assert links["next"] == {"url": "https://example.com/page/2", "rel": "next"}
    assert links["last"] == {
        "url": "https://example.com/page/9",
        "rel": "last",
        "title": "Last Page",
    }


def test_links_is_empty_when_no_link_header():
    response = _response(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    assert response.links == {}
    response = _response(b"HTTP/1.1 200 OK\r\nLink: \r\nContent-Length: 0\r\n\r\n")
    assert response.links == {}


def test_links_keys_by_url_when_no_rel_is_given():
    """requests keys links without a rel parameter by their url."""
    raw = (
        b"HTTP/1.1 200 OK\r\n"
        b'Link: <https://example.com/no-rel>; title="No rel", '
        b'<https://example.com/next>; rel="next"\r\n'
        b"Content-Length: 0\r\n\r\n"
    )
    links = _response(raw).links
    assert links["https://example.com/no-rel"] == {
        "url": "https://example.com/no-rel",
        "title": "No rel",
    }
    assert links["next"] == {"url": "https://example.com/next", "rel": "next"}


def test_iter_content_yields_chunks_of_requested_size():
    body = b"abcdefghij"
    response = _response_with_body(body)
    chunks = list(response.iter_content(chunk_size=3))
    assert chunks == [b"abc", b"def", b"ghi", b"j"]


def test_iter_content_default_chunk_size_and_empty_body():
    response = _response_with_body(b"")
    assert list(response.iter_content()) == []


def _iter_content_of_requests(body, chunk_size):
    """Return the decoded chunks requests yields for a utf-8 body."""
    response = _real_requests.Response()
    response.raw = _io.BytesIO(body)
    response.encoding = "utf-8"
    return list(response.iter_content(chunk_size=chunk_size, decode_unicode=True))


@pytest.mark.parametrize(
    ("body", "chunk_size"),
    [
        ("héllo".encode(), 64),
        # the \xc3\xa9 straddles the size-2 boundary
        ("héllo".encode(), 2),
        # the body ends within a multibyte character
        ("hé".encode()[:-1], 2),
    ],
    ids=["one-chunk", "multibyte-over-chunks", "truncated-multibyte"],
)
def test_iter_content_decoded_matches_requests(body, chunk_size):
    """The charset of the Content-Type decodes the chunks; a character split
    over chunks is reassembled, and an incomplete one at the end of the body
    is replaced, like in requests."""
    response = _response_with_body(body, headers=b"Content-Type: text/plain; charset=utf-8\r\n")
    ours = list(response.iter_content(chunk_size=chunk_size, decode_unicode=True))
    assert ours == _iter_content_of_requests(body, chunk_size)


def test_iter_content_chunk_size_must_be_positive():
    """A non-positive chunk size is clamped to single-byte chunks."""
    response = _response_with_body(b"abc")
    assert list(response.iter_content(chunk_size=0)) == [b"a", b"b", b"c"]


def test_iter_lines_splits_on_newline_by_default():
    body = b"line1\nline2\nline3\n"
    response = _response_with_body(body)
    # trailing newline produces an empty trailing split, which we do not yield
    assert list(response.iter_lines()) == [b"line1", b"line2", b"line3"]


def test_iter_lines_reassembles_lines_that_span_chunks():
    body = b"line1\nline"
    response = _response_with_body(body)
    assert list(response.iter_lines(chunk_size=4)) == [b"line1", b"line"]


def test_iter_lines_yields_a_trailing_partial_line():
    body = b"line1\nline2-partial"
    response = _response_with_body(body)
    assert list(response.iter_lines()) == [b"line1", b"line2-partial"]


def test_iter_lines_custom_delimiter():
    body = b"alpha|beta|gamma"
    response = _response_with_body(body)
    assert list(response.iter_lines(delimiter=b"|")) == [b"alpha", b"beta", b"gamma"]


def test_iter_lines_decode_unicode():
    response = _response_with_body(
        "café\nça".encode(), headers=b"Content-Type: text/plain; charset=utf-8\r\n"
    )
    assert list(response.iter_lines(decode_unicode=True)) == ["café", "ça"]


def test_iter_lines_decode_unicode_with_custom_delimiter():
    response = _response_with_body(
        b"a;b\nc", headers=b"Content-Type: text/plain; charset=utf-8\r\n"
    )
    assert list(response.iter_lines(decode_unicode=True, delimiter=b";")) == ["a", "b\nc"]


def test_iter_lines_splits_crlf_terminated_lines():
    response = _response_with_body(b"line1\r\nline2\r\n")
    assert list(response.iter_lines()) == [b"line1", b"line2"]


def test_iter_lines_chunk_boundaries_on_line_breaks_do_not_merge_lines():
    """A chunk ending exactly on a line break must not glue that line to the
    first line of the next chunk."""
    response = _response_with_body(b"line1\r\nline2\r\n")
    assert list(response.iter_lines(chunk_size=7)) == [b"line1", b"line2"]


def test_iter_lines_crlf_straddling_a_chunk_boundary_is_one_terminator():
    """A \\r that lands on the end of a chunk may pair with the \\n of the next
    chunk; it must not produce a phantom empty line."""
    response = _response_with_body(b"a\r\nb\r\n")
    assert list(response.iter_lines(chunk_size=2)) == [b"a", b"b"]
    response = _response_with_body(b"a\r\nb\r\n")
    assert list(response.iter_lines(chunk_size=3, delimiter=b"x")) == [b"a\r\nb\r\n"]


def test_iter_lines_empty_body_yields_nothing():
    response = _response_with_body(b"")
    assert list(response.iter_lines()) == []


def test_iter_lines_bare_cr_at_end_of_body_terminates_the_last_line():
    """A body ending in a bare \\r (no trailing \\n) terminates the final line;
    the trailing \\r must not leak as an empty trailing line."""
    response = _response_with_body(b"a\r")
    assert list(response.iter_lines()) == [b"a"]
    # same when the lone \\r lands on a chunk boundary of its own
    response = _response_with_body(b"a\r")
    assert list(response.iter_lines(chunk_size=1)) == [b"a"]
    response = _response_with_body(b"a\r")
    assert list(response.iter_lines(chunk_size=2)) == [b"a"]


def test_iter_lines_lone_cr_body_is_one_empty_line():
    response = _response_with_body(b"\r")
    assert list(response.iter_lines()) == [b""]
    response = _response_with_body(b"\r")
    assert list(response.iter_lines(chunk_size=1)) == [b""]


def test_iter_lines_leading_crlf_yields_a_leading_empty_line():
    response = _response_with_body(b"\r\na")
    assert list(response.iter_lines()) == [b"", b"a"]
    response = _response_with_body(b"\r\na")
    assert list(response.iter_lines(chunk_size=1)) == [b"", b"a"]
    response = _response_with_body(b"\r\na")
    assert list(response.iter_lines(chunk_size=2)) == [b"", b"a"]


def test_iter_lines_double_bare_cr_yields_an_empty_line_in_the_middle():
    response = _response_with_body(b"a\r\rb")
    assert list(response.iter_lines()) == [b"a", b"", b"b"]


def test_iter_lines_crlf_followed_by_bare_cr_yields_an_empty_trailing_line():
    """A CRLF-terminated line followed by a bare CR is two terminators: an
    empty trailing line on top of the line before."""
    response = _response_with_body(b"a\r\n\r")
    assert list(response.iter_lines()) == [b"a", b""]
    response = _response_with_body(b"a\r\n\r")
    assert list(response.iter_lines(chunk_size=2)) == [b"a", b""]
    response = _response_with_body(b"a\r\n\r")
    assert list(response.iter_lines(chunk_size=4)) == [b"a", b""]


def test_iter_lines_decode_unicode_handles_bare_cr():
    """The decoded path must apply the same \\r-hold logic as the bytes path."""
    response = _response_with_body(b"a\r", headers=b"Content-Type: text/plain; charset=utf-8\r\n")
    assert list(response.iter_lines(decode_unicode=True)) == ["a"]
    response = _response_with_body(b"\r", headers=b"Content-Type: text/plain; charset=utf-8\r\n")
    assert list(response.iter_lines(decode_unicode=True)) == [""]
    response = _response_with_body(
        b"\r\na\r", headers=b"Content-Type: text/plain; charset=utf-8\r\n"
    )
    assert list(response.iter_lines(decode_unicode=True)) == ["", "a"]


def test_iter_lines_decode_unicode_empty_body():
    response = _response_with_body(b"", headers=b"Content-Type: text/plain; charset=utf-8\r\n")
    assert list(response.iter_lines(decode_unicode=True)) == []


def test_json_decodes_a_valid_body():
    body = b'{"a": 1, "b": 2}'
    response = _response_with_body(body)
    assert response.json() == {"a": 1, "b": 2}


def test_json_forwards_kwargs_to_the_decoder():
    """``**kw`` lands at ``json.loads``; our override adds the forwarding."""
    body = b'{"a": 1, "b": 2}'
    response = _response_with_body(body)
    assert response.json(object_hook=lambda d: {k.upper(): v for k, v in d.items()}) == {
        "A": 1,
        "B": 2,
    }


def test_json_raises_jsondecodeerror_on_bad_input():
    response = _response_with_body(b"not json")
    with pytest.raises(json.JSONDecodeError) as excinfo:
        response.json()
    assert isinstance(excinfo.value, ValueError)


# ---------------------------------------------------------------------------
# Session(auth=) - the requests-style session-level authentication
# ---------------------------------------------------------------------------

import base64 as _base64

from geventhttpclient import BasicAuth as _BasicAuth
from geventhttpclient.requests import Session as _Session
from tests.common import LISTENER as _LISTENER
from tests.common import wsgiserver as _wsgiserver

_BASE = f"http://127.0.0.1:{_LISTENER[1]}"
_EXPECTED_AUTH = "Basic " + _base64.b64encode(b"user:pass").decode("ascii")
_OTHER_AUTH = "Basic " + _base64.b64encode(b"alice:wonderland").decode("ascii")


def _auth_app(environ, start_response):
    path = environ["PATH_INFO"]
    if path == "/auth":
        if environ.get("HTTP_AUTHORIZATION") == _EXPECTED_AUTH:
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]
        if environ.get("HTTP_AUTHORIZATION") == _OTHER_AUTH:
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"other"]
        start_response("401 Unauthorized", [])
        return [b"no auth"]
    if path == "/never":
        if environ.get("HTTP_AUTHORIZATION") != _EXPECTED_AUTH:
            start_response("401 Unauthorized", [])
            return [b"no auth"]
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"ok"]


def test_session_auth_tuple_sets_authorization_header_on_every_request():
    with _wsgiserver(_auth_app), _Session(auth=("user", "pass")) as session:
        assert session.get(f"{_BASE}/never").status_code == 200
        assert session.get(f"{_BASE}/never").status_code == 200


def test_session_auth_basicauth_object_works_the_same():
    with _wsgiserver(_auth_app), _Session(auth=_BasicAuth("user", "pass")) as session:
        assert session.get(f"{_BASE}/never").status_code == 200


def test_per_request_auth_tuple_overrides_session_auth():
    with _wsgiserver(_auth_app), _Session(auth=("user", "pass")) as session:
        assert session.get(f"{_BASE}/auth", auth=("alice", "wonderland")).status_code == 200
        assert session.get(f"{_BASE}/auth").status_code == 200


def test_session_without_auth_does_not_send_authorization_header():
    with _wsgiserver(_auth_app), _Session() as session:
        assert session.get(f"{_BASE}/never").status_code == 401


def test_session_auth_invalid_raises():
    with pytest.raises(NotImplementedError):
        _Session(auth=123)


def test_per_request_auth_invalid_raises():
    with _wsgiserver(_auth_app), _Session() as session, pytest.raises(NotImplementedError):
        session.get(f"{_BASE}/never", auth=object())


@pytest.mark.network
def test_basicauth_end_to_end():
    """End-to-end check against httpbingo's /basic-auth/{user}/{pass}:

    the request goes out, httpbingo decodes the ``Authorization``
    header and answers with a JSON body confirming the credentials.
    Marked ``network`` so the default ``-m 'not network'`` run skips it.
    """
    response = Session().get(
        f"https://{HTTPBIN_HOST}/basic-auth/user/pass",
        auth=BasicAuth("user", "pass"),
    )
    assert response.status_code == 200
    assert response.json() == {
        "authenticated": True,
        "user": "user",
        "authorized": True,
    }


@pytest.mark.network
def test_session_auth_end_to_end():
    """Same, but the auth comes from the session - confirms that
    ``Session(auth=...)`` is wired through ``urlopen`` so the
    ``Authorization`` header actually reaches the server."""
    with Session(auth=BasicAuth("user", "pass")) as session:
        response = session.get(f"https://{HTTPBIN_HOST}/basic-auth/user/pass")
    assert response.status_code == 200
    assert response.json()["authenticated"] is True


# ---------------------------------------------------------------------------
# Surface shared with the new httpx drop-in (see geventhttpclient.httpx)
# ---------------------------------------------------------------------------

import time as _time
from datetime import timedelta as _timedelta
from http.cookiejar import CookieJar as _CookieJar

from geventhttpclient import requests as _requests
from geventhttpclient.useragent import BadStatusCode as _BadStatusCode
from tests.common import wsgiserver as _wsgiserver_httpx

_BASE_HTTPX = f"http://127.0.0.1:{_LISTENER[1]}"


_REDIRECT_STATUS = {
    "/redirect": "301 Moved Permanently",
    "/see-other": "303 See Other",
    "/temporary-redirect": "307 Temporary Redirect",
}


def _shared_app(environ, start_response):
    path = environ["PATH_INFO"]
    if path in _REDIRECT_STATUS:
        start_response(_REDIRECT_STATUS[path], [("Location", "/target")])
        return [b"moved"]
    if path == "/target":
        start_response(
            "200 OK",
            [
                ("Content-Type", "text/plain"),
                ("Set-Cookie", "a=1; Path=/"),
                ("Set-Cookie", "b=2; Path=/"),
            ],
        )
        return [b"done"]
    if path == "/notfound":
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"nope"]
    if path == "/auth":
        if environ.get("HTTP_AUTHORIZATION") == _EXPECTED_AUTH:
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]
        start_response("401 Unauthorized", [])
        return [b"no auth"]
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"ok"]


def test_history_captures_the_redirect_chain():
    with _wsgiserver_httpx(_shared_app), _Session() as session:
        response = session.get(f"{_BASE_HTTPX}/redirect", allow_redirects=True)
    assert response.status_code == 200
    assert len(response.history) == 1
    assert response.history[0].status_code == 301


@pytest.mark.parametrize(
    ("path", "final_method", "final_body"),
    [("/see-other", "GET", None), ("/temporary-redirect", "POST", b"a=1")],
)
def test_history_responses_keep_their_own_request(path, final_method, final_body):
    with _wsgiserver_httpx(_shared_app), _Session() as session:
        response = session.post(f"{_BASE_HTTPX}{path}", data=b"a=1")
    (first,) = response.history
    assert (first.url, first.request.method) == (f"{_BASE_HTTPX}{path}", "POST")
    assert first.request.body == b"a=1"
    assert "content-type" in first.request.headers
    assert (response.url, response.request.method) == (f"{_BASE_HTTPX}/target", final_method)
    assert response.request.body == final_body


def test_elapsed_is_a_timedelta():
    with _wsgiserver_httpx(_shared_app), _Session() as session:
        response = session.get(f"{_BASE_HTTPX}/target")
    assert isinstance(response.elapsed, _timedelta)
    assert response.elapsed.total_seconds() >= 0


class _SlowJSONObject(dict):
    """A JSON object whose encoding takes 0.2 seconds."""

    def items(self):
        _time.sleep(0.2)
        return super().items()


def test_elapsed_starts_when_the_request_is_sent():
    """Like in requests, elapsed leaves out encoding the json body: the wall
    time of the call exceeds it by the 0.2 seconds of the encoding."""
    with _wsgiserver_httpx(_shared_app), _Session() as session:
        started = _time.monotonic()
        response = session.post(f"{_BASE_HTTPX}/target", json=_SlowJSONObject(a=1))
        wall = _timedelta(seconds=_time.monotonic() - started)
    assert response.elapsed < wall - _timedelta(seconds=0.15)


def test_response_cookies_collects_set_cookie():
    with _wsgiserver_httpx(_shared_app), _Session() as session:
        response = session.get(f"{_BASE_HTTPX}/target")
    assert isinstance(response.cookies, _CookieJar)
    assert {cookie.name for cookie in response.cookies} == {"a", "b"}


@pytest.mark.parametrize("client_class", [_Session, _httpx.Client])
def test_session_keeps_the_given_cookiejar(client_class):
    jar = _CookieJar()
    with _wsgiserver_httpx(_shared_app), client_class(cookiejar=jar) as client:
        client.get(f"{_BASE_HTTPX}/target")
        assert client.cookiejar is jar
    assert {cookie.name for cookie in jar} == {"a", "b"}


def _status_app(environ, start_response):
    status = {"/404": "404 Not Found", "/500": "500 Internal Server Error"}[environ["PATH_INFO"]]
    start_response(status, [("Content-Type", "text/plain")])
    return [b"error"]


@pytest.mark.parametrize(
    ("code", "message"),
    [(404, "404 Client Error: Not Found"), (500, "500 Server Error: Internal Server Error")],
    ids=["404", "500"],
)
def test_raise_for_status_raises_http_error(code, message):
    """The HTTPError of requests, with its message, response and request. It
    is the BadStatusCode raise_for_status raised before, with its code."""
    with _wsgiserver_httpx(_status_app), _Session() as session:
        response = session.get(f"{_BASE_HTTPX}/{code}")
    with pytest.raises(_requests.HTTPError) as raised:
        response.raise_for_status()
    error = raised.value
    assert type(error) is _requests.HTTPError
    assert all(
        isinstance(error, base) for base in (_requests.RequestException, OSError, _BadStatusCode)
    )
    assert str(error) == f"{message} for url: {response.url}"
    assert error.response is response
    assert error.request is response.request
    assert error.request.method == "GET"
    assert (error.code, error.url) == (code, response.url)


# ---------------------------------------------------------------------------
# Headers whose value is None - the requests semantics: they are left out
# ---------------------------------------------------------------------------


def test_none_header_is_not_sent():
    with _header_echo_server() as received, _Session() as session:
        session.get(f"{_BASE}/", headers={"X-None": None, "X-Kept": "yes"})
    headers = received[0].headers
    assert "x-none" not in headers
    assert headers["x-kept"] == "yes"


@pytest.mark.parametrize(
    ("field", "session_headers"),
    [("X-Tenant", {"X-Tenant": "acme"}), ("User-Agent", None)],
    ids=["session-header", "default-user-agent"],
)
def test_none_header_removes_the_session_header_of_the_same_name(field, session_headers):
    with _header_echo_server() as received, _Session(headers=session_headers) as session:
        session.get(f"{_BASE}/", headers={field: None})
    headers = received[0].headers
    assert field.lower() not in headers


@pytest.mark.parametrize("field", ["X-Tenant", "User-Agent"], ids=["other-header", "user-agent"])
def test_none_header_in_the_session_headers_is_not_sent(field):
    with _header_echo_server() as received, _Session(headers={field: None}) as session:
        session.get(f"{_BASE}/")
    headers = received[0].headers
    assert field.lower() not in headers


def _json_echo_app(environ, start_response):
    length = int(environ.get("CONTENT_LENGTH") or 0)
    body = environ["wsgi.input"].read(length) if length else b""
    payload = json.dumps(
        {
            "content_type": environ.get("CONTENT_TYPE"),
            "body": body.decode("utf-8"),
        }
    ).encode("utf-8")
    start_response(
        "200 OK",
        [("Content-Type", "application/json"), ("Content-Length", str(len(payload)))],
    )
    return [payload]


@pytest.mark.parametrize(
    ("json_value", "expected_content_type"),
    [
        ({}, "application/json"),
        ([], "application/json"),
        (0, "application/json"),
        (False, "application/json"),
        ("", "application/json"),
        ({"a": 1}, "application/json"),
        (None, None),
    ],
    ids=["empty-dict", "empty-list", "zero", "false", "empty-str", "nonempty-dict", "none"],
)
def test_json_bodies_are_sent(json_value, expected_content_type):
    """``json={}``, ``json=[]`` and other falsy JSON values must still be encoded.

    ``json=None`` means no JSON body, matching ``requests``.
    """
    with _wsgiserver(_json_echo_app), _Session() as session:
        echoed = session.post(f"{_BASE}/", json=json_value).json()
        assert echoed["content_type"] == expected_content_type
        if expected_content_type is None:
            assert echoed["body"] == ""
        else:
            assert json.loads(echoed["body"]) == json_value


def test_headers_without_none_are_sent_unchanged():
    with _header_echo_server() as received, _Session(headers={"X-Default": "keep"}) as session:
        session.get(f"{_BASE}/", headers={"X-Other": "value"})
    headers = received[0].headers
    assert headers["x-default"] == "keep"
    assert headers["x-other"] == "value"


def test_none_in_a_multi_value_header_drops_only_that_value():
    with _header_echo_server() as received, _Session() as session:
        session.get(f"{_BASE}/", headers={"X-Multi": ["a", None]})
    headers = received[0].headers
    assert headers["x-multi"] == "a"


def test_none_line_of_a_headers_instance_is_dropped():
    with _header_echo_server() as received, _Session() as session:
        session.get(f"{_BASE}/", headers=Headers({"X-Multi": ["a", None]}))
    headers = received[0].headers
    assert headers["x-multi"] == "a"


@pytest.mark.parametrize("client_class", [_Session, _httpx.Client])
def test_headers_instance_together_with_json_and_auth(client_class):
    with _header_echo_server() as received, client_class(auth=("user", "pass")) as client:
        client.post(f"{_BASE}/", json={"a": 1}, headers=Headers({"X-Tenant": "a"}))
    tenant_fields = [field for field in received[0].fields if field[0].lower() == "x-tenant"]
    assert tenant_fields == [("X-Tenant", "a")]


# the fields a json body and auth add, whose order is compared
_JSON_AND_AUTH_FIELDS = ("content-type", "authorization")


def _get_json_and_auth_order(names):
    """Return the lowercased names of the fields of a json body and auth, in
    the order of names."""
    return [name.lower() for name in names if name.lower() in _JSON_AND_AUTH_FIELDS]


def _get_json_and_auth_order_of_requests():
    """Return the order of the fields of a json body and auth in requests."""
    request = _real_requests.Request("POST", _BASE, json={"a": 1}, auth=("user", "pass"))
    return _get_json_and_auth_order(request.prepare().headers)


def _get_json_and_auth_order_of_httpx():
    """Return the order of the fields of a json body and auth that httpx sends."""
    sent = []

    def handler(request):
        sent.append(_get_json_and_auth_order(request.headers.keys()))
        return _real_httpx.Response(200)

    with _real_httpx.Client(transport=_real_httpx.MockTransport(handler)) as client:
        client.post(_BASE, json={"a": 1}, auth=("user", "pass"))
    return sent[0]


@pytest.mark.parametrize(
    ("client_class", "get_expected"),
    [
        (_Session, _get_json_and_auth_order_of_requests),
        (_httpx.Client, _get_json_and_auth_order_of_httpx),
    ],
    ids=["requests", "httpx"],
)
def test_json_and_auth_fields_are_sent_in_the_order_of_the_library(client_class, get_expected):
    """The Content-Type of a json body comes before the Authorization of
    auth on the wire, like in requests and httpx."""
    with _header_echo_server() as received, client_class() as client:
        client.post(f"{_BASE}/", json={"a": 1}, auth=("user", "pass"))
    names = [name for name, _ in received[0].fields]
    assert _get_json_and_auth_order(names) == get_expected() == list(_JSON_AND_AUTH_FIELDS)


def _get_authorization_of_requests(session_headers, request_headers, session_auth, request_auth):
    """Return the Authorization header that requests sends."""
    session = _real_requests.Session()
    session.headers.update(session_headers or {})
    session.auth = session_auth
    request = _real_requests.Request("GET", _BASE, headers=request_headers, **request_auth)
    return session.prepare_request(request).headers.get("Authorization")


def _get_authorization_of_httpx(session_headers, request_headers, session_auth, request_auth):
    """Return the Authorization header that httpx sends."""
    sent = []

    def handler(request):
        sent.append(request.headers.get("Authorization"))
        return _real_httpx.Response(200)

    transport = _real_httpx.MockTransport(handler)
    with _real_httpx.Client(
        transport=transport, headers=session_headers, auth=session_auth
    ) as client:
        client.get(_BASE, headers=request_headers, **request_auth)
    return sent[0]


@pytest.mark.parametrize(
    "request_auth",
    [{}, {"auth": None}, {"auth": ("request", "pass")}],
    ids=["no-request-auth", "request-auth-none", "request-auth"],
)
@pytest.mark.parametrize(
    "session_auth", [None, ("session", "pass")], ids=["no-session-auth", "session-auth"]
)
@pytest.mark.parametrize(
    "request_headers",
    [None, {"Authorization": "Bearer request"}],
    ids=["no-request-header", "request-header"],
)
@pytest.mark.parametrize(
    "session_headers",
    [None, {"Authorization": "Bearer session"}],
    ids=["no-session-header", "session-header"],
)
@pytest.mark.parametrize(
    ("client_class", "get_expected"),
    [(_Session, _get_authorization_of_requests), (_httpx.Client, _get_authorization_of_httpx)],
    ids=["requests", "httpx"],
)
def test_authorization_matches_the_library(
    client_class, get_expected, session_headers, request_headers, session_auth, request_auth
):
    """auth, of the request or else of the session, replaces an Authorization
    header of the session and of the request, like in requests and httpx;
    auth=None is the session auth in requests and no auth in httpx."""
    with (
        _header_echo_server() as received,
        client_class(headers=session_headers, auth=session_auth) as client,
    ):
        client.get(f"{_BASE}/", headers=request_headers, **request_auth)
    expected = get_expected(session_headers, request_headers, session_auth, request_auth)
    assert received[0].headers.get("authorization") == expected


# ---------------------------------------------------------------------------
# Exceptions, mirroring requests.exceptions
# ---------------------------------------------------------------------------

import pkgutil as _pkgutil
import types as _types
import zlib as _zlib
from contextlib import contextmanager as _contextmanager
from contextlib import nullcontext as _nullcontext
from unittest import mock as _mock

import gevent as _gevent
import gevent.event as _gevent_event
import httpx as _real_httpx
import requests as _real_requests
import requests.auth as _real_requests_auth
import requests.exceptions as _requests_exceptions
import requests.status_codes as _requests_status_codes

import geventhttpclient as _geventhttpclient
from geventhttpclient import api as _released_api
from geventhttpclient import errors as _errors
from geventhttpclient.connectionpool import ConnectionPool as _ConnectionPool
from geventhttpclient.requests import api as _requests_api
from geventhttpclient.requests import exceptions as _exceptions
from geventhttpclient.requests import status_codes as _status_codes
from tests.common import answering_handler as _answering_handler
from tests.common import assert_pool_slot_is_free as _assert_pool_slot_is_free
from tests.common import dead_port_url as _dead_port_url
from tests.common import read_headers as _read_headers
from tests.common import server as _server

# The public names of requests that geventhttpclient deliberately does not
# provide, with the reason
_NOT_PROVIDED_REQUESTS_NAMES = {
    "PreparedRequest": "Session has no prepare_request() and send(): it builds and sends "
    "a request in one call",
    "Request": "Session has no prepare_request() and send(): it builds and sends a request "
    "in one call",
    "adapters": "the transport adapters of urllib3; the engine is the connection pool of "
    "HTTPClient",
    "certs": "the certifi wrapper of requests; the CA bundle is an ssl_options of Session",
    "check_compatibility": "checks the versions of the dependencies of requests",
    "compat": "the Python 2 and 3 compatibility names of requests",
    "cookies": "the cookie jar of requests; Session keeps an http.cookiejar.CookieJar",
    "help": "the bug report information of requests",
    "hooks": "Session has no event hooks",
    "packages": "the aliases of the vendored modules of requests, like urllib3",
    "structures": "CaseInsensitiveDict; the headers are a geventhttpclient.header.Headers",
    "utils": "the helper functions of requests",
}

_NOT_PROVIDED_REQUESTS_EXCEPTIONS = {
    "InvalidHeader": "an invalid header value raises a ValueError or TypeError before "
    "anything is sent",
    "InvalidProxyURL": "Session takes the proxy as proxy_host and proxy_port, not as a URL",
    "RetryError": "a request is retried on errors only, not on a status, and the last "
    "error is raised",
}

_NOT_PROVIDED_REQUESTS_AUTH_NAMES = {
    "AuthBase": "requests calls an auth on a PreparedRequest, which Session does not build; "
    "auth is turned into an Authorization header",
    "HTTPDigestAuth": "digest auth answers a challenge with a second request; auth is an "
    "Authorization header sent with the first",
    "HTTPProxyAuth": "the credentials for a proxy are the proxy_user and proxy_password of Session",
    "extract_cookies_to_jar": "a helper of requests, imported into requests.auth",
    "parse_dict_header": "a helper of requests, imported into requests.auth",
    "to_native_string": "a helper of requests, imported into requests.auth",
}


def _kind(value):
    if isinstance(value, _types.ModuleType):
        return "module"
    if isinstance(value, type):
        return "class"
    if callable(value):
        return "function"
    return type(value).__name__


def _get_public_requests_names(module):
    """The public names a module of requests defines or exports, its
    submodules included; not the ones it imports for its own use, like
    logging or urllib3."""
    names = {
        name
        for name, value in vars(module).items()
        if not name.startswith("_")
        and (
            name in getattr(module, "__all__", ())
            or (
                value.__name__.startswith("requests.")
                if isinstance(value, _types.ModuleType)
                else getattr(value, "__module__", "").startswith("requests")
            )
        )
    }
    if hasattr(module, "__path__"):
        names |= {
            info.name for info in _pkgutil.iter_modules(module.__path__) if info.name[0] != "_"
        }
    return names


def _get_bases_in(cls, module, names):
    """The names in module of the classes of which cls is a subclass."""
    return {name for name in names if issubclass(cls, getattr(module, name))}


@pytest.mark.parametrize(
    ("theirs", "ours", "not_provided"),
    [
        (_real_requests, _requests, _NOT_PROVIDED_REQUESTS_NAMES),
        (_requests_exceptions, _exceptions, _NOT_PROVIDED_REQUESTS_EXCEPTIONS),
        (_requests_status_codes, _status_codes, {}),
        (_real_requests_auth, _requests.auth, _NOT_PROVIDED_REQUESTS_AUTH_NAMES),
    ],
    ids=["root", "exceptions", "status_codes", "auth"],
)
def test_public_names_match_requests(theirs, ours, not_provided):
    """Every public name of requests is provided with the same kind, the
    exceptions with the same hierarchy and as the same classes as in
    geventhttpclient.requests.exceptions, or it is deliberately not provided."""
    names = _get_public_requests_names(theirs)
    assert set(not_provided) <= names
    provided = sorted(names - set(not_provided))
    assert [name for name in provided if not hasattr(ours, name)] == []
    assert [name for name in not_provided if hasattr(ours, name)] == []
    for name in provided:
        their_value, our_value = getattr(theirs, name), getattr(ours, name)
        assert _kind(our_value) == _kind(their_value), name
        if their_value is getattr(_requests_exceptions, name, None):
            assert our_value is getattr(_exceptions, name)
    classes = [name for name in provided if isinstance(getattr(theirs, name), type)]
    for name in classes:
        our_class, their_class = getattr(ours, name), getattr(theirs, name)
        assert _get_bases_in(our_class, ours, classes) == _get_bases_in(
            their_class, theirs, classes
        ), name
        # a class may derive from an exception of the package too, like
        # ContentDecodingError from a ValueError instead of a urllib3 error
        for builtin in (OSError, ValueError, TypeError, json.JSONDecodeError, Warning):
            assert issubclass(our_class, builtin) or not issubclass(their_class, builtin)


def _send_with_basic_auth_of_requests(username, password):
    """Return the Authorization header that requests sends for an
    HTTPBasicAuth, or the type of the error it raises."""
    request = _real_requests.Request(
        "GET", _BASE, auth=_real_requests_auth.HTTPBasicAuth(username, password)
    )
    try:
        return request.prepare().headers["Authorization"]
    except UnicodeEncodeError as error:
        return type(error)


def _send_with_basic_auth_of_geventhttpclient(username, password):
    """Return the Authorization header that a Session sends for
    geventhttpclient.requests.auth.HTTPBasicAuth, or the type of the error it
    raises."""
    try:
        auth = _requests.auth.HTTPBasicAuth(username, password)
    except UnicodeEncodeError as error:
        return type(error)
    with _header_echo_server() as received, _Session() as session:
        session.get(f"{_BASE}/", auth=auth)
    return received[0].headers["authorization"]


_BASIC_AUTH_CREDENTIALS = {
    "ascii": ("user", "pass"),
    "latin-1": ("\u00fcser", "p\u00e4ss"),
    "bytes": (b"us\xffer", b"pass"),
    "beyond-latin-1": ("\u20acuser", "pass"),
}


@pytest.mark.parametrize(
    ("username", "password"),
    list(_BASIC_AUTH_CREDENTIALS.values()),
    ids=list(_BASIC_AUTH_CREDENTIALS),
)
def test_http_basic_auth_sends_what_requests_sends(username, password):
    """from geventhttpclient import requests; requests.auth.HTTPBasicAuth
    works as auth, with the latin-1 encoding of requests."""
    assert _send_with_basic_auth_of_geventhttpclient(
        username, password
    ) == _send_with_basic_auth_of_requests(username, password)


@pytest.mark.parametrize(
    ("username", "password"),
    [
        credentials
        for name, credentials in _BASIC_AUTH_CREDENTIALS.items()
        if name != "beyond-latin-1"
    ],
    ids=[name for name in _BASIC_AUTH_CREDENTIALS if name != "beyond-latin-1"],
)
def test_http_basic_auth_has_the_attributes_of_requests(username, password):
    ours = _requests.auth.HTTPBasicAuth(username, password)
    theirs = _real_requests_auth.HTTPBasicAuth(username, password)
    assert (ours.username, ours.password) == (theirs.username, theirs.password)
    assert ours == theirs
    assert theirs == ours
    assert ours != _real_requests_auth.HTTPBasicAuth(username, b"other")


# the names of requests that the package root has, for
# "import geventhttpclient as requests"
_ROOT_REQUESTS_NAMES = [
    "Session",
    "session",
    "request",
    "get",
    "options",
    "head",
    "post",
    "put",
    "patch",
    "delete",
]
# the names of requests that only geventhttpclient.requests has
_NOT_AT_THE_ROOT = [
    "Response",
    "codes",
    "status_codes",
    "exceptions",
    "ConnectTimeout",
    "HTTPError",
    "JSONDecodeError",
    "ReadTimeout",
    "RequestException",
    "Timeout",
    "TooManyRedirects",
    "URLRequired",
    "FileModeWarning",
    "RequestsDependencyWarning",
]


def test_package_root_has_the_essentials_of_requests():
    """import geventhttpclient as requests gives Session, session() and the
    request functions of geventhttpclient.requests; the rest of requests,
    like its exceptions, codes and auth, only geventhttpclient.requests has.
    The root keeps the core: auth is geventhttpclient.auth, ConnectionError
    the deprecated alias of RequestError."""
    assert [name for name in _ROOT_REQUESTS_NAMES if name not in _geventhttpclient.__all__] == []
    for name in _ROOT_REQUESTS_NAMES:
        assert getattr(_geventhttpclient, name) is getattr(_requests, name), name
    assert [name for name in _NOT_AT_THE_ROOT if hasattr(_geventhttpclient, name)] == []
    assert _geventhttpclient.auth.__name__ == "geventhttpclient.auth"
    assert _geventhttpclient.api is _released_api
    with pytest.warns(DeprecationWarning):
        assert _geventhttpclient.ConnectionError is _errors.RequestError


@pytest.mark.parametrize("name", _exceptions.__all__)
def test_requests_module_exports_the_requests_exceptions(name):
    assert getattr(_requests, name) is getattr(_exceptions, name)


@pytest.mark.parametrize("name", _released_api.__all__)
def test_api_module_exports_the_request_functions(name):
    assert getattr(_released_api, name) is getattr(_requests_api, name)


@_contextmanager
def _silent_server():
    """A server that accepts connections and never answers."""
    release = _gevent_event.Event()
    with _server(lambda sock, addr: release.wait(5)):
        yield
        release.set()


def _host_without_addresses():
    """getaddrinfo answers without an address, which a real resolver cannot
    be made to do."""
    return _mock.patch.object(_ConnectionPool, "_resolve", return_value=[])


def _redirect_loop_app(environ, start_response):
    start_response("302 Found", [("Location", "/again")])
    return [b""]


def _temporary_redirect_app(environ, start_response):
    environ["wsgi.input"].read()
    start_response("307 Temporary Redirect", [("Location", "/again")])
    return [b""]


_TIMEOUTS = {"connection_timeout": 0.1, "network_timeout": 0.1, "max_retries": 1}
_ConnectionError = _requests.ConnectionError


@pytest.mark.parametrize(
    ("serve", "session_kwargs", "method", "make_url", "kwargs", "expected", "bases", "causes"),
    [
        # default timeouts: Windows retries a connect to a closed port for
        # about 2 s before it reports the refusal
        (
            _nullcontext,
            {"max_retries": 0},
            "GET",
            _dead_port_url,
            {},
            _ConnectionError,
            (),
            (ConnectionRefusedError,),
        ),
        # the server never answers the TLS handshake
        (
            _silent_server,
            _TIMEOUTS,
            "GET",
            lambda: f"https://127.0.0.1:{_LISTENER[1]}/",
            {},
            _requests.ConnectTimeout,
            (_ConnectionError, _requests.Timeout),
            (_errors.RetriesExceeded, _errors.ConnectTimeoutError),
        ),
        (
            _silent_server,
            _TIMEOUTS,
            "GET",
            lambda: _BASE,
            {},
            _requests.ReadTimeout,
            (_requests.Timeout,),
            (_errors.RetriesExceeded, TimeoutError),
        ),
        (
            _silent_server,
            _TIMEOUTS,
            "POST",
            lambda: _BASE,
            {"data": b"a=1"},
            _requests.ReadTimeout,
            (_requests.Timeout,),
            (_errors.RetriesExceeded, TimeoutError),
        ),
        # the server reads no body; 64 MiB is more than the socket buffers
        # of both sides take
        (
            _silent_server,
            _TIMEOUTS,
            "POST",
            lambda: _BASE,
            {"data": b"x" * 64 * 1024 * 1024},
            _ConnectionError,
            (),
            (_errors.RetriesExceeded, _errors.WriteTimeoutError),
        ),
        (
            lambda: _wsgiserver(_redirect_loop_app),
            {"max_redirects": 2},
            "GET",
            lambda: _BASE,
            {},
            _requests.TooManyRedirects,
            (),
            (_errors.TooManyRedirectsError,),
        ),
        (
            _nullcontext,
            {},
            "GET",
            lambda: f"127.0.0.1:{_LISTENER[1]}/",
            {},
            _requests.MissingSchema,
            (ValueError, _errors.MissingSchemeError),
            (_errors.MissingSchemeError,),
        ),
        (
            _nullcontext,
            {},
            "GET",
            lambda: f"ftp://127.0.0.1:{_LISTENER[1]}/",
            {},
            _requests.InvalidSchema,
            (ValueError, _errors.UnsupportedSchemeError),
            (_errors.UnsupportedSchemeError,),
        ),
        (
            _nullcontext,
            {},
            "GET",
            lambda: "http://127.0.0.1:99999/",
            {},
            _requests.InvalidURL,
            (ValueError, _errors.InvalidURL),
            (_errors.InvalidURL,),
        ),
        (
            lambda: _wsgiserver(_temporary_redirect_app),
            {},
            "POST",
            lambda: _BASE,
            {"data": iter([b"a=1"])},
            _requests.UnrewindableBodyError,
            (),
            (_errors.UnrewoundBodyError,),
        ),
        (
            _host_without_addresses,
            {},
            "GET",
            lambda: _BASE,
            {},
            _ConnectionError,
            (),
            (_errors.HostResolutionError,),
        ),
    ],
    ids=[
        "refused",
        "connect-timeout",
        "read-timeout-get",
        "read-timeout-post",
        "write-timeout",
        "redirect-limit",
        "missing-schema",
        "invalid-schema",
        "invalid-url",
        "unrewindable-body",
        "host-without-addresses",
    ],
)
def test_engine_errors_are_translated(
    serve, session_kwargs, method, make_url, kwargs, expected, bases, causes
):
    """The error of the engine is the __cause__, and the error of the last
    attempt its ``original``. Like in requests, an error of the connection
    carries the request, the redirect limit the last redirect response."""
    url = make_url()
    with (
        serve(),
        _Session(**session_kwargs) as session,
        _gevent.Timeout(5),
        pytest.raises(expected) as raised,
    ):
        session.request(method, url, **kwargs)
    error = raised.value
    assert type(error) is expected
    assert all(isinstance(error, base) for base in (_requests.RequestException, OSError, *bases))
    cause = error.__cause__
    assert type(cause) is causes[0]
    if len(causes) > 1:
        assert type(cause.original) is causes[1]
    if causes[-1] is _errors.WriteTimeoutError:
        # like requests, without the ProtocolError of urllib3 around the args
        assert error.args == (("Connection aborted.", cause.original),)
    if expected is _requests.TooManyRedirects:
        assert error.response.status_code == 302
        assert error.request is error.response.request
    elif isinstance(error, (_ConnectionError, _requests.Timeout)):
        assert error.request.url == url
        assert error.response is None


_JSON_BODY = b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nnot json"
_GARBLED_GZIP_BODY = (
    b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 9\r\n\r\nnot gzip!"
)
_TRUNCATED_BODY = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"


def _content_after_iteration(response):
    list(response.iter_content(3))
    return response.content


@pytest.mark.parametrize(
    ("raw", "after", "access", "expected", "bases", "cause"),
    [
        (
            _JSON_BODY,
            "close",
            lambda r: r.json(),
            _requests.JSONDecodeError,
            (_requests.InvalidJSONError, json.JSONDecodeError, ValueError),
            json.JSONDecodeError,
        ),
        (
            _JSON_BODY,
            "close",
            _content_after_iteration,
            _requests.StreamConsumedError,
            (TypeError, RuntimeError, _errors.StreamConsumedError),
            type(None),
        ),
        (
            _GARBLED_GZIP_BODY,
            "close",
            lambda r: r.text,
            _requests.ContentDecodingError,
            (ValueError, _errors.ContentDecodingError),
            _zlib.error,
        ),
        (
            _TRUNCATED_BODY,
            "close",
            lambda r: list(r.iter_lines()),
            _requests.ChunkedEncodingError,
            (),
            _errors.HTTPParseError,
        ),
        (
            _TRUNCATED_BODY,
            "stall",
            lambda r: r.content,
            _requests.ReadTimeout,
            (_requests.Timeout,),
            TimeoutError,
        ),
    ],
    ids=["json-decode", "stream-consumed", "content-decoding", "broken-body", "read-timeout"],
)
def test_body_errors_are_translated(raw, after, access, expected, bases, cause):
    """The errors of the body accesses carry the response, and the request
    from it."""
    handler, release = _answering_handler(raw, after)
    with _server(handler), _Session(network_timeout=0.1) as session, _gevent.Timeout(5):
        response = session.get(_BASE, stream=True)
        with pytest.raises(expected) as raised:
            access(response)
        release.set()
    error = raised.value
    assert type(error) is expected
    assert all(isinstance(error, base) for base in (_requests.RequestException, OSError, *bases))
    assert type(error.__cause__) is cause
    assert error.response is response
    assert error.request is response.request


def _docs_app(environ, start_response):
    if environ["PATH_INFO"] == "/slow":
        _gevent.sleep(1)
    if environ["PATH_INFO"] == "/missing":
        start_response("404 Not Found", [("Content-Length", "0")])
        return [b""]
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"ok"]


def _get_like_the_requests_docs(url, **kwargs):
    """The error handling of the requests documentation, with the requests
    interface of geventhttpclient, which has the exceptions. Returns the body,
    or the name of the except clause that caught the error."""
    from geventhttpclient import requests

    try:
        r = requests.get(url, **kwargs)
        r.raise_for_status()
    except requests.exceptions.HTTPError as err:
        return f"HTTPError {err.response.status_code}"
    except requests.ConnectionError:
        return "ConnectionError"
    except requests.Timeout:
        return "Timeout"
    return r.text


@pytest.mark.parametrize(
    ("make_url", "kwargs", "expected"),
    [
        (lambda: f"{_BASE}/", {}, "ok"),
        (lambda: f"{_BASE}/missing", {}, "HTTPError 404"),
        (_dead_port_url, {}, "ConnectionError"),
        (lambda: f"{_BASE}/slow", {"timeout": 0.1}, "Timeout"),
        (lambda: f"{_BASE}/slow", {"timeout": (5, 0.1)}, "Timeout"),
        (lambda: f"{_BASE}/slow", {"timeout": (0.1, 5)}, "ok"),
    ],
    ids=[
        "ok",
        "http-error",
        "connection-error",
        "timeout",
        "read-timeout",
        "answer-within-read-timeout",
    ],
)
def test_requests_docs_code_runs_on_geventhttpclient(make_url, kwargs, expected):
    with _wsgiserver(_docs_app), _gevent.Timeout(5):
        assert _get_like_the_requests_docs(make_url(), **kwargs) == expected


_PRELOAD_BODY = b"x" * 64 * 1024


def _preload_app(environ, start_response):
    start_response("200 OK", [("Content-Length", str(len(_PRELOAD_BODY)))])
    return [_PRELOAD_BODY]


@pytest.mark.parametrize(
    ("kwargs", "is_preloaded"),
    [({}, True), ({"stream": False}, True), ({"stream": True}, False)],
    ids=["default", "stream-false", "stream-true"],
)
def test_session_reads_the_body_unless_streamed(kwargs, is_preloaded):
    """Like requests, a response is read at once and its connection released,
    unless stream=True; iterating it afterwards gives the read body."""
    with _wsgiserver(_preload_app), _Session() as session, _gevent.Timeout(5):
        response = session.get(_BASE, **kwargs)
        client = session.clientpool.get_client(_BASE)
        if is_preloaded:
            # the only connection of the pool is free for the next request
            _assert_pool_slot_is_free(client)
            assert session.get(_BASE).content == _PRELOAD_BODY
        else:
            # the response holds the connection until its body is read
            with pytest.raises(AssertionError):
                _assert_pool_slot_is_free(client)
        assert b"".join(response.iter_content(4096)) == _PRELOAD_BODY


def _get_with_session(**session_kwargs):
    def get(url):
        with _Session(network_timeout=0.1, **session_kwargs) as session:
            session.get(url)

    return get


@pytest.mark.parametrize(
    ("get", "attempts"),
    [
        (_get_with_session(), 1),
        (_get_with_session(max_retries=2), 3),
        (lambda url: _requests_api.get(url, timeout=0.1), 1),
    ],
    ids=["session", "session-max-retries", "api"],
)
def test_request_is_not_retried_by_default(get, attempts):
    """Like requests, a request that timed out is not sent again, unless
    max_retries is given."""
    received = []
    release = _gevent_event.Event()

    def stalling_handler(sock, addr):
        received.append(_read_headers(sock))
        release.wait(5)

    with _server(stalling_handler), _gevent.Timeout(5), pytest.raises(_requests.ReadTimeout):
        try:
            get(_BASE)
        finally:
            release.set()
    assert len(received) == attempts
