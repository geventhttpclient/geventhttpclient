"""An httpx-compatible interface on top of the geventhttpclient engine.

Drop-in surface for code written against httpx's synchronous ``Client``:
same constructor parameters (session-level), same request parameters, the
same ``Response`` helpers and exception names. Concurrency comes from
gevent, not from asyncio; there is no HTTP/2 and no transport mounting.

Not every httpx feature has an equivalent here. Per-request ``auth``,
``cookies`` and ``timeout`` are session-level settings (configure the
``Client``), and ``build_request``/``send`` are not implemented.
"""

from __future__ import annotations

import json as jsonlib
import socket
import ssl
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any, NoReturn, cast
from urllib.parse import urljoin

from geventhttpclient import errors
from geventhttpclient.auth import BasicAuth, resolve_auth
from geventhttpclient.header import HeadersDataType, copy_headers
from geventhttpclient.requests import RequestsResponse, Session
from geventhttpclient.requests._translate import _copy_proxy_error_fields, _is_redirect_limit
from geventhttpclient.url import URL, ParamsDataType
from geventhttpclient.useragent import CompatRequest, FilesInput, Payload

__all__ = [
    "BasicAuth",
    "Client",
    "ConnectError",
    "ConnectTimeout",
    "DecodingError",
    "HTTPError",
    "HTTPStatusError",
    "InvalidURL",
    "LocalProtocolError",
    "NetworkError",
    "PoolTimeout",
    "ProtocolError",
    "ProxyError",
    "ReadError",
    "ReadTimeout",
    "RemoteProtocolError",
    "RequestError",
    "Response",
    "StreamConsumed",
    "StreamError",
    "TimeoutException",
    "TooManyRedirects",
    "TransportError",
    "UnsupportedProtocol",
    "WriteError",
    "WriteTimeout",
    "delete",
    "get",
    "head",
    "options",
    "patch",
    "post",
    "put",
    "request",
    "stream",
]


# ---------------------------------------------------------------------------
# Exceptions, mirroring the httpx hierarchy names
# ---------------------------------------------------------------------------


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
    if isinstance(error, errors.RetriesExceeded):
        if _is_redirect_limit(error):
            translated: HTTPError = TooManyRedirects(str(error), request=request)
            translated.__cause__ = error
            return translated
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
    _copy_proxy_error_fields(error, translated)
    translated.__cause__ = error
    return translated


def _raise_translated(
    error: BaseException, request: CompatRequest | None, *, is_body_access: bool = False
) -> NoReturn:
    """Raise the httpx exception for one of the _ENGINE_ERRORS."""
    translated = _translate(error, request, is_body_access=is_body_access)
    raise translated from translated.__cause__


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------


class Response(RequestsResponse):
    """httpx-flavored response: status predicates, httpx iterators and
    an httpx-style ``raise_for_status``."""

    _num_bytes_downloaded = 0
    stream_consumed_error = StreamConsumed
    content_decoding_error = DecodingError

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Raise the errors of a body access as they are: read() and
        readline(), which every body access goes through, translate them."""
        return nullcontext()

    @property
    def is_informational(self) -> bool:
        return 100 <= self.status_code < 200

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def has_redirect_location(self) -> bool:
        return self.is_redirect

    @property
    def is_client_error(self) -> bool:
        return 400 <= self.status_code < 500

    @property
    def is_server_error(self) -> bool:
        return 500 <= self.status_code < 600

    @property
    def is_error(self) -> bool:
        return self.is_client_error or self.is_server_error

    @property
    def charset_encoding(self) -> str | None:
        """The charset declared in the Content-Type header, httpx naming."""
        return self.encoding

    @property
    def http_version(self) -> str | None:
        """The HTTP protocol version, e.g. ``"HTTP/1.1"``."""
        try:
            return self._response.get_http_version()
        except Exception:  # noqa: BLE001 - unavailable before headers exist
            return None

    @property
    def num_bytes_downloaded(self) -> int:
        return self._num_bytes_downloaded

    # every body access goes through read() or readline(), so counting and
    # translating the errors there covers .content and all iterators; the
    # count is in received (still encoded) bytes like httpx

    def read(self, n: int | None = None) -> bytes:
        try:
            data = super().read(n)
        except _ENGINE_ERRORS as error:
            _raise_translated(error, self.request, is_body_access=True)
        self._num_bytes_downloaded += len(data)
        return data

    def readline(self) -> bytes:
        try:
            data = super().readline()
        except _ENGINE_ERRORS as error:
            _raise_translated(error, self.request, is_body_access=True)
        self._num_bytes_downloaded += len(data)
        return data

    def iter_bytes(self, chunk_size: int = 1) -> Iterator[bytes]:
        """Iterate over the body with its Content-Encoding undone, like httpx;
        :meth:`iter_raw` iterates over the bytes as received."""
        return self._iter_content_bytes(chunk_size)

    def iter_raw(self, chunk_size: int = 1) -> Iterator[bytes]:
        """Iterate over the raw received bytes, exactly as they arrived.

        Like in httpx, this raises StreamConsumed once the body was read from
        the stream, also by ``.content``.
        """
        return self._iter_received(max(int(chunk_size), 1))

    def iter_text(self, chunk_size: int = 1, encoding: str | None = None) -> Iterator[str]:
        """Iterate over the body decoded to str in ``chunk_size`` chunks."""
        return self._iter_content_decoded(chunk_size, encoding)

    def raise_for_status(self) -> Response:  # type: ignore[override]  # httpx returns the response
        """Raise :class:`HTTPStatusError` for 4xx and 5xx replies.

        The exception carries ``.request`` and ``.response``; on success the
        response itself is returned, like httpx.
        """
        if self.is_error:
            message = f"Client error '{self.status_code} {self.reason}' for url '{self.url}'"
            if self.is_server_error:
                message = f"Server error '{self.status_code} {self.reason}' for url '{self.url}'"
            raise HTTPStatusError(message, request=self.request, response=self)
        return self


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class Client(Session):
    """httpx-style synchronous client on the geventhttpclient engine.

    Session-level configuration follows httpx: ``base_url``, ``params``,
    ``auth`` (``BasicAuth`` or a ``(username, password)`` tuple),
    ``follow_redirects`` (default ``False``, like httpx) and ``timeout``.
    Per-request ``cookies``, ``auth`` and ``timeout`` are not implemented;
    configure them on the client.
    """

    response_type = Response
    session_params: ParamsDataType | None
    follow_redirects: bool
    base_url: str | None
    auth_header: str | None

    #: A header whose value is ``None`` is rejected, like in ``httpx``.
    drop_none_headers = False

    def __init__(
        self,
        *,
        base_url: str | None = None,
        auth: Any = None,
        params: ParamsDataType | None = None,
        follow_redirects: bool = False,
        timeout: float | tuple[float, float] | None = None,
        **kw: Any,
    ) -> None:
        self.base_url = base_url.rstrip("/") if base_url else None
        self.auth_header = resolve_auth(auth)
        if params is None:
            self.session_params = None
        elif isinstance(params, Mapping):
            self.session_params = dict(params)
        else:
            # ParamsDataType also covers query-string / bytes /
            # iterable-of-tuples; carry them through unchanged.
            self.session_params = params
        self.follow_redirects = follow_redirects
        if isinstance(timeout, tuple):
            if len(timeout) == 2:
                kw.setdefault("connection_timeout", timeout[0])
                kw.setdefault("network_timeout", timeout[1])
            else:
                raise ValueError("timeout tuple must be (connect, read)")
        elif timeout is not None:
            kw.setdefault("network_timeout", timeout)
        super().__init__(**kw)

    def _resolve_url(self, url: str | URL) -> str:
        resolved = str(url)
        if self.base_url and not resolved.lower().startswith(("http://", "https://", "//")):
            resolved = urljoin(self.base_url + "/", resolved.lstrip("/"))
        return resolved

    def _merge_params(
        self,
        request_params: ParamsDataType | None,
    ) -> ParamsDataType | None:
        if self.session_params and request_params:
            # ``ParamsDataType`` is too wide for ``dict.update`` (it
            # includes ``str`` / ``bytes`` / ``Iterable[tuple]`` which
            # have no ``__getitem__``); we only merge when both sides
            # are mappings.
            if isinstance(self.session_params, Mapping) and isinstance(request_params, Mapping):
                merged = dict(self.session_params)
                merged.update(request_params)
                return merged
            return request_params or self.session_params
        return request_params or self.session_params

    def request(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        method: str,
        url: str | URL,
        *,
        params: ParamsDataType | None = None,
        content: Payload = None,
        data: Payload = None,
        headers: HeadersDataType | None = None,
        cookies: Any = None,
        files: FilesInput | None = None,
        json: Any = None,
        follow_redirects: bool | None = None,
        auth: Any = None,
        timeout: float | tuple[float, float] | None = None,
    ) -> Response:
        if cookies is not None:
            raise NotImplementedError(
                "per-request cookies are not supported; configure them on the client"
            )
        if timeout is not None:
            raise NotImplementedError(
                "per-request timeouts are not supported; configure a timeout on the client"
            )
        if auth is not None:
            raise NotImplementedError(
                "per-request auth is not supported; configure auth on the client"
            )
        if follow_redirects is None:
            follow_redirects = self.follow_redirects

        payload: Payload | None = data if data is not None else content
        if json is not None:
            if payload is not None:
                raise ValueError("Can send either data/content or json, not both at once")
            payload = jsonlib.dumps(json)
            headers = copy_headers(headers)
            headers["Content-Type"] = "application/json"

        if self.auth_header:
            headers = copy_headers(headers)
            headers.setdefault("Authorization", self.auth_header)

        return cast(
            Response,
            super().request(
                method,
                self._resolve_url(url),
                params=self._merge_params(params),
                headers=headers,
                files=files,
                json=None,
                data=payload,
                allow_redirects=bool(follow_redirects),
                # the httpx surface decides about reading the body itself
                stream=True,
            ),
        )

    @contextmanager
    def _translating_errors(self) -> Iterator[None]:
        """Raise the errors of sending a request, its redirects and retries
        included, as the httpx exceptions."""
        try:
            yield
        except _ENGINE_ERRORS as error:
            _raise_translated(error, None)

    @contextmanager
    def stream(self, method: str, url: str, **kw: Any) -> Iterator[Response]:
        """Request with a streaming response, closed on context exit."""
        response = self.request(method, url, **kw)
        try:
            yield response
        finally:
            response.close()

    def get(self, url: str | URL, **kw: Any) -> Response:
        return self.request("GET", url, **kw)

    def options(self, url: str | URL, **kw: Any) -> Response:
        return self.request("OPTIONS", url, **kw)

    def head(self, url: str | URL, **kw: Any) -> Response:
        return self.request("HEAD", url, **kw)

    def post(
        self,
        url: str | URL,
        data: Payload = None,
        json: Any = None,
        **kw: Any,
    ) -> Response:
        return self.request("POST", url, data=data, json=json, **kw)

    def put(
        self,
        url: str | URL,
        data: Payload = None,
        **kw: Any,
    ) -> Response:
        return self.request("PUT", url, data=data, **kw)

    def patch(
        self,
        url: str | URL,
        data: Payload = None,
        **kw: Any,
    ) -> Response:
        return self.request("PATCH", url, data=data, **kw)

    def delete(self, url: str | URL, **kw: Any) -> Response:
        return self.request("DELETE", url, **kw)

    @property
    def is_closed(self) -> bool:
        return self._closed if hasattr(self, "_closed") else False

    def close(self) -> None:
        self._closed = True
        super().close()


# ---------------------------------------------------------------------------
# Top-level API, mirroring httpx.get & friends
# ---------------------------------------------------------------------------


def request(method: str, url: str, **kw: Any) -> Response:
    """Send a request with a client of its own, like httpx: nothing, cookies
    included, is shared with other calls, and redirects are followed only
    with ``follow_redirects=True``."""
    with Client() as client:
        return client.request(method, url, **kw)


def get(url: str, **kw: Any) -> Response:
    return request("GET", url, **kw)


def post(url: str, **kw: Any) -> Response:
    return request("POST", url, **kw)


def put(url: str, **kw: Any) -> Response:
    return request("PUT", url, **kw)


def patch(url: str, **kw: Any) -> Response:
    return request("PATCH", url, **kw)


def delete(url: str, **kw: Any) -> Response:
    return request("DELETE", url, **kw)


def head(url: str, **kw: Any) -> Response:
    return request("HEAD", url, **kw)


def options(url: str, **kw: Any) -> Response:
    return request("OPTIONS", url, **kw)


@contextmanager
def stream(method: str, url: str, **kw: Any) -> Iterator[Response]:
    """Stream a response with a client of its own, closed together with the
    response when the context exits. Redirects are followed only with
    ``follow_redirects=True``, like in httpx."""
    with Client() as client, client.stream(method, url, **kw) as response:
        yield response
