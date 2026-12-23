import socket
import sys
from contextlib import contextmanager

import gevent.pywsgi
import gevent.queue
import gevent.server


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
        server.stop()
        # libuv on Windows needs a loop tick to retire the accept watcher, otherwise
        # the next server on this port never accepts.
        gevent.sleep(0.001)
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
        server.stop()
        gevent.sleep(0.001)
        _raise_stored_exception(exception_queue)


@contextmanager
def header_echo_server():
    """Serve requests and collect the raw request head they carried.

    Yields a list, one entry per request, with the request head as text.
    """
    received: list[str] = []

    def handler(sock, addr):
        data = b""
        while b"\r\n\r\n" not in data:
            block = sock.recv(4096)
            if not block:
                break
            data += block
        received.append(data.decode("latin-1"))
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        sock.close()

    with server(handler):
        yield received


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
    """The headers of a raw request head, lowercased names, stripped values."""
    headers = {}
    for line in head.split("\r\n")[1:]:
        if not line:
            break
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return headers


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


def read_headers(sock):
    """Read from the socket until the end of the request headers. Returns all
    data received so far, which may include the start of the body."""
    data = b""
    while b"\r\n\r\n" not in data:
        block = sock.recv(4096)
        assert block, "connection closed before request headers were complete"
        data += block
    return data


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
