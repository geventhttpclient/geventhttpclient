from http.client import HTTPException

import gevent.server
import gevent.socket
import pytest

from geventhttpclient.client import CRLF, HTTPClient
from geventhttpclient.response import HTTPParseError
from tests.common import LISTENER, server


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


def test_timeout_send():
    with server(timeout_send):
        connection = HTTPClient(*LISTENER, network_timeout=0.1)
        with pytest.raises(gevent.socket.timeout):
            connection.request("GET", "/")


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


def _assert_pool_slot_is_free(client):
    # the only slot of the pool must be available again
    with gevent.Timeout(1):
        client._connection_pool.get_socket().close()


def _read_only(sock, addr):
    while sock.recv(4096):
        pass


def test_failing_body_iterable_releases_the_pool_slot():
    def body():
        yield b"first"
        raise KeyError("broken body")

    with server(_read_only):
        client = HTTPClient(*LISTENER)
        with pytest.raises(KeyError):
            client.post("/", body=body())
        _assert_pool_slot_is_free(client)


def test_gevent_timeout_while_sending_releases_the_pool_slot():
    def body():
        yield b"first"
        gevent.sleep(10)

    with server(_read_only):
        client = HTTPClient(*LISTENER)
        with pytest.raises(gevent.Timeout), gevent.Timeout(0.1):
            client.post("/", body=body())
        _assert_pool_slot_is_free(client)


def test_parse_error_instead_of_100_continue_releases_the_pool_slot():
    def garbage(sock, addr):
        sock.recv(4096)
        sock.sendall(b"garbage\r\n\r\n")

    with server(garbage):
        client = HTTPClient(*LISTENER)
        with pytest.raises(HTTPParseError):
            client.post("/", body=b"body", headers={"Expect": "100-continue"})
        _assert_pool_slot_is_free(client)


def test_timeout_after_100_continue_releases_the_pool_slot_once():
    def no_final_response(sock, addr):
        sock.recv(4096)
        sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        gevent.sleep(1)

    with server(no_final_response):
        client = HTTPClient(*LISTENER, network_timeout=0.1)
        with pytest.raises(TimeoutError):
            client.post("/", body=b"body", headers={"Expect": "100-continue"})
        _assert_pool_slot_is_free(client)
