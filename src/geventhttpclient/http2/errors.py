"""HTTP/2 transport error hierarchy.

Every h2-specific failure is a builtin :class:`ConnectionError`, an
:class:`OSError` like a refused or a reset connection on HTTP/1.1, and
not a :class:`geventhttpclient.errors.RequestError`. The requests-like
surface raises its ``ConnectionError`` for an :class:`HTTP2Error`, the
httpx-like surface ``RemoteProtocolError``; an :class:`HTTP2TimeoutError`
is a ``ReadTimeout`` on both.

This module does not import the optional ``ngh2`` backend, so the
classes are available to the HTTP/1.1 code paths without it.
"""

from typing import Any

#: RFC 9113 §7 error code of a stream the peer did not process at all.
REFUSED_STREAM = 0x7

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


class HTTP2SessionClosingError(HTTP2WireError):
    """The session is shutting down and did not take the request.

    Nothing was sent, so the request can go to another session
    whatever its method.
    """


class HTTP2TimeoutError(HTTP2Error, TimeoutError):
    """The response did not arrive in time.

    Also a :class:`TimeoutError`, which is what a socket timeout on the
    HTTP/1.1 path is, so code handling one handles the other.
    """


class HTTP2ConnectionPoolError(ConnectionError):
    """Raised when a session cannot be opened. A closed pool raises
    :class:`geventhttpclient.errors.PoolClosedError`, as on HTTP/1.1."""


class HTTP2NotNegotiatedError(HTTP2ConnectionPoolError):
    """The server did not select ``h2`` via ALPN; it speaks HTTP/1.1.

    ``HTTPClient.request_h2`` answers this with its HTTP/1.1 fallback.
    """


__all__ = [
    "MISSING_BACKEND_MESSAGE",
    "HTTP2ConnectionPoolError",
    "HTTP2Error",
    "HTTP2NotNegotiatedError",
    "HTTP2SessionClosingError",
    "HTTP2TimeoutError",
    "HTTP2WireError",
]
