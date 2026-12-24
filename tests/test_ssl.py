import http.client
import os
import re
import ssl
import warnings
from contextlib import contextmanager
from unittest import mock

import dpkt.ssl
import gevent.queue
import gevent.server
import gevent.socket
import gevent.ssl
import pytest
from gevent import joinall
from gevent.socket import error as socket_error

from geventhttpclient import HTTPClient, httplib
from geventhttpclient.connectionpool import SSLConnectionPool
from tests.common import LISTENER, stop_server

CERTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs")
KEY = os.path.join(CERTS_DIR, "server.key")
CERT = os.path.join(CERTS_DIR, "server.crt")
# made with: cat server.key server.crt > server.pem
KEY_AND_CERT = os.path.join(CERTS_DIR, "server.pem")
# made with: openssl pkey -in server.key -aes256 -passout pass:geventhttpclient \
#     -out server-encrypted.key
ENCRYPTED_KEY = os.path.join(CERTS_DIR, "server-encrypted.key")
ENCRYPTED_KEY_PASSWORD = "geventhttpclient"


@contextmanager
def sslserver(handler, backlog=1):
    exception_queue = gevent.queue.Queue()

    def wrapped_handler(env, start_response):
        try:
            return handler(env, start_response)
        except Exception as e:
            exception_queue.put(e)
            raise

    server = gevent.server.StreamServer(
        LISTENER,
        backlog=backlog,
        handle=wrapped_handler,
        keyfile=KEY,
        certfile=CERT,
        ssl_version=ssl.PROTOCOL_TLS_SERVER,
    )
    server.start()
    try:
        yield server.server_host, server.server_port
        if not exception_queue.empty():
            raise exception_queue.get()
    finally:
        stop_server(server)


@contextmanager
def timeout_connect_server():
    sock = gevent.socket.socket(gevent.socket.AF_INET, gevent.socket.SOCK_STREAM, 0)
    sock = gevent.ssl.wrap_socket(
        sock, keyfile=KEY, certfile=CERT, ssl_version=ssl.PROTOCOL_TLS_SERVER
    )
    sock.setsockopt(gevent.socket.SOL_SOCKET, gevent.socket.SO_REUSEADDR, 1)
    sock.bind(("localhost", 0))
    sock.listen(1)

    def run(sock):
        conns = []
        while True:
            conn, _addr = sock.accept()
            conns.append(conns)
            conn.recv(1024)
            gevent.sleep(10)

    job = gevent.spawn(run, sock)
    try:
        yield sock.getsockname()
        sock.close()
    finally:
        job.kill()


def simple_ssl_response(sock, addr):
    sock.recv(1024)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nConnection: close\r\n\r\n")
    sock.close()


def timeout_on_connect(sock, addr):
    sock.recv(1024)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 0\r\n\r\n")


def test_implicit_sni_from_host_in_ssl():
    server_host, _server_port, sent_sni = _get_sni_sent_from_client()
    assert sent_sni == server_host


@pytest.mark.parametrize(
    ("client_args", "expected_sni"),
    [
        ({"headers": {"host": "ololo_special_host"}}, "ololo_special_host"),
        ({"headers": {"Host": "ololo_special_host"}}, "ololo_special_host"),
        ({"headers": {"Host": "ololo_special_host:8443"}}, "ololo_special_host"),
        # no SNI is sent for an IP address
        ({"headers": {"Host": "[::1]:8443"}}, None),
        # the Host header is taken with an ssl_context_factory only
        ({"headers": {"Host": "ololo_special_host"}, "ssl_context_factory": None}, "some_foo"),
    ],
    ids=["lowercase-name", "capitalized-name", "with-port", "ipv6-literal", "no-factory"],
)
def test_implicit_sni_from_header_in_ssl(client_args, expected_sni):
    _server_host, _server_port, sent_sni = _get_sni_sent_from_client(**client_args)
    assert sent_sni == expected_sni


@pytest.mark.parametrize(
    "server_hostname",
    # None is allowed without the check of the host name, and sends no SNI
    ["test_sni", None],
    ids=["name", "none-unchecked"],
)
def test_explicit_sni_in_ssl(server_hostname):
    _server_host, _server_port, sent_sni = _get_sni_sent_from_client(
        ssl_options={"server_hostname": server_hostname},
        headers={"host": "ololo_special_host"},
    )
    assert sent_sni == server_hostname


def _get_sni_sent_from_client(**additional_client_args):
    additional_client_args.setdefault("ssl_context_factory", gevent.ssl.create_default_context)
    with sni_checker_server() as ctx:
        server_sock, server_greenlet = ctx
        _server_addr, server_port = server_sock.getsockname()[:2]

        mock_addrinfo = (
            gevent.socket.AF_INET,
            gevent.socket.SOCK_STREAM,
            gevent.socket.IPPROTO_TCP,
            "localhost",
            ("127.0.0.1", server_port),
        )
        with mock.patch("gevent.socket.getaddrinfo", mock.Mock(return_value=[mock_addrinfo])):
            server_host = "some_foo"
            client = HTTPClient(
                server_host,
                server_port,
                insecure=True,
                ssl=True,
                connection_timeout=0.1,
                **additional_client_args,
            )

            def run(http):
                try:
                    http.get("/")
                except socket_error:
                    pass  # handshake will not be completed

            client_greenlet = gevent.spawn(run, client)
            joinall([client_greenlet, server_greenlet])

    return server_host, server_port, server_greenlet.value


@contextmanager
def sni_checker_server():
    sock = gevent.socket.socket(gevent.socket.AF_INET, gevent.socket.SOCK_STREAM, 0)
    sock.setsockopt(gevent.socket.SOL_SOCKET, gevent.socket.SO_REUSEADDR, 1)
    sock.bind(("localhost", 0))
    sock.listen(1)

    # @cyberw 2021-07-10: seems this doesn't exist any more, hope it doesn't make any difference
    # sock.last_seen_sni = None

    def run(sock):
        while True:
            conn, _addr = sock.accept()
            client_hello = conn.recv(4096)
            return extract_sni_from_client_hello(client_hello)

    def extract_sni_from_client_hello(hello_packet):
        records, _bytes_used = dpkt.ssl.tls_multi_factory(hello_packet)

        for record in records:
            # TLS handshake only
            if record.type != 22:
                continue

            if len(record.data) == 0:
                continue
            # Client Hello only
            if record.data[0] not in (1, chr(1)):
                continue

            handshake = dpkt.ssl.TLSHandshake(record.data)

            ch = handshake.data

            SNI_extension = [
                ext_data
                for (ext_type, ext_data) in ch.extensions
                if ext_type == 0x0  # server_name
            ]
            if SNI_extension:
                SNI_extension = SNI_extension[0]
                sni_list, _ = dpkt.ssl.parse_variable_array(SNI_extension, 2)
                sni_list = sni_list[1:]  # skip SNI entry type
                first_entry, _ = dpkt.ssl.parse_variable_array(sni_list, 2)

                return first_entry.decode()

    job = gevent.spawn(run, sock)
    try:
        yield sock, job
        if job.exception:
            raise job.exception
        sock.close()
    finally:
        job.kill()


def test_timeout_on_connect():
    with timeout_connect_server() as listener:
        client = HTTPClient(*listener, insecure=True, ssl=True, ssl_options={"ca_certs": CERT})

        def run(http, wait_time=100):
            try:
                response = http.get("/")
                gevent.sleep(wait_time)
                response.read()
            except Exception:
                pass

        gevent.spawn(run, client)
        gevent.sleep(0)

        e = None
        try:
            http2 = HTTPClient(
                *listener,
                insecure=True,
                ssl=True,
                connection_timeout=0.1,
                ssl_options={"ca_certs": CERT},
            )
            http2.get("/")
        except gevent.ssl.SSLError as error:
            e = error
        except gevent.socket.timeout as error:
            e = error
        except:
            raise

        assert e is not None, "should have raised"
        if isinstance(e, gevent.ssl.SSLError):
            assert "operation timed out" in str(e)


def network_timeout(sock, addr):
    sock.recv(1024)
    gevent.sleep(10)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 0\r\n\r\n")


def test_network_timeout():
    with sslserver(network_timeout) as listener:
        client = HTTPClient(
            *listener,
            ssl=True,
            insecure=True,
            network_timeout=0.1,
            ssl_options={"ca_certs": CERT},
        )
        with pytest.raises(gevent.socket.timeout):
            client.get("/")


def check_client_cert_required(client):
    """Make sure hostnames are checked by default."""
    ssl_context = client._connection_pool.ssl_context
    assert ssl_context.check_hostname
    assert ssl_context.verify_mode == gevent.ssl.CERT_REQUIRED
    for socket in client._connection_pool._socket_queue.queue:
        assert socket._context.verify_mode == gevent.ssl.CERT_REQUIRED


@pytest.mark.network
def test_client_ssl():
    client = HTTPClient("github.com", ssl=True)
    assert client.port == 443
    response = client.get("/")
    assert response.status_code == 200
    body = response.read()
    assert len(body)
    check_client_cert_required(client)


@pytest.mark.network
def test_fail_invalid_ca_certificate():
    certs = os.path.join(CERTS_DIR, "oncert.pem")
    client = HTTPClient("github.com", ssl_options={"ca_certs": certs})
    assert client.port == 443
    with pytest.raises(gevent.ssl.SSLError) as e_info:
        client.get("/")
    assert e_info.value.reason == "CERTIFICATE_VERIFY_FAILED"
    check_client_cert_required(client)


def _pool_context(**ssl_options):
    """The TLS context a pool would use for a connection."""
    pool = SSLConnectionPool("localhost", 443, "localhost", 443, ssl_options=ssl_options or None)
    return pool.ssl_context


def test_the_cipher_list_is_left_to_openssl():
    """We ship no cipher list, so OpenSSL decides what is acceptable."""
    reference = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert [c["name"] for c in _pool_context().get_ciphers()] == [
        c["name"] for c in reference.get_ciphers()
    ]
    assert "ciphers" not in SSLConnectionPool.default_options


def test_requested_ciphers_are_used():
    """An explicit cipher list still reaches the context."""
    names = [c["name"] for c in _pool_context(ciphers="AES256-GCM-SHA384").get_ciphers()]
    assert "AES256-GCM-SHA384" in names
    assert "AES128-SHA" not in names


# --- the connection classes as a drop-in replacement for http.client ------


def test_https_connection_checks_the_hostname_like_http_client():
    """A connection of ours must not be quieter about the hostname than http.client."""
    reference = http.client.HTTPSConnection("example.com")
    ours = httplib.HTTPSConnection("example.com")
    assert ours._context.check_hostname is True
    assert ours._context.check_hostname == reference._context.check_hostname
    assert ours._context.verify_mode == reference._context.verify_mode
    assert ours._context.post_handshake_auth == reference._context.post_handshake_auth


def test_the_deprecated_arguments_keep_their_positional_places():
    """3.10 and 3.11 took key_file, cert_file, timeout, source_address by position."""
    conn = httplib.HTTPSConnection("example.com", 8443, None, None, 5.0, ("", 0))
    assert conn.port == 8443
    assert conn.timeout == 5.0
    assert conn.source_address == ("", 0)


def test_cert_file_and_key_file_hand_a_client_certificate_to_the_context():
    """What 3.10 and 3.11 did with them, we do: load_cert_chain, same errors."""
    with pytest.raises(gevent.ssl.SSLError, match="PEM lib"):
        httplib.HTTPSConnection("example.com", cert_file=CERT, key_file=CERT)
    with pytest.raises(FileNotFoundError):
        httplib.HTTPSConnection(
            "example.com", cert_file=CERT, key_file=os.path.join(CERTS_DIR, "missing.key")
        )
    # a key without a certificate: the same TypeError from the same OpenSSL call
    with pytest.raises(TypeError, match="certfile should be a valid filesystem path"):
        httplib.HTTPSConnection("example.com", key_file=KEY)


def test_check_hostname_needs_a_verifying_context():
    """The stdlib refuses a hostname check on an unverified context; so do we."""
    context = gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_CLIENT)
    # check_hostname has to go first, OpenSSL refuses the combination otherwise
    context.check_hostname = False
    context.verify_mode = gevent.ssl.CERT_NONE
    with pytest.raises(ValueError, match="check_hostname needs a SSL context"):
        httplib.HTTPSConnection("example.com", context=context, check_hostname=True)


def test_check_hostname_defaults_to_what_the_context_says():
    """An unset check_hostname is inherited, not forced on or off."""
    context = gevent.ssl.create_default_context()
    context.check_hostname = False
    conn = httplib.HTTPSConnection("example.com", context=context)
    assert conn._context is context
    assert conn._context.check_hostname is False


def test_the_deprecated_arguments_warn_like_the_stdlib():
    with pytest.warns(DeprecationWarning, match="key_file, cert_file and check_hostname"):
        httplib.HTTPSConnection("example.com", check_hostname=True)


def test_key_file_and_cert_file_attributes_mirror_the_arguments():
    """3.10 and 3.11 stored both, unset ones as None; readers rely on that."""
    conn = httplib.HTTPSConnection("example.com")
    assert conn.key_file is None
    assert conn.cert_file is None


@contextmanager
def mtls_server():
    """A TLS server that talks to nobody who brings no certificate of its own."""
    listener = gevent.socket.socket(gevent.socket.AF_INET, gevent.socket.SOCK_STREAM)
    listener.setsockopt(gevent.socket.SOL_SOCKET, gevent.socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    seen: gevent.queue.Queue = gevent.queue.Queue()

    def run() -> None:
        plain, _ = listener.accept()
        try:
            # build the context explicitly and force TLS 1.2: on Windows the
            # wrap_socket shortcut with cert_reqs=CERT_REQUIRED finishes the
            # TLS 1.3 handshake before the client cert ever gets asked for,
            # so the connection dies with ConnectionAbortedError instead of
            # completing; on 1.2 the cert is exchanged during the handshake
            # itself, which the same code path on every platform agrees on
            ctx = gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=CERT, keyfile=KEY)
            ctx.load_verify_locations(cafile=CERT)
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.maximum_version = gevent.ssl.TLSVersion.TLSv1_2
            ctx.minimum_version = gevent.ssl.TLSVersion.TLSv1_2
            conn = gevent.ssl.SSLSocket(plain, server_side=True, _context=ctx)
            seen.put(conn.recv(1024))
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            conn.close()
        except Exception as exc:
            seen.put(exc)
        finally:
            plain.close()

    job = gevent.spawn(run)
    try:
        yield listener.getsockname(), seen
    finally:
        job.kill()
        listener.close()
        gevent.sleep(0.001)


def _client_context() -> gevent.ssl.SSLContext:
    """Trust our own test certificate, and do not mind that it names another host."""
    context = gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=CERT)
    context.check_hostname = False
    # keep the mTLS server and its client on the same TLS 1.2 line so the
    # handshake cannot pick the 1.3 post-handshake auth path that Windows
    # gevent.ssl does not negotiate reliably here
    context.maximum_version = gevent.ssl.TLSVersion.TLSv1_2
    context.minimum_version = gevent.ssl.TLSVersion.TLSv1_2
    return context


def test_client_certificate_reaches_the_server():
    """cert_file and key_file have to buy what they promise: a mutual handshake."""
    with mtls_server() as ((host, port), seen):
        conn = httplib.HTTPSConnection(
            host, port, cert_file=CERT, key_file=KEY, context=_client_context()
        )
        conn.request("GET", "/")
        conn.close()
        assert b"GET / " in seen.get(timeout=10)


def test_server_without_client_certificate_is_refused():
    """The same connection without them gets no further than the handshake."""
    with mtls_server() as ((host, port), seen):
        conn = httplib.HTTPSConnection(host, port, context=_client_context())
        # the handshake may be refused on either side, the platform decides
        # which one notices first, and either side raising is enough
        try:
            conn.request("GET", "/")
        except (gevent.ssl.SSLError, OSError):
            pass
        conn.close()
        outcome = seen.get(timeout=10)
        assert isinstance(outcome, gevent.ssl.SSLError), outcome


@pytest.mark.parametrize(
    ("ssl_options", "message"),
    [
        ({"keyfile": KEY}, "'keyfile'] needs a certfile"),
        ({"password": ENCRYPTED_KEY_PASSWORD}, "'password'] needs a certfile"),
        ({"check_hostname": False}, "unknown key 'check_hostname' in ssl_options"),
        # refused before the files are loaded
        (
            {"certfile": os.path.join(CERTS_DIR, "missing.pem"), "cert_file": CERT},
            "unknown key 'cert_file' in ssl_options",
        ),
        ({"server_hostname": None}, "ssl_options['server_hostname'] is None, but the host"),
        ({"server_hostname": ""}, "ssl_options['server_hostname'] is empty"),
    ],
    ids=[
        "keyfile-alone",
        "password-alone",
        "unknown-key",
        "unknown-key-before-certfile",
        "server-hostname-none-checked",
        "server-hostname-empty",
    ],
)
def test_ssl_options_are_refused(ssl_options, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        SSLConnectionPool("localhost", 443, "localhost", 443, ssl_options=ssl_options)


@pytest.mark.parametrize(
    ("ssl_options", "message"),
    [
        ({"cert_reqs": ssl.CERT_REQUIRED}, None),
        (
            {"cert_reqs": ssl.CERT_NONE},
            r"ssl_options\['cert_reqs'\]=.*CERT_NONE.* is ignored.*decides what is verified$",
        ),
        ({"ssl_version": ssl.PROTOCOL_TLS_CLIENT}, None),
        ({"ssl_version": ssl.PROTOCOL_SSLv23}, None),
        (
            {"ssl_version": ssl.PROTOCOL_TLS_SERVER},
            r"ssl_options\['ssl_version'\]=.*TLS_SERVER.* is ignored",
        ),
        ({"server_side": False, "suppress_ragged_eofs": True}, None),
        (
            {"do_handshake_on_connect": False},
            r"ssl_options\['do_handshake_on_connect'\]=False is ignored",
        ),
    ],
    ids=[
        "cert-reqs-applied",
        "cert-reqs-ignored",
        "ssl-version-applied",
        "ssl-version-sslv23",
        "ssl-version-ignored",
        "wrap-socket-defaults",
        "do-handshake-ignored",
    ],
)
def test_wrap_socket_options_are_accepted_or_reported(ssl_options, message):
    """Older versions passed ssl_options to ssl.wrap_socket. An argument of it
    is accepted with the value the connection gets anyway and reported as
    ignored with any other value."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _pool_context(**ssl_options)
    reported = [warning for warning in caught if warning.category is UserWarning]
    if message is None:
        assert reported == []
    else:
        assert len(reported) == 1
        assert re.match(message, str(reported[0].message)), reported[0].message
        # the warning points to the code that made the pool, not into the package
        assert reported[0].filename == __file__
