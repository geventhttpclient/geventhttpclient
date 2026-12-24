from http.client import HTTPException

import gevent.server
import gevent.socket
import pytest

from geventhttpclient.client import CRLF, HTTPClient
from geventhttpclient.errors import WriteTimeoutError
from tests.common import LISTENER, assert_pool_slot_is_free, server


def wrong_response_status_line(sock, addr):
    sock.recv(4096)
    sock.sendall(b"HTTP/1.1 apfais df0 asdf\r\n\r\n")


def test_exception():
    with server(wrong_response_status_line):
        connection = HTTPClient(*LISTENER)
        with pytest.raises(HTTPException):
            connection.get("/")


def close(sock, addr):
    sock.close()


def test_close():
    with server(close):
        client = HTTPClient(*LISTENER)
        with pytest.raises(HTTPException):
            client.get("/")


def close_after_recv(sock, addr):
    sock.recv(4096)
    sock.close()


def test_close_after_recv():
    with server(close_after_recv):
        client = HTTPClient(*LISTENER)
        with pytest.raises(HTTPException):
            client.get("/")


def timeout_recv(sock, addr):
    sock.recv(4096)
    gevent.sleep(1)


def test_timeout_recv():
    with server(timeout_recv):
        connection = HTTPClient(*LISTENER, network_timeout=0.1)
        with pytest.raises(gevent.socket.timeout):
            connection.request("GET", "/")


def timeout_send(sock, addr):
    gevent.sleep(1)


@pytest.mark.parametrize(
    ("method", "body_size", "headers", "expected"),
    [
        ("GET", 0, {}, TimeoutError),
        ("POST", 3, {"Expect": "100-continue"}, TimeoutError),
        # 64 MiB is more than the socket buffers of both sides take
        ("POST", 64 * 1024 * 1024, {}, WriteTimeoutError),
    ],
    ids=["unanswered", "unanswered-expect-continue", "unread-body"],
)
def test_timeout_send(method, body_size, headers, expected):
    """A request that the server does not read raises a WriteTimeoutError,
    one that it does not answer a plain TimeoutError."""
    with server(timeout_send):
        connection = HTTPClient(*LISTENER, network_timeout=0.1)
        with pytest.raises(TimeoutError) as raised:
            connection.request(method, "/", body=b"x" * body_size, headers=headers)
    assert type(raised.value) is expected


def close_during_content(sock, addr):
    sock.recv(4096)
    sock.sendall(b"""HTTP/1.1 200 Ok\r\nContent-Length: 100\r\n\r\n""")
    sock.close()


def test_close_during_content():
    with server(close_during_content):
        client = HTTPClient(*LISTENER, block_size=1)
        response = client.get("/")
        with pytest.raises(HTTPException):
            response.read()


def content_too_small(sock, addr):
    sock.recv(4096)
    sock.sendall(b"""HTTP/1.1 200 Ok\r\nContent-Length: 100\r\n\r\ncontent""")
    gevent.sleep(10)


def test_content_too_small():
    with server(content_too_small):
        client = HTTPClient(*LISTENER, network_timeout=0.2)
        with pytest.raises(gevent.socket.timeout):
            response = client.get("/")
            response.read()


def close_during_chunked_readline(sock, addr):
    sock.recv(4096)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nTransfer-Encoding: chunked\r\n\r\n")

    chunks = [
        "This is the data in the first chunk\r\n",
        "and this is the second one\r\n",
        "con\r\n",
    ]

    for chunk in chunks:
        gevent.sleep(0.1)
        sock.sendall((hex(len(chunk))[2:] + CRLF + chunk + CRLF).encode())
    sock.close()


def test_close_during_chunked_readline():
    with server(close_during_chunked_readline):
        client = HTTPClient(*LISTENER)
        response = client.get("/")
        assert response["transfer-encoding"] == "chunked"
        chunks = []
        with pytest.raises(HTTPException):
            data = "enter_loop"
            while data:
                data = response.readline()
                chunks.append(data)
        assert len(chunks) == 3


def timeout_during_chunked_readline(sock, addr):
    sock.recv(4096)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nTransfer-Encoding: chunked\r\n\r\n")

    chunks = [
        "This is the data in the first chunk\r\n",
        "and this is the second one\r\n",
        "con\r\n",
    ]

    for chunk in chunks:
        sock.sendall((hex(len(chunk))[2:] + CRLF + chunk + CRLF).encode())
    gevent.sleep(2)
    sock.close()


def test_timeout_during_chunked_readline():
    with server(timeout_during_chunked_readline):
        client = HTTPClient(*LISTENER, network_timeout=0.1)
        response = client.get("/")
        assert response["transfer-encoding"] == "chunked"
        chunks = []
        with pytest.raises(gevent.socket.timeout):
            data = "enter_loop"
            while data:
                data = response.readline()
                chunks.append(data)
        assert len(chunks) == 3


def _read_only(sock, addr):
    while sock.recv(4096):
        pass


def _stalling_body():
    yield b"first"
    gevent.sleep(10)


def _post_with_failing_body(client):
    def body():
        yield b"first"
        raise KeyError("broken body")

    with pytest.raises(KeyError):
        client.post("/", body=body())


def _post_until_gevent_timeout(client):
    with pytest.raises(gevent.Timeout), gevent.Timeout(0.1):
        client.post("/", body=_stalling_body())


def _post_in_killed_greenlet(client):
    greenlet = gevent.spawn(client.post, "/", body=_stalling_body())
    gevent.sleep(0.1)
    greenlet.kill()
    assert isinstance(greenlet.value, gevent.GreenletExit)


@pytest.mark.parametrize(
    "interrupted_post",
    [_post_with_failing_body, _post_until_gevent_timeout, _post_in_killed_greenlet],
    ids=["failing-body", "gevent-timeout", "killed-greenlet"],
)
def test_interrupted_sending_releases_the_pool_slot(interrupted_post):
    with server(_read_only):
        client = HTTPClient(*LISTENER)
        interrupted_post(client)
        assert_pool_slot_is_free(client)
