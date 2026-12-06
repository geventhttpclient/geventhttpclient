import base64
import inspect
import os
import select
import sys
import warnings
from collections.abc import Callable
from ssl import get_default_verify_paths
from types import FrameType
from typing import Any, ClassVar, cast

import gevent.queue
import gevent.socket
import gevent.ssl
from gevent import lock
from gevent.monkey import get_original
from gevent.ssl import create_default_context

from geventhttpclient.errors import ConnectTimeoutError as ConnectTimeoutError  # noqa: PLC0414
from geventhttpclient.errors import HostResolutionError, PoolClosedError, ProxyError

_certs = get_default_verify_paths()
_CA_CERTS = _certs.cafile or _certs.capath

if not _CA_CERTS or os.path.isdir(_CA_CERTS):
    import certifi

    _CA_CERTS = certifi.where()

DEFAULT_CONNECTION_TIMEOUT = 5.0
DEFAULT_NETWORK_TIMEOUT = 5.0

# select() fails for file descriptors >= FD_SETSIZE, usually 1024, poll() does
# not. The original is fine also after monkey patching, as it is never asked
# to wait.
try:
    _poll = get_original("select", "poll")
except AttributeError:  # Windows has no poll(), but its select() has no such limit
    _poll = None


class ConnectionPool:
    DEFAULT_CONNECTION_TIMEOUT = 5.0
    DEFAULT_NETWORK_TIMEOUT = 5.0

    def __init__(
        self,
        connection_host: str,
        connection_port: int,
        request_host: str,
        request_port: int,
        size: int = 5,
        disable_ipv6: bool = False,
        connection_timeout: float = DEFAULT_CONNECTION_TIMEOUT,
        network_timeout: float = DEFAULT_NETWORK_TIMEOUT,
        use_proxy: bool = False,
        proxy_user: str | None = None,
        proxy_password: str | None = None,
    ) -> None:
        self._closed = False
        self._connection_host = connection_host
        self._connection_port = connection_port
        self._request_host = request_host
        self._request_port = request_port
        self._semaphore = lock.BoundedSemaphore(size)
        self._socket_queue = gevent.queue.LifoQueue(size)
        self._use_proxy = use_proxy
        self._proxy_credentials: str | None = None
        if proxy_user is not None or proxy_password is not None:
            self._proxy_credentials = f"{proxy_user or ''}:{proxy_password or ''}"

        self.connection_timeout = connection_timeout
        self.network_timeout = network_timeout
        self.size = size
        self.disable_ipv6 = disable_ipv6

    def _resolve(
        self,
    ) -> list[
        tuple[
            gevent.socket.AddressFamily,
            gevent.socket.SocketKind,
            int,
            str,
            tuple[str, int] | tuple[str, int, int, int],
        ]
    ]:
        """resolve (dns) socket information needed to connect it."""
        family = 0
        if self.disable_ipv6:
            family = gevent.socket.AF_INET
        info = gevent.socket.getaddrinfo(
            self._connection_host,
            self._connection_port,
            family,
            gevent.socket.SOCK_STREAM,
            gevent.socket.SOL_TCP,
        )
        # family, socktype, proto, canonname, sockaddr = info[0]
        return cast(
            list[
                tuple[
                    gevent.socket.AddressFamily,
                    gevent.socket.SocketKind,
                    int,
                    str,
                    tuple[str, int] | tuple[str, int, int, int],
                ]
            ],
            info,
        )

    def close(self) -> None:
        self._closed = True
        while not self._socket_queue.empty():
            try:
                sock = self._socket_queue.get(block=False)
                try:
                    sock.close()
                except:  # noqa
                    pass
            except gevent.queue.Empty:
                pass

    def _create_tcp_socket(self, family: int, socktype: int, protocol: int) -> gevent.socket.socket:
        """tcp socket factory."""
        sock = gevent.socket.socket(family, socktype, protocol)
        return sock

    def _create_socket(self) -> gevent.socket.socket:
        """might be overridden and super for wrapping into a ssl socket
        or set tcp/socket options
        """
        sock_infos = self._resolve()
        first_error = None
        for sock_info in sock_infos:
            try:
                sock = self._create_tcp_socket(*sock_info[:3])
            except Exception as e:  # noqa: BLE001
                if not first_error:
                    first_error = e
                continue

            try:
                sock.settimeout(self.connection_timeout)
                try:
                    sock = self._connect_socket(sock, sock_info[-1])
                except TimeoutError as e:
                    raise ConnectTimeoutError(
                        f"connecting to {self._connection_host}:{self._connection_port} timed out"
                    ) from e
                self.after_connect(sock)
                sock.settimeout(self.network_timeout)
                return sock
            except ProxyError:
                # the proxy failed the tunnel, its other addresses are not tried
                sock.close()
                raise
            except OSError as e:
                sock.close()
                if not first_error:
                    first_error = e
            except:
                sock.close()
                raise

        if first_error:
            raise first_error
        else:
            raise HostResolutionError(
                f"Cannot resolve {self._connection_host}:{self._connection_port}"
            )

    def after_connect(self, sock: gevent.socket.socket) -> None:
        pass

    def _connect_socket(
        self,
        sock: gevent.socket.socket,
        address: tuple[str, int] | tuple[str, int, int, int] | bytes | str,
    ) -> gevent.socket.socket:
        sock.connect(address)
        return sock

    def _proxy_connect_request(self) -> str:
        """Build the CONNECT request line and headers for the proxy tunnel."""
        request = f"CONNECT {self._request_host}:{self._request_port} HTTP/1.1\r\n"
        request += f"Host: {self._request_host}:{self._request_port}\r\n"
        if self._proxy_credentials is not None:
            token = base64.b64encode(self._proxy_credentials.encode("utf-8")).decode("ascii")
            request += f"Proxy-Authorization: Basic {token}\r\n"
        return request + "\r\n"

    def _setup_proxy(self, sock: gevent.socket.socket) -> None:
        """Establish a CONNECT tunnel through the proxy (used for SSL targets).

        Plain HTTP requests are forwarded directly using absolute request URIs
        and do not require a tunnel. RFC 9110 section 9.3.6: any 2xx status
        opens the tunnel; otherwise a ProxyError is raised.
        """
        sock.sendall(self._proxy_connect_request().encode("utf-8"))

        tunnel = f"{self._request_host}:{self._request_port}"
        response = b""
        while b"\r\n\r\n" not in response:
            block = sock.recv(4096)
            if not block:
                raise ProxyError(
                    tunnel, "Proxy closed the connection before answering the CONNECT request"
                )
            response += block

        status_line = response.split(b"\r\n", 1)[0]
        parts = status_line.split(None, 2)
        # a status code is three digits; bytes.isdigit() accepts ASCII only
        is_status_code = len(parts) > 1 and len(parts[1]) == 3 and parts[1].isdigit()
        status_code = int(parts[1]) if is_status_code else None
        if status_code is not None and 200 <= status_code < 300:
            return
        hint = " (proxy authentication required?)" if status_code == 407 else ""
        status_text = status_line.decode("latin-1")
        raise ProxyError(
            tunnel,
            f"Proxy CONNECT failed: {status_text}{hint}",
            status_code=status_code,
            status_line=status_text,
        )

    def _is_socket_alive(self, sock: gevent.socket.socket | None) -> bool:
        """Check if a socket is still connected and alive.

        Polls the socket to check if it is readable. An idle keep-alive socket
        should NOT be readable.

        Returns False if connection is closed or broken.
        """
        if sock is None:
            return False
        try:
            # Proactive check: A closed socket has a fileno of -1.
            if sock.fileno() < 0:
                return False
            # If the socket is readable while idle, it's either a FIN or dirty.
            if _poll is not None:
                poller = _poll()
                poller.register(sock, select.POLLIN)
                return not poller.poll(0)
            ready_to_read, _, _ = select.select([sock], [], [], 0.0)
            return not ready_to_read
        except (OSError, ValueError):
            return False

    def get_socket(self) -> gevent.socket.socket:
        """get a socket from the pool. This blocks until one is available."""
        if self._closed:
            raise PoolClosedError("connection pool closed")
        self._semaphore.acquire()
        if self._closed:
            # closed while waiting for a slot
            self._semaphore.release()
            raise PoolClosedError("connection pool closed")

        # Try to get a valid connection from the pool
        while not self._socket_queue.empty():
            try:
                sock = self._socket_queue.get(block=False)
                if self._is_socket_alive(sock):
                    # Connection is still alive, return it
                    return sock
                else:
                    # Connection is dead, close it and try next
                    try:
                        sock.close()
                    except:  # noqa
                        pass
            except gevent.queue.Empty:
                break

        # No valid connections in pool, create a new one
        try:
            return self._create_socket()
        except:
            self._semaphore.release()
            raise

    def return_socket(self, sock: gevent.socket.socket) -> None:
        """return a socket to the pool."""
        if self._closed:
            try:
                sock.close()
            except:  # noqa
                pass
        else:
            self._socket_queue.put(sock)
        self._semaphore.release()

    def release_socket(self, sock: gevent.socket.socket) -> None:
        """call when the socket is no more usable."""
        try:
            sock.close()
        except:  # noqa
            pass
        self._semaphore.release()


# The keys of ssl_options, documented at SSLConnectionPool
_SSL_OPTION_KEYS = frozenset(
    {
        "ca_certs",
        "certfile",
        "keyfile",
        "password",
        "ciphers",
        "options",
        "verify_flags",
        "server_hostname",
    }
)

# On the client side, PROTOCOL_TLS, also named PROTOCOL_SSLv23 and the
# ssl_version of older versions, negotiates like PROTOCOL_TLS_CLIENT
_CLIENT_PROTOCOLS = (gevent.ssl.PROTOCOL_TLS_CLIENT, gevent.ssl.PROTOCOL_TLS)


def _get_protocols(context: gevent.ssl.SSLContext) -> tuple[object, ...]:
    """Return the ssl_version values that negotiate like the protocol of
    context, that protocol first."""
    if context.protocol in _CLIENT_PROTOCOLS:
        return (context.protocol, *_CLIENT_PROTOCOLS)
    return (context.protocol,)


# The other arguments of ssl.wrap_socket, which older versions passed
# ssl_options to: the values that change nothing, the value the connection gets
# first, and where another value comes from
_WRAP_SOCKET_OPTIONS: dict[
    str, tuple[Callable[[gevent.ssl.SSLContext], tuple[object, ...]], str]
] = {
    "cert_reqs": (
        lambda context: (context.verify_mode,),
        "the context of ssl_context_factory decides what is verified",
    ),
    "ssl_version": (_get_protocols, "the context of ssl_context_factory decides the protocol"),
    "server_side": (lambda context: (False,), ""),
    "do_handshake_on_connect": (lambda context: (True,), ""),
    "suppress_ragged_eofs": (lambda context: (True,), ""),
}


_PACKAGE_DIR = os.path.dirname(__file__) + os.sep


def _get_caller_stacklevel() -> int:
    """Return the stacklevel for warnings.warn in the calling function that
    points to the first frame outside this package, the code of the caller.

    warnings.warn takes skip_file_prefixes for this only from Python 3.12 on.
    """
    frame: FrameType | None = sys._getframe(1)
    stacklevel = 1
    while frame is not None and frame.f_code.co_filename.startswith(_PACKAGE_DIR):
        frame = frame.f_back
        stacklevel += 1
    return stacklevel


def _check_ssl_option_keys(ssl_options: dict[str, Any]) -> None:
    """Refuse a key of ssl_options that is neither an option nor an argument
    of ssl.wrap_socket with a ValueError.
    """
    for key in ssl_options:
        if key not in _SSL_OPTION_KEYS and key not in _WRAP_SOCKET_OPTIONS:
            raise ValueError(
                f"unknown key {key!r} in ssl_options, use {', '.join(sorted(_SSL_OPTION_KEYS))}"
            )


def _check_server_hostname(ssl_options: dict[str, Any], check_hostname: bool) -> None:
    """Refuse an explicit server_hostname that no connection could use with a
    ValueError: an empty one, or None while the host name is checked.

    None without the check of the host name sends no SNI.
    """
    if "server_hostname" not in ssl_options:
        return
    server_hostname = ssl_options["server_hostname"]
    if server_hostname == "":
        raise ValueError("ssl_options['server_hostname'] is empty")
    if server_hostname is None and check_hostname:
        raise ValueError(
            "ssl_options['server_hostname'] is None, but the host name is checked; "
            "give a host name, or switch the check off with insecure=True"
        )


def _warn_about_ignored_ssl_options(
    ssl_options: dict[str, Any], ssl_context: gevent.ssl.SSLContext
) -> None:
    """Warn about an argument of ssl.wrap_socket in ssl_options whose value
    the connection with ssl_context does not get.
    """
    for key, value in ssl_options.items():
        if key not in _WRAP_SOCKET_OPTIONS:
            continue
        get_applied_values, hint = _WRAP_SOCKET_OPTIONS[key]
        applied_values = get_applied_values(ssl_context)
        if value not in applied_values:
            # a UserWarning, as a DeprecationWarning is not shown by default
            warnings.warn(
                f"ssl_options[{key!r}]={value!r} is ignored, the connection uses "
                f"{applied_values[0]!r}" + (f"; {hint}" if hint else ""),
                UserWarning,
                stacklevel=_get_caller_stacklevel(),
            )


def _load_client_certificate(
    ssl_context: gevent.ssl.SSLContext, ssl_options: dict[str, Any]
) -> None:
    """Load the client certificate of ssl_options into ssl_context.

    certfile may hold the private key too, then keyfile is left out; password
    decrypts the key. A keyfile or password without a certfile is refused with
    a ValueError.
    """
    if "certfile" not in ssl_options:
        for key in ("keyfile", "password"):
            if key in ssl_options:
                raise ValueError(f"ssl_options[{key!r}] needs a certfile")
        return
    ssl_context.load_cert_chain(
        certfile=ssl_options["certfile"],
        keyfile=ssl_options.get("keyfile"),
        password=ssl_options.get("password"),
    )


def _create_ssl_context(
    ssl_context_factory: Callable[..., gevent.ssl.SSLContext], ca_certs: str | None
) -> gevent.ssl.SSLContext:
    """Return a context of ssl_context_factory that trusts ca_certs.

    A factory that takes cafile gets it, the context of any other one loads it.
    An error raised inside the factory propagates.
    """
    try:
        inspect.signature(ssl_context_factory).bind(cafile=ca_certs)
    except (TypeError, ValueError):  # no cafile parameter, or no signature to tell
        ssl_context = ssl_context_factory()
        ssl_context.load_verify_locations(cafile=ca_certs)
        return ssl_context
    return ssl_context_factory(cafile=ca_certs)


def init_ssl_context(
    ssl_context_factory: Callable[..., gevent.ssl.SSLContext],
    ca_certs: str | None,
    check_hostname: bool = True,
    ssl_options: dict[str, Any] | None = None,
) -> gevent.ssl.SSLContext:
    """
    Initializes an SSL context with additional SSL options.

    :param ssl_context_factory: Callable to create an SSL context
    :param ca_certs: Path to CA certificates file
    :param check_hostname: Whether to enable hostname checking
    :param ssl_options: Optional dictionary of additional SSL options
    :return: Configured SSLContext instance
    """
    ssl_options = ssl_options or {}
    _check_ssl_option_keys(ssl_options)
    _check_server_hostname(ssl_options, check_hostname)

    ssl_context = _create_ssl_context(ssl_context_factory, ca_certs)

    ssl_context.check_hostname = check_hostname
    if check_hostname:
        ssl_context.verify_mode = gevent.ssl.CERT_REQUIRED
    else:
        # ``insecure`` mode: turn certificate verification off
        # entirely. ``create_default_context`` defaults to
        # ``CERT_REQUIRED`` regardless of ``check_hostname``, so we
        # must override explicitly.
        ssl_context.verify_mode = gevent.ssl.CERT_NONE

    _load_client_certificate(ssl_context, ssl_options)

    if "ciphers" in ssl_options:
        ssl_context.set_ciphers(ssl_options["ciphers"])

    # Apply additional SSL options (e.g., options, verify_flags)
    for option in ["options", "verify_flags"]:
        if option in ssl_options:
            setattr(ssl_context, option, ssl_options[option])

    _warn_about_ignored_ssl_options(ssl_options, ssl_context)
    return ssl_context


class SSLConnectionPool(ConnectionPool):
    """SSLConnectionPool creates connections wrapped with SSL/TLS.

    :param host: hostname
    :param port: port
    :param ssl_options: the TLS options, a dict with any of the keys
        ``ca_certs`` (the CA bundle; the one of the system or of certifi by
        default), ``certfile`` (the client certificate, with its key unless
        ``keyfile`` is given), ``keyfile``, ``password`` (of the key),
        ``ciphers``, ``options`` and ``verify_flags`` (set on the context) and
        ``server_hostname`` (sent as SNI and checked against the
        certificate; None sends no SNI and needs ``insecure=True``). The other arguments of ``ssl.wrap_socket``, like
        ``cert_reqs`` and ``ssl_version``, are accepted with the value the
        connection gets anyway and are warned about as ignored with any other
        value. Any other key raises a ValueError.
    :param ssl_context_factory: use `ssl.create_default_context` by default
        if provided. It must be a callable that returns a SSLContext.
    :param alpn_protocols: ALPN protocol list passed to the SSL
        context via ``set_alpn_protocols``. The default
        ``["http/1.1"]`` keeps the pool HTTP/1.1-only: HTTP/2 is
        opt-in (``HTTPClient(http2=True)``) and negotiated by its
        own transport, so offering ``h2`` here would let the server
        select h2 via ALPN (RFC 7301) and break every subsequent
        HTTP/1.1 request on that connection. Pass
        ``["h2", "http/1.1"]`` explicitly to allow an h2 upgrade on
        this pool, or ``[]`` to disable ALPN negotiation.
    """

    default_options: ClassVar[dict[str, Any]] = {
        "ca_certs": _CA_CERTS,
    }

    def __init__(
        self,
        connection_host: str,
        connection_port: int,
        request_host: str,
        request_port: int,
        insecure: bool = False,
        ssl_context_factory: Callable[..., gevent.ssl.SSLContext] | None = None,
        ssl_options: dict[str, Any] | None = None,
        *,
        alpn_protocols: list[str] | None = None,
        **kw: Any,
    ) -> None:
        self.insecure = insecure

        self.ssl_options = self.default_options.copy()
        self.ssl_options.update(ssl_options or {})

        self.ssl_context = init_ssl_context(
            ssl_context_factory or create_default_context,
            self.ssl_options["ca_certs"],
            check_hostname=not self.insecure,
            ssl_options=ssl_options,
        )
        # Default ALPN: ``["http/1.1"]``. HTTP/2 is opt-in and its
        # transport lives in ``HTTP2ConnectionPool``, which advertises
        # ``["h2", "http/1.1"]`` on its own sockets. See the
        # ``alpn_protocols`` docs above for the protocol-violation
        # rationale.
        if alpn_protocols is None:
            alpn_protocols = ["http/1.1"]
        # ALPN must be set on the SSLContext *before* the handshake.
        # ``set_alpn_protocols`` raises ``NotImplementedError`` on
        # platforms without OpenSSL 1.0.2+; we surface that as a
        # clear RuntimeError so callers know to disable ALPN by
        # passing ``alpn_protocols=[]``.
        if alpn_protocols:
            try:
                self.ssl_context.set_alpn_protocols(list(alpn_protocols))
            except (AttributeError, NotImplementedError) as exc:
                raise RuntimeError(
                    "ALPN not available on this OpenSSL build; "
                    "create the SSLContext with alpn_protocols=[] to opt out"
                ) from exc

        super().__init__(connection_host, connection_port, request_host, request_port, **kw)

    def _connect_socket(
        self,
        sock: gevent.socket.socket,
        address: tuple[str, int] | tuple[str, int, int, int] | bytes | str,
    ) -> gevent.socket.socket:
        sock = super()._connect_socket(sock, address)

        if self._use_proxy:
            self._setup_proxy(sock)

        server_hostname = self.ssl_options.get("server_hostname", self._request_host)
        return self.ssl_context.wrap_socket(sock, server_hostname=server_hostname)
