"""Stream outcomes, connection failures and concurrent waiting of
:class:`HTTP2Session`, against an in-memory server scripted per test."""

import errno
import time
from collections.abc import Callable

import gevent
import ngh2
import pytest

from geventhttpclient.http2.pool import HTTP2ConnectionPool
from geventhttpclient.http2.session import (
    MAX_INFORMATIONAL_RESPONSES,
    HTTP2ResponseHandle,
    HTTP2Session,
    HTTP2WireError,
)

from .fakes import FakeServerSession, HeaderList, decode_headers
from .test_session import FakeSocket

RequestHandler = Callable[["Exchange", int, HeaderList], None]


class Exchange:
    """A client session and a scripted server joined by a fake socket."""

    def __init__(
        self,
        on_request: RequestHandler | None = None,
        *,
        server_settings: dict[ngh2.Setting, int] | None = None,
    ) -> None:
        self.socket = FakeSocket()
        self.client_sock = self.socket.side_a()
        self.server_sock = self.socket.side_b()
        self.session = HTTP2Session(self.client_sock)
        self.server = FakeServerSession(server_settings)
        self.on_request = on_request
        self.server_events: list[ngh2.Event] = []
        self.session.flush_outbound()
        # Settle the SETTINGS exchange, so limits apply from the start.
        self.pump()

    def send(self, data: bytes) -> None:
        """Write server bytes to the client."""
        if data:
            self.server_sock.sendall(data)

    def pump(self, rounds: int = 10) -> None:
        """Move bytes in both directions until both sides are quiet."""
        for _ in range(rounds):
            progressed = self.serve() | self._drive_client()
            if not progressed:
                return

    def pump_until_closed(self, *handles: HTTP2ResponseHandle) -> None:
        for _ in range(200):
            if all(handle.is_closed for handle in handles):
                return
            self.pump(rounds=1)
        raise AssertionError("streams did not close")

    def serve(self) -> bool:
        """Let the server process what the client wrote; True if it did anything."""
        try:
            data = self.server_sock.recv(65536)
        except OSError as e:
            if e.errno != errno.EAGAIN:
                raise
            data = b""
        events, outbound = self.server.recv(data)
        self.server_events.extend(events)
        self.send(outbound)
        for event in events:
            if isinstance(event, ngh2.RequestReceived) and self.on_request is not None:
                self.on_request(self, event.stream_id, decode_headers(event.headers))
        return bool(data or outbound)

    def _drive_client(self) -> bool:
        if self.session.is_broken:
            return False
        return self.session.drive_once()


def reply_ok(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
    exchange.send(exchange.server.submit_response(stream_id, [(":status", "200")], with_body=True))
    exchange.send(exchange.server.submit_data(stream_id, b"ok", end_stream=True))


def test_fields_are_lowercased_and_connection_specific_ones_dropped() -> None:
    seen: list[HeaderList] = []
    exchange = Exchange(lambda ex, sid, headers: (seen.append(headers), reply_ok(ex, sid, headers)))
    handle = exchange.session.submit_request(
        "GET",
        "/path",
        "example.com",
        [
            ("User-Agent", "test"),
            ("Connection", "keep-alive"),
            ("Host", "other.example"),
            ("Transfer-Encoding", "chunked"),
            (":path", "/forged"),
            ("X-Latin", "\xfc\xf1\xee"),
        ],
    )
    exchange.pump_until_closed(handle)
    assert seen == [
        [
            (":method", "GET"),
            (":scheme", "https"),
            (":path", "/path"),
            (":authority", "example.com"),
            ("user-agent", "test"),
            ("x-latin", "\xfc\xf1\xee"),
        ]
    ]
    assert handle.failure is None


def test_unencodable_header_leaves_the_session_intact() -> None:
    exchange = Exchange(reply_ok)
    with pytest.raises(UnicodeEncodeError):
        exchange.session.submit_request("GET", "/", "example.com", [("x-emoji", "\u2603")])
    assert exchange.session.is_usable
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(handle)
    assert handle.status_code == 200


def test_complete_response_has_no_failure() -> None:
    exchange = Exchange(reply_ok)
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(handle)
    assert handle.failure is None
    assert handle.error_code == ngh2.ErrorCode.NO_ERROR
    assert handle.body == b"ok"


def test_reset_by_peer_fails_the_handle_only() -> None:
    def reset(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        exchange.send(exchange.server.submit_rst_stream(stream_id, ngh2.ErrorCode.INTERNAL_ERROR))

    exchange = Exchange(reset)
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(handle)
    assert handle.error_code == ngh2.ErrorCode.INTERNAL_ERROR
    assert handle.failure is not None and "INTERNAL_ERROR" in handle.failure
    assert handle.is_headers_ready  # waiters for the headers are released
    assert handle.status_code is None
    # A stream error leaves the connection usable.
    assert exchange.session.is_usable
    assert exchange.session.active_streams == 0


def test_informational_responses_are_kept_apart() -> None:
    def early_hints(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        exchange.send(
            exchange.server.submit_informational(
                stream_id, [(":status", "103"), ("link", "</style.css>; rel=preload")]
            )
        )
        reply_ok(exchange, stream_id, headers)

    exchange = Exchange(early_hints)
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(handle)
    assert handle.status_code == 200
    assert handle.informational == [(103, [("link", "</style.css>; rel=preload")])]
    assert handle.headers == []


def test_flood_of_informational_responses_aborts_the_stream() -> None:
    """Nothing in HTTP/2 limits the 1xx responses to a request, and
    HPACK lets each cost the server a few bytes while it decodes to
    kilobytes. The client keeps a bounded number and gives up after."""

    def flood(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        for _ in range(MAX_INFORMATIONAL_RESPONSES + 5):
            exchange.send(
                exchange.server.submit_informational(
                    stream_id, [(":status", "103"), ("link", "x" * 1000)]
                )
            )

    exchange = Exchange(flood)
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(handle)
    assert len(handle.informational) == MAX_INFORMATIONAL_RESPONSES
    assert handle.failure is not None and "informational" in handle.failure
    exchange.pump()
    assert any(
        isinstance(e, ngh2.StreamReset) and e.error_code == ngh2.ErrorCode.CANCEL
        for e in exchange.server_events
    )
    # Only that stream is given up.
    assert exchange.session.is_usable


def test_early_response_cancels_the_rest_of_the_upload() -> None:
    """A server may answer before it has read the request body. The
    response must be delivered then, although flow control still
    holds back most of the upload, and the stream must not linger."""

    def reject(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        exchange.send(exchange.server.submit_response(stream_id, [(":status", "413")]))

    # A tiny window, never reopened: the body cannot get through.
    exchange = Exchange(reject, server_settings={ngh2.Setting.INITIAL_WINDOW_SIZE: 16})
    handle = exchange.session.submit_request("POST", "/", "example.com", body=b"x" * 100_000)
    exchange.pump_until_closed(handle)
    assert handle.status_code == 413
    assert handle.failure is None
    exchange.pump()
    assert exchange.session.active_streams == 0
    assert exchange.session.connection.queued_body_size() == 0
    resets = [e for e in exchange.server_events if isinstance(e, ngh2.StreamReset)]
    assert [(e.stream_id, e.error_code) for e in resets] == [
        (handle.stream_id, ngh2.ErrorCode.CANCEL)
    ]
    # The connection is fine and serves the next request.
    exchange.on_request = reply_ok
    follow_up = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(follow_up)
    assert follow_up.status_code == 200


def test_requests_beyond_the_peer_limit_are_queued() -> None:
    """MAX_CONCURRENT_STREAMS is not an error for the caller: the
    requests wait inside the protocol engine for a free stream."""
    open_streams: set[int] = set()
    peak = 0

    def track(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        nonlocal peak
        open_streams.add(stream_id)
        peak = max(peak, len(open_streams))

    exchange = Exchange(track, server_settings={ngh2.Setting.MAX_CONCURRENT_STREAMS: 2})
    handles = [exchange.session.submit_request("GET", f"/{i}", "example.com") for i in range(5)]
    for _ in range(5):
        exchange.pump()
        for stream_id in sorted(open_streams):
            open_streams.discard(stream_id)
            reply_ok(exchange, stream_id, [])
    exchange.pump_until_closed(*handles)
    assert peak == 2
    assert [handle.status_code for handle in handles] == [200] * 5
    assert all(handle.failure is None for handle in handles)


def test_goaway_refuses_later_streams_and_new_requests() -> None:
    pending: list[int] = []
    exchange = Exchange(lambda ex, sid, headers: pending.append(sid))
    first = exchange.session.submit_request("GET", "/1", "example.com")
    second = exchange.session.submit_request("GET", "/2", "example.com")
    exchange.pump()
    assert pending == [first.stream_id, second.stream_id]

    # The server only promises to finish the first stream.
    exchange.send(exchange.server.submit_goaway(first.stream_id))
    exchange.pump_until_closed(second)
    assert second.error_code == ngh2.ErrorCode.REFUSED_STREAM
    assert second.failure is not None and "REFUSED_STREAM" in second.failure
    assert not exchange.session.is_usable
    with pytest.raises(HTTP2WireError, match="shutting down"):
        exchange.session.submit_request("GET", "/3", "example.com")

    # The stream the GOAWAY covers still completes.
    assert not first.is_closed
    reply_ok(exchange, first.stream_id, [])
    exchange.pump_until_closed(first)
    assert first.status_code == 200 and first.failure is None
    with pytest.raises(HTTP2WireError):
        exchange.session.submit_request("GET", "/4", "example.com")


def test_stream_closed_before_its_end_is_a_failure() -> None:
    """RST_STREAM(NO_ERROR) in the middle of a body is not a clean end,
    whatever the error code says: the tail of the response is missing."""

    def cut_off(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        server = exchange.server
        exchange.send(server.submit_response(stream_id, [(":status", "200")], with_body=True))
        exchange.send(server.submit_data(stream_id, b"partial"))
        exchange.send(server.submit_rst_stream(stream_id, ngh2.ErrorCode.NO_ERROR))

    exchange = Exchange(cut_off)
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.pump_until_closed(handle)
    assert handle.status_code == 200
    assert handle.body == b"partial"
    assert handle.failure is not None and "before the response was complete" in handle.failure


def test_complete_response_survives_a_dying_connection() -> None:
    """The peer may close right after its last frame. If the client then
    fails to write an acknowledgement, the response it already holds is
    no less complete."""

    def reply_and_change_settings(exchange: Exchange, stream_id: int, headers: HeaderList) -> None:
        reply_ok(exchange, stream_id, headers)
        # Something the client has to answer: a SETTINGS acknowledgement.
        exchange.server.connection.update_settings({ngh2.Setting.MAX_CONCURRENT_STREAMS: 10})
        exchange.send(exchange.server.connection.data_to_send())

    exchange = Exchange(reply_and_change_settings)
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.serve()

    def fail(data: bytes) -> None:
        raise BrokenPipeError(errno.EPIPE, "peer is gone")

    exchange.client_sock.sendall = fail  # type: ignore[method-assign]
    assert exchange.session.wait_for_response(handle, timeout=2.0) is True
    assert handle.status_code == 200 and handle.failure is None
    assert exchange.session.is_broken


def test_interrupted_write_breaks_the_session() -> None:
    """``gevent.Timeout`` or a kill can hit a greenlet in ``sendall``.
    The bytes are out of the protocol engine by then and part of them
    may be on the wire, so nothing may be written after them."""
    exchange = Exchange(reply_ok)
    waiting = exchange.session.submit_request("GET", "/other", "example.com")
    sendall = exchange.client_sock.sendall

    def interrupted(data: bytes) -> None:
        sendall(data[: len(data) // 2])
        # What a kill does to the greenlet. Not ``raise gevent.Timeout(...)``:
        # a Timeout that is created without being started and closed
        # leaves a dangling timer handle in gevent's libuv loop, which
        # corrupts the heap on Windows (gevent 26.9).
        raise gevent.GreenletExit

    exchange.client_sock.sendall = interrupted  # type: ignore[method-assign]
    with pytest.raises(gevent.GreenletExit):
        exchange.session.submit_request("GET", "/", "example.com")

    assert exchange.session.is_broken
    assert not exchange.session.is_usable
    assert exchange.client_sock._closed
    # The other greenlets learn about it instead of waiting forever.
    assert waiting.is_closed and waiting.failure is not None
    with pytest.raises(HTTP2WireError, match="interrupted"):
        exchange.session.submit_request("GET", "/", "example.com")


def test_lost_connection_fails_every_outstanding_stream() -> None:
    exchange = Exchange()
    handles = [exchange.session.submit_request("GET", f"/{i}", "example.com") for i in range(3)]
    exchange.server_sock.close()
    with pytest.raises(HTTP2WireError, match="peer closed"):
        exchange.session.drive_once()
    # Greenlets waiting for the other streams must not wait forever.
    assert all(handle.is_closed for handle in handles)
    assert all("peer closed" in (handle.failure or "") for handle in handles)
    assert exchange.session.active_streams == 0


def test_close_fails_streams_and_sends_goaway() -> None:
    exchange = Exchange()
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.session.close()
    assert handle.is_closed and handle.failure is not None
    # Read the buffer directly: the fake socket reports EOF as soon
    # as the other end is closed.
    events, _ = exchange.server.recv(bytes(exchange.socket.a_to_b))
    assert any(isinstance(event, ngh2.GoAwayReceived) for event in events)


def _make_pool() -> tuple[HTTP2ConnectionPool, list[FakeSocket]]:
    pool = HTTP2ConnectionPool()
    sockets: list[FakeSocket] = []

    def open_socket(host: str, port: int) -> object:
        sockets.append(FakeSocket())
        return sockets[-1].side_a()

    pool._open_socket = open_socket  # type: ignore[assignment,method-assign]
    return pool, sockets


def test_session_is_replaced_after_goaway() -> None:
    pool, sockets = _make_pool()
    session = pool.get_session("example.com", 443)
    handle = session.submit_request("GET", "/", "example.com")

    server = FakeServerSession()
    server_sock = sockets[0].side_b()
    _events, outbound = server.recv(server_sock.recv(65536))
    server_sock.sendall(outbound + server.submit_goaway(handle.stream_id))
    session.drive_once()
    assert not session.is_usable

    replacement = pool.get_session("example.com", 443)
    assert replacement is not session
    assert pool.active_sessions() == 1
    # The stream in flight keeps its connection ...
    assert not session.sock._closed  # type: ignore[attr-defined]
    # ... and completes on it. The body matters: receiving it makes the
    # client acknowledge data, and that write must still find the
    # socket open.
    body = b"x" * 60_000
    server_sock.sendall(
        server.submit_response(handle.stream_id, [(":status", "200")], with_body=True)
        + server.submit_data(handle.stream_id, body, end_stream=True)
    )
    assert session.wait_for_response(handle, timeout=2.0) is True
    assert handle.status_code == 200 and handle.failure is None
    assert handle.body == body
    # The connection is closed as soon as that stream is done.
    assert session.sock._closed  # type: ignore[attr-defined]


def test_idle_session_notices_goaway_before_reuse() -> None:
    """Nobody reads from a session without streams. The pool has to look
    at what arrived in the meantime, or the next request is sent into a
    connection the peer has already given up."""
    pool, sockets = _make_pool()
    session = pool.get_session("example.com", 443)
    server = FakeServerSession()
    server_sock = sockets[0].side_b()
    _events, outbound = server.recv(server_sock.recv(65536))
    server_sock.sendall(outbound + server.submit_goaway(0))

    replacement = pool.get_session("example.com", 443)
    assert replacement is not session
    assert session.sock._closed  # type: ignore[attr-defined]


def test_idle_session_notices_closed_connection_before_reuse() -> None:
    pool, sockets = _make_pool()
    session = pool.get_session("example.com", 443)
    sockets[0].side_b().close()

    replacement = pool.get_session("example.com", 443)
    assert replacement is not session
    assert replacement.is_usable


def test_busy_session_is_not_polled() -> None:
    """With streams in flight a greenlet is reading already; a second
    reader must not steal its data."""
    pool, sockets = _make_pool()
    session = pool.get_session("example.com", 443)
    session.submit_request("GET", "/", "example.com")
    sockets[0].side_b().sendall(b"bytes for the reading greenlet")
    assert pool.get_session("example.com", 443) is session
    assert len(sockets[0].b_to_a) > 0


def test_broken_session_is_replaced() -> None:
    pool, sockets = _make_pool()
    session = pool.get_session("example.com", 443)
    sockets[0].side_b().close()
    with pytest.raises(HTTP2WireError):
        session.drive_once()

    replacement = pool.get_session("example.com", 443)
    assert replacement is not session
    assert replacement.is_usable
    assert session.sock._closed  # type: ignore[attr-defined]


# Several greenlets wait on one session; a single one of them reads.


def _spawn_waiters(
    exchange: Exchange, count: int, timeout: float | None = 5.0
) -> tuple[list[HTTP2ResponseHandle], list[gevent.Greenlet]]:
    handles = [exchange.session.submit_request("GET", f"/{i}", "example.com") for i in range(count)]
    waiters = [
        gevent.spawn(exchange.session.wait_for_response, handle, timeout) for handle in handles
    ]
    gevent.sleep(0.01)  # let every waiter start, one becomes the reader
    exchange.serve()
    return handles, waiters


def test_each_waiter_returns_as_soon_as_its_own_stream_is_done() -> None:
    exchange = Exchange()
    handles, waiters = _spawn_waiters(exchange, 3)

    # Answer the streams one by one, last first: no waiter may
    # depend on the streams of the others.
    for index in (2, 1, 0):
        reply_ok(exchange, handles[index].stream_id, [])
        waiters[index].join(timeout=2.0)
        assert waiters[index].ready(), f"waiter {index} did not return"
        assert waiters[index].value is True
        assert handles[index].status_code == 200
        assert [w.ready() for w in waiters] == [i >= index for i in range(3)]


def test_timeout_returns_false_and_cancel_frees_the_stream() -> None:
    exchange = Exchange()
    handle = exchange.session.submit_request("GET", "/", "example.com")
    assert exchange.session.wait_for_response(handle, timeout=0.05) is False
    assert not handle.is_closed

    exchange.session.cancel(handle)
    assert handle.is_closed
    assert handle.failure is not None and "cancelled" in handle.failure
    assert exchange.session.active_streams == 0
    exchange.serve()
    resets = [e for e in exchange.server_events if isinstance(e, ngh2.StreamReset)]
    assert [(e.stream_id, e.error_code) for e in resets] == [
        (handle.stream_id, ngh2.ErrorCode.CANCEL)
    ]
    # Cancelling twice, or after the end, is harmless.
    exchange.session.cancel(handle)
    assert exchange.session.is_usable


def test_expired_waiter_does_not_take_the_others_down() -> None:
    exchange = Exchange()
    patient = exchange.session.submit_request("GET", "/slow", "example.com")
    hasty = exchange.session.submit_request("GET", "/never", "example.com")
    # The hasty waiter starts first and so is the one reading.
    hasty_waiter = gevent.spawn(exchange.session.wait_for_response, hasty, 0.05)
    patient_waiter = gevent.spawn(exchange.session.wait_for_response, patient, 5.0)
    hasty_waiter.join(timeout=2.0)
    assert hasty_waiter.value is False

    # The other waiter took over reading and still gets its response.
    exchange.serve()
    reply_ok(exchange, patient.stream_id, [])
    patient_waiter.join(timeout=2.0)
    assert patient_waiter.value is True
    assert patient.status_code == 200


def test_connection_failure_releases_every_waiter() -> None:
    exchange = Exchange()
    handles, waiters = _spawn_waiters(exchange, 3, timeout=None)
    exchange.server_sock.close()
    gevent.joinall(waiters, timeout=2.0)
    assert all(waiter.ready() for waiter in waiters)
    # The reading greenlet gets the error itself, the others find
    # it on their handle.
    failed = [w for w in waiters if isinstance(w.exception, HTTP2WireError)]
    assert len(failed) == 1
    assert [w.value for w in waiters if w is not failed[0]] == [True, True]
    assert all("peer closed" in (handle.failure or "") for handle in handles)


def test_idle_timeout_restarts_with_every_frame() -> None:
    """A response that keeps arriving is not idle, however long it takes
    as a whole."""
    exchange = Exchange()
    handle = exchange.session.submit_request("GET", "/", "example.com")
    exchange.serve()
    stream_id = handle.stream_id
    exchange.send(exchange.server.submit_response(stream_id, [(":status", "200")], with_body=True))

    def trickle() -> None:
        for _ in range(5):
            gevent.sleep(0.1)
            exchange.send(exchange.server.submit_data(stream_id, b"."))
        # ... and then nothing more.

    sender = gevent.spawn(trickle)
    started = time.monotonic()
    assert exchange.session.wait_for_response(handle, idle_timeout=0.25) is False
    elapsed = time.monotonic() - started
    sender.join()
    assert handle.body == b"....."
    # Five frames 0.1 s apart kept it alive; 0.25 s of silence ended it.
    assert 0.7 < elapsed < 1.5
