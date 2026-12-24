"""Tests for the httpx-compatible interface in geventhttpclient.httpx."""

import ast
import base64
import enum
import gzip
import importlib.util
import inspect
import pkgutil
import ssl
import sys
import zlib
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from operator import attrgetter
from pathlib import Path

import brotli
import gevent
import gevent.event
import httpx as httpx_library
import pytest

from geventhttpclient import errors, httpx, requests
from geventhttpclient.httpx import (
    Client,
    ConnectError,
    ConnectTimeout,
    HTTPError,
    HTTPStatusError,
    InvalidURL,
    ReadTimeout,
    TooManyRedirects,
)
from geventhttpclient.useragent import UserAgent
from tests.common import (
    LISTENER,
    answering_handler,
    dead_port_url,
    header_echo_server,
    read_headers,
    server,
    wsgiserver,
)

BASE = f"http://127.0.0.1:{LISTENER[1]}"


def app(environ, start_response):
    path = environ["PATH_INFO"]
    if path == "/redirect":
        start_response("301 Moved Permanently", [("Location", "/target")])
        return [b"moved"]
    if path == "/loop":
        start_response("301 Moved Permanently", [("Location", "/loop")])
        return [b"loop"]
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
        if environ.get("HTTP_AUTHORIZATION") != EXPECTED_AUTH:
            start_response("401 Unauthorized", [])
            return [b"no auth"]
        start_response("200 OK", [("Content-Type", "application/json")])
        return [b'{"ok": true}']
    if path == "/params":
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [environ["QUERY_STRING"].encode()]
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"ok"]


EXPECTED_AUTH = "Basic " + base64.b64encode(b"user:pass").decode("ascii")


def test_status_predicates():
    with wsgiserver(app), Client() as client:
        ok = client.request("GET", BASE)
        assert ok.status_code == 200
        assert ok.is_success
        assert not ok.is_error
        assert ok

        missing = client.request("GET", f"{BASE}/notfound")
        assert missing.is_client_error and missing.is_error and not missing.is_success


def test_raise_for_status_carries_request_and_response():
    with wsgiserver(app), Client() as client:
        response = client.request("GET", f"{BASE}/notfound")
        with pytest.raises(HTTPStatusError) as exc_info:
            response.raise_for_status()
        error = exc_info.value
        assert isinstance(error, HTTPError)
        assert error.response is response
        assert error.request is not None
        assert error.request.method == "GET"
        assert response.raise_for_status.__doc__


def test_follow_redirects_defaults_to_false_like_httpx():
    with wsgiserver(app), Client() as client:
        response = client.request("GET", f"{BASE}/redirect")
    assert (response.status_code, response.history) == (301, [])
    assert response.is_redirect


def test_follow_redirects_with_own_request():
    with wsgiserver(app), Client() as client:
        followed = client.request("GET", f"{BASE}/redirect", follow_redirects=True)
        assert followed.status_code == 200
        assert followed.history and followed.history[0].status_code == 301


def test_too_many_redirects_translation():
    with (
        wsgiserver(app),
        Client(max_redirects=3) as client,
        pytest.raises(TooManyRedirects) as raised,
    ):
        client.request("GET", f"{BASE}/loop", follow_redirects=True)
    assert type(raised.value.__cause__) is errors.TooManyRedirectsError


def test_base_url_joins_relative_paths():
    with wsgiserver(app), Client(base_url=f"http://127.0.0.1:{LISTENER[1]}") as client:
        response = client.request("GET", "target")
        assert response.status_code == 200 and response.read() == b"done"


def test_session_params_merge_with_request_params():
    with wsgiserver(app), Client(params={"a": "1"}) as client:
        merged = client.request("GET", f"{BASE}/params", params={"b": "2"}).read()
        overridden = client.request("GET", f"{BASE}/params", params={"a": "9"}).read()
        session_only = client.request("GET", f"{BASE}/params").read()
    assert b"a=1" in merged and b"b=2" in merged
    assert b"a=9" in overridden
    assert b"a=1" in session_only


def test_auth_tuple_and_basicauth_send_authorization_header():
    with wsgiserver(app), Client(auth=("user", "pass")) as client:
        assert client.request("GET", f"{BASE}/auth").status_code == 200
    with wsgiserver(app), Client(auth=httpx.BasicAuth("user", "pass")) as client:
        assert client.request("GET", f"{BASE}/auth").status_code == 200


def test_content_alias_and_json_body():
    with wsgiserver(app), Client() as client:
        response = client.request("POST", f"{BASE}/", content=b"payload")
        assert response.status_code == 200
        with pytest.raises(ValueError):
            client.request("POST", f"{BASE}/", content=b"x", json={"a": 1})


def test_iter_bytes_and_iter_text():
    with wsgiserver(app), Client() as client:
        response = client.request("GET", f"{BASE}/target")
        assert b"".join(response.iter_bytes(2)) == b"done"

        fresh = client.request("GET", f"{BASE}/target")
        assert "".join(fresh.iter_text(2)) == "done"


_TEXT = "line one\nline two \u00fc\n"


def _compress_raw_deflate(data):
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return compressor.compress(data) + compressor.flush()


def _compress_gzip_then_br(data):
    return brotli.compress(gzip.compress(data))


# the Content-Encoding header lines and the encoder of each kind of body
_CONTENT_ENCODINGS = {
    "identity": (["identity"], lambda data: data),
    "gzip": (["gzip"], gzip.compress),
    "deflate": (["deflate"], zlib.compress),
    "raw-deflate": (["deflate"], _compress_raw_deflate),
    "br": (["br"], brotli.compress),
    "gzip-br-in-one-line": (["gzip, br"], _compress_gzip_then_br),
    "gzip-br-in-two-lines": (["gzip", "br"], _compress_gzip_then_br),
    "identity-gzip": (["identity, gzip"], gzip.compress),
    # unknown codings are passed through as received
    "compress": (["compress"], lambda data: data),
    "unknown": (["x-unknown"], lambda data: data),
    "gzip-unknown": (["gzip, x-unknown"], lambda data: data),
}


def _encoded_text_app(environ, start_response):
    header_lines, encode = _CONTENT_ENCODINGS[environ["PATH_INFO"].strip("/")]
    start_response(
        "200 OK",
        [("Content-Type", "text/plain; charset=utf-8")]
        + [("Content-Encoding", line) for line in header_lines],
    )
    return [encode(_TEXT.encode())]


@contextmanager
def _stream_with_httpx(url):
    with Client() as client, client.stream("GET", url) as response:
        yield response


@contextmanager
def _stream_with_requests(url):
    with requests.Session() as session, session.get(url, stream=True) as response:
        yield response


# each iterator, with the surface that streams the response and what the
# iterator yields joined into the text of the body
_ITERATORS = {
    "requests-iter_content": (
        _stream_with_requests,
        lambda r: b"".join(r.iter_content(3)).decode(),
    ),
    "requests-iter_content-decoded": (
        _stream_with_requests,
        lambda r: "".join(r.iter_content(3, decode_unicode=True)),
    ),
    "iter_bytes": (_stream_with_httpx, lambda r: b"".join(r.iter_bytes(3)).decode()),
    "iter_text": (_stream_with_httpx, lambda r: "".join(r.iter_text(3))),
    "iter_lines": (_stream_with_httpx, lambda r: "".join(line + "\n" for line in r.iter_lines())),
    "iteration": (_stream_with_httpx, lambda r: b"".join(r).decode()),
}


@pytest.mark.parametrize("content_first", [False, True], ids=["streamed", "after-content"])
@pytest.mark.parametrize("encoding", list(_CONTENT_ENCODINGS))
@pytest.mark.parametrize(("stream", "iterate"), list(_ITERATORS.values()), ids=list(_ITERATORS))
def test_iterators_undo_the_content_encoding(stream, iterate, encoding, content_first):
    """The same decoded body, or the body as received for an unknown coding,
    streamed chunk by chunk or served from the content, which lets the
    iterators run more than once."""
    with wsgiserver(_encoded_text_app), stream(f"{BASE}/{encoding}") as response:
        if content_first:
            assert response.content == _TEXT.encode()
            assert iterate(response) == _TEXT
        assert iterate(response) == _TEXT


def _open_httpx_stream(body, headers=()):
    """Return the context of a streamed httpx response with headers and
    body, from a transport that keeps the body unread."""

    def handler(request):
        return httpx_library.Response(200, headers=headers, stream=httpx_library.ByteStream(body))

    client = httpx_library.Client(transport=httpx_library.MockTransport(handler))
    return client.stream("GET", BASE)


# each iterator of httpx that takes a chunk size, with what it yields
_CHUNKING_ITERATORS = {
    "iter_bytes": lambda r: list(r.iter_bytes(4)),
    "iter_text": lambda r: list(r.iter_text(4)),
    "iter_raw": lambda r: list(r.iter_raw(4)),
}


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize(
    "iterate", list(_CHUNKING_ITERATORS.values()), ids=list(_CHUNKING_ITERATORS)
)
def test_streamed_chunks_match_httpx(iterate, encoding):
    """Every chunk but the last has the chunk size, in bytes or characters,
    whatever the chunks received and decoded."""
    with (
        wsgiserver(_encoded_text_app),
        Client() as client,
        client.stream("GET", f"{BASE}/{encoding}") as response,
    ):
        ours = iterate(response)
    header_lines, encode = _CONTENT_ENCODINGS[encoding]
    headers = [("Content-Type", "text/plain; charset=utf-8")]
    headers += [("Content-Encoding", line) for line in header_lines]
    with _open_httpx_stream(encode(_TEXT.encode()), headers) as response:
        assert ours == iterate(response)


# each iterator that reads the body from the stream, per surface, with the
# error that surface raises when the stream was already consumed
_STREAMING_ITERATORS = {
    "requests-iter_content": (
        requests.Session,
        lambda r: r.iter_content(3),
        requests.StreamConsumedError,
    ),
    "requests-iter_lines": (
        requests.Session,
        lambda r: r.iter_lines(3),
        requests.StreamConsumedError,
    ),
    "httpx-iter_bytes": (Client, lambda r: r.iter_bytes(3), httpx.StreamConsumed),
    "httpx-iter_text": (Client, lambda r: r.iter_text(3), httpx.StreamConsumed),
    "httpx-iter_lines": (Client, lambda r: r.iter_lines(), httpx.StreamConsumed),
    "httpx-iter_raw": (Client, lambda r: r.iter_raw(3), httpx.StreamConsumed),
    "useragent-iteration": (UserAgent, iter, errors.StreamConsumedError),
}


@pytest.mark.parametrize(
    "read_again",
    [lambda iterate, r: list(iterate(r)), lambda iterate, r: r.content],
    ids=["second-iteration", "content"],
)
@pytest.mark.parametrize("iterate_first", [list, next], ids=["complete", "partial"])
@pytest.mark.parametrize(
    ("agent_type", "iterate", "error"),
    list(_STREAMING_ITERATORS.values()),
    ids=list(_STREAMING_ITERATORS),
)
def test_a_streamed_body_is_not_read_again(agent_type, iterate, error, iterate_first, read_again):
    """An iterator reads the body from the stream without keeping it: a
    second iterator and .content raise, also after a complete iteration,
    which shows that the iteration cached nothing."""
    with wsgiserver(_encoded_text_app), agent_type() as agent, gevent.Timeout(3):
        response = agent.urlopen(f"{BASE}/identity")
        iterate_first(iterate(response))
        with pytest.raises(error, match="already streamed") as excinfo:
            read_again(iterate, response)
    assert type(excinfo.value) is error
    assert isinstance(excinfo.value, errors.StreamConsumedError)


def test_iter_raw_after_content_raises():
    """The content is decoded, the bytes as received are gone."""
    with wsgiserver(_encoded_text_app), Client() as client:
        response = client.get(f"{BASE}/gzip")
        assert response.content == _TEXT.encode()
        with pytest.raises(httpx.StreamConsumed):
            list(response.iter_raw())


_ENCODERS = {"gzip": gzip.compress, "deflate": zlib.compress, "br": brotli.compress}
# each way to damage an encoded body
_DAMAGES = {
    "garbled": lambda encoded: b"broken",
    "truncated": lambda encoded: encoded[: len(encoded) // 2],
}


def _damaged_body_app(environ, start_response):
    coding, damage = environ["PATH_INFO"].strip("/").split("/")
    start_response(
        "200 OK", [("Content-Type", "text/plain; charset=utf-8"), ("Content-Encoding", coding)]
    )
    return [_DAMAGES[damage](_ENCODERS[coding](_TEXT.encode() * 20))]


# each access to the decoded body, per surface, with the error that surface
# raises for a body that cannot be decoded
_DECODING_ACCESSES = {
    "useragent-content": (UserAgent, lambda r: r.content, errors.ContentDecodingError),
    "useragent-iteration": (UserAgent, list, errors.ContentDecodingError),
    "requests-content": (requests.Session, lambda r: r.content, requests.ContentDecodingError),
    "requests-json": (requests.Session, lambda r: r.json(), requests.ContentDecodingError),
    "requests-iter_content": (
        requests.Session,
        lambda r: list(r.iter_content(3)),
        requests.ContentDecodingError,
    ),
    "requests-iter_lines": (
        requests.Session,
        lambda r: list(r.iter_lines(3)),
        requests.ContentDecodingError,
    ),
    "httpx-content": (Client, lambda r: r.content, httpx.DecodingError),
    "httpx-text": (Client, lambda r: r.text, httpx.DecodingError),
    "httpx-json": (Client, lambda r: r.json(), httpx.DecodingError),
    "httpx-iter_bytes": (Client, lambda r: list(r.iter_bytes(3)), httpx.DecodingError),
    "httpx-iter_text": (Client, lambda r: list(r.iter_text(3)), httpx.DecodingError),
    "httpx-iter_lines": (Client, lambda r: list(r.iter_lines()), httpx.DecodingError),
}


@pytest.mark.parametrize("damage", list(_DAMAGES))
@pytest.mark.parametrize("coding", list(_ENCODERS))
@pytest.mark.parametrize(
    ("agent_type", "access", "error"),
    list(_DECODING_ACCESSES.values()),
    ids=list(_DECODING_ACCESSES),
)
def test_a_damaged_body_raises_a_decoding_error(agent_type, access, error, coding, damage):
    """The error names the content coding and has the error of zlib or
    brotli as its cause."""
    with wsgiserver(_damaged_body_app), agent_type() as agent, gevent.Timeout(3):
        response = agent.urlopen(f"{BASE}/{coding}/{damage}")
        with pytest.raises(error, match=f"from the {coding} content coding") as excinfo:
            access(response)
    assert type(excinfo.value) is error
    assert isinstance(excinfo.value, errors.ContentDecodingError)
    assert isinstance(excinfo.value.__cause__, (zlib.error, brotli.error))


_GZIPPED_LINES = gzip.compress(b"line1\r\nline2\r\n")


def _read_all_lines(response):
    while response.readline():
        pass


@pytest.mark.parametrize(
    "consume",
    [
        lambda response: response.read(),
        lambda response: response.content,
        lambda response: list(response.iter_bytes(4)),
        lambda response: list(response.iter_raw(4)),
        lambda response: list(response.iter_text(4)),
        lambda response: list(response.iter_lines()),
        list,
        _read_all_lines,
    ],
    ids=[
        "read",
        "content",
        "iter_bytes",
        "iter_raw",
        "iter_text",
        "iter_lines",
        "iteration",
        "readline",
    ],
)
def test_num_bytes_downloaded_counts_the_received_body(consume):
    def gzip_app(environ, start_response):
        start_response("200 OK", [("Content-Encoding", "gzip")])
        return [_GZIPPED_LINES]

    with wsgiserver(gzip_app), Client() as client, client.stream("GET", BASE) as response:
        consume(response)
    # httpx counts the bytes as received, before decoding
    assert response.num_bytes_downloaded == len(_GZIPPED_LINES)


# each answer, as status line, header fields and body
_ANSWERS = {
    "text": ("200 OK", [("Content-Type", "text/plain; charset=utf-8")], "a\nü\r\nb".encode()),
    # every line break of str.splitlines
    "line-breaks": (
        "200 OK",
        [("Content-Type", "text/plain; charset=utf-8")],
        "a\x0bb\x0cc\x1cd\x1de\x1ef\x85g\u2028h\u2029i\r\nj\rk\nl\r".encode(),
    ),
    "json-without-charset": ("200 OK", [("Content-Type", "application/json")], b'{"a": 1}'),
    "latin-1": ("200 OK", [("Content-Type", "text/html; charset=latin-1")], "ü".encode("latin-1")),
    "unknown-charset": ("200 OK", [("Content-Type", "text/plain; charset=x-unknown")], b"a"),
    "undecodable": ("200 OK", [("Content-Type", "text/plain")], b"a\xffb"),
    # the body ends within a multibyte character
    "truncated-multibyte": (
        "200 OK",
        [("Content-Type", "text/plain; charset=utf-8")],
        "a\nü".encode()[:-1],
    ),
    "own-reason-phrase": ("201 Fine", [], b""),
    "redirect": ("301 Moved Permanently", [("Location", "/target")], b""),
    "redirect-without-location": ("302 Found", [], b""),
    "not-modified": ("304 Not Modified", [], b""),
    "client-error": ("404 Not Found", [("Content-Type", "text/plain")], b"nope"),
    "server-error": ("500 Internal Server Error", [], b""),
}


def _describe_response(response, status_error):
    """Return what the httpx API tells about a response whose body is read."""
    try:
        raised = response.raise_for_status() is response
    except status_error as error:
        raised = str(error)
    return {
        **{
            name: getattr(response, name)
            for name in (
                "status_code",
                "reason_phrase",
                "http_version",
                "is_informational",
                "is_success",
                "is_redirect",
                "has_redirect_location",
                "is_client_error",
                "is_server_error",
                "is_error",
                "charset_encoding",
                "default_encoding",
                "encoding",
                "text",
                "is_closed",
                "is_stream_consumed",
                "extensions",
            )
        },
        "read": [response.read(), response.read()],
        "iter_bytes": list(response.iter_bytes(3)),
        "iter_text": list(response.iter_text(3)),
        "iter_lines": list(response.iter_lines()),
        "raise_for_status": raised,
        "bool": bool(response),
        "requests-names": [
            name
            for name in ("ok", "raw", "reason", "is_permanent_redirect", "iter_content")
            if hasattr(response, name)
        ],
        "request-body": hasattr(response.request, "body"),
    }


@pytest.mark.parametrize(("status", "fields", "body"), list(_ANSWERS.values()), ids=list(_ANSWERS))
def test_response_matches_httpx(status, fields, body):
    """A response of the engine tells the same as an httpx response with the
    same status line, header fields and body."""
    fields = [*fields, ("Content-Length", str(len(body)))]
    head = "".join(f"{name}: {value}\r\n" for name, value in fields)
    handler, _ = answering_handler(f"HTTP/1.1 {status}\r\n{head}\r\n".encode() + body)
    with server(handler), Client() as client, gevent.Timeout(3):
        ours = _describe_response(client.get(BASE), HTTPStatusError)
    status_code, reason_phrase = status.split(" ", 1)
    theirs = httpx_library.Response(
        int(status_code),
        headers=fields,
        content=body,
        request=httpx_library.Request("GET", BASE),
        extensions={"reason_phrase": reason_phrase.encode(), "http_version": b"HTTP/1.1"},
    )
    assert ours == _describe_response(theirs, httpx_library.HTTPStatusError)


_STREAMED_BODY = b"0123456789"

# each access to a streamed response
_STREAM_ACCESSES = {
    "unread": lambda response: None,
    "iter_raw-partial": lambda response: next(response.iter_raw(1)),
    "iter_bytes-complete": lambda response: list(response.iter_bytes()),
    "read": lambda response: response.read(),
    "close": lambda response: response.close(),
}


def _describe_stream_state(response):
    """Return what the httpx API tells about the state of a streamed response."""
    try:
        elapsed = type(response.elapsed)
    except RuntimeError as error:
        elapsed = type(error)
    return {
        "is_closed": response.is_closed,
        "is_stream_consumed": response.is_stream_consumed,
        "elapsed": elapsed,
    }


@pytest.mark.parametrize("access", list(_STREAM_ACCESSES.values()), ids=list(_STREAM_ACCESSES))
def test_stream_state_matches_httpx(access):
    """A streamed response is closed and its stream consumed when httpx says
    so: reading the body to its end closes it."""
    handler, _ = answering_handler(
        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(_STREAMED_BODY) + _STREAMED_BODY
    )
    with (
        server(handler),
        Client() as client,
        gevent.Timeout(3),
        client.stream("GET", BASE) as response,
    ):
        access(response)
        ours = _describe_stream_state(response)
    with _open_httpx_stream(_STREAMED_BODY) as response:
        access(response)
        theirs = _describe_stream_state(response)
    assert ours == theirs


def test_elapsed_lasts_until_the_body_is_read():
    """Like in httpx, elapsed ends when the response is closed, here when the
    body that comes 0.1 s after the head was read, not with the head."""

    def handler(sock, addr):
        read_headers(sock)
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n")
        gevent.sleep(0.1)
        sock.sendall(b"body")

    with server(handler), Client() as client, gevent.Timeout(3):
        response = client.get(BASE)
    assert response.elapsed >= timedelta(seconds=0.1)


@pytest.mark.parametrize(
    "default_encoding",
    ["utf-8", "latin-1", lambda content: "latin-1"],
    ids=["utf-8", "latin-1", "function"],
)
def test_default_encoding_matches_httpx(default_encoding):
    """The default encoding decodes a body whose Content-Type names no charset."""
    body = "\u00fc".encode("latin-1")
    handler, _ = answering_handler(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\n" + body)
    with server(handler), Client() as client, gevent.Timeout(3):
        response = client.get(BASE)
    response.default_encoding = default_encoding
    theirs = httpx_library.Response(200, content=body, default_encoding=default_encoding)
    assert (response.encoding, response.text) == (theirs.encoding, theirs.text)


def test_setting_the_encoding_after_the_text_raises():
    with wsgiserver(app), Client() as client:
        response = client.get(BASE)
        response.encoding = "latin-1"
        assert response.text == "ok"
        with pytest.raises(ValueError):
            response.encoding = "utf-8"


_LARGE_BODY = b"x" * (64 * 1024)


def _large_body_app(environ, start_response):
    start_response("200 OK", [("Content-Length", str(len(_LARGE_BODY)))])
    return [_LARGE_BODY]


def _open_with_request(client):
    return nullcontext(client.get(BASE))


@contextmanager
def _open_with_stream(client):
    with client.stream("GET", BASE) as response:
        yield response


@pytest.mark.parametrize(
    ("open_response", "expected"),
    [(_open_with_request, len(_LARGE_BODY)), (_open_with_stream, 0)],
    ids=["request", "stream"],
)
def test_only_stream_leaves_the_body_unread(open_response, expected):
    with (
        wsgiserver(_large_body_app),
        Client() as client,
        gevent.Timeout(3),
        open_response(client) as response,
    ):
        assert response.num_bytes_downloaded == expected


def test_read_responses_free_their_connection():
    """The client has one connection per host; a body left unread would
    hold it."""
    with wsgiserver(_large_body_app), Client() as client, gevent.Timeout(3):
        responses = [client.get(BASE), client.get(BASE)]
    assert [response.content for response in responses] == [_LARGE_BODY, _LARGE_BODY]


def _get_with_client(url):
    with Client(timeout=0.1) as client:
        return client.get(url)


@pytest.mark.parametrize(
    "get",
    [_get_with_client, lambda url: httpx.get(url, timeout=0.1)],
    ids=["client", "module-function"],
)
def test_a_request_is_sent_once_by_default(get):
    connections = []
    release = gevent.event.Event()

    def stalling_handler(sock, addr):
        connections.append(addr)
        read_headers(sock)
        release.wait(5)

    with server(stalling_handler), gevent.Timeout(3):
        with pytest.raises(ReadTimeout):
            get(BASE)
        release.set()
    assert len(connections) == 1


def test_stream_context_closes_response():
    with wsgiserver(app), Client() as client:
        with client.stream("GET", f"{BASE}/target") as response:
            assert response.status_code == 200
        assert response._response._sock is None


def _read_with_get(url):
    return httpx.get(url).content


def _read_with_stream(url):
    with httpx.stream("GET", url) as response:
        return response.content


@pytest.mark.parametrize("read", [_read_with_get, _read_with_stream], ids=["get", "stream"])
def test_module_functions_share_no_cookies(read):
    """Every call of the module level functions has a client of its own, like
    in httpx: a cookie set on one call is not sent on the next."""

    def cookie_app(environ, start_response):
        start_response("200 OK", [("Set-Cookie", "s=1; Path=/")])
        return [environ.get("HTTP_COOKIE", "").encode()]

    with wsgiserver(cookie_app), gevent.Timeout(3):
        read(BASE)
        assert read(BASE) == b""


def _request_with_get(url, **kw):
    response = httpx.get(url, **kw)
    return response.status_code, len(response.history)


def _request_with_stream(url, **kw):
    with httpx.stream("GET", url, **kw) as response:
        return response.status_code, len(response.history)


@pytest.mark.parametrize("call", [_request_with_get, _request_with_stream], ids=["get", "stream"])
@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({}, (301, 0)),
        ({"follow_redirects": False}, (301, 0)),
        ({"follow_redirects": True}, (200, 1)),
    ],
    ids=["default", "off", "on"],
)
def test_module_functions_follow_redirects_only_when_asked(call, kw, expected):
    """Like in httpx, the module level functions do not follow redirects by default."""
    with wsgiserver(app), gevent.Timeout(3):
        assert call(f"{BASE}/redirect", **kw) == expected


@pytest.mark.parametrize("kw", [{"cookies": {}}, {"timeout": 5}], ids=["cookies", "timeout"])
def test_per_request_options_not_supported(kw):
    with Client() as client, pytest.raises(NotImplementedError):
        client.request("GET", BASE, **kw)


@pytest.mark.parametrize(
    ("client_auth", "request_kw", "expected"),
    [
        (("user", "pass"), {}, EXPECTED_AUTH),
        (None, {"auth": ("user", "pass")}, EXPECTED_AUTH),
        (("other", "pass"), {"auth": httpx.BasicAuth("user", "pass")}, EXPECTED_AUTH),
        (("user", "pass"), {"auth": None}, None),
    ],
    ids=["client", "request", "request-wins", "request-without-auth"],
)
def test_per_request_auth(client_auth, request_kw, expected):
    with header_echo_server() as received, Client(auth=client_auth) as client:
        client.get(BASE, **request_kw)
    assert received[0].headers.get("authorization") == expected


@pytest.mark.parametrize(
    ("kw", "field", "expected"),
    [
        ({"cookies": {"a": "1"}}, "cookie", "a=1"),
        ({"auth": ("user", "pass")}, "authorization", EXPECTED_AUTH),
        ({"headers": {"X-Test": "1"}}, "x-test", "1"),
    ],
    ids=["cookies", "auth", "headers"],
)
def test_module_functions_take_the_arguments_of_httpx(kw, field, expected):
    with header_echo_server() as received:
        httpx.get(BASE, **kw)
    assert received[0].headers[field] == expected


def test_elapsed_and_cookies_of_a_read_response():
    with wsgiserver(app), Client() as client:
        response = client.request("GET", f"{BASE}/target")
        assert isinstance(response.elapsed, timedelta)
        assert {cookie.name for cookie in response.cookies} == {"a", "b"}


# the parameters of httpx that geventhttpclient.httpx does not take, with the reason
_MISSING_PARAMETERS = {
    "cert": "deprecated in httpx; a client certificate goes into the ssl_options of the engine",
    "http1": "the engine always speaks HTTP/1.1",
    "mounts": "the engine is the only transport",
    "transport": "the engine is the only transport",
    "limits": "the engine limits the connections per host, with its concurrency option",
    "event_hooks": "the engine has no hooks",
    "default_encoding": "the default encoding is utf-8",
    "extensions": "the engine takes no request extensions",
}


def _describe_parameters(module, name):
    """Return name, kind and default of the parameters of the function name
    of module that httpx has too."""
    return [
        (
            parameter.name,
            parameter.kind,
            "USE_CLIENT_DEFAULT"
            if parameter.default is module.USE_CLIENT_DEFAULT
            else repr(parameter.default),
        )
        for parameter in inspect.signature(attrgetter(name)(module)).parameters.values()
        if parameter.name not in _MISSING_PARAMETERS and parameter.kind is not parameter.VAR_KEYWORD
    ]


_METHODS = ["request", "stream", "get", "options", "head", "post", "put", "patch", "delete"]


@pytest.mark.parametrize("name", ["Client", *_METHODS, *(f"Client.{name}" for name in _METHODS)])
def test_signature_matches_httpx(name):
    """The parameters have the names, kinds and defaults of httpx; Client
    takes the options of the engine as further keyword arguments."""
    assert _describe_parameters(httpx, name) == _describe_parameters(httpx_library, name)


# the names of httpx that geventhttpclient.httpx deliberately does not
# provide, with the reason
_MISSING_NAMES = {
    "__description__": "describes the httpx package",
    "__title__": "describes the httpx package",
    "__version__": "the version of the httpx package",
    "AsyncClient": "concurrency comes from gevent, there is no asyncio API",
    "AsyncBaseTransport": "concurrency comes from gevent, there is no asyncio API",
    "AsyncByteStream": "concurrency comes from gevent, there is no asyncio API",
    "AsyncHTTPTransport": "concurrency comes from gevent, there is no asyncio API",
    "ASGITransport": "concurrency comes from gevent, there is no asyncio API",
    "BaseTransport": "the engine is the only transport",
    "HTTPTransport": "the engine is the only transport",
    "MockTransport": "the engine is the only transport",
    "WSGITransport": "the engine is the only transport",
    "ByteStream": "the body stream of a transport",
    "SyncByteStream": "the body stream of a transport",
    "Auth": "auth is an Authorization header from BasicAuth or a pair, no auth flow",
    "DigestAuth": "auth is an Authorization header from BasicAuth or a pair, no auth flow",
    "FunctionAuth": "auth is an Authorization header from BasicAuth or a pair, no auth flow",
    "NetRCAuth": "auth is an Authorization header from BasicAuth or a pair, no auth flow",
    "Cookies": "cookies are kept in an http.cookiejar.CookieJar, Response.cookies is one",
    "CookieConflict": "raised by Cookies only",
    "Headers": "Response.headers are the Headers of the engine, a repeated field is a list",
    "URL": "Response.url is a str",
    "QueryParams": "params are a mapping, a str or a sequence of pairs",
    "Request": "Client.request builds and sends a request; Response.request is a CompatRequest",
    "RequestNotRead": "raised by Request only",
    "Limits": "the engine limits the connections per host, with its concurrency option",
    "Proxy": "a proxy is given as an http URL",
    "create_ssl_context": "TLS is configured with verify or the ssl_options of the engine",
    "main": "the command line client of httpx",
}


def _get_kind(value):
    """Return what kind of name value is."""
    if isinstance(value, type):
        for kind in (BaseException, enum.Enum):
            if issubclass(value, kind):
                return kind.__name__
        return "class"
    if inspect.isfunction(value):
        return "function"
    return type(value).__name__


def test_names_match_httpx():
    """Every name of httpx is provided or deliberately missing; a missing
    name is not there at all."""
    assert sorted(httpx.__all__) == sorted(set(httpx_library.__all__) - set(_MISSING_NAMES))
    assert [name for name in _MISSING_NAMES if hasattr(httpx, name)] == []


@pytest.mark.parametrize("name", httpx.__all__)
def test_names_are_of_the_kind_of_httpx(name):
    assert _get_kind(getattr(httpx, name)) == _get_kind(getattr(httpx_library, name))


@pytest.mark.parametrize("name", httpx.__all__)
def test_names_show_as_names_of_the_package(name):
    """Like in httpx, a name shows as one of the package, not of the private
    module that defines it."""
    expected = "geventhttpclient.auth" if name == "BasicAuth" else "geventhttpclient.httpx"
    assert getattr(httpx, name).__module__ == expected


def _get_imported_modules(source, package):
    """Return the geventhttpclient modules that source, the code of a module
    of package, imports, also under TYPE_CHECKING. A relative import is
    resolved against package; a name imported from a package counts as the
    module of that name where it is one."""
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                name = f"{base}.{alias.name}"
                imported.add(name if name in sys.modules else base)
    return {name for name in imported if name.split(".")[0] == "geventhttpclient"}


def _get_imports_of_module(name):
    """Return the geventhttpclient modules that the module name imports; a
    compiled extension imports none. The module is found, not imported, so
    that a module that needs an optional dependency is followed too."""
    spec = importlib.util.find_spec(name)
    path = Path(spec.origin)
    if path.suffix != ".py":
        return set()
    return _get_imported_modules(path.read_text(encoding="utf-8"), spec.parent)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import geventhttpclient.requests", {"geventhttpclient.requests"}),
        ("from geventhttpclient.requests import Session", {"geventhttpclient.requests"}),
        ("from geventhttpclient import requests", {"geventhttpclient.requests"}),
        ("from ..requests import Session", {"geventhttpclient.requests"}),
        ("from .. import requests", {"geventhttpclient.requests"}),
        ("from ..requests.models import RequestsResponse", {"geventhttpclient.requests.models"}),
        ("from . import _models", {"geventhttpclient.httpx._models"}),
    ],
    ids=[
        "import",
        "from-module",
        "from-package",
        "relative-from-module",
        "relative-from-package",
        "relative-from-submodule",
        "relative-sibling",
    ],
)
def test_imported_modules_are_found(source, expected):
    """The import graph below sees an import of a module of the httpx
    package, absolute or relative."""
    assert _get_imported_modules(source, "geventhttpclient.httpx") == expected


def test_httpx_does_not_import_the_requests_interface():
    """The httpx interface is built on the core: no module it imports,
    directly or through other modules, belongs to geventhttpclient.requests.
    The package geventhttpclient, which Python imports before any of its
    modules, is not followed."""
    pending = [
        "geventhttpclient.httpx",
        *(f"geventhttpclient.httpx.{info.name}" for info in pkgutil.iter_modules(httpx.__path__)),
    ]
    reached = set()
    while pending:
        name = pending.pop()
        if name not in reached:
            reached.add(name)
            pending.extend(_get_imports_of_module(name) - {"geventhttpclient"})
    assert "geventhttpclient.httpx._client" in reached
    assert sorted(name for name in reached if name.startswith("geventhttpclient.requests")) == []


def test_codes_match_httpx():
    assert [(code.name, code.value, code.phrase, str(code)) for code in httpx.codes] == [
        (code.name, code.value, code.phrase, str(code)) for code in httpx_library.codes
    ]
    assert httpx.codes.not_found == httpx_library.codes.not_found == 404
    assert httpx.codes.get_reason_phrase(999) == httpx_library.codes.get_reason_phrase(999) == ""


_MIRRORED_EXCEPTIONS = [
    name for name in httpx.__all__ if _get_kind(getattr(httpx, name)) == "BaseException"
]


@pytest.mark.parametrize("name", _MIRRORED_EXCEPTIONS)
def test_exception_hierarchy_matches_httpx(name):
    ours = getattr(httpx, name)
    theirs = getattr(httpx_library, name)
    assert name in httpx.__all__
    assert {other for other in _MIRRORED_EXCEPTIONS if issubclass(ours, getattr(httpx, other))} == {
        other for other in _MIRRORED_EXCEPTIONS if issubclass(theirs, getattr(httpx_library, other))
    }
    for builtin in (OSError, ValueError, TypeError, RuntimeError):
        assert issubclass(ours, builtin) or not issubclass(theirs, builtin)


_TIMEOUTS = {"timeout": (0.1, 0.1), "max_retries": 1}


@pytest.mark.parametrize(
    ("method", "make_url", "client_kwargs", "expected"),
    [
        # default timeouts: Windows retries a connect to a closed port for
        # about 2 s before it reports the refusal
        ("GET", dead_port_url, {"max_retries": 0}, ConnectError),
        # the server never answers the TLS handshake
        ("GET", lambda: f"https://127.0.0.1:{LISTENER[1]}/", _TIMEOUTS, ConnectTimeout),
        # like in httpx, a single timeout applies to the connect too
        ("GET", lambda: f"https://127.0.0.1:{LISTENER[1]}/", {"timeout": 0.1}, ConnectTimeout),
        (
            "GET",
            lambda: f"https://127.0.0.1:{LISTENER[1]}/",
            {"timeout": httpx.Timeout(5.0, connect=0.1)},
            ConnectTimeout,
        ),
        ("GET", lambda: BASE, {"timeout": 0.1}, ReadTimeout),
        ("GET", lambda: BASE, _TIMEOUTS, ReadTimeout),
        ("POST", lambda: BASE, _TIMEOUTS, ReadTimeout),
        ("GET", lambda: f"127.0.0.1:{LISTENER[1]}/", {}, httpx.UnsupportedProtocol),
        ("GET", lambda: f"ftp://127.0.0.1:{LISTENER[1]}/", {}, httpx.UnsupportedProtocol),
        ("GET", lambda: "http://127.0.0.1:99999/", {}, InvalidURL),
        # an IPv6 address has no IPv4 address to resolve to
        ("GET", lambda: f"http://[::1]:{LISTENER[1]}/", {"disable_ipv6": True}, ConnectError),
    ],
    ids=[
        "refused",
        "connect-timeout",
        "connect-timeout-float",
        "connect-timeout-object",
        "read-timeout-float",
        "read-timeout-get",
        "read-timeout-post",
        "missing-scheme",
        "unsupported-scheme",
        "invalid-url",
        "unresolvable-host",
    ],
)
def test_engine_errors_are_translated(method, make_url, client_kwargs, expected):
    release = gevent.event.Event()

    # less than the connect timeout of the engine
    with server(lambda sock, addr: release.wait(5)), gevent.Timeout(4):
        with Client(**client_kwargs) as client, pytest.raises(expected) as raised:
            client.request(method, make_url())
        release.set()
    assert type(raised.value) is expected


def _get(client, head_read):
    return client.get(BASE)


_TRUNCATED_BODY = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"

_BODY_ACCESSES = {
    "read": lambda response: response.read(),
    "content": lambda response: response.content,
    "text": lambda response: response.text,
    "json": lambda response: response.json(),
    "iter-bytes": lambda response: list(response.iter_bytes()),
    "iter-text": lambda response: list(response.iter_text()),
    "iter-lines": lambda response: list(response.iter_lines()),
    "iter-raw": lambda response: list(response.iter_raw()),
}


def _post_unread_body(client, head_read):
    # 64 MiB is more than the socket buffers of both sides take
    client.post(BASE, content=b"x" * (64 * 1024 * 1024))


def _get_and_access_body(name):
    def access(client, head_read):
        with client.stream("GET", BASE) as response:
            head_read.set()
            _BODY_ACCESSES[name](response)

    return access


@pytest.mark.parametrize(
    ("raw", "after", "access", "expected", "cause"),
    [
        (
            b"HTTP/1.1 302 Found\r\nLocation: ftp://127.0.0.1/\r\nContent-Length: 0\r\n\r\n",
            "close",
            _get,
            httpx.UnsupportedProtocol,
            errors.UnsupportedRedirectSchemeError,
        ),
        (
            b"HTTP/1.1 abc\r\n\r\n",
            "close",
            _get,
            httpx.RemoteProtocolError,
            errors.HTTPParseError,
        ),
        (b"", "close", _get, httpx.RemoteProtocolError, errors.HTTPConnectionClosed),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
            "close",
            _get,
            httpx.RemoteProtocolError,
            errors.HTTPParseError,
        ),
        *[
            (
                _TRUNCATED_BODY,
                "close",
                _get_and_access_body(name),
                httpx.RemoteProtocolError,
                errors.HTTPParseError,
            )
            for name in _BODY_ACCESSES
        ],
        (_TRUNCATED_BODY, "stall", _get_and_access_body("read"), ReadTimeout, TimeoutError),
        (b"", "stall", _post_unread_body, httpx.WriteTimeout, errors.RetriesExceeded),
        (
            _TRUNCATED_BODY,
            "reset",
            _get_and_access_body("read"),
            httpx.ReadError,
            ConnectionResetError,
        ),
    ],
    ids=[
        "redirect-to-ftp",
        "bad-status-line",
        "closed-before-answer",
        "bad-chunk-size",
        *[f"body-cut-off-{name}" for name in _BODY_ACCESSES],
        "body-read-timeout",
        "write-timeout",
        "body-reset",
    ],
)
def test_answer_errors_are_translated(raw, after, access, expected, cause):
    """The error of the engine is the __cause__."""
    head_read = gevent.event.Event()
    handler, release = answering_handler(raw, after, head_read)
    with (
        server(handler),
        Client(network_timeout=0.1, max_retries=0, follow_redirects=True) as client,
        gevent.Timeout(5),
    ):
        with pytest.raises(expected) as raised:
            access(client, head_read)
        release.set()
    error = raised.value
    assert type(error) is expected
    assert type(error.__cause__) is cause
    # UserAgent attaches no request to the error of a refused redirect
    assert (error.request is not None) is (cause is not errors.UnsupportedRedirectSchemeError)


@pytest.mark.parametrize(
    ("client_class", "kwargs", "expected"),
    [
        # httpx rejects a header whose value is None, requests leaves it out
        (Client, {"headers": {"X-None": None}}, TypeError),
        (Client, {"headers": {"X-Split": "a\r\nb"}}, ValueError),
        (Client, {"data": "a=1", "files": {"f": b"x"}}, ValueError),
        (requests.Session, {"headers": {"X-Split": "a\r\nb"}}, ValueError),
        (requests.Session, {"data": "a=1", "files": {"f": b"x"}}, ValueError),
    ],
    ids=[
        "httpx-none-header-value",
        "httpx-header-value-with-crlf",
        "httpx-str-data-with-files",
        "requests-header-value-with-crlf",
        "requests-str-data-with-files",
    ],
)
def test_invalid_request_raises_its_own_error(client_class, kwargs, expected):
    with client_class() as client, pytest.raises(expected) as raised:
        client.request("POST", BASE, **kwargs)
    assert not isinstance(raised.value, (HTTPError, requests.RequestException))


@pytest.mark.parametrize(
    ("client_class", "expected"),
    [(Client, errors.PoolClosedError), (requests.Session, requests.ConnectionError)],
    ids=["httpx", "requests"],
)
def test_closed_pool_raises_pool_closed_error(client_class, expected):
    """httpx raises a RuntimeError for a closed client, which PoolClosedError
    is; requests raises a ConnectionError for the closed pool of urllib3."""
    with client_class() as client:
        client.clientpool.get_client(BASE).close()
        with pytest.raises(expected) as raised:
            client.request("GET", BASE)
    error = raised.value
    assert type(error) is expected
    pool_closed = error if expected is errors.PoolClosedError else error.__cause__
    assert type(pool_closed) is errors.PoolClosedError


@pytest.mark.parametrize("client_class", [Client, requests.Session], ids=["httpx", "requests"])
@pytest.mark.parametrize(
    "interruption", [gevent.GreenletExit(), gevent.Timeout()], ids=["killed", "callers-timeout"]
)
def test_interruption_is_raised_as_it_is(interruption, client_class):
    requested = gevent.event.Event()
    release = gevent.event.Event()

    def handler(sock, addr):
        read_headers(sock)
        requested.set()
        release.wait(5)

    def fetch(client):
        try:
            client.request("GET", BASE)
        except BaseException as error:
            return error

    with server(handler), client_class() as client:
        fetching = gevent.spawn(fetch, client)
        requested.wait(5)
        fetching.kill(interruption)
        release.set()
    assert fetching.value is interruption


@pytest.mark.parametrize(
    "cookies",
    [{"a": "1", "b": "2"}, [("a", "1"), ("b", "2")], None],
    ids=["dict", "pairs", "cookiejar"],
)
def test_client_sends_its_cookies(cookies):
    if cookies is None:
        cookies = httpx_library.Cookies({"a": "1", "b": "2"}).jar
    with header_echo_server() as received, Client(cookies=cookies) as client:
        client.get(BASE)
    assert received[0].headers["cookie"] == "a=1; b=2"


def _describe_sent_request(headers, query):
    """Return what a client sent of what its headers, cookies and params set."""
    return {
        "x-test": headers.get("x-test"),
        "cookie": headers.get("cookie"),
        "has-user-agent": "user-agent" in headers,
        "query": query,
    }


# each change of the headers, cookies and params of a client
_CLIENT_CHANGES = {
    "headers-item": lambda client: client.headers.update({"X-Test": "1"}),
    "headers": lambda client: setattr(client, "headers", {"X-Test": "1"}),
    "cookies": lambda client: setattr(client, "cookies", {"a": "1"}),
    "params": lambda client: setattr(client, "params", {"a": "1"}),
    "params-str": lambda client: setattr(client, "params", "a=1&b=2"),
}


@pytest.mark.parametrize("change", list(_CLIENT_CHANGES.values()), ids=list(_CLIENT_CHANGES))
def test_client_attributes_match_httpx(change):
    """What is changed on the headers, cookies and params of a client is sent
    with the next request, like in httpx."""
    with header_echo_server() as received, Client() as client:
        change(client)
        client.get(f"{BASE}/")
    query = received[0].request_line.split()[1].partition("?")[2]
    ours = _describe_sent_request(received[0].headers, query)

    sent = []

    def handler(request):
        sent.append(_describe_sent_request(request.headers, request.url.query.decode()))
        return httpx_library.Response(200)

    with httpx_library.Client(transport=httpx_library.MockTransport(handler)) as client:
        change(client)
        client.get(f"{BASE}/")
    assert ours == sent[0]


def test_verify_with_an_ssl_context_is_not_supported():
    with pytest.raises(NotImplementedError):
        Client(verify=ssl.create_default_context())


def test_none_default_header_value_raises_a_type_error():
    with pytest.raises(TypeError):
        Client(headers={"X-None": None})
