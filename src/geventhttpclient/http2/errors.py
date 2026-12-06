"""HTTP/2 transport error hierarchy.

Every h2-specific failure is a :class:`ConnectionError`, so
``except ConnectionError`` (and the ``UserAgent`` retry loop) catches
HTTP/2 the same way it catches HTTP/1.1.

This module does not import the optional ``ngh2`` backend, so the
classes are available to the HTTP/1.1 code paths without it.
"""

from typing import Any

#: Raised (as :class:`ImportError`) when HTTP/2 is requested without the
#: optional backend being installed.
MISSING_BACKEND_MESSAGE = (
    "HTTP/2 support needs the optional ngh2 package; "
    "install it with: pip install 'geventhttpclient[http2]'"
)


class HTTP2Error(ConnectionError):
    """A failure during an HTTP/2 round-trip.

    Carries the optional ``response`` / ``request`` that was active
    at the time the error surfaced, mirroring :class:`BadStatusCode`.
    """

    def __init__(
        self,
        message: str,
        *,
        response: Any = None,
        request: Any = None,
    ) -> None:
        super().__init__(message)
        self.response = response
        self.request = request


class HTTP2WireError(ConnectionError):
    """Raised when an HTTP/2 connection fails: socket error, peer close,
    protocol violation, or a connection that no longer accepts requests."""


class HTTP2ConnectionPoolError(ConnectionError):
    """Raised when a session lookup or handshake fails.

    The ALPN-mismatch message is matched by ``HTTPClient.request_h2``
    for the transparent HTTP/1.1 fallback.
    """


__all__ = [
    "MISSING_BACKEND_MESSAGE",
    "HTTP2ConnectionPoolError",
    "HTTP2Error",
    "HTTP2WireError",
]
