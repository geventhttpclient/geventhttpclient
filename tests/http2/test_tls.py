"""HTTP/2 with certificate verification switched on.

The test servers present the self-signed ``tests/certs/localhost.crt``,
issued for ``localhost`` and ``127.0.0.1``, and the client has to be told
to trust it, exactly like on the HTTP/1.1 path (``ssl_options`` /
``ssl_context_factory``). Most HTTP/2 tests do so with
``ssl_options=TRUST_TEST_CA``; these test the verification itself.
"""

import ssl
import warnings
from collections.abc import Iterator
from typing import Any

import pytest

from geventhttpclient import HTTPClient, Session, requests
from geventhttpclient.http2.session import HTTP2ResponseHandle

from .servers import CERT_FILE, TRUST_TEST_CA, H1OnlyTestServer, H2TestServer


@pytest.fixture
def h2_server() -> Iterator[H2TestServer]:
    with H2TestServer() as server:
        yield server


def make_client(server: H2TestServer | H1OnlyTestServer, host: str = "127.0.0.1", **kw: Any):
    """An HTTP/2 client for *server* that verifies certificates."""
    return HTTPClient(host, port=server.port, ssl=True, http2=True, **kw)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_trusted_certificate_is_accepted(h2_server: H2TestServer, host: str) -> None:
    client = make_client(h2_server, host, ssl_options=TRUST_TEST_CA)
    try:
        handle = client.request_h2("GET", "/")
        assert isinstance(handle, HTTP2ResponseHandle)
        assert handle.status_code == 200
        sock = handle.session.sock
        assert sock.selected_alpn_protocol() == "h2"
        # The handshake really verified the peer.
        assert sock.context.verify_mode == ssl.CERT_REQUIRED
        assert sock.context.check_hostname is True
        assert sock.getpeercert()["subjectAltName"]
    finally:
        client.close()


def test_untrusted_certificate_is_rejected(h2_server: H2TestServer) -> None:
    # The default CA bundle does not know the test certificate.
    client = make_client(h2_server)
    try:
        with pytest.raises(ssl.SSLCertVerificationError) as excinfo:
            client.request_h2("GET", "/")
        assert excinfo.value.verify_code != 0
        assert client._h2_pool is not None
        assert client._h2_pool.active_sessions() == 0
    finally:
        client.close()

    # The refused handshake did not upset the server.
    trusting = make_client(h2_server, ssl_options=TRUST_TEST_CA)
    try:
        assert trusting.request_h2("GET", "/").status_code == 200
    finally:
        trusting.close()


def test_certificate_for_another_host_is_rejected(h2_server: H2TestServer) -> None:
    # Trusted issuer, but the certificate does not name this host.
    client = make_client(h2_server, ssl_options={**TRUST_TEST_CA, "server_hostname": "example.com"})
    try:
        with pytest.raises(ssl.SSLCertVerificationError, match=r"[Hh]ostname mismatch"):
            client.request_h2("GET", "/")
    finally:
        client.close()


@pytest.mark.parametrize(
    "server_class",
    [pytest.param(H2TestServer, id="h2"), pytest.param(H1OnlyTestServer, id="http1-fallback")],
)
@pytest.mark.parametrize(
    ("ssl_options", "accepted"),
    [
        pytest.param(
            {**TRUST_TEST_CA, "server_hostname": "example.com"}, True, id="trusted-for-another-host"
        ),
        pytest.param({}, False, id="self-signed-not-in-ca-certs"),
    ],
)
def test_insecure_skips_only_the_host_name_check(
    server_class: type[H2TestServer | H1OnlyTestServer], ssl_options: dict, accepted: bool
) -> None:
    """Like on HTTP/1.1, ``insecure=True`` accepts a certificate that does
    not name the host, but still verifies its chain."""
    with server_class() as server:
        client = make_client(server, insecure=True, ssl_options=ssl_options)
        try:
            if accepted:
                assert client.request_h2("GET", "/get").status_code == 200
            else:
                with pytest.raises(ssl.SSLCertVerificationError, match="self-signed certificate"):
                    client.request_h2("GET", "/get")
        finally:
            client.close()


def test_ignored_ssl_option_warns_only_when_the_client_is_made(h2_server: H2TestServer) -> None:
    """As on HTTP/1.1, an ignored argument of ssl.wrap_socket is reported
    when the client is made, not again for each HTTP/2 connection."""
    ssl_options = {**TRUST_TEST_CA, "cert_reqs": ssl.CERT_NONE}
    with pytest.warns(UserWarning, match="cert_reqs"):
        client = make_client(h2_server, ssl_options=ssl_options)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert client.request_h2("GET", "/").status_code == 200
    finally:
        client.close()


def test_ssl_context_factory_is_used(h2_server: H2TestServer) -> None:
    created: list[ssl.SSLContext] = []

    def create_context(cafile: str | None = None) -> ssl.SSLContext:
        # Ignores the default bundle it is handed and trusts only
        # the test certificate.
        context = ssl.create_default_context(cafile=CERT_FILE)
        created.append(context)
        return context

    client = make_client(h2_server, ssl_context_factory=create_context)
    try:
        handle = client.request_h2("GET", "/")
        assert handle.status_code == 200
        assert handle.session.sock.context in created
    finally:
        client.close()


def test_http1_fallback_verifies_as_well() -> None:
    with H1OnlyTestServer() as server:
        client = make_client(server, ssl_options=TRUST_TEST_CA)
        try:
            response = client.request_h2("GET", "/get")
            assert response.status_code == 200
            assert response.read() == H1OnlyTestServer.BODY
            assert hasattr(response, "_sent_request"), "expected an HTTP/1.1 response"
        finally:
            client.close()


def test_http1_only_server_with_untrusted_certificate_is_rejected() -> None:
    with H1OnlyTestServer() as server:
        client = make_client(server)
        try:
            with pytest.raises(ssl.SSLCertVerificationError):
                client.request_h2("GET", "/get")
        finally:
            client.close()


# The same through the requests-like surface.


def test_session_accepts_trusted_certificate(h2_server: H2TestServer) -> None:
    with Session(http2=True, ssl_options=TRUST_TEST_CA) as session:
        response = session.get(f"https://localhost:{h2_server.port}/hello")
        assert response.status_code == 200
        assert b"GET /hello" in response.content


def test_session_rejects_untrusted_certificate(h2_server: H2TestServer) -> None:
    # By address: where ``localhost`` resolves to ``::1`` first, the
    # refused connection there would be the error reported.
    with Session(http2=True) as session, pytest.raises(requests.exceptions.SSLError) as excinfo:
        session.get(f"https://127.0.0.1:{h2_server.port}/")
    assert type(excinfo.value.__cause__) is ssl.SSLCertVerificationError


def test_proxied_client_stays_on_http1() -> None:
    """HTTP/2 through a proxy is not supported; the client must not go
    around the proxy to get it."""
    client = HTTPClient(
        "example.com", ssl=True, http2=True, proxy_host="proxy.example", proxy_port=3128
    )
    try:
        assert client.http2 is True
        assert client.has_http2_transport is False
    finally:
        client.close()
