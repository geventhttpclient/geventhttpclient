import gzip
import http.client
import io
import urllib.error
import urllib.request

import gevent
import pytest

from geventhttpclient.httplib import HTTPConnection, patched
from tests.common import (
    HTTPBIN_HOST,
    LISTENER,
    LISTENER_URL,
    keep_alive_server,
    read_headers,
    server,
)

# larger than a read of the response, so the body is read after getresponse()
BIG_BODY = b"x" * 65536


def wrong_response_status_line(sock, addr):
    sock.recv(4096)
    sock.sendall(b"HTTP/1.1 apfais df0 asdf\r\n\r\n")


def close_without_response(sock, addr):
    read_headers(sock)
    sock.close()


@pytest.mark.parametrize(
    ("handler", "exception"),
    [
        (wrong_response_status_line, http.client.HTTPException),
        (close_without_response, http.client.RemoteDisconnected),
    ],
    ids=["wrong-status-line", "closed-without-response"],
)
def test_httplib_exception(handler, exception):
    with server(handler), gevent.Timeout(5):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        with pytest.raises(exception):
            connection.getresponse()


def success_response(sock, addr):
    sock.recv(4096)
    sock.sendall(
        b"HTTP/1.1 200 Ok\r\n"
        b"Content-Type: text/plain\r\n"
        b"Set-Cookie: foo=bar\r\n"
        b"Set-Cookie: baz=bar\r\n"
        b"Content-Length: 12\r\n\r\n"
        b"Hello World!"
    )


def test_success_response():
    with server(success_response):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        response = connection.getresponse()
        assert (response.status, response.reason) == (200, "Ok")
        assert response.should_keep_alive()
        assert response.message_complete
        assert not response.should_close()
        response.flush()
        assert response.read().decode() == "Hello World!"
        assert response.content_length == 12


def test_msg():
    with server(success_response):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        response = connection.getresponse()

        assert response.msg["Set-Cookie"] == "foo=bar, baz=bar"
        assert response.msg["Content-Type"] == "text/plain"


def test_response_stays_open_until_the_buffered_body_is_consumed():
    """Small responses complete within one read: the parser hands the socket
    back to the pool while the body is still buffered. urllib3's
    is_fp_closed() consults isclosed() first and must not see such a
    response as finished before the buffered body has been consumed."""
    with server(success_response):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        response = connection.getresponse()

        # the socket is already pooled at this point
        assert response._sock is None
        # ... but the buffered body must keep the stream open
        assert not response.isclosed()
        assert not response.closed

        assert response.read() == b"Hello World!"

        # only now the stream is exhausted
        assert response.isclosed()
        assert response.closed


def chunked_gzip_response(sock, addr):
    sock.recv(4096)
    body = gzip.compress(b"Hello World!")
    chunk = b"%x\r\n%s\r\n" % (len(body), body)
    sock.sendall(
        b"HTTP/1.1 200 Ok\r\n"
        b"Content-Type: text/plain\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n" + chunk + b"0\r\n\r\n"
    )


def test_chunked_response_reads_body_after_socket_is_pooled():
    """Chunked responses release the socket at the terminal chunk while the
    decoded body stays buffered; reads must still return it."""
    with server(chunked_gzip_response):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        response = connection.getresponse()

        assert gzip.decompress(response.read()) == b"Hello World!"
        assert response.closed
        # no `fp` attribute: urllib3's supports_chunked_reads() keys on it and
        # would otherwise read our decoded payload as chunked wire format
        assert not hasattr(response, "fp")


def test_msg_items_are_a_reiterable_list():
    """urllib3 walks msg.items() twice when rebuilding its header dict
    (normalize, then consume): a one-shot iterator would exhaust on the
    first walk and silently drop every header, including Content-Encoding,
    leaving compressed bodies undecoded."""
    with server(success_response):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        response = connection.getresponse()

        items = response.msg.items()
        first = list(items)  # urllib3's normalize walk
        second = list(items)  # urllib3's rebuild walk
        assert first == second
        assert ("set-cookie", "foo=bar") in first
        assert ("set-cookie", "baz=bar") in first


@pytest.mark.parametrize(
    "read_lines",
    [
        lambda f: (f.readline(), f.readline(), f.readline(), f.readline()),
        lambda f: (f.readline(1), f.readline(5), f.readline(0), f.read()),
        list,
        lambda f: f.readlines(),
        lambda f: (f.readlines(3), f.read()),
    ],
    ids=["readline", "readline-limit", "iteration", "readlines", "readlines-hint"],
)
def test_lines_are_split_like_io(read_lines):
    body = b"a\nbc\r\nd"
    with keep_alive_server(body), gevent.Timeout(5):
        connection = HTTPConnection(*LISTENER)
        connection.request("GET", "/")
        assert read_lines(connection.getresponse()) == read_lines(io.BytesIO(body))
        connection.close()


@pytest.mark.parametrize(
    ("request_headers", "response_headers", "connections"),
    [
        ({}, b"", 1),
        ({"Connection": "close"}, b"", 2),
        ({}, b"Connection: close\r\n", 2),
    ],
    ids=["keep-alive", "request-closes", "response-closes"],
)
def test_connection_is_kept_alive_unless_closed(request_headers, response_headers, connections):
    with keep_alive_server(BIG_BODY, response_headers) as accepted, gevent.Timeout(5):
        connection = HTTPConnection(*LISTENER)
        for _ in range(2):
            connection.request("GET", "/", headers=request_headers)
            assert connection.getresponse().read() == BIG_BODY
        connection.close()
    assert len(accepted) == connections


def test_urllib_reads_the_body_after_closing_the_connection():
    """urllib's do_open() sends "Connection: close" and closes the socket of
    the connection right after getresponse(), the response keeps reading."""
    with keep_alive_server(BIG_BODY) as accepted, gevent.Timeout(5), patched():
        for _ in range(2):
            assert urllib.request.urlopen(LISTENER_URL).read() == BIG_BODY
    assert len(accepted) == 2


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [(b"200 OK", 200, "OK"), (b"404 Not Found", 404, "Not Found")],
    ids=["ok", "not-found"],
)
def test_urllib_response_has_the_reason_and_the_headers(status, code, reason):
    def handler(sock, addr):
        read_headers(sock)
        sock.sendall(
            b"HTTP/1.1 %s\r\nContent-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: 2\r\nConnection: close\r\n\r\nok" % status
        )
        sock.close()

    with server(handler), gevent.Timeout(5), patched():
        try:
            response = urllib.request.urlopen(LISTENER_URL)
        except urllib.error.HTTPError as error:
            response = error
        # urllib replaces msg with the reason phrase
        assert (response.code, response.reason, response.msg) == (code, reason, reason)
        assert response.headers["Content-Type"] == "text/plain; charset=utf-8"
        assert response.info()["Content-Type"] == "text/plain; charset=utf-8"
        assert response.read() == b"ok"


def test_patched():
    assert http.client.HTTPResponse.__module__ == "http.client"
    assert http.client.HTTPConnection.__module__ == "http.client"
    with patched():
        assert http.client.HTTPResponse.__module__ == "geventhttpclient.httplib"
        assert http.client.HTTPConnection.__module__ == "geventhttpclient.httplib"
    assert http.client.HTTPResponse.__module__ == "http.client"
    assert http.client.HTTPConnection.__module__ == "http.client"


@pytest.mark.network
@pytest.mark.parametrize("url", [f"http://{HTTPBIN_HOST}", "https://github.com"])
def test_urllib_request(url):
    with patched():
        content = urllib.request.urlopen(url).read()
        assert content
        assert b"body" in content
