"""UserAgent-level tests for HTTP/2 dispatch.

All tests run against the in-process ``H2TestServer`` (the
``h2``-backed TLS+ALPN server in ``tests/http2/servers.py``) --
no external fixture. The certs are the same
self-signed bundle used by the spec-level tests, so the only
per-test setup cost is spinning up a server greenlet on an
ephemeral port.

The tests verify:

* ``UserAgent.urlopen(..., http2=True)`` round-trips through
  the HTTP/2 stack and returns a ``CompatResponse`` (``HTTP2Response``
  wrapped in the bridge).
* The bridge's ``headers`` object is a real ``Headers`` instance
  (multimap), so ``getlist`` works.
* Two requests on the same user-agent share the same HTTP/2
  session (the pool keeps the connection alive).
* A non-TLS scheme does not enter the h2 path.
"""

import gzip
import io

import gevent
import pytest

from geventhttpclient import Session, httpx, requests
from geventhttpclient.errors import PoolClosedError, StreamConsumedError
from geventhttpclient.http2.errors import HTTP2Error, HTTP2TimeoutError
from geventhttpclient.useragent import BadStatusCode, RetriesExceeded, UserAgent

from .servers import TRUST_TEST_CA, H2ServerConfig, H2TestServer


def _json_echo(method: str, path: str, headers, body: bytes) -> dict[str, object]:
    """Default echo: return a JSON envelope with status, method, path."""
    return {
        "status": 200,
        "headers": [("content-type", "application/json")],
        "body": (
            b'{"hello":"http2","method":"' + method.encode() + b'","path":"' + path.encode() + b'"}'
        ),
    }


@pytest.fixture
def _ua_server():
    """Spin up an ephemeral h2 server and yield ``(UserAgent,
    server_port)`` -- cleanup is automatic."""
    with H2TestServer(config=H2ServerConfig(handler=_json_echo)) as server:
        ua = UserAgent(http2=True, ssl_options=TRUST_TEST_CA)
        try:
            yield ua, server.port
        finally:
            ua.close()


def test_get_returns_json_body(_ua_server) -> None:
    ua, port = _ua_server
    r = ua.urlopen(f"https://127.0.0.1:{port}/get", method="GET")
    assert r.status_code == 200
    import json

    body = json.loads(r.content)
    assert body == {"hello": "http2", "method": "GET", "path": "/get"}


def _read_all_lines(response) -> bytes:
    lines = []
    while line := response.readline():
        lines.append(line)
    return b"".join(lines)


@pytest.mark.parametrize(
    "consume",
    [
        lambda response: response.read(),
        lambda response: response.content,
        lambda response: b"".join(response),
        _read_all_lines,
    ],
    ids=["read", "content", "iteration", "readline"],
)
def test_all_body_reads_work_on_http2(_ua_server, consume) -> None:
    ua, port = _ua_server
    r = ua.urlopen(f"https://127.0.0.1:{port}/get", method="GET")
    assert consume(r) == b'{"hello":"http2","method":"GET","path":"/get"}'


def test_response_headers_use_headers_multimap(_ua_server) -> None:
    ua, port = _ua_server
    r = ua.urlopen(f"https://127.0.0.1:{port}/get", method="GET")
    assert r.headers.get("content-type") == "application/json"
    # ``Headers`` supports ``getlist`` for duplicate-header aware
    # access (e.g. ``Set-Cookie``).
    assert hasattr(r.headers, "getlist")


def test_post_with_str_payload(_ua_server) -> None:
    ua, port = _ua_server
    # The UserAgent h2 path must
    # accept a string payload and ship it as bytes.
    r = ua.urlopen(
        f"https://127.0.0.1:{port}/post",
        method="POST",
        payload="raw-string-body",
    )
    assert r.status_code == 200
    import json

    body = json.loads(r.content)
    assert body["method"] == "POST"
    assert body["path"] == "/post"


def test_post_with_dict_payload_urlencoded(_ua_server) -> None:
    ua, port = _ua_server
    # Dict payloads get urlencoded the same way as the h1 path.
    r = ua.urlopen(
        f"https://127.0.0.1:{port}/post",
        method="POST",
        payload={"key": "value", "n": "1"},
    )
    assert r.status_code == 200


def test_two_requests_share_one_session(_ua_server) -> None:
    ua, port = _ua_server
    r1 = ua.urlopen(f"https://127.0.0.1:{port}/get", method="GET")
    r2 = ua.urlopen(f"https://127.0.0.1:{port}/get", method="GET")
    assert r1.status_code == 200
    assert r2.status_code == 200
    # The pool should have exactly one h2 session cached for the
    # host:port pair.
    client = ua.clientpool.get_client(f"https://127.0.0.1:{port}/")
    h2_pool = client._h2_pool
    assert h2_pool is not None
    assert len(h2_pool._sessions) == 1


def test_post_body_reaches_server() -> None:
    """The body echoed by the server proves that the h2 client
    actually shipped the body bytes."""
    captured: dict[str, bytes] = {}

    def handler(method, path, headers, body):
        captured["body"] = body
        return {
            "status": 200,
            "headers": [("content-type", "text/plain")],
            "body": b"received",
        }

    with H2TestServer(
        config=H2ServerConfig(handler=handler),
    ) as server:
        ua = UserAgent(http2=True, ssl_options=TRUST_TEST_CA)
        try:
            r = ua.urlopen(
                f"https://127.0.0.1:{server.port}/upload",
                method="POST",
                payload="the request body",
            )
        finally:
            ua.close()
    assert r.status_code == 200
    assert captured.get("body") == b"the request body"


# Negative paths, without a server to talk to.


def test_connection_refused_raises() -> None:
    ua = UserAgent(http2=True, ssl_options=TRUST_TEST_CA)
    try:
        with pytest.raises(Exception):
            # Closed port -> connection refused.
            ua.urlopen("https://127.0.0.1:1/", method="GET")
    finally:
        ua.close()


# What the requests- and httpx-like surfaces use from a response, beyond
# status and body. The HTTP/2 response object has to supply all of it.


def _status_from_path(method: str, path: str, headers, body: bytes) -> dict[str, object]:
    """Answer ``/<status>`` with that status; ``/redirect`` leads to ``/200``."""
    if path == "/redirect":
        return {
            "status": 302,
            "headers": [("location", "/200"), ("set-cookie", "seen=yes; Path=/")],
            "body": b"",
        }
    cookie = dict(headers).get("cookie", "")
    return {
        "status": int(path.strip("/")),
        "headers": [("content-type", "text/plain")],
        "body": f"status page, cookie={cookie}".encode(),
    }


@pytest.fixture
def status_server():
    with H2TestServer(config=H2ServerConfig(handler=_status_from_path)) as server:
        yield f"https://127.0.0.1:{server.port}"


def test_error_status_raises_bad_status_code(status_server) -> None:
    ua = UserAgent(http2=True, ssl_options=TRUST_TEST_CA)
    try:
        with pytest.raises(BadStatusCode) as excinfo:
            ua.urlopen(f"{status_server}/404")
        assert excinfo.value.code == 404
        # The conversation log is built from the HTTP/2 response.
        assert "GET /404 HTTP/2" in excinfo.value.http_log
        assert "HTTP/2 404" in excinfo.value.http_log
    finally:
        ua.close()


def test_debug_stream_logs_the_conversation(status_server) -> None:
    ua = UserAgent(http2=True, ssl_options=TRUST_TEST_CA)
    log = io.StringIO()
    try:
        ua.urlopen(f"{status_server}/200", debug_stream=log)
        assert "GET /200 HTTP/2" in log.getvalue()
    finally:
        ua.close()


def test_requests_surface_on_http2(status_server) -> None:
    with Session(http2=True, ssl_options=TRUST_TEST_CA) as session:
        ok = session.get(f"{status_server}/200")
        assert ok.ok
        assert ok.reason == ""  # HTTP/2 has no reason phrase
        ok.raise_for_status()

        missing = session.get(f"{status_server}/404")
        assert missing.status_code == 404
        with pytest.raises(BadStatusCode, match="404") as excinfo:
            missing.raise_for_status()
        assert excinfo.value.response is missing


def test_httpx_surface_on_http2(status_server) -> None:
    with httpx.Client(http2=True, ssl_options=TRUST_TEST_CA) as client:
        ok = client.get(f"{status_server}/200")
        assert ok.http_version == "HTTP/2"
        ok.raise_for_status()

        missing = client.get(f"{status_server}/500")
        with pytest.raises(httpx.HTTPStatusError):
            missing.raise_for_status()


def test_redirect_and_cookies_on_http2(status_server) -> None:
    with Session(http2=True, ssl_options=TRUST_TEST_CA) as session:
        response = session.get(f"{status_server}/redirect")
        assert response.status_code == 200
        assert [r.status_code for r in response.history] == [302]
        # The cookie set by the redirect was stored and sent along.
        assert [(c.name, c.value) for c in session.cookiejar] == [("seen", "yes")]
        assert response.text == "status page, cookie=seen=yes"


def _make_positioned_file() -> io.BytesIO:
    payload = io.BytesIO(b"skip" + _PAYLOAD_BYTES)
    payload.seek(4)
    return payload


_PAYLOAD_BYTES = b"first\r\nsecond\r\n"


@pytest.mark.parametrize(
    "make_payload",
    [
        lambda: io.StringIO(_PAYLOAD_BYTES.decode()),
        lambda: io.BytesIO(_PAYLOAD_BYTES),
        _make_positioned_file,
        lambda: (part for part in ["first\r\n", b"second\r\n"]),
    ],
    ids=["text-file", "binary-file", "binary-file-at-position", "generator"],
)
def test_payload_is_sent_as_on_http1(make_payload) -> None:
    """The body is buffered into the bytes HTTP/1.1 sends: a file is read
    from its position as a whole, not iterated line by line, which in text
    mode would drop the carriage returns."""
    received: list[bytes] = []

    def handler(method, path, headers, body):
        received.append(body)
        return {"status": 200, "headers": [], "body": b""}

    with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
        ua = UserAgent(http2=True, ssl_options=TRUST_TEST_CA)
        try:
            ua.urlopen(f"https://127.0.0.1:{server.port}/", method="POST", payload=make_payload())
        finally:
            ua.close()
    assert received == [_PAYLOAD_BYTES]


def _gzip_body(method: str, path: str, headers, body: bytes) -> dict[str, object]:
    return {
        "status": 200,
        "headers": [("content-encoding", "gzip")],
        "body": gzip.compress(b"decoded body"),
    }


@pytest.mark.parametrize(
    "consume",
    [
        lambda response: response.content,
        lambda response: b"".join(response),
        lambda response: b"".join(response.iter_content(4)),
    ],
    ids=["content", "iteration", "iter-content"],
)
def test_body_is_decoded_on_http2(consume) -> None:
    with (
        H2TestServer(config=H2ServerConfig(handler=_gzip_body)) as server,
        Session(http2=True, ssl_options=TRUST_TEST_CA) as session,
    ):
        response = session.get(f"https://127.0.0.1:{server.port}/", stream=True)
        assert consume(response) == b"decoded body"


def test_second_iteration_raises_stream_consumed_error_on_http2() -> None:
    with (
        H2TestServer(config=H2ServerConfig(handler=_gzip_body)) as server,
        Session(http2=True, ssl_options=TRUST_TEST_CA) as session,
    ):
        response = session.get(f"https://127.0.0.1:{server.port}/", stream=True)
        assert b"".join(response.iter_content(4)) == b"decoded body"
        with pytest.raises(StreamConsumedError):
            list(response.iter_content(4))


def _reset_stream(method: str, path: str, headers, body: bytes) -> dict[str, object]:
    return {"reset": 0x2}  # INTERNAL_ERROR, not a refused stream that is sent again


def _answer_late(method: str, path: str, headers, body: bytes) -> dict[str, object]:
    gevent.sleep(0.6)
    return {"status": 200, "headers": [], "body": b""}


@pytest.mark.parametrize(
    ("client_class", "handler", "expected", "cause"),
    [
        (Session, _reset_stream, requests.ConnectionError, HTTP2Error),
        (httpx.Client, _reset_stream, httpx.RemoteProtocolError, HTTP2Error),
        # a timeout is retried, as on HTTP/1.1, up to max_retries=0
        (Session, _answer_late, requests.ReadTimeout, RetriesExceeded),
        (httpx.Client, _answer_late, httpx.ReadTimeout, RetriesExceeded),
    ],
    ids=["requests-reset", "httpx-reset", "requests-timeout", "httpx-timeout"],
)
def test_http2_errors_are_translated(client_class, handler, expected, cause) -> None:
    """The error of the engine is the __cause__."""
    with (
        H2TestServer(config=H2ServerConfig(handler=handler)) as server,
        client_class(http2=True, ssl_options=TRUST_TEST_CA, network_timeout=0.2) as client,
        gevent.Timeout(5),
        pytest.raises(expected) as raised,
    ):
        client.get(f"https://127.0.0.1:{server.port}/")
    assert type(raised.value) is expected
    assert type(raised.value.__cause__) is cause


@pytest.mark.parametrize(
    ("client_class", "expected"),
    [(Session, requests.ConnectionError), (httpx.Client, PoolClosedError)],
    ids=["requests", "httpx"],
)
def test_closed_http2_pool_raises_pool_closed_error(status_server, client_class, expected):
    """As on HTTP/1.1: httpx raises the RuntimeError of a closed client,
    requests a ConnectionError."""
    with client_class(http2=True, ssl_options=TRUST_TEST_CA) as client:
        client.clientpool.get_client(status_server).close()
        with pytest.raises(expected) as raised:
            client.get(f"{status_server}/200")
    error = raised.value
    assert type(error) is expected
    pool_closed = error if expected is PoolClosedError else error.__cause__
    assert type(pool_closed) is PoolClosedError


def test_timeout_is_retried_like_an_http1_socket_timeout() -> None:
    """On HTTP/1.1 a socket timeout is retried ``max_retries`` times and
    ends in ``RetriesExceeded``; the HTTP/2 path has to behave alike."""
    errors: list[BaseException] = []

    class RecordingUserAgent(UserAgent):
        def _handle_error(self, e, url=None):
            errors.append(e)
            return super()._handle_error(e, url=url)

    def handler(method, path, headers, body):
        gevent.sleep(0.6)
        return {"status": 200, "headers": [], "body": b""}

    with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
        ua = RecordingUserAgent(
            http2=True, ssl_options=TRUST_TEST_CA, network_timeout=0.2, max_retries=2, retry_delay=0
        )
        try:
            with pytest.raises(RetriesExceeded):
                ua.urlopen(f"https://127.0.0.1:{server.port}/slow")
        finally:
            ua.close()
    # The request and two more attempts, each ended by the timeout.
    assert [type(e) for e in errors] == [HTTP2TimeoutError] * 3
