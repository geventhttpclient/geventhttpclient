"""Tests for :mod:`geventhttpclient.http2.response`.

Covers the :class:`HTTP2Response` read/iter API and the retry logic in
:meth:`HTTPClient.request_h2`.
"""

import sys
from typing import Any

import pytest

from geventhttpclient.http2.errors import HTTP2Error
from geventhttpclient.http2.response import HTTP2Response, HTTP2ResponseError

# Reuse the FakeSocket helpers from test_http2_session
sys.path.insert(0, "tests")
from geventhttpclient.http2.pool import HTTP2ConnectionPool, HTTP2ConnectionPoolError
from geventhttpclient.http2.session import (
    HTTP2ResponseHandle,
    HTTP2Session,
    HTTP2WireError,
)

from .fakes import FakeServerSession
from .test_session import (
    FakeSocket,
    _server_drive,
    _server_replies_with,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_round_trip(
    response_body: bytes = b"hello world",
    *,
    status: int = 200,
    content_type: str = "text/plain",
    chunks: list[bytes] | None = None,
) -> HTTP2ResponseHandle:
    """Wire a one-off HTTP2Session against a fake server, submit a GET,
    and return the closed response handle."""
    fs = FakeSocket()
    client_sock = fs.side_a()
    server_sock = fs.side_b()

    session = HTTP2Session(client_sock)
    server_session = FakeServerSession()
    server_events: list[Any] = []

    def on_request(stream_id: int, headers_list: list[Any]) -> None:
        if chunks is not None:
            response = server_session.submit_response(
                stream_id,
                [(":status", str(status)), ("content-type", content_type)],
                with_body=True,
            )
            for chunk in chunks[:-1]:
                response += server_session.submit_data(stream_id, chunk, end_stream=False)
            response += server_session.submit_data(stream_id, chunks[-1], end_stream=True)
            server_sock.sendall(response)
        else:
            _server_replies_with(
                server_sock,
                server_session,
                stream_id,
                status,
                response_body,
                content_type=content_type,
            )

    _server_drive(server_sock, server_session, server_events, on_request)

    handle = session.submit_request("GET", "/", "example.com")
    for _ in range(50):
        if handle.is_closed:
            break
        try:
            session.drive_once()
        except HTTP2WireError:
            pass
        _server_drive(server_sock, server_session, server_events, on_request)

    assert handle.is_closed, f"handle never closed; events={server_events[-2:]}"
    return handle


# ---------------------------------------------------------------------------
# HTTP2Response API tests
# ---------------------------------------------------------------------------


def test_read_all() -> None:
    h = _make_round_trip(b"the body")
    r = HTTP2Response(h)
    assert r.read() == b"the body"
    assert r.status_code == 200


def test_read_n_bytes() -> None:
    h = _make_round_trip(b"abcdefghij")
    r = HTTP2Response(h)
    assert r.read(3) == b"abc"
    assert r.read(3) == b"def"
    assert r.read(10) == b"ghij"


def test_read_returns_empty_at_eof() -> None:
    h = _make_round_trip(b"")
    r = HTTP2Response(h)
    assert r.read() == b""
    assert r.read(1024) == b""


def test_iter_chunks() -> None:
    h = _make_round_trip(b"x" * 100, chunks=[b"x" * 100])
    r = HTTP2Response(h)
    chunks = list(r.iter_content(chunk_size=10))
    assert b"".join(chunks) == b"x" * 100
    # All chunks except possibly the last are exactly chunk_size.
    for c in chunks[:-1]:
        assert len(c) == 10


def test_iter_handles_multi_frame_body() -> None:
    h = _make_round_trip(
        chunks=[b"chunk-1-", b"chunk-2-", b"chunk-3"],
    )
    r = HTTP2Response(h)
    assert b"".join(r.iter_content()) == b"chunk-1-chunk-2-chunk-3"


# Regression tests for cursor and body cache handling.


def test_read_without_arg_returns_remainder() -> None:
    """``read()`` with no argument must return the remainder,
    not the full body (reset cursor bug)."""
    h = _make_round_trip(b"0123456789")
    r = HTTP2Response(h)
    assert r.read(3) == b"012"
    assert r.read() == b"3456789"
    # Subsequent read returns empty.
    assert r.read() == b""


def test_iter_lines_across_chunk_boundary() -> None:
    """A ``\\r\\n`` straddling a chunk boundary must produce one
    line, not a phantom empty one."""
    body = b"a" * 4095 + b"\r\nb"
    h = _make_round_trip(body)
    r = HTTP2Response(h)
    lines = list(r.iter_lines(chunk_size=4096))
    assert lines == [b"a" * 4095, b"b"]


def test_readline_does_not_eat_remainder() -> None:
    """``HTTP2SocketResponseBridge.readline`` must leave the
    rest of the body for subsequent ``read()`` calls."""
    from geventhttpclient.http2.response import HTTP2SocketResponseBridge

    h = _make_round_trip(b"zeile1\r\nzeile2\r\nzeile3")
    r = HTTP2Response(h)
    bridge = HTTP2SocketResponseBridge(r)
    assert bridge.readline() == b"zeile1\r\n"
    assert bridge.read() == b"zeile2\r\nzeile3"


def test_body_cache_picks_up_late_data_frames() -> None:
    """Reading before the stream ended used
    to freeze the body cache -- a later DATA frame was invisible
    and repeated reads kept returning the stale partial body.
    The cache must rebuild as ``unread remainder + new parts``
    and reset the cursor."""
    h = _make_round_trip(b"first-part|")
    r = HTTP2Response(h)
    assert r.read(5) == b"first"
    # The session's ``_on_data`` appends to ``handle.body_parts``.
    h.body_parts.append(b"second-part|")
    # The unread remainder plus the late frame, no duplication.
    assert r.read() == b"-part|second-part|"
    # A fully drained response still surfaces late frames.
    h2 = _make_round_trip(b"abc")
    r2 = HTTP2Response(h2)
    assert r2.read() == b"abc"
    h2.body_parts.append(b"def")
    assert r2.read() == b"def"


def test_iter_lines_splits_on_newlines() -> None:
    h = _make_round_trip(b"alpha\r\nbeta\r\ngamma")
    r = HTTP2Response(h)
    lines = list(r.iter_lines())
    assert lines == [b"alpha", b"beta", b"gamma"]


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        (b"a\nb\r\nc", [b"a", b"b", b"c"]),
        (b"a\rb\nc\r\n", [b"a", b"b", b"c"]),
        (b"a\n\nb", [b"a", b"", b"b"]),
        (b"", []),
    ],
)
def test_iter_lines_handles_mixed_newlines(body: bytes, lines: list[bytes]) -> None:
    assert list(HTTP2Response(_make_round_trip(body)).iter_lines()) == lines


def test_read_with_negative_size_returns_everything() -> None:
    r = HTTP2Response(_make_round_trip(b"0123456789"))
    assert r.read(2) == b"01"
    assert r.read(-1) == b"23456789"


def test_json_body() -> None:
    h = _make_round_trip(b'{"key":"value","n":1}')
    r = HTTP2Response(h)
    assert r.json() == {"key": "value", "n": 1}


@pytest.mark.parametrize("status", [400, 404, 500, 503])
def test_4xx_5xx_raises(status: int) -> None:
    h = _make_round_trip(b"", status=status)
    r = HTTP2Response(h)
    with pytest.raises(HTTP2ResponseError, match=str(status)):
        r.raise_for_status()


@pytest.mark.parametrize("status", [200, 201, 204, 301, 302, 304])
def test_2xx_3xx_does_not_raise(status: int) -> None:
    h = _make_round_trip(b"", status=status)
    r = HTTP2Response(h)
    r.raise_for_status()  # must not raise


def test_with_statement() -> None:
    h = _make_round_trip(b"hi")
    with HTTP2Response(h) as r:
        assert r.read() == b"hi"


# ---------------------------------------------------------------------------
# Retry tests (via fake-socket pool)
# ---------------------------------------------------------------------------


class _BrokenFirstOpenPool(HTTP2ConnectionPool):
    """HTTP2ConnectionPool subclass whose first ``_open_socket`` raises.

    Used to simulate a transient connection error on the first attempt.
    """

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.open_calls = 0

    def _open_socket(self, host: str, port: int) -> Any:
        self.open_calls += 1
        if self.open_calls == 1:
            raise HTTP2ConnectionPoolError("simulated transient failure")
        return super()._open_socket(host, port)


# `request_h2` retries idempotent methods on transient errors.


def test_no_retry_without_max_retries() -> None:
    pool = _BrokenFirstOpenPool(insecure=True)
    try:
        client = _make_http_client(pool, host="never-resolves")
        with pytest.raises(HTTP2Error, match="simulated transient failure"):
            client.request_h2(
                "GET",
                "/",
                max_retries=0,
            )
    finally:
        pool.close()


def test_get_retries_then_succeeds() -> None:
    # The retry path needs the second attempt to actually succeed
    # — we monkey-patch _open_socket to raise on the first call
    # and succeed on the second. We point at an in-process
    # H2TestServer so the test is deterministic (a live-server
    # round trip plus transient-failure injection would be flaky
    # -- the network error path is unit-level by nature).
    from .servers import TRUST_TEST_CA, H2TestServer

    with H2TestServer() as server:
        real_open = HTTP2ConnectionPool._open_socket
        calls = {"n": 0}

        def flaky_open(self, host, port):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            if calls["n"] == 1:
                raise HTTP2ConnectionPoolError("transient")
            return real_open(self, host, port)

        HTTP2ConnectionPool._open_socket = flaky_open  # type: ignore[method-assign]
        try:
            client = _make_http_client(
                HTTP2ConnectionPool(ssl_options=TRUST_TEST_CA),
                host="127.0.0.1",
                port=server.port,
            )
            handle = client.request_h2(
                "GET",
                "/get",
                max_retries=1,
                timeout=5.0,
            )
            assert handle.status_code == 200
            assert calls["n"] == 2
        finally:
            HTTP2ConnectionPool._open_socket = real_open  # type: ignore[method-assign]


def test_post_does_not_retry_on_send_error() -> None:
    # Even with max_retries > 0, POST must not auto-retry on a
    # connection error (RFC 9110 §9.2.2).

    real_open = HTTP2ConnectionPool._open_socket
    calls = {"n": 0}

    def always_fail(self, host, port):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        raise HTTP2ConnectionPoolError("never resolves")

    HTTP2ConnectionPool._open_socket = always_fail  # type: ignore[method-assign]
    try:
        client = _make_http_client(
            HTTP2ConnectionPool(insecure=True),
        )
        with pytest.raises(HTTP2Error):
            client.request_h2("POST", "/", body=b"x", max_retries=3)
        # POST should NOT retry, so we must have made a single
        # attempt (plus the one we count in the wrapper itself).
        assert calls["n"] == 1
    finally:
        HTTP2ConnectionPool._open_socket = real_open  # type: ignore[method-assign]


def _make_http_client(
    pool: HTTP2ConnectionPool,
    host: str = "127.0.0.1",
    port: int = 443,
) -> Any:
    """Construct an HTTPClient wired with the supplied h2 pool.

    Monkey-patches the HTTPClient constructor to skip pool creation (we
    pass our own). For tests that don't go through real network, the
    connection details are irrelevant.
    """
    from geventhttpclient.client import HTTPClient
    from geventhttpclient.header import Headers

    client = HTTPClient.__new__(HTTPClient)
    # Replicate the parts of __init__ we need for request_h2.
    client.host = host
    client.port = port
    client.ssl = True
    client._h2_pool = pool
    client.http2 = True
    client.headers_type = Headers
    client.default_headers = Headers()
    client.DEFAULT_HEADERS = Headers()
    return client
