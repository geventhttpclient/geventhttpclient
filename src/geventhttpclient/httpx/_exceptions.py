"""The exceptions of the httpx module, with the names and the hierarchy of
httpx, and the translation of the errors of the engine into them."""

from __future__ import annotations

import socket
import ssl
from typing import TYPE_CHECKING, NoReturn

from geventhttpclient import errors
from geventhttpclient.http2.errors import HTTP2Error
from geventhttpclient.useragent import CompatRequest

if TYPE_CHECKING:
    from geventhttpclient.httpx._models import Response


class HTTPError(Exception):
    """Base class for all errors this client raises."""

    _request: CompatRequest | None = None

    def __init__(self, message: str, *, request: CompatRequest | None = None) -> None:
        super().__init__(message)
        self._request = request

    @property
    def request(self) -> CompatRequest | None:
        return self._request


class RequestError(HTTPError):
    """An error while sending the request or processing the response."""


class HTTPStatusError(HTTPError):
    """Raised by :meth:`Response.raise_for_status` for 4xx and 5xx replies."""

    def __init__(
        self,
        message: str,
        *,
        request: CompatRequest | None = None,
        response: Response | None = None,
    ) -> None:
        super().__init__(message)
        self._request = request
        self._response = response

    @property
    def request(self) -> CompatRequest | None:
        return self._request

    @property
    def response(self) -> Response | None:
        return self._response


class TransportError(RequestError):
    """The connection failed at the transport level."""


class NetworkError(TransportError):
    """The connection failed or broke."""


class ConnectError(NetworkError):
    """The TCP/TLS connection could not be established."""


class ReadError(NetworkError):
    """The connection broke while reading the response."""


class WriteError(NetworkError):
    """The connection broke while sending the request."""


class CloseError(NetworkError):
    """Closing the connection failed. Not raised: the engine ignores the
    errors of closing a connection."""


class ProtocolError(TransportError):
    """A side of the connection violated HTTP."""


class LocalProtocolError(ProtocolError):
    """The request would violate HTTP. Not raised: like everywhere in the
    package, a request that cannot be sent raises a ValueError or TypeError
    before anything is sent."""


class RemoteProtocolError(ProtocolError):
    """The server sent a response that violates HTTP."""


class ProxyError(TransportError, errors.ProxyError):
    """The proxy did not open the tunnel of a CONNECT request. It is an
    errors.ProxyError too, with the url, status_code and status_line of the
    error it translates."""


class UnsupportedProtocol(TransportError, errors.UnsupportedSchemeError):
    """The URL, also the one of a redirect, has no scheme or one other than
    http and https. Unlike in httpx, it is an errors.UnsupportedSchemeError
    too, and so a ValueError."""


class TimeoutException(TransportError):
    """The operation timed out."""


class ConnectTimeout(TimeoutException):
    """Timed out while establishing the connection."""


class ReadTimeout(TimeoutException):
    """Timed out while reading the response."""


class WriteTimeout(TimeoutException):
    """Timed out while sending the request body."""


class PoolTimeout(TimeoutException):
    """Timed out waiting for a free connection from the pool."""


class TooManyRedirects(RequestError):
    """More redirects than ``max_redirects`` were followed."""


class DecodingError(RequestError, errors.ContentDecodingError):
    """The response body could not be decoded from its content coding.

    Like in httpx, the error of zlib or brotli is its __cause__. Unlike in
    httpx, its request is not set, and it is a ValueError too.
    """


class InvalidURL(errors.InvalidURL):
    """The URL could not be parsed: a bad port, a bad IPv6 address or no
    host. Like in httpx, it is no HTTPError; unlike in httpx, it is a
    ValueError."""


class StreamError(RuntimeError):
    """A response body was used in a way that its stream does not allow."""


class StreamClosed(StreamError):
    """The body was read after the response was closed. Not raised: the
    engine reads what is left of the body."""


class ResponseNotRead(StreamError):
    """The body of a streamed response was accessed before it was read. Not
    raised: ``.content`` reads the body."""


class StreamConsumed(StreamError, errors.StreamConsumedError):
    """The body was already read from the stream, by an iterator or by
    ``.content``. Unlike httpx, ``.content`` after an iteration raises this
    error, not ResponseNotRead."""


# The errors of the engine that _translate turns into the httpx hierarchy. Any
# other error, like a ValueError for a header value or the gevent.Timeout of
# the caller, is raised as it is; so is errors.PoolClosedError, a RuntimeError
# like the one httpx raises for a closed client. errors.RequestError is the
# base class of the engine's request errors, not the httpx-named RequestError
# above.
_ENGINE_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    errors.HTTPParseError,
    errors.RequestError,
    errors.InvalidURL,
)

_TRANSLATIONS: tuple[tuple[type[Exception], type[HTTPError]], ...] = (
    (errors.ProxyError, ProxyError),
    (errors.ConnectTimeoutError, ConnectTimeout),
    (errors.WriteTimeoutError, WriteTimeout),
    (TimeoutError, ReadTimeout),
    (errors.BadStatusCode, HTTPStatusError),
    (errors.RetriesExceeded, TransportError),
    (errors.UnrewoundBodyError, TransportError),
    (errors.MissingSchemeError, UnsupportedProtocol),
    (errors.UnsupportedSchemeError, UnsupportedProtocol),
    (errors.UnsupportedRedirectSchemeError, UnsupportedProtocol),
    # a malformed response, or a connection closed before its end
    (errors.HTTPParseError, RemoteProtocolError),
    # like httpx with http2=True: a stream reset by the server, a GOAWAY or
    # a connection lost during the HTTP/2 exchange
    (HTTP2Error, RemoteProtocolError),
    # the TLS handshake failed, a certificate that does not verify included
    (ssl.SSLError, ConnectError),
    # the builtin ConnectionError, an OSError such as a refused connection
    (ConnectionError, ConnectError),
    # a failed name resolution, HostResolutionError included
    (socket.gaierror, ConnectError),
)


def _translate(
    error: BaseException, request: CompatRequest | None, *, is_body_access: bool = False
) -> HTTPError | InvalidURL:
    """Wrap one of the engine's errors into the httpx-named hierarchy.

    is_body_access tells that the error comes from reading the body of a
    response; like in httpx, a broken connection is then a ReadError. request
    defaults to the one the engine attached to the error.
    """
    if request is None:
        request = getattr(error, "request", None)
    if isinstance(error, HTTPError):
        if error._request is None:
            error._request = request
        return error
    if isinstance(error, errors.TooManyRedirectsError):
        translated: HTTPError = TooManyRedirects(str(error), request=request)
        translated.__cause__ = error
        return translated
    if isinstance(error, errors.RetriesExceeded):
        original = getattr(error, "original", None)
        if original is not None:
            # the error of the last attempt says what went wrong
            translated_original = _translate(original, request, is_body_access=is_body_access)
            translated_original.__cause__ = error
            return translated_original
    target = next((target for base, target in _TRANSLATIONS if isinstance(error, base)), None)
    if target is None and isinstance(error, errors.InvalidURL):
        # like in httpx, an InvalidURL is no HTTPError and has no request
        invalid_url = InvalidURL(f"{type(error).__name__}: {error}")
        invalid_url.__cause__ = error
        return invalid_url
    if target is None:
        # OSError covers EPIPE, ECONNRESET and the like
        target = NetworkError
    if is_body_access and target in (ConnectError, NetworkError):
        target = ReadError
    translated = target(f"{type(error).__name__}: {error}", request=request)
    if isinstance(error, errors.ProxyError) and isinstance(translated, errors.ProxyError):
        error.copy_answer_to(translated)
    translated.__cause__ = error
    return translated


def _raise_translated(
    error: BaseException, request: CompatRequest | None, *, is_body_access: bool = False
) -> NoReturn:
    """Raise the httpx exception for one of the _ENGINE_ERRORS."""
    translated = _translate(error, request, is_body_access=is_body_access)
    raise translated from translated.__cause__
