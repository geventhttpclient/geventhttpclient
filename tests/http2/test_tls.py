"""HTTP/2 with certificate verification switched on.

Most HTTP/2 tests pass ``insecure=True`` because TLS is not their
subject. These do not: the test servers present the self-signed
``tests/certs/localhost.crt``, issued for ``localhost`` and ``127.0.0.1``, and
the client has to be told to trust it, exactly like on the HTTP/1.1
path (``ssl_options`` / ``ssl_context_factory``).
"""

import ssl
from collections.abc import Iterator
from typing import Any

import pytest

from geventhttpclient import HTTPClient, Session
from geventhttpclient.http2.session import HTTP2ResponseHandle

from .servers import CERT_FILE, H1OnlyTestServer, H2TestServer

TRUST_TEST_CA = {"ca_certs": CERT_FILE}


@pytest.fixture
def h2_server() -> Iterator[H2TestServer]:
    with H2TestServer() as server:
        yield server


def make_client(server: H2TestServer | H1OnlyTestServer, host: str = "127.0.0.1", **kw: Any):
    """An HTTP/2 client for *server* that verifies certificates."""
    return HTTPClient(host, port=server.port, ssl=True, http2=True, **kw)


class TestVerifiedConnection:
    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
    def test_trusted_certificate_is_accepted(self, h2_server: H2TestServer, host: str) -> None:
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

    def test_untrusted_certificate_is_rejected(self, h2_server: H2TestServer) -> None:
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

    def test_certificate_for_another_host_is_rejected(self, h2_server: H2TestServer) -> None:
        # Trusted issuer, but the certificate does not name this host.
        client = make_client(
            h2_server, ssl_options={**TRUST_TEST_CA, "server_hostname": "example.com"}
        )
        try:
            with pytest.raises(ssl.SSLCertVerificationError, match=r"[Hh]ostname mismatch"):
                client.request_h2("GET", "/")
        finally:
            client.close()

    def test_insecure_skips_verification(self, h2_server: H2TestServer) -> None:
        client = make_client(h2_server, insecure=True)
        try:
            handle = client.request_h2("GET", "/")
            assert handle.status_code == 200
            assert handle.session.sock.context.verify_mode == ssl.CERT_NONE
        finally:
            client.close()

    def test_ssl_context_factory_is_used(self, h2_server: H2TestServer) -> None:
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


class TestVerifiedFallback:
    def test_http1_fallback_verifies_as_well(self) -> None:
        with H1OnlyTestServer() as server:
            client = make_client(server, ssl_options=TRUST_TEST_CA)
            try:
                response = client.request_h2("GET", "/get")
                assert response.status_code == 200
                assert response.read() == H1OnlyTestServer.BODY
                assert hasattr(response, "_sent_request"), "expected an HTTP/1.1 response"
            finally:
                client.close()

    def test_http1_only_server_with_untrusted_certificate_is_rejected(self) -> None:
        with H1OnlyTestServer() as server:
            client = make_client(server)
            try:
                with pytest.raises(ssl.SSLCertVerificationError):
                    client.request_h2("GET", "/get")
            finally:
                client.close()


class TestVerifiedSession:
    """The same through the requests-like surface."""

    def test_trusted_certificate_is_accepted(self, h2_server: H2TestServer) -> None:
        with Session(http2=True, ssl_options=TRUST_TEST_CA) as session:
            response = session.get(f"https://localhost:{h2_server.port}/hello")
            assert response.status_code == 200
            assert b"GET /hello" in response.content

    def test_untrusted_certificate_is_rejected(self, h2_server: H2TestServer) -> None:
        with Session(http2=True) as session, pytest.raises(ssl.SSLCertVerificationError):
            session.get(f"https://localhost:{h2_server.port}/")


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
