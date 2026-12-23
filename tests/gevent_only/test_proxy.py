import http.client

import gevent
import gevent.ssl
import pytest

from geventhttpclient import httplib
from tests.common import LISTENER, server
from tests.test_proxy import EXPECTED_AUTH, TARGET_HOST, proxy_client, read_request
from tests.test_ssl import CERT, KEY

TLS_SERVER_OPTIONS = {
    "server_side": True,
    "keyfile": KEY,
    "certfile": CERT,
    "ssl_version": gevent.ssl.PROTOCOL_TLS_SERVER,
}


def tls_proxy_handler(
    expect_auth=True, connect_lines=None, answer=b"HTTP/1.1 200 Connection established"
):
    """Answer the CONNECT request with the status line answer, then serve
    HTTP inside the TLS tunnel.

    The CONNECT request line has to name HTTP/1.1, unless a connect_lines list
    is given, which collects the lines for the test to compare.
    """

    def handler(sock, addr):
        request = read_request(sock)
        header = request.split(b"\r\n\r\n", 1)[0].lower()
        connect_line = header.split(b"\r\n", 1)[0]
        if connect_lines is None:
            assert connect_line == b"connect " + TARGET_HOST.encode() + b":443 http/1.1"
        else:
            connect_lines.append(connect_line)
        auth_lines = [
            line for line in header.split(b"\r\n") if line.startswith(b"proxy-authorization:")
        ]
        if expect_auth:
            assert auth_lines == [b"proxy-authorization: " + EXPECTED_AUTH.lower()]
        else:
            assert auth_lines == []
        sock.sendall(answer + b"\r\n\r\n")

        tls_sock = gevent.ssl.wrap_socket(sock, **TLS_SERVER_OPTIONS)
        try:
            request = b""
            while b"\r\n\r\n" not in request:
                block = tls_sock.recv(4096)
                assert block, "tunnel closed before request was complete"
                request += block
            assert request.split(b"\r\n", 1)[0] == b"GET /path HTTP/1.1"
            tls_sock.sendall(
                b"HTTP/1.1 200 Ok\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello"
            )
        finally:
            tls_sock.close()

    return handler


def test_https_via_proxy_with_auth():
    with server(tls_proxy_handler(expect_auth=True)):
        client = proxy_client(
            port=443,
            ssl=True,
            insecure=True,
            ssl_options={"ca_certs": CERT},
            proxy_user="user",
            proxy_password="pass",
        )
        response = client.get("/path")
        assert response.status_code == 200
        assert response.read() == b"hello"


@pytest.mark.parametrize(
    "answer",
    [b"HTTP/1.1 200 Connection established", b"HTTP/1.1 204 No Content"],
    ids=["200", "204"],
)
def test_https_via_proxy_without_auth(answer):
    """RFC 9110 section 9.3.6: any 2xx answer opens the tunnel."""
    with server(tls_proxy_handler(expect_auth=False, answer=answer)):
        client = proxy_client(
            port=443,
            ssl=True,
            insecure=True,
            ssl_options={"ca_certs": CERT},
        )
        response = client.get("/path")
        assert response.status_code == 200
        assert response.read() == b"hello"


@pytest.mark.parametrize(
    ("expect_auth", "tunnel_headers"),
    [(True, {"Proxy-Authorization": EXPECTED_AUTH.decode()}), (False, None)],
    ids=["with-auth", "without-auth"],
)
def test_httplib_https_via_proxy(expect_auth, tunnel_headers):
    """The shim sends the CONNECT request of the running http.client, which
    names HTTP/1.0 before Python 3.12."""
    context = gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=CERT)
    context.check_hostname = False
    connect_lines = []
    with server(tls_proxy_handler(expect_auth, connect_lines)), gevent.Timeout(5):
        for connection_class in (http.client.HTTPSConnection, httplib.HTTPSConnection):
            connection = connection_class(*LISTENER, context=context)
            connection.set_tunnel(TARGET_HOST, 443, headers=tunnel_headers)
            connection.request("GET", "/path")
            response = connection.getresponse()
            assert response.status == 200
            assert response.read() == b"hello"
    stock_line, shim_line = connect_lines
    assert stock_line.startswith(b"connect " + TARGET_HOST.encode() + b":443 http/1.")
    assert shim_line == stock_line
