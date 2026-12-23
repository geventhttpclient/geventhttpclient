import base64

import gevent
import pytest

from geventhttpclient import HTTPClient, errors, httplib, httpx, requests
from tests.common import LISTENER, server
from tests.test_ssl import CERT

TARGET_HOST = "target.example.com"
EXPECTED_AUTH = b"Basic " + base64.b64encode(b"user:pass")


def plain_proxy_handler(expect_auth=False):
    """Assert the request arrives with an absolute URI and no CONNECT."""
    expected_auth = b"Basic " + base64.b64encode(b"user:pass")

    def handler(sock, addr):
        data = b""
        while b"\r\n\r\n" not in data:
            block = sock.recv(4096)
            assert block, "connection closed before request was complete"
            data += block
        header = data.split(b"\r\n\r\n", 1)[0]
        first_line = header.split(b"\r\n", 1)[0]
        assert first_line.startswith(b"GET http://" + TARGET_HOST.encode())
        assert first_line.endswith(b"/path HTTP/1.1")
        assert b"CONNECT" not in data
        auth_lines = [
            line
            for line in header.lower().split(b"\r\n")
            if line.startswith(b"proxy-authorization:")
        ]
        if expect_auth:
            assert auth_lines == [b"proxy-authorization: " + expected_auth.lower()]
        else:
            assert auth_lines == []
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 8\r\nConnection: close\r\n\r\nproxied!")

    return handler


def read_request(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        block = sock.recv(4096)
        assert block, "connection closed before request was complete"
        data += block
    return data


PROXY_AUTHENTICATION_REQUIRED = (
    b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="proxy"\r\n\r\n'
)


def refusing_proxy_handler(answer):
    """Answer any CONNECT request with answer, then close the connection; an
    empty answer closes it without answering."""

    def handler(sock, addr):
        read_request(sock)
        sock.sendall(answer)
        sock.close()

    return handler


def proxy_client(**kw):
    defaults = {
        "proxy_host": LISTENER[0],
        "proxy_port": LISTENER[1],
    }
    defaults.update(kw)
    return HTTPClient(TARGET_HOST, **defaults)


def test_plain_http_via_proxy():
    with server(plain_proxy_handler()):
        client = proxy_client()
        response = client.get("/path")
        assert response.status_code == 200
        assert response.read() == b"proxied!"


def test_plain_http_via_proxy_with_auth():
    with server(plain_proxy_handler(expect_auth=True)):
        client = proxy_client(proxy_user="user", proxy_password="pass")
        response = client.get("/path")
        assert response.status_code == 200
        assert response.read() == b"proxied!"


@pytest.mark.parametrize(
    ("proxy", "expect_auth"),
    [
        (f"http://{LISTENER[0]}:{LISTENER[1]}", False),
        (f"http://user:pass@{LISTENER[0]}:{LISTENER[1]}", True),
    ],
    ids=["plain", "with-auth"],
)
def test_httpx_proxy_argument(proxy, expect_auth):
    with server(plain_proxy_handler(expect_auth)), httpx.Client(proxy=proxy) as client:
        response = client.get(f"http://{TARGET_HOST}/path")
    assert response.content == b"proxied!"


def test_httpx_proxy_over_tls_is_not_supported():
    with pytest.raises(NotImplementedError):
        httpx.Client(proxy=f"https://{LISTENER[0]}:{LISTENER[1]}")


def _get_with_client(**proxy_kw):
    client = proxy_client(
        port=443, ssl=True, insecure=True, ssl_options={"ca_certs": CERT}, **proxy_kw
    )
    client.get("/path")


def _get_with_agent(agent_type):
    def get(**proxy_kw):
        with agent_type(
            proxy_host=LISTENER[0], proxy_port=LISTENER[1], insecure=True, **proxy_kw
        ) as agent:
            agent.get(f"https://{TARGET_HOST}/path")

    return get


@pytest.mark.parametrize(
    ("get", "expected"),
    [
        (_get_with_client, errors.ProxyError),
        (_get_with_agent(requests.Session), requests.ProxyError),
        (_get_with_agent(httpx.Client), httpx.ProxyError),
    ],
    ids=["client", "requests", "httpx"],
)
@pytest.mark.parametrize(
    ("answer", "status_code", "tunnel_failure"),
    [
        (PROXY_AUTHENTICATION_REQUIRED, 407, "407 Proxy Authentication Required"),
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", 403, "403 Forbidden"),
        (b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n", 502, "502 Bad Gateway"),
        (b"", None, "proxy closed the connection without answering"),
    ],
    ids=["407", "403", "502", "closed"],
)
def test_proxy_connect_refused(get, expected, answer, status_code, tunnel_failure):
    """A surface raises its ProxyError, with the one of the pool as its
    cause; both carry the answer of the proxy."""
    with (
        server(refusing_proxy_handler(answer)),
        gevent.Timeout(5),
        pytest.raises(expected) as raised,
    ):
        get(proxy_user="user", proxy_password="wrong")
    error = raised.value
    assert type(error) is expected
    assert isinstance(error, errors.ProxyError)
    status_line = answer.split(b"\r\n", 1)[0].decode() or None
    for proxy_error in (error, error.__cause__ or error):
        assert proxy_error.url == f"{TARGET_HOST}:443"
        assert proxy_error.status_code == status_code
        assert proxy_error.status_line == status_line
    if expected is errors.ProxyError:
        assert error.__cause__ is None
    else:
        assert type(error.__cause__) is errors.ProxyError
    if expected is requests.ProxyError:
        # the message of requests, without the urllib3 errors around it
        assert str(error) == str(
            ("Unable to connect to proxy", OSError(f"Tunnel connection failed: {tunnel_failure}"))
        )
    elif expected is httpx.ProxyError:
        assert str(error) == str(error.__cause__)


def test_httplib_proxy_auth_rejected():
    with server(refusing_proxy_handler(PROXY_AUTHENTICATION_REQUIRED)), gevent.Timeout(5):
        connection = httplib.HTTPConnection(*LISTENER)
        connection.set_tunnel(TARGET_HOST, 443)
        with pytest.raises(OSError, match="407"):
            connection.request("GET", "/path")
