import sys
from ssl import CertificateError

import gevent
import gevent.ssl
import pytest

from geventhttpclient import HTTPClient, httpx, requests
from tests.common import LISTENER
from tests.test_ssl import (
    CERT,
    ENCRYPTED_KEY,
    ENCRYPTED_KEY_PASSWORD,
    KEY,
    KEY_AND_CERT,
    check_client_cert_required,
    mtls_server,
    simple_ssl_response,
    sslserver,
)

# Local SSL tests relying on the gevent SSL server. The client-side handshake
# on a stdlib SSLSocket (non-gevent mode) blocks the OS thread, so the
# gevent-based test server cannot make progress; these tests only work
# monkey patched.


def test_simple_ssl():
    with sslserver(simple_ssl_response) as listener:
        client = HTTPClient(*listener, insecure=True, ssl=True, ssl_options={"ca_certs": CERT})
        response = client.get("/")
        assert response.status_code == 200
        response.read()


def test_verify_self_signed_fail(capsys):
    with sslserver(simple_ssl_response) as listener:
        client = HTTPClient(*listener, ssl=True)
        with pytest.raises(CertificateError) as raised:
            client.get("/")
        assert "CERTIFICATE_VERIFY_FAILED" in str(raised.value)
        assert raised.value.verify_message == "self-signed certificate"
        check_client_cert_required(client)
        client.close()

    # This tests breaking server side socket confusingly prints its certificate error message delayed
    # into other tests output, if we don't give it a split second for printing now.
    gevent.sleep(0.01)
    captured = capsys.readouterr().err
    if sys.platform == "win32":
        # Windows tears the connection down before the TLS alert reaches the server.
        assert "ConnectionResetError" in captured or "ssl.SSLError" in captured
    else:
        assert "ssl.SSLError" in captured
        assert "ALERT_UNKNOWN_CA" in captured


@pytest.mark.parametrize(
    ("agent_type", "expected", "bases"),
    [
        (requests.Session, requests.SSLError, (requests.ConnectionError,)),
        (httpx.Client, httpx.ConnectError, (httpx.NetworkError,)),
    ],
    ids=["requests", "httpx"],
)
def test_verify_self_signed_fail_raises_the_error_of_the_surface(agent_type, expected, bases):
    """The requests-compatible Session raises the SSLError of requests, a
    ConnectionError, and the httpx surface a ConnectError, like httpx; the
    error of the handshake is the cause. A row of the
    test_engine_errors_are_translated tests that needs a TLS server."""
    with sslserver(simple_ssl_response) as listener, agent_type(max_retries=0) as agent:
        url = f"https://{listener[0]}:{listener[1]}/"
        with pytest.raises(expected) as raised:
            agent.get(url)
    error = raised.value
    assert type(error) is expected
    assert all(isinstance(error, base) for base in bases)
    assert type(error.__cause__) is CertificateError
    assert error.request.url == url
    assert getattr(error, "response", None) is None


def _ssl_get(**kw):
    with sslserver(simple_ssl_response), httpx.Client(**kw) as client, gevent.Timeout(3):
        return client.get(f"https://127.0.0.1:{LISTENER[1]}/").status_code


@pytest.mark.parametrize(
    ("verify", "expected"),
    [
        (False, None),
        # OpenSSL words its messages differently between versions
        (True, "self"),
        # the certificate verifies, its host name does not match
        (CERT, "mismatch"),
    ],
    ids=["off", "default-ca", "ca-file"],
)
def test_httpx_verify_chooses_what_is_verified(verify, expected):
    if expected is None:
        assert _ssl_get(verify=verify) == 200
        return
    with pytest.raises(httpx.ConnectError) as raised:
        _ssl_get(verify=verify)
    assert expected in raised.value.__cause__.verify_message


@pytest.mark.parametrize(
    "client_certificate",
    [
        {"certfile": CERT, "keyfile": KEY},
        {"certfile": KEY_AND_CERT},
        {"certfile": CERT, "keyfile": ENCRYPTED_KEY, "password": ENCRYPTED_KEY_PASSWORD},
    ],
    ids=["cert-and-key", "key-in-certfile", "encrypted-key"],
)
def test_client_certificate_of_ssl_options_reaches_the_server(client_certificate):
    """certfile, with the key in it or in keyfile, and password present a client certificate."""
    with mtls_server() as ((host, port), seen), gevent.Timeout(10):
        client = HTTPClient(
            host,
            port,
            ssl=True,
            insecure=True,
            ssl_options={"ca_certs": CERT, **client_certificate},
        )
        assert client.get("/").status_code == 200
        assert b"GET / " in seen.get(timeout=10)


def _create_context_failing_inside(cafile=None):
    """A factory whose own code raises a TypeError, on the path the pool takes."""
    if cafile is not None:
        raise TypeError("failed inside the factory")
    return gevent.ssl.create_default_context()


@pytest.mark.parametrize(
    ("ssl_context_factory", "error"),
    [
        (gevent.ssl.create_default_context, None),
        (lambda: gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_CLIENT), None),
        (_create_context_failing_inside, "failed inside the factory"),
    ],
    ids=["cafile-parameter", "no-cafile-parameter", "error-inside"],
)
def test_ssl_context_factory_gets_the_ca_certs(ssl_context_factory, error):
    """A factory gets ca_certs as cafile or its context loads them; an error
    inside the factory is raised, not taken for a missing cafile parameter."""
    with sslserver(simple_ssl_response) as listener, gevent.Timeout(3):

        def create_client():
            return HTTPClient(
                *listener,
                ssl=True,
                insecure=True,
                ssl_context_factory=ssl_context_factory,
                ssl_options={"ca_certs": CERT},
            )

        if error is not None:
            with pytest.raises(TypeError, match=error):
                create_client()
            return
        assert create_client().get("/").status_code == 200
