import sys
from ssl import CertificateError

import gevent
import pytest

from geventhttpclient import HTTPClient, requests
from tests.test_ssl import CERT, check_client_cert_required, simple_ssl_response, sslserver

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


def test_verify_self_signed_fail_raises_ssl_error_of_requests():
    """The requests-compatible Session raises the SSLError of requests, a
    ConnectionError, with the error of the handshake as its cause; a row of
    test_requests.py::test_engine_errors_are_translated that needs a TLS
    server."""
    with sslserver(simple_ssl_response) as listener, requests.Session(max_retries=0) as session:
        url = f"https://{listener[0]}:{listener[1]}/"
        with pytest.raises(requests.SSLError) as raised:
            session.get(url)
    error = raised.value
    assert type(error) is requests.SSLError
    assert isinstance(error, requests.ConnectionError)
    assert type(error.__cause__) is CertificateError
    assert error.request.url == url
    assert error.response is None
    # let the server print its side of the broken handshake now, not into
    # the output of the next test
    gevent.sleep(0.01)
