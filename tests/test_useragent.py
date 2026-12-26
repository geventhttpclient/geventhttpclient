import gzip
import traceback
import urllib.request
from email.message import Message
from http.cookiejar import CookieJar, DefaultCookiePolicy
from io import BytesIO, StringIO
from types import MappingProxyType, NoneType

import gevent.event
import gevent.server
import pytest

from geventhttpclient.connectionpool import ConnectionPool
from geventhttpclient.errors import (
    ContentDecodingError,
    InvalidURL,
    MissingSchemeError,
    TooManyRedirectsError,
    UnsupportedSchemeError,
)
from geventhttpclient.header import Headers
from geventhttpclient.response import HTTPParseError
from geventhttpclient.url import URL
from geventhttpclient.useragent import (
    BadStatusCode,
    CompatRequest,
    EmptyResponse,
    RetriesExceeded,
    UnrewoundBodyError,
    UnsupportedRedirectSchemeError,
    UserAgent,
    _encode_multipart_formdata,
)
from tests.common import (
    HTTPBIN_HOST,
    LISTENER,
    LISTENER_URL,
    TEST_HOST,
    TEST_PORT,
    check_upload,
    header_echo_server,
    parse_request_headers,
    read_headers,
    recording_app,
    server,
    stop_server,
    wsgiserver,
)


@pytest.fixture
def tmp_file(tmp_path):
    fpath = tmp_path / "tmp.bin"
    with open(fpath, "wb") as f:
        f.write(b"123456789")
    return fpath


def internal_server_error():
    def wsgi_handler(env, start_response):
        start_response("500 Internal Server Error", [])
        return []

    return wsgi_handler


def check_redirect():
    def wsgi_handler(env, start_response):
        path_info = env.get("PATH_INFO")
        if path_info == "/":
            start_response("301 Moved Permanently", [("Location", LISTENER_URL + "redirected")])
            return []
        else:
            assert path_info == "/redirected"
            start_response("200 OK", [])
            return [b"redirected"]

    return wsgi_handler


def check_redirect_308():
    def wsgi_handler(env, start_response):
        path_info = env.get("PATH_INFO")
        if path_info == "/":
            start_response(
                "308 Permanent Redirect", [("Location", LISTENER_URL + "redirected_308")]
            )
            return []
        else:
            assert path_info == "/redirected_308"
            start_response("200 OK", [])
            return [b"redirected_308"]

    return wsgi_handler


def check_querystring():
    def wsgi_handler(env, start_response):
        querystring = env["QUERY_STRING"]
        start_response("200 OK", [("Content-type", "text/plaim")])
        return [querystring.encode("utf-8")]

    return wsgi_handler


def set_cookie():
    def wsgi_handler(env, start_response):
        start_response("200 OK", [("Set-Cookie", "testcookie=testdata")])
        return []

    return wsgi_handler


def set_cookie_401():
    def wsgi_handler(env, start_response):
        start_response("401 Unauthorized", [("Set-Cookie", "testcookie=testdata")])
        return []

    return wsgi_handler


def return_brotli():
    def wsgi_handler(env, start_response):
        path_info = env.get("PATH_INFO")
        if path_info == "/":
            start_response("200 OK", [("Content-Encoding", "br")])
        return [
            b"\x1b'\x00\x98\x04rq\x88\xa1'\xbf]\x12\xac+g!%\x98\xf4\x02\xc4\xda~)8\xba\x06xO\x11)Y\x02"
        ]

    return wsgi_handler


def test_unicode_post():
    byte_string = b"\xc8\xb9\xc8\xbc\xc9\x85"
    unicode_string = byte_string.decode("utf-8")
    headers = {
        "Content-Length": str(len(byte_string)),
        "Content-Type": "text/plain; charset=utf-8",
    }
    with wsgiserver(check_upload(byte_string, headers)):
        useragent = UserAgent()
        useragent.urlopen(LISTENER_URL, method="POST", payload=unicode_string)


def test_bytes_post():
    headers = {"Content-Length": "5", "Content-Type": "application/octet-stream"}
    with wsgiserver(check_upload(b"12345", headers)):
        useragent = UserAgent()
        useragent.urlopen(LISTENER_URL, method="POST", payload=b"12345")


def test_dict_post_with_content_type():
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    payload = {"foo": "bar"}
    with wsgiserver(set_cookie()):  # lazy. I just want to see that we dont crash making the request
        resp = UserAgent().urlopen(LISTENER_URL, method="POST", payload=payload, headers=headers)
        assert resp.status_code == 200


_FORM_DATA_CASES = [
    ({"a": "1", "b": "2"}, b"a=1&b=2"),
    (MappingProxyType({"a": "1", "b": "2"}), b"a=1&b=2"),
    ([("a", "1"), ("a", "2")], b"a=1&a=2"),
    ((("a", "1"), ("b", "2")), b"a=1&b=2"),
]


@pytest.mark.parametrize(
    ("payload", "body"),
    _FORM_DATA_CASES,
    ids=["dict", "mapping", "list-of-pairs", "tuple-of-pairs"],
)
def test_form_data_post(payload, body):
    headers = {
        "Content-Length": str(len(body)),
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
    }
    with wsgiserver(check_upload(body, headers)), gevent.Timeout(3):
        resp = UserAgent().urlopen(LISTENER_URL, method="POST", payload=payload)
        assert resp.status_code == 200


def test_file_post(tmp_file):
    headers = {"Content-Length": "9", "Content-Type": "application/octet-stream"}
    with wsgiserver(check_upload(b"123456789", headers)):
        useragent = UserAgent()
        with open(tmp_file, "rb") as body:
            useragent.urlopen(LISTENER_URL, method="POST", payload=body)


def test_retry_after_timeout_sends_the_whole_file_again(tmp_file):
    bodies = []
    retried = gevent.event.Event()
    first_done = gevent.event.Event()

    def handler(env, start_response):
        bodies.append(env["wsgi.input"].read())
        if len(bodies) == 1:
            # answer the first request only after the client gave up on it
            retried.wait(5)
            first_done.set()
        start_response("200 OK", [])
        return []

    with wsgiserver(handler), open(tmp_file, "rb") as payload:
        UserAgent(network_timeout=0.2).urlopen(LISTENER_URL, method="PUT", payload=payload)
        retried.set()
        first_done.wait(5)
    assert bodies == [b"123456789", b"123456789"]


class _RetryingUserAgent(UserAgent):
    def _handle_error(self, e, url=None):
        if isinstance(e, BadStatusCode):
            return e
        return super()._handle_error(e, url=url)


@pytest.mark.parametrize("first_status", ["200 OK", "503 Service Unavailable"])
def test_retry_after_an_unwanted_response_sends_the_whole_file_again(tmp_file, first_status):
    bodies = []
    app = recording_app(bodies, (first_status, b""), ("200 OK", b"ok"))

    with wsgiserver(app), open(tmp_file, "rb") as payload:
        payload.seek(4)
        agent = _RetryingUserAgent(network_timeout=1)
        assert agent.urlopen(LISTENER_URL, method="PUT", payload=payload, to_string=True) == b"ok"
    assert bodies == [b"56789", b"56789"]


def test_used_up_payload_is_not_retried():
    bodies = []

    with (
        wsgiserver(recording_app(bodies, ("200 OK", b""))),
        pytest.raises(RetriesExceeded) as excinfo,
    ):
        UserAgent().urlopen(LISTENER_URL, method="PUT", payload=iter([b"abc"]), to_string=True)
    assert isinstance(excinfo.value.original, EmptyResponse)
    assert bodies == [b"abc"]


def test_one_shot_payload_is_retried_if_the_server_did_not_want_it_yet():
    requests = []

    def handler(sock, addr):
        requests.append(sock.recv(4096))
        if len(requests) == 1:
            sock.sendall(b"HTTP/1.1 503 Unavailable\r\nConnection: close\r\n\r\n")
            return
        sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        body = b""
        while not body.endswith(b"0\r\n\r\n"):
            block = sock.recv(4096)
            assert block, "connection closed before the final chunk"
            body += block
        requests.append(body)
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    with server(handler):
        response = _RetryingUserAgent(network_timeout=1).urlopen(
            LISTENER_URL,
            method="PUT",
            payload=iter([b"abc"]),
            headers={"Expect": "100-continue"},
        )
        assert response.status_code == 200
    assert requests[-1] == b"3\r\nabc\r\n0\r\n\r\n"


def test_one_shot_payload_is_retried_after_a_connect_timeout(monkeypatch):
    connect = ConnectionPool._connect_socket
    attempts = []

    def flaky_connect(self, sock, address):
        attempts.append(address)
        if len(attempts) == 1:
            raise TimeoutError("timed out")
        return connect(self, sock, address)

    monkeypatch.setattr(ConnectionPool, "_connect_socket", flaky_connect)
    with wsgiserver(check_upload(b"abc", method="PUT")):
        response = UserAgent().urlopen(LISTENER_URL, method="PUT", payload=iter([b"abc"]))
        assert response.status_code == 200
    assert len(attempts) == 2


@pytest.mark.parametrize(
    ("sent", "fetch"),
    [
        (b"", lambda agent, path: agent.urlopen(LISTENER_URL)),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc",
            lambda agent, path: agent.download(LISTENER_URL, path),
        ),
    ],
    ids=["urlopen-waiting-for-the-head", "download-reading-the-body"],
)
def test_callers_timeout_is_raised_and_not_retried(tmp_path, sent, fetch):
    connections = []
    release = gevent.event.Event()

    def handler(sock, addr):
        connections.append(addr)
        read_headers(sock)
        sock.sendall(sent)
        release.wait(5)

    deadline = gevent.Timeout(0.1)
    with server(handler):
        with pytest.raises(gevent.Timeout) as raised, deadline:
            fetch(UserAgent(max_retries=1), tmp_path / "download.bin")
        release.set()
    assert raised.value is deadline
    assert len(connections) == 1


def _redirect_307_app(bodies):
    def app(env, start_response):
        bodies.append(env["wsgi.input"].read())
        if env["PATH_INFO"] == "/":
            start_response("307 Temporary Redirect", [("Location", "/target")])
        else:
            start_response("200 OK", [])
        return []

    return app


def test_redirect_307_resends_from_the_same_position(tmp_file):
    bodies = []
    with wsgiserver(_redirect_307_app(bodies)), open(tmp_file, "rb") as payload:
        payload.seek(4)
        UserAgent(network_timeout=1).urlopen(LISTENER_URL, method="PUT", payload=payload)
    assert bodies == [b"56789", b"56789"]


class _Chunks:
    """An iterable which starts over when iterated again."""

    def __iter__(self):
        yield b"1234"
        yield b"56789"


def test_redirect_307_resends_an_iterable_which_starts_over():
    bodies = []
    with wsgiserver(_redirect_307_app(bodies)):
        UserAgent(network_timeout=1).urlopen(LISTENER_URL, method="PUT", payload=_Chunks())
    assert bodies == [b"123456789", b"123456789"]


def test_multipart_file(tmp_file):
    with open(tmp_file, "rb") as f:
        headers = {
            "Content-Length": "173",
            "Content-Type": "multipart/form-data; boundary=custom_boundary",
        }
        files = {
            "file": (
                "report.xls",
                f,
                "application/vnd.ms-excel",
                {"Expires": "0"},
                "custom_boundary",
            )
        }

        with wsgiserver(
            check_upload(
                (
                    b"--custom_boundary\r\n"
                    b'Content-Disposition: form-data; name="file"; filename="report.xls"\r\n'
                    b"Content-Type: application/vnd.ms-excel\r\n"
                    b"Expires: 0\r\n"
                    b"\r\n"
                    b"123456789\r\n"
                    b"--custom_boundary--"
                    b"\r\n"
                ),
                headers,
            )
        ):
            useragent = UserAgent()
            useragent.urlopen(LISTENER_URL, method="POST", files=files)


def test_multipart_mixed(tmp_file):
    with open(tmp_file, "rb") as f:
        headers = {
            "Content-Length": "248",
            "Content-Type": "multipart/form-data; boundary=custom_boundary",
        }
        files = {
            "file": (
                "report.xls",
                f,
                "application/vnd.ms-excel",
                {"Expires": "0"},
                "custom_boundary",
            )
        }

        with wsgiserver(
            check_upload(
                (
                    b"--custom_boundary\r\n"
                    b'Content-Disposition: form-data; name="bla"\r\n'
                    b"\r\n"
                    b"sometext\r\n"
                    b"--custom_boundary\r\n"
                    b'Content-Disposition: form-data; name="file"; filename="report.xls"\r\n'
                    b"Content-Type: application/vnd.ms-excel\r\n"
                    b"Expires: 0\r\n"
                    b"\r\n"
                    b"123456789\r\n"
                    b"--custom_boundary--"
                    b"\r\n"
                ),
                headers,
            )
        ):
            useragent = UserAgent()
            useragent.urlopen(LISTENER_URL, method="POST", files=files, bla="sometext")


def test_multipart_boundary_none_in_5_tuple():
    """A 5-tuple with boundary=None must yield a consistent random boundary."""
    body, content_type = _encode_multipart_formdata(
        {"file": ("a.txt", BytesIO(b"hi"), None, None, None)}, None
    )
    boundary = content_type.rsplit("=", 1)[1]
    assert boundary != "None"
    assert body.startswith(b"--%s\r\n" % boundary.encode())
    assert body.endswith(b"--%s--\r\n" % boundary.encode())


def test_multipart_two_custom_boundaries_first_wins():
    """Header and body must use the same boundary when files disagree."""
    body, content_type = _encode_multipart_formdata(
        [
            ("f1", ("a.txt", BytesIO(b"hi"), None, None, "first")),
            ("f2", ("b.txt", BytesIO(b"ho"), None, None, "second")),
        ],
        None,
    )
    assert content_type == "multipart/form-data; boundary=first"
    assert body.startswith(b"--first\r\n")
    assert body.endswith(b"--first--\r\n")
    assert b"second" not in body


def test_multipart_too_long_tuple_raises():
    """File tuples with more than 5 elements must raise a ValueError."""
    with pytest.raises(ValueError):
        _encode_multipart_formdata(
            {"file": ("a.txt", BytesIO(b"hi"), None, None, "b", "extra")}, None
        )


@pytest.mark.parametrize(
    ("field", "filename", "disposition"),
    [
        pytest.param(
            "file",
            'a.txt"\r\nContent-Disposition: form-data; name="is_admin"\r\n\r\ntrue',
            b'Content-Disposition: form-data; name="file"; filename="a.txt%22%0D%0A'
            b'Content-Disposition: form-data; name=%22is_admin%22%0D%0A%0D%0Atrue"',
            id="filename-with-crlf",
        ),
        pytest.param(
            "a\nb",
            "c\rd",
            b'Content-Disposition: form-data; name="a%0Ab"; filename="c%0Dd"',
            id="name-with-lf-filename-with-cr",
        ),
        pytest.param(
            'say "hi"',
            "x.txt",
            b'Content-Disposition: form-data; name="say %22hi%22"; filename="x.txt"',
            id="double-quote",
        ),
    ],
)
def test_multipart_names_cannot_end_the_disposition_header(field, filename, disposition):
    """Like the HTML standard's multipart/form-data encoding: LF, CR and the
    double quote of a field or file name are percent-encoded, so a name
    cannot add headers to its part."""
    body, _ = _encode_multipart_formdata({field: (filename, b"data", None, None, "b")}, None)
    assert body == b"--b\r\n" + disposition + b"\r\n\r\ndata\r\n--b--\r\n"


@pytest.mark.parametrize(
    ("content_type", "extra_headers", "boundary"),
    [
        pytest.param("text/plain\r\nX-Injected: 1", None, "b", id="content-type-with-crlf"),
        pytest.param(None, {"X-Extra": "1\r\nX-Injected: 1"}, "b", id="header-value-with-crlf"),
        pytest.param(None, {"X-Extra\r\nX-Injected": "1"}, "b", id="header-name-with-crlf"),
        pytest.param(None, {"X Extra": "1"}, "b", id="header-name-not-a-token"),
        pytest.param(None, None, "b\r\nX-Injected: 1", id="boundary-with-crlf"),
        pytest.param(None, None, "b ", id="boundary-ending-in-a-space"),
        pytest.param(None, None, "b" * 71, id="boundary-too-long"),
    ],
)
def test_multipart_part_headers_with_line_breaks_are_refused(content_type, extra_headers, boundary):
    """The content type and the extra headers of a part are checked like the
    headers of a request, and a boundary must be one of RFC 2046 section
    5.1.1, before anything is sent."""
    files = {"file": ("a.txt", b"data", content_type, extra_headers, boundary)}
    with header_echo_server() as received, pytest.raises(ValueError):
        UserAgent().urlopen(LISTENER_URL, method="POST", files=files)
    assert received == []


def test_multipart_data_names_cannot_end_the_disposition_header():
    """The names of the data fields of a multipart request are quoted like
    the names of its files."""
    body, _ = _encode_multipart_formdata(
        {"file": ("a.txt", b"x", None, None, "b")}, {'f"\r\nX-Injected: 1': "v"}
    )
    assert b'name="f%22%0D%0AX-Injected: 1"\r\n\r\nv\r\n' in body
    assert b"\r\nX-Injected" not in body


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(
            b'X\r\n--b\r\nContent-Disposition: form-data; name="is_admin"\r\n\r\nt', id="inside"
        ),
        pytest.param(b"--b--\r\n", id="at-the-start"),
    ],
)
def test_multipart_boundary_in_the_content_is_refused(content):
    """RFC 2046 section 5.1.1: content that contains the delimiter of the
    boundary would add parts of its own, so it is refused."""
    with pytest.raises(ValueError, match="boundary occurs"):
        _encode_multipart_formdata({"upload": ("evil.txt", content, None, None, "b")}, None)


def test_multipart_content_with_the_boundary_text_but_no_delimiter_is_sent():
    """Only a delimiter (CRLF, "--", boundary) is refused, not the bare text."""
    body, _ = _encode_multipart_formdata({"f": ("a.txt", b"a--b b", None, None, "b")}, None)
    assert b"\r\n\r\na--b b\r\n--b--\r\n" in body


def test_multipart_extra_header_list_values_are_sent_as_lines():
    """A list value of an extra header of a part is sent as one line per item,
    like in the request head."""
    body, _ = _encode_multipart_formdata(
        {"file": ("a.txt", b"x", None, {"X-Multi": ["a", "b"]}, "b")}, None
    )
    assert b"\r\nX-Multi: a\r\nX-Multi: b\r\n\r\nx\r\n" in body


def test_redirect():
    with wsgiserver(check_redirect()):
        resp = UserAgent().urlopen(LISTENER_URL)
        assert resp.status_code == 200
        assert resp.content == b"redirected"


@pytest.mark.parametrize(
    ("agent_kwargs", "urlopen_kwargs", "limit"),
    [
        ({"max_redirects": 2}, {}, 2),
        ({"max_redirects": 5}, {"max_redirects": 1}, 1),
    ],
    ids=["agent-limit", "call-limit"],
)
def test_redirect_limit_raises_too_many_redirects_error(agent_kwargs, urlopen_kwargs, limit):
    """The message names the limit of the call, which overrides the one of
    the agent; the error carries the redirect response it did not follow."""
    paths = []

    def redirect_loop_app(environ, start_response):
        paths.append(environ["PATH_INFO"])
        start_response("302 Found", [("Location", "/again")])
        return [b""]

    with (
        wsgiserver(redirect_loop_app),
        pytest.raises(TooManyRedirectsError) as raised,
    ):
        UserAgent(**agent_kwargs).urlopen(LISTENER_URL, **urlopen_kwargs)
    assert str(raised.value) == f"URL {LISTENER_URL}: Redirection limit reached ({limit})"
    assert raised.value.response.status_code == 302
    assert len(paths) == limit + 1


def _read_request_target(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(8192)
        if not chunk:
            break
        data += chunk
    return data.split(b" ", 2)[1]


@pytest.mark.parametrize(
    ("reference", "expected_target"),
    [
        ("resource;session=abc", "/resource;session=abc"),
        (
            "dir;prefix=value/resource;session=abc?query=1",
            "/dir;prefix=value/resource;session=abc?query=1",
        ),
        (
            "resource;name=two words?token=a%2Fb%3Bc#ignored",
            "/resource;name=two%20words?token=a%2Fb%3Bc",
        ),
    ],
)
def test_path_parameters_reach_server(reference, expected_target):
    received = []

    def handler(sock, address):
        received.append(_read_request_target(sock))
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    with server(handler), UserAgent() as useragent:
        resp = useragent.urlopen(LISTENER_URL + reference)
        assert resp.status_code == 200
        assert resp.content == b"ok"
    assert received == [expected_target.encode("ascii")]


@pytest.mark.parametrize(
    ("location", "expected_target"),
    [
        ("target;session=new?query=1", "/dir/target;session=new?query=1"),
        (
            LISTENER_URL + "target;token=a%2Fb%3Bc?query=1#ignored",
            "/target;token=a%2Fb%3Bc?query=1",
        ),
        ("?query=2", "/dir/start;session=old?query=2"),
    ],
)
def test_redirect_path_parameters_reach_server(location, expected_target):
    received = []

    def handler(sock, address):
        received.append(_read_request_target(sock))
        if len(received) == 1:
            sock.sendall(
                (
                    f"HTTP/1.1 302 Found\r\nLocation: {location}\r\n"
                    "Content-Length: 0\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
            )
        else:
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    with server(handler), UserAgent() as useragent:
        resp = useragent.urlopen(LISTENER_URL + "dir/start;session=old?original=1")
        assert resp.status_code == 200
        assert resp.content == b"ok"
    assert received == [
        b"/dir/start;session=old?original=1",
        expected_target.encode("ascii"),
    ]


def test_redirect_drops_authorization_across_origins():
    """A caller-supplied Authorization header must not travel to a redirect
    target on a different origin (RFC 9110 section 15.4 asks implementations
    to consider removing it; browsers and requests do the same)."""
    req = CompatRequest("https://example.com/", headers=Headers({"authorization": "Basic x"}))
    req.redirect(302, "https://other.example.com/sub")
    assert "authorization" not in req.headers


def test_redirect_keeps_authorization_for_same_origin():
    req = CompatRequest("https://example.com/", headers=Headers({"authorization": "Basic x"}))
    req.redirect(302, "https://example.com/sub")
    assert req.headers["authorization"] == "Basic x"


def test_redirect_drops_authorization_on_scheme_downgrade():
    """Same host, but https -> http: a different origin, credentials out."""
    req = CompatRequest("https://example.com/", headers=Headers({"authorization": "Basic x"}))
    req.redirect(302, "http://example.com/sub")
    assert "authorization" not in req.headers


def test_redirect_307_rewinds_seekable_payload():
    payload = BytesIO(b"123456789")
    payload.read(3)
    # explicit empty Headers: redirect() drops cookies, which needs a real
    # mapping (pre-existing requirement, unchecked before this change)
    req = CompatRequest("https://example.com/", method="POST", headers=Headers(), payload=payload)
    req.redirect(307, "/other")
    assert payload.tell() == 0


def test_redirect_307_rejects_unrewindable_payload():
    """A consumed iterator cannot be resent; failing loudly beats shipping a
    truncated body under the original length. The same holds for a partially
    consumed generator."""
    req = CompatRequest("https://example.com/", method="POST", payload=iter([b"abc"]))
    with pytest.raises(UnrewoundBodyError):
        req.redirect(307, "/other")

    def two_chunks():
        yield b"a"
        yield b"b"

    generator = two_chunks()
    next(generator)  # half of the body already consumed
    req = CompatRequest("https://example.com/", method="POST", headers=Headers(), payload=generator)
    with pytest.raises(UnrewoundBodyError):
        req.redirect(307, "/other")


def test_redirect_307_rejects_stream_whose_seek_fails():
    """A BufferedReader on a pipe (subprocess.Popen.stdout) has a seek
    attribute, but seek(0) raises OSError (ESPIPE) - not rewindable either,
    and it must surface as UnrewoundBodyError, not as a raw OSError."""

    class PipeLike:
        def seek(self, offset: int, whence: int = 0) -> int:
            raise OSError(29, "Illegal seek")

    req = CompatRequest(
        "https://example.com/", method="POST", headers=Headers(), payload=PipeLike()
    )
    with pytest.raises(UnrewoundBodyError):
        req.redirect(307, "/other")


def test_redirect_307_resends_the_full_body():
    received = []

    def handler(env, start_response):
        # the BytesIO payload has no fileno, so the client streams it chunked
        # and CONTENT_LENGTH is absent; read() drains the de-chunked stream
        body = env["wsgi.input"].read()
        received.append(body)
        if env["PATH_INFO"] == "/":
            start_response("307 Temporary Redirect", [("Location", "target")])
            return []
        start_response("200 OK", [])
        return [body]

    with wsgiserver(handler):
        resp = UserAgent().urlopen(LISTENER_URL, method="POST", payload=BytesIO(b"123456789"))
        assert resp.status_code == 200
        assert resp.content == b"123456789"
        assert received == [b"123456789", b"123456789"]


def test_redirect_refuses_foreign_schemes():
    """A redirect must stay within http(s). The request stays on the original
    URL."""
    req = CompatRequest("https://example.com/", headers=Headers())
    with pytest.raises(UnsupportedRedirectSchemeError):
        req.redirect(302, "ftp://other.example.com/file")
    assert req.url == "https://example.com/"


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("ftp://other.example.com/file", UnsupportedRedirectSchemeError),
        ("http:///file", InvalidURL),
        (f"http://{TEST_HOST}:99999/", InvalidURL),
        ("http://[::1/", InvalidURL),
    ],
    ids=["ftp", "no-host", "port-out-of-range", "bad-ipv6"],
)
def test_redirect_to_a_url_that_cannot_be_requested_is_refused(location, expected):
    def handler(env, start_response):
        start_response("302 Found", [("Location", location)])
        return []

    with wsgiserver(handler), pytest.raises(expected) as raised:
        UserAgent().urlopen(LISTENER_URL)
    assert type(raised.value) is expected


@pytest.mark.parametrize(
    ("url", "expected", "cause"),
    [
        (f"//{TEST_HOST}:{TEST_PORT}/", MissingSchemeError, NoneType),
        (f"{TEST_HOST}:{TEST_PORT}/", MissingSchemeError, NoneType),
        (f"ftp://{TEST_HOST}:{TEST_PORT}/", UnsupportedSchemeError, NoneType),
        ("http:///file", InvalidURL, NoneType),
        (f"http://{TEST_HOST}:99999/", InvalidURL, ValueError),
        ("http://[::1/", InvalidURL, ValueError),
    ],
    ids=["scheme-relative", "no-scheme", "ftp", "no-host", "port-out-of-range", "bad-ipv6"],
)
def test_url_that_cannot_be_requested_is_refused_before_sending(url, expected, cause):
    """Only http and https URLs with a host are requested; anything else
    raises an InvalidURL, which is a ValueError, before a connection is made."""
    with header_echo_server() as received, pytest.raises(expected) as raised:
        UserAgent().urlopen(url)
    assert type(raised.value) is expected
    assert isinstance(raised.value, ValueError)
    assert type(raised.value.__cause__) is cause
    assert received == []


_REDIRECT_METHOD_CASES = [
    ("POST", 301, "GET", b""),
    ("POST", 302, "GET", b""),
    ("POST", 303, "GET", b""),
    ("PUT", 301, "PUT", b"data"),
    ("PUT", 302, "PUT", b"data"),
    ("PUT", 303, "GET", b""),
    ("PATCH", 301, "PATCH", b"data"),
    ("PATCH", 302, "PATCH", b"data"),
    ("DELETE", 301, "DELETE", b"data"),
    ("DELETE", 302, "DELETE", b"data"),
    ("DELETE", 303, "GET", b""),
    ("OPTIONS", 301, "OPTIONS", b"data"),
    ("OPTIONS", 302, "OPTIONS", b"data"),
    ("HEAD", 301, "HEAD", b""),
    ("HEAD", 302, "HEAD", b""),
    ("HEAD", 303, "HEAD", b""),
    ("POST", 307, "POST", b"data"),
    ("POST", 308, "POST", b"data"),
]


@pytest.mark.parametrize(
    ("method", "code", "sent_method", "sent_body"),
    _REDIRECT_METHOD_CASES,
    ids=[f"{method}-{code}" for method, code, _, _ in _REDIRECT_METHOD_CASES],
)
def test_redirect_method_and_body(method, code, sent_method, sent_body):
    """RFC 9110 section 15.4: 303 turns anything but HEAD into GET, 301 and
    302 only POST; every other method is resent with its whole body. A GET
    carries neither the body nor its Transfer-Encoding."""
    received = []

    def handler(env, start_response):
        body = env["wsgi.input"].read()
        if env["PATH_INFO"] == "/":
            start_response(f"{code} Redirect", [("Location", "target")])
            return []
        received.append((env["REQUEST_METHOD"], body, env.get("HTTP_TRANSFER_ENCODING")))
        start_response("200 OK", [])
        return []

    payload = None if method == "HEAD" else b"data"
    headers = {"Transfer-Encoding": "chunked"} if payload else None
    with wsgiserver(handler), gevent.Timeout(3):
        resp = UserAgent().urlopen(LISTENER_URL, method=method, headers=headers, payload=payload)
        assert resp.status_code == 200
    transfer_encoding = "chunked" if sent_body else None
    assert received == [(sent_method, sent_body, transfer_encoding)]


def test_list_header_value_reaches_the_wire_as_two_field_lines():
    """End to end through the UserAgent: a Mapping with a list value arrives
    as two field lines on the wire, never as the Python repr of the list.
    A raw socket server sees the actual request head - gevent's WSGI server
    would silently keep only the last of the duplicate lines."""
    received = []

    def handle(sock, address):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
        received.append(data)
        body = b"ok"
        sock.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )

    server = gevent.server.StreamServer(LISTENER, handle)
    server.start()
    try:
        resp = UserAgent().urlopen(LISTENER_URL, headers={"X-Multi": ["a", "b"]})
        assert resp.status_code == 200
    finally:
        stop_server(server)
    head = received[0].decode("latin-1")
    assert "X-Multi: a\r\nX-Multi: b\r\n" in head
    assert "['a', 'b']" not in head


def test_is_unverifiable_follows_the_redirect_chain():
    """RFC 2965 section 3.3: any request produced by an automatic redirect
    is unverifiable from the user's perspective - same origin or not, like
    urllib.request's redirect handler."""
    req = CompatRequest("https://example.com/", headers=Headers())
    assert req.is_unverifiable() is False
    req.redirect(302, "https://example.com/first-hop")
    assert req.is_unverifiable() is True


def test_strict_policy_skips_cookies_set_after_a_redirect():
    """End to end: the cookie of the redirecting response stays verifiable
    and is stored. The cookie of the redirect target is unverifiable AND
    third-party (different host string), so a strict policy refuses to
    store it. localhost and 127.0.0.1 are the same server here, but
    different hosts for the policy."""

    def handler(env, start_response):
        if env["PATH_INFO"] == "/":
            start_response(
                "302 Found",
                [
                    ("Location", f"http://localhost:{TEST_PORT}/target"),
                    ("Set-Cookie", "first=1; Path=/"),
                ],
            )
            return []
        start_response("200 OK", [("Set-Cookie", "second=2; Path=/")])
        return [b""]

    jar = CookieJar(policy=DefaultCookiePolicy(strict_ns_unverifiable=True))
    with wsgiserver(handler):
        resp = UserAgent(cookiejar=jar).urlopen(LISTENER_URL)
        assert resp.status_code == 200
    assert {cookie.name for cookie in jar} == {"first"}


def test_redirect_308():
    with wsgiserver(check_redirect_308()):
        resp = UserAgent().urlopen(LISTENER_URL)
        assert resp.status_code == 200
        assert resp.content == b"redirected_308"


@pytest.mark.parametrize(
    ("url", "params", "expected"),
    [
        (LISTENER_URL + "?param1=b", {"param2": "hello"}, b"param1=b&param2=hello"),
        (URL(LISTENER_URL + "?param1=b"), {"param2": "hello"}, b"param1=b&param2=hello"),
        (LISTENER_URL + "?param1=b", b"param2=hello", b"param1=b&param2=hello"),
        (LISTENER_URL + "?param1=b", {}, b"param1=b"),
    ],
    ids=["str", "URL", "bytes-params", "empty-params"],
)
def test_params(url, params, expected):
    with wsgiserver(check_querystring()):
        resp = UserAgent().urlopen(url, params=params)
        assert resp.status_code == 200
        assert resp.content == expected


def test_params_quoted():
    with wsgiserver(check_querystring()):
        resp = UserAgent().urlopen(LISTENER_URL + "?a/b", params={"path": "/"})
        assert resp.status_code == 200
        assert resp.content == b"a/b&path=%2F"


@pytest.mark.parametrize("url", ["http://gevent.org/?a=1", URL("http://gevent.org/?a=1")])
def test_params_are_part_of_the_request_url(url):
    request = CompatRequest(url, params={"b": 2})
    assert request.url == request.full_url == "http://gevent.org/?a=1&b=2"
    assert request.url_split.request_uri == request.selector == "/?a=1&b=2"


def test_server_error_with_bytes():
    with wsgiserver(internal_server_error()):
        useragent = UserAgent()
        with pytest.raises(BadStatusCode):
            useragent.urlopen(LISTENER_URL, method="POST", payload=b"12345")


def test_server_error_with_unicode():
    with wsgiserver(internal_server_error()):
        useragent = UserAgent()
        with pytest.raises(BadStatusCode):
            useragent.urlopen(LISTENER_URL, method="POST", payload="12345")


def test_server_error_with_file(tmp_file):
    with wsgiserver(internal_server_error()):
        useragent = UserAgent()
        with pytest.raises(BadStatusCode), open(tmp_file, "rb") as body:
            useragent.urlopen(LISTENER_URL, method="POST", payload=body)


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ([], b"\xe9t\xe9"),
        ([("Content-Encoding", "gzip")], b"not gzip"),
        ([("Content-Encoding", "unknown")], b"body"),
    ],
)
def test_undecodable_error_body_does_not_hide_the_status(headers, body):
    def app(env, start_response):
        start_response("404 Not Found", headers)
        return [body]

    with wsgiserver(app), pytest.raises(BadStatusCode) as excinfo:
        UserAgent().urlopen(LISTENER_URL)
    assert excinfo.value.code == 404
    assert "RESPONSE: HTTP/1.1 404" in excinfo.value.http_log


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br"])
def test_broken_content_encoding_never_becomes_empty_content(encoding):
    def app(env, start_response):
        start_response("200 OK", [("Content-Encoding", encoding)])
        return [b"broken"]

    with wsgiserver(app):
        response = UserAgent().urlopen(LISTENER_URL, debug_stream=StringIO())
    with pytest.raises(ContentDecodingError):
        _ = response.content
    # the stream is consumed, but neither that nor a second attempt turns the
    # broken body into empty content
    assert response.read() == b""
    with pytest.raises(ContentDecodingError):
        _ = response.content


def test_debug_stream_does_not_hide_a_truncated_body():
    def handler(sock, addr):
        sock.recv(4096)
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nshort")
        sock.close()

    with server(handler), pytest.raises(HTTPParseError):
        UserAgent().urlopen(LISTENER_URL, debug_stream=StringIO())


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br"])
def test_content_of_a_head_response_with_content_encoding(encoding):
    def app(env, start_response):
        start_response("200 OK", [("Content-Encoding", encoding), ("Content-Length", "20")])
        return []

    with wsgiserver(app):
        assert UserAgent().urlopen(LISTENER_URL, method="HEAD").content == b""


def test_cookiejar():
    with wsgiserver(set_cookie()):
        useragent = UserAgent(cookiejar=CookieJar())
        assert useragent.urlopen(LISTENER_URL).read() == b""


def test_cookiejar_response_error():
    with wsgiserver(set_cookie_401()):
        useragent = UserAgent(cookiejar=CookieJar())
        with pytest.raises(BadStatusCode):
            assert useragent.urlopen(LISTENER_URL) == b""

        assert (
            next(cookie for cookie in useragent.cookiejar if cookie.name == "testcookie").value
            == "testdata"
        )


def test_brotli_response():
    with wsgiserver(return_brotli()):
        resp = UserAgent().urlopen(LISTENER_URL, params={"path": "/"})
        assert resp.status_code == 200
        assert resp.content == b"https://github.com/gwik/geventhttpclient"


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
@pytest.mark.parametrize("content_first", [False, True], ids=["json-only", "content-first"])
def test_json_decodes_the_cached_content(encoding, content_first):
    body = b'{"ok": true}'

    def app(env, start_response):
        start_response("200 OK", [("Content-Encoding", encoding)])
        return [gzip.compress(body) if encoding == "gzip" else body]

    with wsgiserver(app):
        response = UserAgent().urlopen(LISTENER_URL)
        if content_first:
            assert response.content == body
        assert response.json() == {"ok": True}


@pytest.mark.network
def test_no_form_encoded_header():
    url = f"https://{HTTPBIN_HOST}/headers"
    hdrs = Headers(UserAgent().urlopen(url).json()["headers"])
    print(hdrs)
    assert "content-type" not in hdrs
    assert "content-length" not in hdrs


@pytest.mark.network
def test_download(tmp_path):
    url = "https://proof.ovh.net/files/1Mb.dat"
    fpath = tmp_path / url.rsplit("/", 1)[-1]
    UserAgent().download(url, fpath)
    assert fpath.stat().st_size == 2**20  # 1 MB


def test_download_retry_does_not_duplicate_resumed_data(tmp_path):
    """The first resumed response stalls half way. Without Accept-Ranges, the
    retry starts at the same offset again."""
    path = tmp_path / "download"
    path.write_bytes(b"012")
    ranges = []

    def handler(sock, addr):
        head = sock.recv(4096).decode("latin-1")
        ranges.append(parse_request_headers(head).get("range"))
        sock.sendall(
            b"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 3-9/10\r\n"
            b"Content-Length: 7\r\nConnection: close\r\n\r\n"
        )
        if len(ranges) == 1:
            sock.sendall(b"3456")
            gevent.sleep(0.5)
        else:
            sock.sendall(b"3456789")

    with server(handler):
        agent = UserAgent(network_timeout=0.1)
        agent.download(LISTENER_URL, path, chunk_size=2, resume=True)
    assert ranges == ["bytes=3-", "bytes=3-"]
    assert path.read_bytes() == b"0123456789"


def test_download_writes_the_body_as_received(tmp_path):
    """A resumed download continues the bytes as received, so they are not
    decoded."""
    body = gzip.compress(b"0123456789")

    def app(env, start_response):
        start_response("200 OK", [("Content-Encoding", "gzip")])
        return [body]

    path = tmp_path / "download.gz"
    with wsgiserver(app), gevent.Timeout(3):
        UserAgent().download(LISTENER_URL, path, chunk_size=4)
    assert path.read_bytes() == body


def test_download_raises_retries_exceeded(tmp_path):
    def handler(sock, addr):
        sock.recv(4096)
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\n345")
        gevent.sleep(0.5)

    with server(handler), pytest.raises(RetriesExceeded) as excinfo:
        UserAgent(network_timeout=0.1, max_retries=1).download(LISTENER_URL, tmp_path / "file")
    assert isinstance(excinfo.value.original, TimeoutError)


@pytest.mark.network
def test_httpbin_multipart():
    """Sent a request body with mixed form data:

    --custom_boundary_12345
    Content-Disposition: form-data; name="bla"

    sometext
    --custom_boundary_12345
    Content-Disposition: form-data; name="file"; filename="report.xls"
    Content-Type: application/vnd.ms-excel
    Expires: 0

    1234567890
    --custom_boundary_12345--
    """

    custom_boundary = "custom_boundary_12345"
    files = {
        "file": (
            "report.xls",
            b"1234567890",
            "application/vnd.ms-excel",
            {"Expires": "0"},
            custom_boundary,
        )
    }
    resp = UserAgent().urlopen(
        f"http://{HTTPBIN_HOST}/post", method="POST", files=files, bla="sometext"
    )
    rjson = resp.json()
    request_lines = rjson["data"].splitlines()
    assert request_lines[0] == f"--{custom_boundary}"
    assert request_lines[-1] == f"--{custom_boundary}--"
    assert rjson["headers"]["Content-Type"] == [f"multipart/form-data; boundary={custom_boundary}"]
    assert rjson["files"]["file"] == ["1234567890"]
    assert rjson["form"]["bla"] == ["sometext"]


def test_make_request_without_headers():
    """A caller that hands us headers=None must not crash."""
    request = UserAgent()._make_request("http://example.com/", method="GET", headers=None)
    assert request.method == "GET"
    assert len(request.headers) == 0
    assert request.headers.get("content-type") is None


def test_make_request_still_describes_the_payload():
    """The headers invented for a headerless request still get the payload ones."""
    request = UserAgent()._make_request(
        "http://example.com/", method="POST", headers=None, payload={"a": "b"}
    )
    assert request.headers.get("content-type") == "application/x-www-form-urlencoded; charset=utf-8"
    assert request.headers.get("content-length") == "3"
    assert request.payload == b"a=b"


def test_make_request_uses_the_agents_request_type():
    """The method on the agent exists to pass on its own request type."""

    class CustomRequest(CompatRequest):
        pass

    class CustomAgent(UserAgent):
        request_type = CustomRequest

    made = CustomAgent()._make_request("http://example.com/", method="GET", headers=None)
    assert type(made) is CustomRequest
    assert type(UserAgent()._make_request("http://example.com/")) is CompatRequest


def test_handle_error_keeps_the_traceback_of_the_error():
    """The error hook must not lean on the ambient exception state.

    From inside an ``except`` clause both spellings give the same traceback;
    called once the clause is left, the frames the error came through have
    to stay attached to it.
    """

    def failing():
        raise ValueError("raised deep")

    with pytest.raises(ValueError) as deep:
        failing()

    # the except clause above is left by now
    with pytest.raises(ValueError) as raised:
        UserAgent()._handle_error(deep.value)

    assert "in failing" in "".join(traceback.format_tb(raised.value.__traceback__))


class ResponseInfo:
    """Enough of a response for the cookie jar: headers carrying a Set-Cookie."""

    def __init__(self, set_cookie: str) -> None:
        message = Message()
        message["Set-Cookie"] = set_cookie
        self._message = message

    def info(self) -> Message:
        return self._message


def test_compat_request_is_a_urllib_request():
    """The base class provides the urllib surface with our real values in it."""
    request = CompatRequest("https://example.com:8443/p?a=1", method="post", payload=b"x=1")
    assert isinstance(request, urllib.request.Request)
    assert request.get_method() == "POST"
    assert request.data == b"x=1"
    assert (request.type, request.host, request.selector) == (
        "https",
        "example.com:8443",
        "/p?a=1",
    )
    # get_host is our legacy reading, without the port; the host attribute
    # of the base class carries the netloc
    assert request.get_host() == "example.com"
    assert request.get_type() == "https"


def test_cookiejar_adds_its_cookies_into_the_headers():
    """A secure cookie on https needs request.type, and it must land in the
    headers our client sends, not in an unredirected dict it never reads."""
    request = CompatRequest("https://example.com/p", headers=Headers())
    jar = CookieJar()
    jar.extract_cookies(ResponseInfo("k=v; Path=/; Domain=example.com; Secure"), request)
    assert list(jar)
    jar.add_cookie_header(request)
    assert request.get_header("Cookie") == "k=v"
    assert request.headers.get("cookie") == "k=v"


def test_full_url_assignment_reparses_the_request():
    """Assigning full_url updates url, the split, and the parsed attributes."""
    request = CompatRequest("http://example.com/p")
    request.full_url = "https://other.example:8443/q"
    assert request.url == "https://other.example:8443/q"
    assert request.url_split.host == "other.example"
    # host is the netloc, the base class keeps the port in it
    assert request.host == "other.example:8443"
    assert (request.type, request.selector) == ("https", "/q")


@pytest.mark.parametrize(
    ("method", "attempts"), [("GET", 3), ("POST", 1)], ids=["get-is-retried", "post-is-not"]
)
@pytest.mark.parametrize(
    "sent",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc",
        b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
    ],
    ids=["empty-body", "body-timeout", "unwanted-status"],
)
def test_only_idempotent_requests_are_retried(sent, method, attempts):
    """RFC 9110 section 9.2.2: a non-idempotent request must not be retried
    automatically - the first attempt may have been executed already."""
    connections = []
    release = gevent.event.Event()

    def handler(sock, addr):
        connections.append(addr)
        read_headers(sock)
        sock.sendall(sent)
        release.wait(5)

    agent = _RetryingUserAgent(max_retries=2, network_timeout=0.1)
    with server(handler):
        with pytest.raises(RetriesExceeded):
            agent.urlopen(LISTENER_URL, method=method, to_string=True)
        release.set()
    assert len(connections) == attempts
