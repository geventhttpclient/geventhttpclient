"""``HTTPClient.request_h2``: what goes on the wire, what is rejected
before it gets there, timeouts and connection reuse, against the local
TLS test servers."""

import ssl
import time
from collections.abc import Iterator
from typing import Any

import gevent
import pytest

from geventhttpclient import HTTPClient
from geventhttpclient.http2.errors import HTTP2Error, HTTP2TimeoutError
from geventhttpclient.http2.pool import HTTP2ConnectionPool
from geventhttpclient.http2.session import RECEIVE_WINDOW_SIZE

from .servers import (
    CERT_FILE,
    KEY_FILE,
    TRUST_TEST_CA,
    H1OnlyTestServer,
    H2ServerConfig,
    H2TestServer,
)

RequestLog = list[tuple[str, str, dict[str, str], bytes]]


@pytest.fixture
def echo_server() -> Iterator[tuple[H2TestServer, RequestLog]]:
    """A server that records every request and answers with its body."""
    requests: RequestLog = []

    def handler(method, path, headers, body):
        requests.append((method, path, dict(headers), body))
        return {"status": 200, "headers": [("content-type", "text/plain")], "body": body}

    with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
        yield server, requests


def make_client(server: Any, host: str = "127.0.0.1", **kw: Any) -> HTTPClient:
    kw.setdefault("ssl_options", TRUST_TEST_CA)
    return HTTPClient(host, port=server.port, ssl=True, http2=True, **kw)


# What is sent


def test_authority_defaults_to_host_and_port(echo_server) -> None:
    server, requests = echo_server
    client = make_client(server)
    try:
        client.request_h2("GET", "/")
        assert requests[0][2][":authority"] == f"127.0.0.1:{server.port}"
    finally:
        client.close()


def test_host_header_becomes_authority(echo_server) -> None:
    server, requests = echo_server
    client = make_client(server)
    try:
        client.request_h2("GET", "/", headers={"Host": "virtual.example"})
        headers = requests[0][2]
        assert headers[":authority"] == "virtual.example"
        assert "host" not in headers
    finally:
        client.close()


def test_ipv6_host_is_bracketed_in_authority() -> None:
    client = HTTPClient("::1", port=8443, ssl=True, http2=True, insecure=True)
    try:
        assert client._compose_h2_authority(client._merge_headers(None)) == "[::1]:8443"
    finally:
        client.close()


@pytest.mark.parametrize(
    ("request_uri", "expected_path"),
    [
        ("/a/b?x=1", "/a/b?x=1"),
        ("relative", "/relative"),
        ("https://other.example/abs/path?q=2", "/abs/path?q=2"),
    ],
)
def test_path_is_origin_form(echo_server, request_uri: str, expected_path: str) -> None:
    server, requests = echo_server
    client = make_client(server)
    try:
        client.request_h2("GET", request_uri)
        assert requests[0][1] == expected_path
    finally:
        client.close()


def test_non_string_header_values_are_converted(echo_server) -> None:
    server, requests = echo_server
    client = make_client(server)
    try:
        client.request_h2("GET", "/", headers={"X-Retry": 3})  # type: ignore[dict-item]
        assert requests[0][2]["x-retry"] == "3"
    finally:
        client.close()


@pytest.mark.parametrize("size", [100_000, 1_000_000])
def test_bodies_larger_than_the_default_window_round_trip(echo_server, size: int) -> None:
    server, requests = echo_server
    client = make_client(server)
    payload = bytes(range(256)) * (size // 256)
    try:
        handle = client.request_h2("POST", "/upload", body=payload)
        assert handle.status_code == 200
        assert requests[0][3] == payload
        assert handle.body == payload
    finally:
        client.close()


def test_receive_windows_are_raised(echo_server) -> None:
    server, _ = echo_server
    client = make_client(server)
    try:
        connection = client.request_h2("GET", "/").session.connection
        assert connection.local_window_size() == RECEIVE_WINDOW_SIZE
    finally:
        client.close()


# What is rejected before it is sent


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"method": "GET\r\nX: y", "request_uri": "/"}, ValueError),
        ({"method": "GET", "request_uri": "/a b"}, ValueError),
        ({"method": "GET", "request_uri": "/a\r\nX: y"}, ValueError),
        ({"method": "GET", "request_uri": "//other.example/x"}, ValueError),
        ({"method": "GET", "request_uri": "/", "headers": {"X-A": "b\r\nX-C: d"}}, ValueError),
        ({"method": "GET", "request_uri": "/", "headers": {"X-A": "b\x00"}}, ValueError),
        ({"method": "GET", "request_uri": "/", "headers": {"X A": "b"}}, ValueError),
        ({"method": "GET", "request_uri": "/", "headers": {"Host": "a\r\nX: y"}}, ValueError),
        ({"method": "GET", "request_uri": "/", "headers": {"X-A": None}}, TypeError),
    ],
)
def test_invalid_requests_are_rejected_like_on_http1(echo_server, kwargs, error) -> None:
    """Whatever the HTTP/1.1 path refuses for fear of request smuggling
    must not get through on HTTP/2 either: a front end may forward the
    request as HTTP/1.1."""
    server, requests = echo_server
    client = make_client(server)
    try:
        with pytest.raises(error):
            client.request_h2(**kwargs)
        assert requests == []
    finally:
        client.close()


# Timeouts


@pytest.fixture
def silent_server() -> Iterator[int]:
    """A TLS listener that negotiates h2 and then never says a word."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
    context.set_alpn_protocols(["h2"])
    listener = gevent.socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    connections = []

    def accept() -> None:
        while True:
            conn, _ = listener.accept()
            connections.append(context.wrap_socket(conn, server_side=True))

    acceptor = gevent.spawn(accept)
    try:
        yield listener.getsockname()[1]
    finally:
        acceptor.kill()
        for conn in connections:
            conn.close()
        listener.close()


@pytest.mark.parametrize("option", ["timeout", "idle_timeout"])
def test_timeout_is_kept_and_frees_the_stream(silent_server: int, option: str) -> None:
    client = HTTPClient(
        "127.0.0.1", port=silent_server, ssl=True, http2=True, ssl_options=TRUST_TEST_CA
    )
    try:
        started = time.monotonic()
        with pytest.raises(HTTP2TimeoutError) as excinfo:
            client.request_h2("GET", "/", **{option: 0.3})
        # Well below the 5 s socket timeout the read would block for.
        assert time.monotonic() - started < 2.0
        # The same kind of error as an HTTP/1.1 socket timeout, and
        # still an h2 transport failure.
        assert isinstance(excinfo.value, TimeoutError)
        assert isinstance(excinfo.value, HTTP2Error)
        assert client._h2_pool is not None
        session = client._h2_pool.get_session("127.0.0.1", silent_server)
        assert session.active_streams == 0
    finally:
        client.close()


def test_interrupted_caller_leaves_no_stream_behind(silent_server: int) -> None:
    """``gevent.Timeout`` is how gevent code bounds a call. The stream of
    the abandoned request must not stay open: enough of them reach the
    peer's concurrency limit and stall the session for everybody."""
    client = HTTPClient(
        "127.0.0.1", port=silent_server, ssl=True, http2=True, ssl_options=TRUST_TEST_CA
    )
    try:
        with pytest.raises(gevent.Timeout), gevent.Timeout(0.2):
            client.request_h2("GET", "/")
        assert client._h2_pool is not None
        session = client._h2_pool.get_session("127.0.0.1", silent_server)
        assert session.active_streams == 0
        assert session.is_usable
    finally:
        client.close()


def test_slow_response_survives_the_idle_timeout() -> None:
    """The idle timeout is not a limit for the whole response."""

    def handler(method, path, headers, body):
        gevent.sleep(0.5)
        return {"status": 200, "headers": [], "body": b"late"}

    with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
        client = make_client(server)
        try:
            with pytest.raises(HTTP2TimeoutError):
                client.request_h2("GET", "/", idle_timeout=0.1)
            assert client.request_h2("GET", "/", idle_timeout=2.0).body == b"late"
        finally:
            client.close()


# Connections


def test_session_is_replaced_when_the_server_went_away(echo_server) -> None:
    """Nobody reads from an idle connection, so the client only finds
    out that the server closed it when the next request comes. That
    request must go to a new connection instead of failing."""
    server, requests = echo_server
    client = make_client(server)
    try:
        first = client.request_h2("GET", "/1")
        for sock in list(server._client_socks):
            sock.close()
        gevent.sleep(0.05)
        second = client.request_h2("POST", "/2", body=b"x")
        assert second.status_code == 200
        assert second.session is not first.session
        assert [path for _, path, _, _ in requests] == ["/1", "/2"]
    finally:
        client.close()


def test_http1_only_server_is_remembered() -> None:
    """Without the memory every request would pay for a TLS handshake
    that is thrown away before the HTTP/1.1 fallback."""
    with H1OnlyTestServer() as server:
        client = make_client(server)
        opened = []
        open_socket = HTTP2ConnectionPool._open_socket

        def counting_open_socket(self, host, port):
            opened.append((host, port))
            return open_socket(self, host, port)

        assert client._h2_pool is not None
        client._h2_pool._open_socket = counting_open_socket.__get__(client._h2_pool)  # type: ignore[method-assign]
        try:
            for _ in range(3):
                response = client.request_h2("GET", "/get")
                assert response.read() == H1OnlyTestServer.BODY
            assert len(opened) == 1
        finally:
            client.close()


def test_shared_ssl_context_is_refused() -> None:
    """The two pools of a client need different ALPN lists, and ALPN is
    set on the context: a shared one would make the HTTP/1.1 pool offer
    h2."""
    shared = ssl.create_default_context()
    with pytest.raises(ValueError, match="new SSLContext"):
        HTTPClient("example.com", ssl=True, http2=True, ssl_context_factory=lambda **kw: shared)
    # Without HTTP/2 there is only one pool, and sharing is fine.
    HTTPClient("example.com", ssl=True, ssl_context_factory=lambda **kw: shared).close()


def test_disable_ipv6_reaches_the_http2_pool() -> None:
    client = HTTPClient("example.com", ssl=True, http2=True, disable_ipv6=True)
    try:
        assert client._h2_pool is not None
        assert client._h2_pool.disable_ipv6 is True
    finally:
        client.close()
