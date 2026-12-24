"""The httpx module on top of the geventhttpclient engine.

``from geventhttpclient import httpx`` gives the names of ``import httpx``
that the engine can support, with the signatures and the behaviour of
httpx: the module functions, ``Client``, ``Response``, ``codes``,
``Timeout``, ``BasicAuth`` and the exceptions. Concurrency comes from
gevent, not from asyncio. The names the engine cannot support, like
``AsyncClient``, the transports or ``URL``, are not there; the README lists
them with the other differences.
"""

from __future__ import annotations

import codecs
import json as jsonlib
import socket
import ssl
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from enum import IntEnum
from http.cookiejar import Cookie, CookieJar
from typing import Any, NoReturn, Self, Union, cast
from urllib.parse import unquote, urljoin

import gevent.ssl

from geventhttpclient import errors
from geventhttpclient.auth import AuthValue, BasicAuth, resolve_auth
from geventhttpclient.header import HeadersDataType, copy_headers
from geventhttpclient.requests import RequestsResponse, Session
from geventhttpclient.url import URL as _URL
from geventhttpclient.url import ParamsDataType
from geventhttpclient.useragent import CompatRequest, FilesInput, Payload

__all__ = [
    "USE_CLIENT_DEFAULT",
    "BasicAuth",
    "Client",
    "CloseError",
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
    "ResponseNotRead",
    "StreamClosed",
    "StreamConsumed",
    "StreamError",
    "Timeout",
    "TimeoutException",
    "TooManyRedirects",
    "TransportError",
    "UnsupportedProtocol",
    "WriteError",
    "WriteTimeout",
    "codes",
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


#: Like httpx, a client follows at most 20 redirects.
DEFAULT_MAX_REDIRECTS = 20

CookieTypes = CookieJar | Mapping[str, str] | list[tuple[str, str]]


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


# ---------------------------------------------------------------------------
# Status codes
# ---------------------------------------------------------------------------


class codes(IntEnum):
    """The HTTP status codes with their reason phrases, those of httpx.codes,
    which also has each name in lower case."""

    phrase: str

    def __new__(cls, value: int, phrase: str = "") -> Self:
        member = int.__new__(cls, value)
        member._value_ = value
        member.phrase = phrase
        return member

    def __str__(self) -> str:
        return str(self.value)

    @classmethod
    def get_reason_phrase(cls, value: int) -> str:
        """Return the reason phrase of the status code value, or ""."""
        try:
            return cls(value).phrase
        except ValueError:
            return ""

    @classmethod
    def is_informational(cls, value: int) -> bool:
        return 100 <= value <= 199

    @classmethod
    def is_success(cls, value: int) -> bool:
        return 200 <= value <= 299

    @classmethod
    def is_redirect(cls, value: int) -> bool:
        return 300 <= value <= 399

    @classmethod
    def is_client_error(cls, value: int) -> bool:
        return 400 <= value <= 499

    @classmethod
    def is_server_error(cls, value: int) -> bool:
        return 500 <= value <= 599

    @classmethod
    def is_error(cls, value: int) -> bool:
        return 400 <= value <= 599

    # informational
    CONTINUE = 100, "Continue"
    SWITCHING_PROTOCOLS = 101, "Switching Protocols"
    PROCESSING = 102, "Processing"
    EARLY_HINTS = 103, "Early Hints"

    # success
    OK = 200, "OK"
    CREATED = 201, "Created"
    ACCEPTED = 202, "Accepted"
    NON_AUTHORITATIVE_INFORMATION = 203, "Non-Authoritative Information"
    NO_CONTENT = 204, "No Content"
    RESET_CONTENT = 205, "Reset Content"
    PARTIAL_CONTENT = 206, "Partial Content"
    MULTI_STATUS = 207, "Multi-Status"
    ALREADY_REPORTED = 208, "Already Reported"
    IM_USED = 226, "IM Used"

    # redirection
    MULTIPLE_CHOICES = 300, "Multiple Choices"
    MOVED_PERMANENTLY = 301, "Moved Permanently"
    FOUND = 302, "Found"
    SEE_OTHER = 303, "See Other"
    NOT_MODIFIED = 304, "Not Modified"
    USE_PROXY = 305, "Use Proxy"
    TEMPORARY_REDIRECT = 307, "Temporary Redirect"
    PERMANENT_REDIRECT = 308, "Permanent Redirect"

    # client error
    BAD_REQUEST = 400, "Bad Request"
    UNAUTHORIZED = 401, "Unauthorized"
    PAYMENT_REQUIRED = 402, "Payment Required"
    FORBIDDEN = 403, "Forbidden"
    NOT_FOUND = 404, "Not Found"
    METHOD_NOT_ALLOWED = 405, "Method Not Allowed"
    NOT_ACCEPTABLE = 406, "Not Acceptable"
    PROXY_AUTHENTICATION_REQUIRED = 407, "Proxy Authentication Required"
    REQUEST_TIMEOUT = 408, "Request Timeout"
    CONFLICT = 409, "Conflict"
    GONE = 410, "Gone"
    LENGTH_REQUIRED = 411, "Length Required"
    PRECONDITION_FAILED = 412, "Precondition Failed"
    REQUEST_ENTITY_TOO_LARGE = 413, "Request Entity Too Large"
    REQUEST_URI_TOO_LONG = 414, "Request-URI Too Long"
    UNSUPPORTED_MEDIA_TYPE = 415, "Unsupported Media Type"
    REQUESTED_RANGE_NOT_SATISFIABLE = 416, "Requested Range Not Satisfiable"
    EXPECTATION_FAILED = 417, "Expectation Failed"
    IM_A_TEAPOT = 418, "I'm a teapot"
    MISDIRECTED_REQUEST = 421, "Misdirected Request"
    UNPROCESSABLE_ENTITY = 422, "Unprocessable Entity"
    LOCKED = 423, "Locked"
    FAILED_DEPENDENCY = 424, "Failed Dependency"
    TOO_EARLY = 425, "Too Early"
    UPGRADE_REQUIRED = 426, "Upgrade Required"
    PRECONDITION_REQUIRED = 428, "Precondition Required"
    TOO_MANY_REQUESTS = 429, "Too Many Requests"
    REQUEST_HEADER_FIELDS_TOO_LARGE = 431, "Request Header Fields Too Large"
    UNAVAILABLE_FOR_LEGAL_REASONS = 451, "Unavailable For Legal Reasons"

    # server errors
    INTERNAL_SERVER_ERROR = 500, "Internal Server Error"
    NOT_IMPLEMENTED = 501, "Not Implemented"
    BAD_GATEWAY = 502, "Bad Gateway"
    SERVICE_UNAVAILABLE = 503, "Service Unavailable"
    GATEWAY_TIMEOUT = 504, "Gateway Timeout"
    HTTP_VERSION_NOT_SUPPORTED = 505, "HTTP Version Not Supported"
    VARIANT_ALSO_NEGOTIATES = 506, "Variant Also Negotiates"
    INSUFFICIENT_STORAGE = 507, "Insufficient Storage"
    LOOP_DETECTED = 508, "Loop Detected"
    NOT_EXTENDED = 510, "Not Extended"
    NETWORK_AUTHENTICATION_REQUIRED = 511, "Network Authentication Required"


for _code in codes:
    setattr(codes, _code.name.lower(), int(_code))


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------


class Response(RequestsResponse):
    """httpx-flavored response: status predicates, httpx iterators and
    an httpx-style ``raise_for_status``."""

    _num_bytes_downloaded = 0
    # the encoding set by the caller, which wins over the Content-Type header
    _set_encoding: str | None = None
    _text: str
    stream_consumed_error = StreamConsumed
    content_decoding_error = DecodingError

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Raise the errors of a body access as they are: _read_body() and
        readline(), which every body access goes through, translate them."""
        return nullcontext()

    @property
    def reason_phrase(self) -> str:
        """The reason phrase of the status line as received."""
        return self.reason or ""

    @property
    def is_informational(self) -> bool:
        return codes.is_informational(self.status_code)

    @property
    def is_success(self) -> bool:
        return codes.is_success(self.status_code)

    @property
    def is_redirect(self) -> bool:
        """True for every 3xx status, like httpx; has_redirect_location tells
        whether the response can be followed."""
        return codes.is_redirect(self.status_code)

    @property
    def has_redirect_location(self) -> bool:
        """True for a redirect status with a Location header."""
        return super().is_redirect

    @property
    def is_client_error(self) -> bool:
        return codes.is_client_error(self.status_code)

    @property
    def is_server_error(self) -> bool:
        return codes.is_server_error(self.status_code)

    @property
    def is_error(self) -> bool:
        return codes.is_error(self.status_code)

    @property
    def charset_encoding(self) -> str | None:
        """The charset declared in the Content-Type header."""
        return super().encoding

    @property
    def encoding(self) -> str:
        """The encoding of ``.text`` and the text iterators: the one set on
        the response, else the charset of the Content-Type header if Python
        knows it, else utf-8, like the default of httpx."""
        if self._set_encoding is not None:
            return self._set_encoding
        charset = self.charset_encoding
        if charset is not None and _is_known_encoding(charset):
            return charset
        return "utf-8"

    @encoding.setter
    def encoding(self, value: str) -> None:
        if hasattr(self, "_text"):
            raise ValueError("Setting encoding after `text` has been accessed is not allowed.")
        self._set_encoding = value

    @property
    def text(self) -> str:
        """The body decoded with :attr:`encoding`, undecodable bytes
        replaced, like httpx; also for a body that is not of a text type."""
        if not hasattr(self, "_text"):
            decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
            self._text = decoder.decode(self.content, final=True)
        return self._text

    @property
    def http_version(self) -> str:
        """The HTTP protocol version, e.g. ``"HTTP/1.1"``."""
        return self._response.get_http_version()

    @property
    def num_bytes_downloaded(self) -> int:
        return self._num_bytes_downloaded

    # every body access goes through _read_body() or readline(), so counting
    # and translating the errors there covers read(), .content and all
    # iterators; the count is in received (still encoded) bytes like httpx

    def _read_body(self, n: int | None = None) -> bytes:
        try:
            data = super()._read_body(n)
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

    def read(self) -> bytes:  # type: ignore[override]  # httpx reads the whole body
        """Read the whole body with its Content-Encoding undone and return
        it; it is kept, so read() can be called again, like in httpx."""
        return self.content

    def _get_chunk_size(self, chunk_size: int | None) -> int:
        """Return chunk_size, or the block size of the connection for None."""
        return self._response.block_size if chunk_size is None else chunk_size

    def iter_bytes(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """Iterate over the body with its Content-Encoding undone, like httpx;
        :meth:`iter_raw` iterates over the bytes as received."""
        return self._iter_content_bytes(self._get_chunk_size(chunk_size))

    def iter_raw(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """Iterate over the raw received bytes, exactly as they arrived.

        Like in httpx, this raises StreamConsumed once the body was read from
        the stream, also by ``.content``.
        """
        return self._iter_received(max(self._get_chunk_size(chunk_size), 1))

    def iter_text(self, chunk_size: int | None = None) -> Iterator[str]:
        """Iterate over the body decoded with :attr:`encoding`."""
        return self._iter_content_decoded(self._get_chunk_size(chunk_size), self.encoding)

    def iter_lines(self) -> Iterator[str]:  # type: ignore[override]  # httpx yields str lines
        """Iterate over the lines of the body decoded with :attr:`encoding`,
        without their line breaks."""
        return self._iter_lines_decoded(self._get_chunk_size(None), None)

    def raise_for_status(self) -> Response:  # type: ignore[override]  # httpx returns the response
        """Raise :class:`HTTPStatusError` for every status but 2xx, like
        httpx, also for a redirect that was not followed.

        The exception carries ``.request`` and ``.response``; on success the
        response itself is returned.
        """
        if self.is_success:
            return self
        error_type = _STATUS_ERROR_TYPES.get(self.status_code // 100, "Invalid status code")
        message = f"{error_type} '{self.status_code} {self.reason_phrase}' for url '{self.url}'\n"
        if self.has_redirect_location:
            message += f"Redirect location: '{self.headers['location']}'\n"
        message += (
            "For more information check: "
            f"https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/{self.status_code}"
        )
        raise HTTPStatusError(message, request=self.request, response=self)


# the error type in the message of Response.raise_for_status, per status class
_STATUS_ERROR_TYPES = {
    1: "Informational response",
    3: "Redirect response",
    4: "Client error",
    5: "Server error",
}


def _is_known_encoding(encoding: str) -> bool:
    """Return True if Python has a codec for encoding."""
    try:
        codecs.lookup(encoding)
    except LookupError:
        return False
    return True


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class UseClientDefault:
    """The type of USE_CLIENT_DEFAULT, the default of the parameters of a
    request that the client configures, like httpx: ``auth=None`` on a
    request means no auth, ``auth=USE_CLIENT_DEFAULT`` the auth of the
    client."""


USE_CLIENT_DEFAULT = UseClientDefault()


class _Unset:
    """The type of the default of a Timeout parameter that is not given."""


_UNSET = _Unset()

TimeoutTypes = Union[float, None, tuple[float | None, ...], "Timeout"]


class Timeout:
    """The timeouts of a client, with the constructor of httpx.

    The engine applies ``connect`` to establishing a connection and ``read``
    to every wait on the connection after that, sending included; ``write``
    and ``pool`` are kept but not applied: there is no separate write
    timeout, and the wait for a free connection is not limited.
    """

    connect: float | None
    read: float | None
    write: float | None
    pool: float | None

    def __init__(
        self,
        timeout: TimeoutTypes | _Unset = _UNSET,
        *,
        connect: float | None | _Unset = _UNSET,
        read: float | None | _Unset = _UNSET,
        write: float | None | _Unset = _UNSET,
        pool: float | None | _Unset = _UNSET,
    ) -> None:
        if isinstance(timeout, Timeout):
            if not all(value is _UNSET for value in (connect, read, write, pool)):
                raise ValueError("a Timeout given as the default takes no other timeouts")
            connect, read, write, pool = timeout.connect, timeout.read, timeout.write, timeout.pool
        elif isinstance(timeout, tuple):
            # (connect, read), optionally followed by write and pool
            connect, read, write, pool = (*timeout, None, None)[:4]
        elif timeout is _UNSET and _UNSET in (connect, read, write, pool):
            raise ValueError(
                "httpx.Timeout must either include a default, or set all four parameters explicitly."
            )
        # the timeout of every phase that is not given on its own
        default = timeout if timeout is None or isinstance(timeout, (int, float)) else None
        self.connect = default if isinstance(connect, _Unset) else connect
        self.read = default if isinstance(read, _Unset) else read
        self.write = default if isinstance(write, _Unset) else write
        self.pool = default if isinstance(pool, _Unset) else pool

    def as_dict(self) -> dict[str, float | None]:
        return {"connect": self.connect, "read": self.read, "write": self.write, "pool": self.pool}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Timeout) and self.as_dict() == other.as_dict()

    def __repr__(self) -> str:
        if len({self.connect, self.read, self.write, self.pool}) == 1:
            return f"Timeout(timeout={self.connect})"
        return (
            f"Timeout(connect={self.connect}, read={self.read}, "
            f"write={self.write}, pool={self.pool})"
        )


DEFAULT_TIMEOUT_CONFIG = Timeout(5.0)


def _create_unverified_context(cafile: str | None = None) -> ssl.SSLContext:
    """Return a TLS context that verifies neither the certificate nor the
    host name, for ``verify=False``."""
    context = gevent.ssl.create_default_context(cafile=cafile)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _make_cookiejar(cookies: CookieTypes) -> CookieJar:
    """Return a CookieJar with cookies, sent to every host like the cookies
    httpx makes of a dict; a CookieJar is used as it is."""
    if isinstance(cookies, CookieJar):
        return cookies
    jar = CookieJar()
    pairs = cookies.items() if isinstance(cookies, Mapping) else cookies
    for name, value in pairs:
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain="",
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=False,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None},  # type: ignore[dict-item]  # how httpx sets it
                rfc2109=False,
            )
        )
    return jar


def _get_verify_options(verify: bool | str | ssl.SSLContext) -> dict[str, Any]:
    """Return the engine options for the ``verify`` argument of httpx."""
    if isinstance(verify, ssl.SSLContext):
        raise NotImplementedError(
            "verify=<SSLContext> is not supported; pass ssl_context_factory or ssl_options"
        )
    if verify is True:
        return {}
    if verify is False:
        return {"insecure": True, "ssl_context_factory": _create_unverified_context}
    if isinstance(verify, str):
        return {"ssl_options": {"ca_certs": verify}}
    raise TypeError(f"verify must be a bool, a str or an SSLContext, not {type(verify).__name__}")


def _get_proxy_options(proxy: str | None) -> dict[str, Any]:
    """Return the engine options for a proxy URL; the engine talks plain
    HTTP to the proxy and tunnels https requests with CONNECT."""
    if proxy is None:
        return {}
    proxy_url = _URL(proxy)
    if proxy_url.scheme != "http":
        raise NotImplementedError(f"only an http proxy is supported, not {proxy!r}")
    return {
        "proxy_host": proxy_url.host,
        "proxy_port": proxy_url.port,
        "proxy_user": unquote(proxy_url.username) if proxy_url.username else None,
        "proxy_password": unquote(proxy_url.password) if proxy_url.password else None,
    }


class Client(Session):
    """httpx-style synchronous client on the geventhttpclient engine.

    The parameters of httpx that the engine supports, with the defaults of
    httpx: a timeout of 5 seconds, no redirects followed, at most 20
    redirects, a request sent only once. The other keyword arguments are
    the options of the engine, like ``network_timeout`` or ``concurrency``,
    and win over the httpx parameters. ``trust_env`` is accepted, but the
    environment is not read. Per-request ``cookies`` and ``timeout`` are
    not implemented; configure them on the client.
    """

    response_type = Response
    session_params: ParamsDataType | None
    follow_redirects: bool
    base_url: str | None
    auth_header: str | None
    timeout: Timeout
    trust_env: bool

    #: A header whose value is ``None`` is rejected, like in ``httpx``.
    drop_none_headers = False

    def __init__(
        self,
        *,
        auth: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        verify: bool | str | ssl.SSLContext = True,
        trust_env: bool = True,
        proxy: str | None = None,
        timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
        follow_redirects: bool = False,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        base_url: str = "",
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
        self.trust_env = trust_env
        self.timeout = Timeout(timeout)
        if cookies is not None:
            kw.setdefault("cookiejar", _make_cookiejar(cookies))
        kw = {
            "connection_timeout": self.timeout.connect,
            "network_timeout": self.timeout.read,
            # httpx sends a request only once
            "max_retries": 0,
            **_get_verify_options(verify),
            **_get_proxy_options(proxy),
            **kw,
        }
        super().__init__(headers=headers, max_redirects=max_redirects, **kw)

    def _resolve_url(self, url: str | _URL) -> str:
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
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        """Send a request and read the body of its response, like httpx;
        :meth:`stream` leaves the body to the caller."""
        response = self._send(
            method,
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )
        try:
            response.read()
        except BaseException:
            response.close()
            raise
        return response

    @contextmanager
    def stream(
        self,
        method: str,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Iterator[Response]:
        """Send a request and leave the body of its response unread; the
        response is closed on context exit."""
        response = self._send(
            method,
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )
        try:
            yield response
        finally:
            response.close()

    def _send(
        self,
        method: str,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        """Send a request and return its response with the body unread.

        Like in httpx, ``auth=None`` sends no Authorization header, also
        when the client has auth.
        """
        if cookies is not None:
            raise NotImplementedError(
                "per-request cookies are not supported; configure them on the client"
            )
        if not isinstance(timeout, UseClientDefault):
            raise NotImplementedError(
                "per-request timeouts are not supported; configure a timeout on the client"
            )
        auth_header = self.auth_header if isinstance(auth, UseClientDefault) else resolve_auth(auth)
        if isinstance(follow_redirects, UseClientDefault):
            follow_redirects = self.follow_redirects

        payload: Payload | None = data if data is not None else content
        if json is not None:
            if payload is not None:
                raise ValueError("Can send either data/content or json, not both at once")
            payload = jsonlib.dumps(json)
            headers = copy_headers(headers)
            headers["Content-Type"] = "application/json"

        if auth_header:
            headers = copy_headers(headers)
            headers.setdefault("Authorization", auth_header)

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
                allow_redirects=follow_redirects,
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

    def get(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "GET",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def options(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "OPTIONS",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def head(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "HEAD",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def post(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "POST",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def put(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "PUT",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def patch(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "PATCH",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def delete(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "DELETE",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    @property
    def is_closed(self) -> bool:
        return self._closed if hasattr(self, "_closed") else False

    def close(self) -> None:
        self._closed = True
        super().close()


# ---------------------------------------------------------------------------
# Top-level API, mirroring httpx.get & friends
# ---------------------------------------------------------------------------


def request(
    method: str,
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = True,
) -> Response:
    """Send a request with a client of its own, like httpx: nothing, cookies
    included, is shared with other calls, and redirects are followed only
    with ``follow_redirects=True``. The cookies, proxy, verify, timeout and
    trust_env arguments configure that client."""
    with Client(
        cookies=cookies,
        proxy=proxy,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    ) as client:
        return client.request(
            method,
            url,
            params=params,
            content=content,
            data=data,
            files=files,
            json=json,
            headers=headers,
            auth=auth,
            follow_redirects=follow_redirects,
        )


def get(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "GET",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def options(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "OPTIONS",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def head(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "HEAD",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def post(
    url: str | _URL,
    *,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "POST",
        url,
        content=content,
        data=data,
        files=files,
        json=json,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def put(
    url: str | _URL,
    *,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "PUT",
        url,
        content=content,
        data=data,
        files=files,
        json=json,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def patch(
    url: str | _URL,
    *,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "PATCH",
        url,
        content=content,
        data=data,
        files=files,
        json=json,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def delete(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = True,
) -> Response:
    return request(
        "DELETE",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        timeout=timeout,
        verify=verify,
        trust_env=trust_env,
    )


@contextmanager
def stream(
    method: str,
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = True,
) -> Iterator[Response]:
    """Stream a response with a client of its own, closed together with the
    response when the context exits. Redirects are followed only with
    ``follow_redirects=True``, like in httpx."""
    with (
        Client(
            cookies=cookies,
            proxy=proxy,
            verify=verify,
            timeout=timeout,
            trust_env=trust_env,
        ) as client,
        client.stream(
            method,
            url,
            params=params,
            content=content,
            data=data,
            files=files,
            json=json,
            headers=headers,
            auth=auth,
            follow_redirects=follow_redirects,
        ) as response,
    ):
        yield response
