"""HTTP/2 connection pool.

A multiplexed h2 connection has a different lifecycle from an HTTP/1.1
socket:

* it stays open across many requests,
* "releasing" a request is a no-op (the connection is shared),
* closing sends a GOAWAY and only then closes the underlying socket.

The :class:`HTTP2ConnectionPool` owns one HTTP/2 session per
``(host, port, scheme)`` triple and replaces it once it stops accepting
requests (fatal error, or GOAWAY from the peer). It does not spawn
greenlets: the caller drives the session with ``drive_once()`` until
its response handle closes.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import gevent.lock
import gevent.socket
import gevent.ssl

from geventhttpclient.connectionpool import SSLConnectionPool, init_ssl_context
from geventhttpclient.http2.errors import HTTP2ConnectionPoolError
from geventhttpclient.http2.session import HTTP2Session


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

    TLS is set up like in :class:`SSLConnectionPool`: the server
    certificate is verified against the same CA bundle unless
    ``insecure`` is set, and ``ssl_options`` (``ca_certs``,
    ``certfile``/``keyfile``, ``ciphers``, ``server_hostname``, ...) and
    ``ssl_context_factory`` have the same meaning.
    """

    def __init__(
        self,
        *,
        connection_timeout: float = 5.0,
        network_timeout: float = 5.0,
        insecure: bool = False,
        ssl_options: dict[str, Any] | None = None,
        ssl_context_factory: Callable[..., gevent.ssl.SSLContext] | None = None,
    ) -> None:
        self._sessions: dict[_PoolKey, HTTP2Session] = {}
        # ``gevent.lock.Lock`` cooperates with the gevent hub; a plain
        # ``threading.Lock`` would deadlock if the section between
        # ``acquire`` and ``release`` yields (e.g. during DNS or TLS).
        # ``gevent.lock`` keeps the API identical so the call sites
        # do not change.
        self._lock = gevent.lock.RLock()
        self.connection_timeout = connection_timeout
        self.network_timeout = network_timeout
        self.insecure = insecure
        self.ssl_options = dict(ssl_options or {})
        self.ssl_context = init_ssl_context(
            ssl_context_factory or gevent.ssl.create_default_context,
            self.ssl_options.get("ca_certs", SSLConnectionPool.default_options["ca_certs"]),
            check_hostname=not insecure,
            ssl_options=self.ssl_options,
        )
        # Offer both protocols: the server picks, and the client falls
        # back to its HTTP/1.1 pool if the answer is not ``h2``.
        self.ssl_context.set_alpn_protocols(["h2", "http/1.1"])
        self._closed = False

    def get_session(self, host: str, port: int, *, scheme: str = "https") -> HTTP2Session:
        """Return the h2 session for the given endpoint, opening one if
        necessary.

        On first use the socket is opened, wrapped with TLS+ALPN
        (``h2, http/1.1``) and the session preface + initial SETTINGS
        are flushed. Subsequent calls reuse the same session until it
        stops accepting requests; it is then replaced, while its
        streams in flight still complete.
        """
        if self._closed:
            raise HTTP2ConnectionPoolError("pool closed")

        key = _PoolKey(scheme=scheme, host=host, port=port)
        session = self._sessions.get(key)
        if session is not None and session.is_usable:
            return session

        with self._lock:
            session = self._sessions.get(key)
            if session is not None:
                if session.is_usable:
                    return session
                del self._sessions[key]
                session.retire()
            sock = self._open_socket(host, port)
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

    def drop_session(self, session: HTTP2Session) -> None:
        """Remove exactly ``session`` from the pool and close its socket.

        Used by ``HTTPClient.request_h2`` when a session turns out to
        be unusable (ALPN resolved to ``http/1.1`` after the preface
        was already written). Removes by identity, so other pooled
        hosts are left alone.
        """
        with self._lock:
            key = next(
                (k for k, s in self._sessions.items() if s is session),
                None,
            )
            if key is None:
                return
            del self._sessions[key]
        # ``close_sock`` swallows its own errors; the pool's job here
        # is to detach the session and best-effort close the socket.
        session.close_sock()

    def close(self) -> None:
        """Close every session. The pool refuses further requests after."""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._closed = True
        for session in sessions:
            session.close()

    def active_sessions(self) -> int:
        """How many h2 sessions this pool is currently keeping.

        Exposed for diagnostics and tests; not used for backpressure
        (the per-session MAX_CONCURRENT_STREAMS gate handles that).
        """
        return len(self._sessions)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _open_socket(self, host: str, port: int) -> gevent.socket.socket:
        """Open a TCP socket (and wrap in TLS+ALPN ``h2`` if needed).

        HTTP/2 over plaintext (h2c) is not supported in this pool — the
        web has converged on ``https://`` for h2.
        """
        sock = gevent.socket.create_connection(
            (host, port),
            timeout=self.connection_timeout,
        )
        sock.settimeout(self.network_timeout)
        server_hostname = self.ssl_options.get("server_hostname", host)
        try:
            sock = self.ssl_context.wrap_socket(sock, server_hostname=server_hostname)
        except BaseException:
            # A failed handshake (e.g. an untrusted certificate) must
            # not leak the TCP connection.
            sock.close()
            raise
        if sock.selected_alpn_protocol() != "h2":
            sock.close()
            raise HTTP2ConnectionPoolError(
                f"server at {host}:{port} did not negotiate h2 "
                f"(got {sock.selected_alpn_protocol()!r})",
            )
        return sock


__all__ = ["HTTP2ConnectionPool", "HTTP2ConnectionPoolError"]
