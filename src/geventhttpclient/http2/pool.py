"""HTTP/2 connection pool.

A multiplexed h2 connection has a different lifecycle from an HTTP/1.1
socket:

* it stays open across many requests,
* "releasing" a request is a no-op (the connection is shared),
* closing sends a GOAWAY and only then closes the underlying socket.

The :class:`HTTP2ConnectionPool` owns one HTTP/2 session per
``(host, port, scheme)`` triple and replaces it once it stops accepting
requests (fatal error, or GOAWAY from the peer). It does not spawn
greenlets: the callers drive the session with
:meth:`HTTP2Session.wait_for_response` until their response handle
closes.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import gevent.lock
import gevent.socket
import gevent.ssl

from geventhttpclient.connectionpool import SSLConnectionPool, init_ssl_context
from geventhttpclient.errors import PoolClosedError
from geventhttpclient.http2.errors import HTTP2ConnectionPoolError, HTTP2NotNegotiatedError
from geventhttpclient.http2.session import HTTP2Session

#: Protocols offered via ALPN: the server picks, and the client falls
#: back to its HTTP/1.1 pool if the answer is not ``h2``.
ALPN_PROTOCOLS = ["h2", "http/1.1"]

#: How long a host that did not select ``h2`` is taken at its word,
#: in seconds. Until then requests go straight to HTTP/1.1 instead of
#: paying for a TLS handshake that is thrown away each time.
HTTP1_ONLY_TTL = 300.0


@dataclass(frozen=True)
class _PoolKey:
    scheme: str
    host: str
    port: int

    def __str__(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"


class HTTP2ConnectionPool:
    """Pool of multiplexed HTTP/2 sessions, keyed by endpoint.

    Public methods:
    :meth:`get_session` returns the session for ``(host, port, scheme)``,
    creating it lazily on first use. :meth:`release_session` is a
    no-op (the session stays open for more requests). :meth:`close`
    sends a GOAWAY on every live session and closes the underlying
    sockets.

    Sockets are opened by :class:`SSLConnectionPool`, so address
    resolution, timeouts and TLS behave exactly like on the HTTP/1.1
    path: the server certificate is verified against the same CA bundle,
    ``insecure`` switches off only the check of the host name, and
    ``ssl_options`` (``ca_certs``, ``certfile``/``keyfile``, ``ciphers``,
    ``server_hostname``, ...), ``ssl_context_factory`` and
    ``disable_ipv6`` have the same meaning.
    """

    def __init__(
        self,
        *,
        connection_timeout: float = 5.0,
        network_timeout: float = 5.0,
        insecure: bool = False,
        ssl_options: dict[str, Any] | None = None,
        ssl_context_factory: Callable[..., gevent.ssl.SSLContext] | None = None,
        disable_ipv6: bool = False,
    ) -> None:
        self._sessions: dict[_PoolKey, HTTP2Session] = {}
        # Replaced sessions that still have streams in flight.
        self._retired: list[HTTP2Session] = []
        # Hosts that answered ALPN with HTTP/1.1, with the time
        # (``time.monotonic()``) until which that is remembered.
        self._http1_only: dict[_PoolKey, float] = {}
        # A gevent lock: the section it guards yields during DNS, the
        # TCP connect and the TLS handshake.
        self._lock = gevent.lock.RLock()
        self.connection_timeout = connection_timeout
        self.network_timeout = network_timeout
        self.insecure = insecure
        self.disable_ipv6 = disable_ipv6
        self.ssl_options = dict(ssl_options or {})
        self.ssl_context = init_ssl_context(
            ssl_context_factory or gevent.ssl.create_default_context,
            self.ssl_options.get("ca_certs", SSLConnectionPool.default_options["ca_certs"]),
            check_hostname=not insecure,
            ssl_options=self.ssl_options,
        )
        self.ssl_context.set_alpn_protocols(ALPN_PROTOCOLS)
        self._closed = False

    def get_session(self, host: str, port: int, *, scheme: str = "https") -> HTTP2Session:
        """Return the h2 session for the given endpoint, opening one if
        necessary.

        On first use the socket is opened, wrapped with TLS+ALPN
        (``h2, http/1.1``) and the session preface + initial SETTINGS
        are flushed. Subsequent calls reuse the same session until it
        stops accepting requests; it is then replaced, while its
        streams in flight still complete.

        Raises :exc:`HTTP2NotNegotiatedError` if the server speaks
        HTTP/1.1 only, and :exc:`PoolClosedError`, like the HTTP/1.1
        pool, once the pool is closed.
        """
        if self._closed:
            raise PoolClosedError("HTTP/2 connection pool closed")

        key = _PoolKey(scheme=scheme, host=host, port=port)
        session = self._sessions.get(key)
        if session is not None and self._is_reusable(session):
            return session
        if self._http1_only.get(key, 0.0) > time.monotonic():
            raise HTTP2NotNegotiatedError(f"server at {host}:{port} did not negotiate h2")

        with self._lock:
            if self._closed:
                # Closed while this greenlet waited for the lock.
                raise PoolClosedError("HTTP/2 connection pool closed")
            session = self._sessions.get(key)
            if session is not None:
                if session.is_usable:
                    return session
                del self._sessions[key]
                self._retire(session)
            try:
                sock = self._open_socket(host, port)
            except HTTP2NotNegotiatedError:
                self._http1_only[key] = time.monotonic() + HTTP1_ONLY_TTL
                raise
            self._http1_only.pop(key, None)
            session = HTTP2Session(sock)
            try:
                # Flush preface + initial SETTINGS.
                session.flush_outbound()
            except BaseException:
                session.close_sock()
                raise
            self._sessions[key] = session
            return session

    def release_session(self, session: HTTP2Session) -> None:
        """No-op for h2 — the session stays open for further requests.

        Kept on the API for parity with :class:`ConnectionPool`.
        """

    def close(self) -> None:
        """Close every session. The pool refuses further requests after."""
        with self._lock:
            sessions = [*self._sessions.values(), *self._retired]
            self._sessions.clear()
            self._retired.clear()
            self._closed = True
        for session in sessions:
            session.close()

    def active_sessions(self) -> int:
        """How many h2 sessions this pool is currently keeping.

        Exposed for diagnostics and tests; not used for backpressure
        (the peer's MAX_CONCURRENT_STREAMS handles that).
        """
        return len(self._sessions)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _is_reusable(self, session: HTTP2Session) -> bool:
        """Whether *session* takes another request.

        A session without streams has nobody reading from its socket,
        so what the peer sent in the meantime (a GOAWAY, or the end of
        the connection after an idle timeout) is looked at first.
        """
        if session.active_streams == 0:
            session.poll()
        return session.is_usable

    def _retire(self, session: HTTP2Session) -> None:
        """Take *session* out of service; its streams may still finish."""
        session.retire()
        self._retired = [s for s in self._retired if s.active_streams]
        if session.active_streams:
            self._retired.append(session)

    def _open_socket(self, host: str, port: int) -> gevent.socket.socket:
        """Open a TLS socket to the endpoint and insist on ALPN ``h2``.

        HTTP/2 over plaintext (h2c) is not supported in this pool — the
        web has converged on ``https://`` for h2.
        """
        # The context exists already, with ssl_options applied; the
        # connector must not build (or ask the user's factory for) a
        # second one, nor apply ssl_options to it again, which would
        # repeat their warnings. It only needs the name sent as SNI.
        sni_options = (
            {"server_hostname": self.ssl_options["server_hostname"]}
            if "server_hostname" in self.ssl_options
            else {}
        )
        connector = SSLConnectionPool(
            host,
            port,
            host,
            port,
            insecure=self.insecure,
            ssl_context_factory=lambda cafile=None: self.ssl_context,
            ssl_options=sni_options,
            alpn_protocols=ALPN_PROTOCOLS,
            disable_ipv6=self.disable_ipv6,
            connection_timeout=self.connection_timeout,
            network_timeout=self.network_timeout,
        )
        sock = connector._create_socket()
        selected = sock.selected_alpn_protocol()
        if selected != "h2":
            sock.close()
            raise HTTP2NotNegotiatedError(
                f"server at {host}:{port} did not negotiate h2 (got {selected!r})",
            )
        return sock


__all__ = ["HTTP2ConnectionPool", "HTTP2ConnectionPoolError", "HTTP2NotNegotiatedError"]
