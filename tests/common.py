import socket
import struct
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass

import gevent.event
import gevent.pywsgi
import gevent.queue
import gevent.server
import gevent.socket


def free_port() -> int:
    """Return a free TCP port on 127.0.0.1.

    The kernel hands out a port while the probe socket is bound; we
    close it before returning so the test's listener can rebind the
    same port. There is an unavoidable race window (another process
    could grab the port between probe-close and live-bind) but on
    the test runners it is tight enough to be reliable.

    The probe socket is closed in a ``finally`` block so a bind
    error does not leak the descriptor.
    """
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


def _raise_stored_exception(exception_queue):
    """Raise a handler exception after the server has been stopped, so that
    late handler failures do not go unnoticed. An exception already propagating
    through the context manager takes precedence."""
    if not exception_queue.empty() and sys.exc_info()[0] is None:
        raise exception_queue.get()


TEST_HOST = "127.0.0.1"
TEST_PORT = 54323
LISTENER = TEST_HOST, TEST_PORT
LISTENER_URL = f"http://{TEST_HOST}:{TEST_PORT}/"
HTTPBIN_HOST = "httpbingo.org"  # this might be exchanged with a self-hosted version


def stop_server(server):
    """Stop a gevent server and close the io watcher of its listener.

    The libuv loop keeps one io watcher per socket handle until no gevent
    watcher is attached to it, and hands it to the next socket with the same
    handle. Watchers stay attached when a gevent socket is garbage collected
    unclosed, and a server always leaves those of its listener. On Windows the
    handle of the next listener is mostly the same, and a late completion of
    the poll on the closed listener then stops the poll of the next one, which
    never accepts. Closing the io watcher gives the next listener its own.
    """
    listener_fd = server.socket.fileno()
    server.stop()
    # only the libuv loop keeps io watchers per handle
    io_watchers = getattr(server.loop, "_io_watchers", None)
    if io_watchers is not None and listener_fd in io_watchers:
        io_watchers[listener_fd].close_all()


@contextmanager
def server(handler):
    exception_queue = gevent.queue.Queue()

    def wrapped_handler(env, start_response):
        try:
            return handler(env, start_response)
        except Exception as e:
            exception_queue.put(e)
            raise

    server = gevent.server.StreamServer(LISTENER, handle=wrapped_handler)
    server.start()
    try:
        yield
        _raise_stored_exception(exception_queue)
    finally:
        stop_server(server)
        _raise_stored_exception(exception_queue)


@contextmanager
def wsgiserver(handler):
    exception_queue = gevent.queue.Queue()

    def wrapped_handler(env, start_response):
        try:
            return handler(env, start_response)
        except Exception as e:
            exception_queue.put(e)
            raise

    server = gevent.pywsgi.WSGIServer(LISTENER, wrapped_handler)
    server.start()
    try:
        yield
        _raise_stored_exception(exception_queue)
    finally:
        stop_server(server)
        _raise_stored_exception(exception_queue)


@dataclass(frozen=True)
class ReceivedRequest:
    """A request as a test server received it.

    ``fields`` are the header field lines in the order they came, the names
    in their original case and the values without the whitespace around
    them. ``body`` is the content as RFC 9112 section 6.3 frames it:
    de-chunked for a final chunked transfer coding, as many bytes as the
    Content-Length says, and empty without either. ``rest`` is what the
    client sent after the end of the request: the content of a body that
    went out without framing, or the bytes beyond the announced length.
    """

    request_line: str
    fields: tuple[tuple[str, str], ...]
    body: bytes
    rest: bytes

    @property
    def headers(self) -> dict[str, str]:
        """The fields by lowercased name, the lines of a field combined with
        ", " (RFC 9110 section 5.3)."""
        return _combine_fields(self.fields)

    def get_field_values(self, name: str) -> list[str]:
        """The values of all lines of the field, in order."""
        return _get_field_values(self.fields, name)

    def count_field_names(self) -> Counter[str]:
        """How often each field name was sent, lowercased."""
        return Counter(field.lower() for field, _ in self.fields)


def parse_request_head(head: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    """The request line and the field lines of a raw request head, see
    ``ReceivedRequest.fields``."""
    request_line, *lines = head.split("\r\n\r\n", 1)[0].split("\r\n")
    fields = []
    for line in lines:
        name, _, value = line.partition(":")
        fields.append((name, value.strip(" \t")))
    return request_line, tuple(fields)


def _get_field_values(fields: tuple[tuple[str, str], ...], name: str) -> list[str]:
    return [value for field, value in fields if field.lower() == name.lower()]


def _combine_fields(fields: tuple[tuple[str, str], ...]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in fields:
        name = name.strip().lower()
        headers[name] = f"{headers[name]}, {value}" if name in headers else value
    return headers


@contextmanager
def keep_alive_server(body=b"ok", response_headers=b"", close_after_response=False):
    """Answer GET requests on persistent connections and collect the connections.

    Yields a list with the peer address of every accepted connection. A
    connection is closed after a response when the request or the response
    carries "Connection: close". With ``close_after_response``, which stands
    for a server that closes an idle connection, the server only shuts down
    its sending side and reads on: the next request then meets the end of the
    connection on every platform. After a full close the request is answered
    with a reset, which Windows reports as ConnectionAbortedError, and which
    httplib2 on http.client does not retry either.
    """
    accepted = []

    def handler(sock, addr):
        accepted.append(addr)
        data = b""
        while True:
            while b"\r\n\r\n" not in data:
                block = sock.recv(4096)
                if not block:
                    return
                data += block
            head, data = data.split(b"\r\n\r\n", 1)
            sock.sendall(
                b"HTTP/1.1 200 OK\r\n%sContent-Length: %d\r\n\r\n%s"
                % (response_headers, len(body), body)
            )
            if close_after_response:
                sock.shutdown(socket.SHUT_WR)
                while sock.recv(4096):
                    pass
                sock.close()
                return
            if b"connection: close" in (head + b"\r\n" + response_headers).lower():
                sock.close()
                return

    with server(handler):
        yield accepted


def parse_request_headers(head: str) -> dict[str, str]:
    """The headers of a raw request head, see ``ReceivedRequest.headers``."""
    return _combine_fields(parse_request_head(head)[1])


def _receive_request(sock) -> tuple[str, tuple[tuple[str, str], ...], bytes, bytes]:
    """Receive one request: its request line, fields and body, and the bytes
    received beyond its end. See ``read_request``."""
    head, _, buffered = read_headers(sock).partition(b"\r\n\r\n")
    request_line, fields = parse_request_head(head.decode("latin-1"))
    if "100-continue" in _combine_fields(fields).get("expect", "").lower():
        sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")

    def receive(is_complete):
        nonlocal buffered
        while not is_complete(buffered):
            block = sock.recv(4096)
            assert block, "connection closed before the request body was complete"
            buffered += block

    codings = [
        coding.strip().lower()
        for value in _get_field_values(fields, "Transfer-Encoding")
        for coding in value.split(",")
    ]
    lengths = _get_field_values(fields, "Content-Length")
    body = b""
    if codings and codings[-1] == "chunked":
        while True:
            receive(lambda data: b"\r\n" in data)
            size_line, _, buffered = buffered.partition(b"\r\n")
            size = int(size_line.split(b";")[0], 16)
            if not size:
                break
            receive(lambda data, size=size: len(data) >= size + 2)
            assert buffered[size : size + 2] == b"\r\n", "chunk data not followed by CRLF"
            body += buffered[:size]
            buffered = buffered[size + 2 :]
        # the trailer section ends with an empty line
        while True:
            receive(lambda data: b"\r\n" in data)
            line, _, buffered = buffered.partition(b"\r\n")
            if not line:
                break
    elif lengths:
        length = int(lengths[0])
        receive(lambda data: len(data) >= length)
        body, buffered = buffered[:length], buffered[length:]
    return request_line, fields, body, buffered


def read_request(sock) -> ReceivedRequest:
    """Read one request with its body, framed as RFC 9112 section 6.3 says.

    Like a server, it answers ``Expect: 100-continue`` with an interim
    ``100 Continue`` before it reads the body. ``rest`` holds the bytes that
    were received beyond the end of the request.
    """
    return ReceivedRequest(*_receive_request(sock))


@contextmanager
def header_echo_server():
    """Serve requests, one per connection, and collect them.

    Yields a list with a ``ReceivedRequest`` per request. Each is answered
    with an empty ``200 OK`` and ``Connection: close``; whatever the client
    sends after the request until it closes the connection goes to ``rest``.
    Leaving the context waits until every connection is done, so an empty
    list means that no request reached the server.
    """
    received: list[ReceivedRequest] = []
    connections_done: list[gevent.event.Event] = []
    empty_connection_seen = gevent.event.Event()

    def handler(sock, addr):
        done = gevent.event.Event()
        connections_done.append(done)
        try:
            if not sock.recv(1, socket.MSG_PEEK):
                # a connection without a request, like the last one below
                empty_connection_seen.set()
                return
            request_line, fields, body, rest = _receive_request(sock)
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            # bounded, for a client which does not close the connection
            sock.settimeout(1)
            try:
                while block := sock.recv(4096):
                    rest += block
            except TimeoutError:
                pass
            sock.close()
            received.append(ReceivedRequest(request_line, fields, body, rest))
        finally:
            done.set()

    with server(handler):
        yield received
        # the server accepts connections in order: once the handler of this
        # last connection ran, the handlers of all earlier ones have started
        gevent.socket.create_connection(LISTENER).close()
        empty_connection_seen.wait(timeout=2)
        for done in connections_done:
            done.wait(timeout=2)


def check_upload(body, headers=None, length=None, method="POST"):
    def wsgi_handler(env, start_response):
        assert body == env["wsgi.input"].read()
        assert env["REQUEST_METHOD"] == method
        if length is not None:
            assert int(env.get("CONTENT_LENGTH")) == length
            assert len(body) == length
        if headers:
            for field, val in headers.items():
                env_key = field.upper().replace("-", "_")
                assert env[env_key] == val
                if env_key == "CONTENT_LENGTH":
                    assert len(body) == int(val)
        start_response("200 OK", [])
        return []

    return wsgi_handler


def assert_pool_slot_is_free(client):
    """All slots of the connection pool of the client are available again.

    Checked on the semaphore of the pool: taking a socket would open another
    connection, which the server of the test does not expect.
    """
    pool = client._connection_pool
    assert pool._semaphore.counter == pool.size


def dead_port_url():
    """An http URL on a local port nothing listens on."""
    probe = socket.socket()
    probe.bind((TEST_HOST, 0))
    dead_port = probe.getsockname()[1]
    probe.close()
    return f"http://{TEST_HOST}:{dead_port}/"


def read_headers(sock):
    """Read from the socket until the end of the request headers. Returns all
    data received so far, which may include the start of the body."""
    data = b""
    while b"\r\n\r\n" not in data:
        block = sock.recv(4096)
        assert block, "connection closed before request headers were complete"
        data += block
    return data


def answering_handler(raw, after="close", head_read=None):
    """A server handler that answers every request with the raw response.
    Then it closes the connection (``after="close"``), keeps it open without
    sending more (``"stall"``) until the returned event is set, or resets it
    (``"reset"``) once the client set the head_read event. A reset discards
    on some systems, like Windows, what the client has not read yet, so the
    client sets head_read after it read the response head. Returns the
    handler and the event."""
    release = gevent.event.Event()

    def handler(sock, addr):
        read_headers(sock)
        sock.sendall(raw)
        if after == "stall":
            release.wait(5)
        elif after == "reset":
            head_read.wait(5)
            # a linger time of 0 makes close() send a RST instead of a FIN
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.close()

    return handler, release


def recording_app(bodies, *responses):
    """WSGI app which records the request bodies and answers with the given
    ``(status, body)`` responses in turn, the last one for all further
    requests."""

    def app(env, start_response):
        bodies.append(env["wsgi.input"].read())
        status, body = responses[min(len(bodies), len(responses)) - 1]
        start_response(status, [])
        return [body]

    return app
