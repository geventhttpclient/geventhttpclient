"""HTTP/2 session: an ``ngh2`` connection pumped over a gevent socket.

``ngh2`` (a sans-IO binding of libnghttp2) owns the protocol: framing,
HPACK, flow control, stream states and validation. This module only
adds the I/O glue:

* :class:`HTTP2Wire` -- moves bytes between a socket and an
  :class:`ngh2.Connection`. The caller drives the pump; no greenlet is
  spawned here.
* :class:`HTTP2Session` -- adds :meth:`~HTTP2Session.submit_request`,
  which returns an :class:`HTTP2ResponseHandle` collecting the response
  of one stream.
"""

import errno
import os
import time
from collections.abc import Iterable

import gevent.event
import gevent.lock
import gevent.socket
import gevent.ssl

from geventhttpclient.http2.errors import (
    MISSING_BACKEND_MESSAGE,
    HTTP2SessionClosingError,
    HTTP2WireError,
)

try:
    import ngh2
except ImportError as e:
    raise ImportError(MISSING_BACKEND_MESSAGE, name="ngh2") from e

#: Receive window per stream and for the connection as a whole. The
#: protocol default of 65,535 bytes makes the peer stop after every
#: 64 KiB until our WINDOW_UPDATE has crossed the network, which caps
#: the download rate of all streams together at about 64 KiB per round
#: trip. Response bodies are buffered in memory anyway, so a large
#: window costs nothing extra.
RECEIVE_WINDOW_SIZE = 16 * 1024 * 1024

#: 1xx responses kept per request. The protocol sets no limit, and a
#: header block of a few bytes on the wire can decode to tens of
#: kilobytes (HPACK references), so a server could otherwise make the
#: client hold any amount of memory for a single request.
MAX_INFORMATIONAL_RESPONSES = 16

#: SETTINGS sent with the connection preface. Server push is disabled
#: (a client has no use for it), and the header list limit is advertised
#: so that well-behaved servers do not send blocks we would reject.
DEFAULT_LOCAL_SETTINGS: dict[ngh2.Setting, int] = {
    ngh2.Setting.ENABLE_PUSH: 0,
    ngh2.Setting.MAX_HEADER_LIST_SIZE: 65536,
    ngh2.Setting.INITIAL_WINDOW_SIZE: RECEIVE_WINDOW_SIZE,
}

#: Connection-specific header fields, which must not be sent over
#: HTTP/2 (RFC 9113 §8.2.2). ``host`` is carried by ``:authority``.
_CONNECTION_SPECIFIC_HEADERS = frozenset(
    {"connection", "host", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade"}
)

HeaderList = list[tuple[str, str]]

_DEBUG = set(os.environ.get("GHC_H2_DEBUG", "").split(","))
_LEAKED: list = []


def format_error_code(error_code: int) -> str:
    """Return the RFC 9113 §7 name of *error_code*, or its hex value."""
    try:
        return ngh2.ErrorCode(error_code).name
    except ValueError:
        return f"0x{error_code:x}"


def encode_headers(headers: Iterable[tuple[str, str]]) -> list[tuple[bytes, bytes]]:
    """Encode header fields for the wire.

    Names are lowercased as HTTP/2 requires (RFC 9113 §8.2.1). Both
    names and values are encoded as latin-1, symmetric with
    :func:`decode_headers`; characters outside latin-1 raise
    :class:`UnicodeEncodeError` instead of silently becoming mojibake.
    """
    return [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers]


def decode_headers(headers: Iterable[tuple[bytes, bytes]]) -> HeaderList:
    """Decode received header fields, dropping pseudo-headers.

    Header values are bytes on the wire, and a peer sending non-UTF-8
    must not be able to break the response, so decoding is latin-1
    (1:1 byte mapping, never fails).
    """
    return [
        (name.decode("latin-1"), value.decode("latin-1"))
        for name, value in headers
        if not name.startswith(b":")
    ]


def extract_status_code(headers: Iterable[tuple[bytes, bytes]]) -> int | None:
    """Return the ``:status`` pseudo-header as an int, if there is one."""
    for name, value in headers:
        if name == b":status":
            try:
                return int(value)
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------------------
# Response handle
# ---------------------------------------------------------------------------


class HTTP2ResponseHandle:
    """Response state of one stream.

    Filled by the session while it is driven. ``wait_ready`` blocks
    until the response headers have arrived, ``wait_closed`` until the
    stream ended. Check :attr:`failure` once the stream is closed: it is
    ``None`` only for a response that was received completely.
    """

    __slots__ = (
        "_closed",
        "_headers_ready",
        "body_parts",
        "error_code",
        "failure",
        "headers",
        "informational",
        "last_activity",
        "session",
        "status_code",
        "stream_id",
        "trailers",
    )

    def __init__(self, session: "HTTP2Session", stream_id: int) -> None:
        self.stream_id = stream_id
        self.session = session
        self.status_code: int | None = None
        self.headers: HeaderList = []
        self.body_parts: list[bytes] = []
        self.trailers: HeaderList = []
        # 1xx informational responses (RFC 9113 §8.1.1) seen before the
        # final response, e.g. ``103 Early Hints``, as
        # ``(status_code, headers)`` tuples.
        self.informational: list[tuple[int, HeaderList]] = []
        # HTTP/2 error code the stream was closed with; ``None`` while
        # it is open, 0 (NO_ERROR) for a clean end.
        self.error_code: int | None = None
        # Why the response is incomplete, or ``None``.
        self.failure: str | None = None
        # ``time.monotonic()`` of the last frame received for the
        # stream; the idle timeout counts from here.
        self.last_activity = time.monotonic()
        self._headers_ready = gevent.event.Event()
        self._closed = gevent.event.Event()

    def wait_ready(self, timeout: float | None = None) -> bool:
        """Block until response HEADERS have arrived."""
        return self._headers_ready.wait(timeout=timeout)

    def wait_closed(self, timeout: float | None = None) -> bool:
        """Block until the stream becomes closed (clean or reset)."""
        return self._closed.wait(timeout=timeout)

    @property
    def is_headers_ready(self) -> bool:
        return self._headers_ready.is_set()

    @property
    def is_closed(self) -> bool:
        return self._closed.is_set()

    @property
    def body(self) -> bytes:
        return b"".join(self.body_parts)

    def _close(
        self, error_code: int, failure: str | None = None, *, is_complete: bool = False
    ) -> None:
        """Mark the stream as ended; later calls are ignored.

        *is_complete* says that the peer ended its side of the stream
        properly. Everything else is a failure, even with NO_ERROR: the
        response may lack its tail.
        """
        if self._closed.is_set():
            return
        self.error_code = error_code
        if failure is None and error_code != ngh2.ErrorCode.NO_ERROR:
            failure = f"stream {self.stream_id} was reset: {format_error_code(error_code)}"
        if failure is None and self.status_code is None:
            failure = f"stream {self.stream_id} ended without a response"
        if failure is None and not is_complete:
            failure = f"stream {self.stream_id} was closed before the response was complete"
        self.failure = failure
        # Waiters for the headers must not hang on a stream that died
        # before they arrived.
        self._headers_ready.set()
        self._closed.set()


# ---------------------------------------------------------------------------
# Wire / session
# ---------------------------------------------------------------------------


def create_client_connection(
    settings: dict[ngh2.Setting, int] | None = None,
) -> ngh2.Connection:
    """Create a client connection with the preface and SETTINGS queued."""
    connection = ngh2.Connection(ngh2.Role.CLIENT)
    if "smallwindow" in _DEBUG:
        connection.initiate_connection({ngh2.Setting.ENABLE_PUSH: 0})
        return connection
    connection.initiate_connection(DEFAULT_LOCAL_SETTINGS if settings is None else settings)
    # SETTINGS only covers the stream windows; the connection window is
    # raised with a WINDOW_UPDATE of its own.
    connection.set_local_window_size(RECEIVE_WINDOW_SIZE)
    return connection


class HTTP2Wire:
    """Pump bytes between a socket and an :class:`ngh2.Connection`.

    ``drive_once`` reads at most once and returns, so the caller decides
    when to yield to other greenlets and when to stop.

    Greenlets only switch while one of them blocks on the socket, so the
    protocol engine itself needs no lock. What needs coordination is the
    socket: one greenlet reads at a time, one writes at a time, and the
    two do not wait for each other.
    """

    def __init__(self, sock: gevent.socket.socket, connection: ngh2.Connection) -> None:
        self._sock = sock
        self._connection = connection
        # Held by the greenlet that reads from the socket.
        self._recv_lock = gevent.lock.BoundedSemaphore(1)
        # Set and replaced each time the reading greenlet gives up its
        # role, to wake the greenlets waiting for it to do their work.
        self._reader_released = gevent.event.Event()
        # Held by the greenlet that writes to the socket.
        self._send_lock = gevent.lock.BoundedSemaphore(1)
        # Fatal-error latch: once the socket or the protocol engine
        # failed, the wire must not be driven again.
        self._wire_error: Exception | None = None
        self._sock_closed = False
        # ``time.monotonic()`` of the last successful write.
        self._last_write = time.monotonic()

    @property
    def sock(self) -> gevent.socket.socket:
        """The underlying TCP/SSL socket.

        Exposed for read-only inspection (e.g. the ALPN result); do not
        send or receive on it directly.
        """
        return self._sock

    @property
    def connection(self) -> ngh2.Connection:
        """The protocol engine, for inspection (settings, windows)."""
        return self._connection

    @property
    def is_broken(self) -> bool:
        """Whether a fatal error made this wire unusable."""
        return self._wire_error is not None

    def close_sock(self) -> None:
        """Close the underlying socket. Idempotent.

        A greenlet blocked in ``recv`` on it is woken with an error.
        """
        if self._sock_closed:
            return
        self._sock_closed = True
        import traceback

        with open("close.log", "a") as log:
            frames = traceback.extract_stack(limit=7)[:-1]
            log.write(
                f"{os.environ.get('PYTEST_CURRENT_TEST')} fd={getattr(self._sock, 'fileno', lambda: None)()} "
                f"broken={self._wire_error!r} "
                + " < ".join(f"{f.name}:{f.lineno}" for f in reversed(frames))
                + "\n"
            )
        if "neverclose" in _DEBUG:
            _LEAKED.append(self._sock)
            return
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001,S110
            pass

    def flush_outbound(self) -> int:
        """Write everything the protocol engine wants to send.

        Returns the number of bytes this call wrote. The first call
        sends the connection preface and the initial SETTINGS frame.

        If another greenlet is writing right now, this returns 0 at
        once: that greenlet keeps going until nothing is left to send,
        which covers the frames queued in the meantime. A greenlet
        reading responses is thus never held up by a slow upload.
        """
        self._raise_if_broken()
        if self._sock_closed or not self._send_lock.acquire(blocking=False):
            return 0
        written = 0
        try:
            while True:
                data = self._connection.data_to_send()
                if data:
                    self._sock.sendall(data)
                    written += len(data)
                    self._last_write = time.monotonic()
                # Serialising frames can produce events as well (a
                # stream that failed locally, the end of the
                # connection). They are handled after the write: the
                # final GOAWAY must reach the peer first.
                events = self._connection.events()
                self._dispatch(events)
                # Handling events may queue frames again, hence the
                # second condition. No greenlet switch happens between
                # this check and the release below, so no queued frame
                # is left behind.
                if (not data and not events) or self.is_broken:
                    return written
        except Exception as e:  # noqa: BLE001
            # Deliberately blind: whatever failed here, the wire is
            # broken; ``_fatal`` latches it and maps it.
            raise self._fatal(e)
        except BaseException:
            # A ``gevent.Timeout`` or a kill hit this greenlet in the
            # middle of a write. The bytes were taken out of the
            # protocol engine already (and its HPACK state moved on), so
            # they can neither be sent again nor skipped: the peer sees
            # a torn frame. Other greenlets must not write after it.
            self._fatal(HTTP2WireError("a write to the connection was interrupted"))
            raise
        finally:
            self._send_lock.release()
            self._close_if_done()

    def drive_once(self, max_bytes: int = 65536) -> bool:
        """Read one batch from the socket, process it and write the
        frames produced in response (ACKs, WINDOW_UPDATE, request data
        that flow control held back, ...).

        Returns True if bytes were received, False if the socket would
        block. Every fatal failure (peer close, protocol error, socket
        error) raises :exc:`HTTP2WireError`, a :class:`ConnectionError`.

        Waits its turn if another greenlet is reading.
        """
        with self._recv_lock:
            try:
                return self._receive_once(max_bytes)
            finally:
                self._wake_waiting_readers()

    def _receive_once(
        self,
        max_bytes: int = 65536,
        *,
        recv_timeout: float | None = None,
        should_flush: bool = True,
    ) -> bool:
        """``drive_once`` body; the caller holds ``_recv_lock``.

        *recv_timeout* bounds the wait for data, on top of the socket's
        own timeout. It only covers the ``recv`` call, which can be
        abandoned safely, never a write.
        """
        self._raise_if_broken()
        try:
            try:
                if recv_timeout is None or "notimeout" in _DEBUG:
                    inbound = self._sock.recv(max_bytes)
                else:
                    inbound = None
                    with gevent.Timeout(max(recv_timeout, 0.0), False):
                        inbound = self._sock.recv(max_bytes)
                    if inbound is None:
                        return False
            except (gevent.socket.timeout, gevent.ssl.SSLWantReadError):
                return False
            except gevent.socket.error as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return False
                raise HTTP2WireError(str(e)) from e
            if not inbound:
                raise HTTP2WireError("peer closed the connection")
            # The wire may have failed while this greenlet was blocked
            # in ``recv`` (a write error in another greenlet).
            self._raise_if_broken()
            self._connection.receive_data(inbound)
            self._dispatch(self._connection.events())
        except Exception as e:  # noqa: BLE001
            # Latch so follow-up calls fail fast instead of feeding the
            # broken connection again, and map into the wire's error
            # taxonomy.
            raise self._fatal(e)
        if should_flush and not self.is_broken:
            self.flush_outbound()
        self._close_if_done()
        return True

    def _wake_waiting_readers(self) -> None:
        """Tell the greenlets waiting for the reader that it stopped."""
        released, self._reader_released = self._reader_released, gevent.event.Event()
        released.set()

    def _close_if_done(self) -> None:
        """Close the socket once the wire has no further use for it.

        Called after the frames of the current step were written, never
        from inside event handling: the events of one batch may end the
        last stream and still leave frames to send.
        """
        if self._should_close():
            self.close_sock()

    def _should_close(self) -> bool:
        return self.is_broken

    def _fatal(self, error: Exception) -> Exception:
        """Record *error* as fatal and return the exception to raise.

        Everything leaving the wire is an :exc:`HTTP2WireError`, a
        :class:`ConnectionError`, so ``except ConnectionError`` catches
        this transport the way it catches HTTP/1. Other exceptions
        (socket errors, ``ngh2`` errors) are wrapped; the original stays
        in the message and in ``__cause__``.
        """
        if isinstance(error, HTTP2WireError):
            mapped: Exception = error
        else:
            mapped = HTTP2WireError(f"HTTP/2 wire failed: {type(error).__name__}: {error}")
            mapped.__cause__ = error
        if self._wire_error is None:
            self._wire_error = error
            self._on_broken(mapped)
            # Nothing can be read or written any more. Closing also
            # wakes a greenlet blocked in ``recv``.
            if "noclose" not in _DEBUG:
                self.close_sock()
        return mapped

    def _raise_if_broken(self) -> None:
        """Refuse to drive a wire that already failed fatally."""
        if self._wire_error is not None:
            raise HTTP2WireError(
                f"HTTP/2 wire is unusable after a fatal error: {self._wire_error}",
            ) from self._wire_error

    # Hooks for subclasses.
    def _dispatch(self, events: list[ngh2.Event]) -> None:
        pass

    def _on_broken(self, error: Exception) -> None:
        pass


class HTTP2Session(HTTP2Wire):
    """HTTP/2 client session over an established (TLS) socket.

    Greenlet-safe: any number of greenlets may submit requests and
    wait for their responses with :meth:`wait_for_response`.
    """

    def __init__(
        self,
        sock: gevent.socket.socket,
        connection: ngh2.Connection | None = None,
    ) -> None:
        super().__init__(sock, create_client_connection() if connection is None else connection)
        self._handles: dict[int, HTTP2ResponseHandle] = {}
        # Set by the pool once the session is replaced: the socket is
        # closed as soon as the streams still in flight are done.
        self._retired = False

    @property
    def is_usable(self) -> bool:
        """Whether new requests can be submitted.

        False after a fatal error and after the peer announced shutdown
        with GOAWAY; streams in flight may still complete then.
        """
        if self.is_broken:
            return False
        try:
            return self._connection.can_send_request
        except ngh2.NGH2Error:
            return False

    @property
    def active_streams(self) -> int:
        """Number of streams whose response is still outstanding."""
        return len(self._handles)

    def submit_request(
        self,
        method: str,
        path: str,
        authority: str,
        headers: Iterable[tuple[str, str]] | None = None,
        *,
        scheme: str = "https",
        body: bytes | None = None,
    ) -> HTTP2ResponseHandle:
        """Submit a request and return the handle for its response.

        Pseudo-headers are built from the arguments; pseudo-headers and
        connection-specific fields in *headers* are dropped. A request
        beyond the peer's ``MAX_CONCURRENT_STREAMS`` is queued and sent
        as soon as a stream is free, and a body larger than the flow
        control window is sent as the window opens; both happen while
        the session is driven.

        Raises :exc:`HTTP2SessionClosingError` if the session no
        longer takes requests (after the peer's GOAWAY), and
        :exc:`HTTP2WireError` if the connection failed.
        """
        self._raise_if_broken()
        fields: HeaderList = [
            (":method", method),
            (":scheme", scheme),
            (":path", path),
            (":authority", authority),
        ]
        for name, value in headers or ():
            if name.startswith(":") or name.lower() in _CONNECTION_SPECIFIC_HEADERS:
                continue
            fields.append((name, value))
        encoded = encode_headers(fields)
        try:
            stream_id = self._connection.send_request(encoded, end_stream=not body)
            if body:
                self._connection.send_data(stream_id, body, end_stream=True)
        except ngh2.ConnectionClosingError as e:
            # Not fatal for the streams in flight: the connection
            # merely stopped accepting new ones.
            raise HTTP2SessionClosingError(f"HTTP/2 connection is shutting down: {e}") from e
        except ngh2.NGH2Error as e:
            raise self._fatal(e)
        handle = HTTP2ResponseHandle(self, stream_id)
        self._handles[stream_id] = handle
        # Send right away, so the peer can work on the request before
        # the caller starts waiting for the response.
        self.flush_outbound()
        return handle

    def wait_for_response(
        self,
        handle: HTTP2ResponseHandle,
        timeout: float | None = None,
        *,
        idle_timeout: float | None = None,
    ) -> bool:
        """Block until the stream of *handle* is closed.

        *timeout* limits the whole wait. *idle_timeout* limits the time
        without progress on the stream, like a socket timeout does for
        HTTP/1.1: it starts anew with every frame received for the
        stream and, while the request body is still being sent, with
        every write to the connection. Both are in seconds.

        Returns False if a timeout expired first; the stream stays open
        then, see :meth:`cancel`. Raises :exc:`HTTP2WireError` if the
        connection fails while this greenlet is the one reading from
        it, unless the response was complete by then.

        Any number of greenlets can wait at the same time. One of them
        reads from the socket and dispatches the responses of all
        streams; the others sleep until their own stream is closed, or
        until the reader is done with its own and one of them has to
        take over.
        """
        deadline = None if timeout is None else time.monotonic() + timeout

        def get_remaining() -> float | None:
            now = time.monotonic()
            remaining = None if deadline is None else deadline - now
            if idle_timeout is not None:
                idle_remaining = self._get_last_activity(handle) + idle_timeout - now
                if remaining is None or idle_remaining < remaining:
                    remaining = idle_remaining
            return remaining

        while not handle.is_closed:
            remaining = get_remaining()
            if remaining is not None and remaining <= 0:
                return False
            if not self._recv_lock.acquire(blocking=False):
                gevent.wait([handle._closed, self._reader_released], timeout=remaining, count=1)
                continue
            try:
                stall = 0.0
                while not handle.is_closed:
                    remaining = get_remaining()
                    if remaining is not None and remaining <= 0:
                        return False
                    if self._receive_once(recv_timeout=remaining):
                        stall = 0.0
                    else:
                        # Nothing arrived in time, or the socket is
                        # non-blocking: back off instead of spinning.
                        stall = min(stall + 0.001, 0.05)
                        gevent.sleep(stall if remaining is None else min(stall, remaining))
            except HTTP2WireError:
                # The batch that completed this response may have been
                # the last thing the connection did (the peer closed
                # right after it, or an acknowledgement could not be
                # written any more). The response is no less valid.
                if handle.is_closed and handle.failure is None:
                    return True
                raise
            finally:
                self._recv_lock.release()
                self._wake_waiting_readers()
        return True

    def poll(self) -> None:
        """Process what the peer sent while nobody was reading.

        Between requests no greenlet reads from the socket, so a GOAWAY
        or the end of the connection goes unnoticed, and the next
        request would be sent into a connection the peer has given up.
        Call this before reusing an idle session and check
        :attr:`is_usable` afterwards. Never blocks.
        """
        if self.is_broken or self._sock_closed or "nopoll" in _DEBUG:
            return
        is_real = isinstance(self._sock, gevent.socket.socket)
        if "pollonlyfakes" in _DEBUG and is_real:
            return
        if "pollonlyreal" in _DEBUG and not is_real:
            return
        if "p1" in _DEBUG:
            socket_timeout = self._sock.gettimeout()
            self._sock.settimeout(0)
            self._sock.settimeout(socket_timeout)
            return
        if "p3" in _DEBUG and is_real:
            import select

            if not self._sock.pending() and not select.select([self._sock], [], [], 0.0)[0]:
                return
        if "p4" in _DEBUG:
            if self._recv_lock.acquire(blocking=False):
                self._recv_lock.release()
                self._wake_waiting_readers()
            return
        if not self._recv_lock.acquire(blocking=False):
            return  # a greenlet is reading, the session is up to date
        try:
            if "pollselect" in _DEBUG or "polltimeoutrecv" in _DEBUG:
                import select

                pending = getattr(self._sock, "pending", lambda: 0)()
                try:
                    readable = bool(select.select([self._sock], [], [], 0.0)[0])
                except (OSError, ValueError, TypeError):
                    readable = True
                if not pending and not readable:
                    return
            if "polltimeoutrecv" in _DEBUG:
                while self._receive_once(recv_timeout=0.05, should_flush=False):
                    pass
            else:
                socket_timeout = self._sock.gettimeout()
                # Non-blocking, so no other greenlet runs in between.
                self._sock.settimeout(0)
                try:
                    while self._receive_once(should_flush=False):
                        pass
                finally:
                    self._sock.settimeout(socket_timeout)
            if "pollnoflush" not in _DEBUG:
                self.flush_outbound()
        except HTTP2WireError:
            pass  # latched; ``is_usable`` reports it
        finally:
            self._recv_lock.release()
            self._wake_waiting_readers()

    def cancel(self, handle: HTTP2ResponseHandle) -> None:
        """Give up on the response of *handle*: reset its stream.

        Frees the stream on both ends, e.g. after a timeout. Does
        nothing if the stream is closed already. Never raises.
        """
        if self._handles.pop(handle.stream_id, None) is None:
            return
        handle._close(ngh2.ErrorCode.CANCEL, f"stream {handle.stream_id} was cancelled")
        try:
            if not self.is_broken:
                self._connection.reset_stream(handle.stream_id, ngh2.ErrorCode.CANCEL)
                self.flush_outbound()
        except (ngh2.NGH2Error, ConnectionError):
            pass
        self._close_if_done()

    def retire(self) -> None:
        """Take the session out of service without cutting off streams
        in flight: the socket is closed once the last of them ended."""
        self._retired = True
        self._close_if_done()

    def close(self) -> None:
        """Send GOAWAY (best effort) and close the socket.

        Streams still in flight are failed.
        """
        if not self.is_broken:
            try:
                self._connection.terminate_connection()
                self.flush_outbound()
            except Exception:  # noqa: BLE001,S110
                pass
        self._fail_streams(ngh2.ErrorCode.CANCEL, "HTTP/2 session closed")
        self.close_sock()

    def _should_close(self) -> bool:
        return self.is_broken or (self._retired and not self._handles)

    def _get_last_activity(self, handle: HTTP2ResponseHandle) -> float:
        """When the stream of *handle* last made progress."""
        if self.is_broken or not self._connection.queued_body_size(handle.stream_id):
            return handle.last_activity
        # The request body is still on its way out: writes count too.
        return max(handle.last_activity, self._last_write)

    # -- Event dispatch ---------------------------------------------------

    def _dispatch(self, events: list[ngh2.Event]) -> None:
        now = time.monotonic()
        for event in events:
            # SETTINGS, PING, WINDOW_UPDATE and GOAWAY need no action:
            # ngh2 answers and applies them, and refuses the streams a
            # GOAWAY did not cover, which arrive here as StreamClosed.
            match event:
                case ngh2.DataReceived(stream_id=stream_id, data=data):
                    if (handle := self._handles.get(stream_id)) is not None:
                        handle.last_activity = now
                        if data:
                            handle.body_parts.append(data)
                    if event.end_stream:
                        self._complete_stream(stream_id)
                case ngh2.ResponseReceived(stream_id=stream_id, headers=headers):
                    if (handle := self._handles.get(stream_id)) is not None:
                        handle.last_activity = now
                        handle.status_code = extract_status_code(headers)
                        handle.headers = decode_headers(headers)
                        handle._headers_ready.set()
                    if event.end_stream:
                        self._complete_stream(stream_id)
                case ngh2.InformationalResponseReceived(stream_id=stream_id, headers=headers):
                    if (handle := self._handles.get(stream_id)) is not None:
                        handle.last_activity = now
                        status_code = extract_status_code(headers)
                        if len(handle.informational) >= MAX_INFORMATIONAL_RESPONSES:
                            self._abort_stream(
                                handle, "the server sent too many informational responses"
                            )
                        elif status_code is not None:
                            handle.informational.append((status_code, decode_headers(headers)))
                case ngh2.TrailersReceived(stream_id=stream_id, headers=headers):
                    if (handle := self._handles.get(stream_id)) is not None:
                        handle.trailers.extend(decode_headers(headers))
                    # Trailers always end the peer's side of the stream.
                    self._complete_stream(stream_id)
                case ngh2.StreamClosed(stream_id=stream_id, error_code=error_code):
                    # A handle that is still registered never saw the
                    # end of its response: ``_complete_stream`` would
                    # have taken it out.
                    self._finish_stream(stream_id, int(error_code), event.local_error)
                case ngh2.PushedStreamReceived(promised_stream_id=promised_stream_id):
                    # Only possible until the peer has seen our
                    # ENABLE_PUSH=0.
                    self._connection.reset_stream(promised_stream_id, ngh2.ErrorCode.REFUSED_STREAM)
                case ngh2.ConnectionClosed(error_code=error_code, debug_data=debug_data):
                    reason = f"HTTP/2 connection closed: {format_error_code(int(error_code))}"
                    if debug_data:
                        reason += f" ({debug_data.decode('latin-1')})"
                    if self._wire_error is None:
                        self._wire_error = HTTP2WireError(reason)
                    self._fail_streams(int(error_code), reason)

    def _abort_stream(self, handle: HTTP2ResponseHandle, reason: str) -> None:
        """Fail the stream of *handle* from this side and tell the peer."""
        del self._handles[handle.stream_id]
        handle._close(ngh2.ErrorCode.CANCEL, f"stream {handle.stream_id} was aborted: {reason}")
        self._connection.reset_stream(handle.stream_id, ngh2.ErrorCode.CANCEL)

    def _complete_stream(self, stream_id: int) -> None:
        """The peer finished its response on *stream_id*.

        The response is handed over right away. Usually the stream
        closes with the same frame, but a server may answer before it
        has read the request body (an early error response, say). The
        rest of the upload is pointless then, and without the reset the
        stream would stay open until flow control lets it through.
        """
        if stream_id not in self._handles:
            return
        self._finish_stream(stream_id, ngh2.ErrorCode.NO_ERROR, None, is_complete=True)
        if self._connection.queued_body_size(stream_id):
            self._connection.reset_stream(stream_id, ngh2.ErrorCode.CANCEL)

    def _finish_stream(
        self,
        stream_id: int,
        error_code: int,
        local_error: Exception | None,
        *,
        is_complete: bool = False,
    ) -> None:
        # Dropping the handle here keeps the dict from growing over the
        # life of the session; the caller holds its own reference. The
        # socket of a retired session is closed by ``_close_if_done``
        # once the frames this batch produced are written.
        handle = self._handles.pop(stream_id, None)
        if handle is not None:
            failure = None
            if local_error is not None:
                failure = f"stream {stream_id} failed: {local_error}"
            handle._close(error_code, failure, is_complete=is_complete)

    def _fail_streams(self, error_code: int, reason: str) -> None:
        """Close every outstanding handle as failed."""
        handles = list(self._handles.values())
        self._handles.clear()
        for handle in handles:
            handle._close(error_code, reason)

    def _on_broken(self, error: Exception) -> None:
        # Greenlets waiting on other streams of this session must not
        # wait for a response that can no longer arrive.
        self._fail_streams(ngh2.ErrorCode.INTERNAL_ERROR, str(error))


__all__ = [
    "HTTP2ResponseHandle",
    "HTTP2Session",
    "HTTP2Wire",
    "HTTP2WireError",
    "create_client_connection",
]
