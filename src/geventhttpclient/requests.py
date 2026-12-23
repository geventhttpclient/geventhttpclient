import json as jsonlib
import re
import ssl
import time
from codecs import getincrementaldecoder as _getincrementaldecoder
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from http.cookiejar import CookieJar
from typing import Any, ClassVar, TypeVar, cast

from geventhttpclient import errors, useragent
from geventhttpclient.auth import resolve_auth
from geventhttpclient.header import (
    Headers,
    HeadersDataType,
    copy_headers,
    parse_content_type_charset,
)
from geventhttpclient.response import HTTPSocketResponse
from geventhttpclient.url import URL, ParamsDataType

# Split a Link header on commas that are not inside angle brackets. requests
# uses the same shortcut; it is good enough for the headers servers actually
# send, where link targets are always bracketed and relation attributes never
# contain commas of their own.
_LINK_HEADER_SPLIT = re.compile(r",\s*<")

# Default read chunk for ``iter_lines``; requests reads 512 at a time, we
# take a socket block worth of bytes.
_ITER_LINES_CHUNK_SIZE = 8192

# Line terminators for ``iter_lines``. HTTP allows \r\n, \r and \n; unlike
# bytes.splitlines we do not split on exotic control characters.
_LINE_TERMINATORS_BYTES = re.compile(rb"\r\n|\r|\n")
_LINE_TERMINATORS_STR = re.compile(r"\r\n|\r|\n")


class _CookieHeadersInfo:
    """The ``get_all()`` view http.cookiejar expects from a response's
    ``info()``."""

    def __init__(self, headers: Headers) -> None:
        self._headers = headers

    def get_all(self, name: str, default: list[str] | None = None) -> list[str] | None:
        values = self._headers.get(name)
        if values is None:
            return default
        if isinstance(values, str):
            return [values]
        return list(values)


class _CookieJarResponse:
    """http.client-like response view for ``CookieJar.extract_cookies``."""

    def __init__(self, headers: Headers) -> None:
        self._headers = headers

    def info(self) -> _CookieHeadersInfo:
        return _CookieHeadersInfo(self._headers)


def _parse_link_header(value: str) -> list[dict[str, str]]:
    """Parse a single Link header value into the list of links RFC 5988 describes."""
    out: list[dict[str, str]] = []
    if not value:
        return out
    for raw in _LINK_HEADER_SPLIT.split(value):
        try:
            url_part, params = raw.split(";", 1)
        except ValueError:
            url_part, params = raw, ""
        link: dict[str, str] = {"url": url_part.strip(" <>\"'")}
        for param in params.split(";"):
            if "=" not in param:
                continue
            key, val = param.split("=", 1)
            link[key.strip().lower()] = val.strip().strip("\"'")
        out.append(link)
    return out


class RequestsRequest(useragent.CompatRequest):
    @property
    def body(self) -> useragent.Payload:
        return self.payload


# ---------------------------------------------------------------------------
# Exceptions, mirroring requests.exceptions: the same names, bases and
# attributes. Where an exception of the package is the natural base too, a
# class derives from both, so that one except clause covers every surface.
# ---------------------------------------------------------------------------


class RequestException(IOError):
    """There was an ambiguous exception that occurred while handling your
    request.

    Carries the ``request`` and the ``response`` where there is one; the
    request defaults to the one of the response.
    """

    request: useragent.CompatRequest | None
    response: "RequestsResponse | None"

    def __init__(
        self,
        *args: Any,
        request: useragent.CompatRequest | None = None,
        response: "RequestsResponse | None" = None,
    ) -> None:
        self.response = response
        if request is None and response is not None:
            request = response.request
        self.request = request
        super().__init__(*args)


class InvalidJSONError(RequestException):
    """A JSON error occurred."""


class JSONDecodeError(InvalidJSONError, jsonlib.JSONDecodeError):
    """Couldn't decode the text into json. Raised by ``json()``."""

    def __init__(self, *args: Any, **kw: Any) -> None:
        # the arguments of json.JSONDecodeError make its message, which is
        # then the only argument of the OSError, like in requests
        jsonlib.JSONDecodeError.__init__(self, *args)
        InvalidJSONError.__init__(self, *self.args, **kw)

    def __reduce__(self) -> str | tuple[Any, ...]:
        # pickle with the arguments of json.JSONDecodeError, not of OSError
        return jsonlib.JSONDecodeError.__reduce__(self)


# the response of BadStatusCode is a CompatResponse, this one the subclass
# RequestsResponse, which mypy does not accept from two bases
class HTTPError(RequestException, errors.BadStatusCode):  # type: ignore[misc]
    """An HTTP error occurred: raise_for_status() found a 4xx or 5xx status.

    It is a BadStatusCode too, which raise_for_status() raised before, with
    the URL and the status code of the response as its url and code.
    """

    def __init__(
        self,
        *args: Any,
        request: useragent.CompatRequest | None = None,
        response: "RequestsResponse | None" = None,
    ) -> None:
        super().__init__(*args, request=request, response=response)
        # the fields of BadStatusCode, whose __init__ is not called
        self.url = response.url if response is not None else None
        self.code = response.status_code if response is not None else 0
        self.text = str(self)
        self.kw_text = ""


class ConnectionError(RequestException):
    """A Connection error occurred."""


class SSLError(ConnectionError):
    """An SSL error occurred."""


class ProxyError(ConnectionError, errors.ProxyError):
    """A proxy error occurred: the proxy did not open the tunnel of a CONNECT
    request. It is an errors.ProxyError too, with the url, status_code and
    status_line of the error it translates."""


class Timeout(RequestException):
    """The request timed out.

    Catching this error will catch both ConnectTimeout and ReadTimeout.
    """


class ConnectTimeout(ConnectionError, Timeout):
    """The request timed out while trying to connect to the remote server,
    including a proxy tunnel and the TLS handshake."""


class ReadTimeout(Timeout):
    """The server did not send any data in the allotted amount of time.

    Unlike requests, a timeout while the body is read raises this error too,
    not a ConnectionError.
    """


class TooManyRedirects(RequestException):
    """Too many redirects."""


class MissingSchema(RequestException, errors.MissingSchemeError):
    """The URL scheme (e.g. http or https) is missing."""


class InvalidSchema(RequestException, errors.UnsupportedSchemeError):
    """The URL scheme provided is either invalid or unsupported, also in the
    Location of a redirect."""


class InvalidURL(RequestException, errors.InvalidURL):
    """The URL provided was somehow invalid."""


class ChunkedEncodingError(RequestException):
    """The connection broke or the server sent an invalid chunk while the
    body was read."""


class ContentDecodingError(RequestException, errors.ContentDecodingError):
    """Failed to decode response content. Unlike in requests, it is a
    ValueError, not a urllib3 HTTPError."""


class StreamConsumedError(RequestException, errors.StreamConsumedError, TypeError):
    """The body of a response was already read from the stream.

    requests raises its StreamConsumedError, a TypeError, from a second
    iter_content and a RuntimeError from ``.content`` after an iteration;
    this error is both, so ``except TypeError`` and ``except RuntimeError``
    written for requests catch it. Unlike in requests, it is also raised
    after a partial iteration, where requests goes on with the rest of the
    stream.
    """


class UnrewindableBodyError(RequestException):
    """The body of a request cannot be rewound to send it again on a
    redirect."""


# The errors that _translate turns into the requests hierarchy: the errors of
# the engine, and the JSONDecodeError of json(). Any other error, like a
# ValueError for a header value or the gevent.Timeout of the caller, is
# raised as it is.
_TRANSLATED_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    errors.HTTPParseError,
    errors.RequestError,
    errors.InvalidURL,
    errors.PoolClosedError,
    jsonlib.JSONDecodeError,
)

# The first match wins: a ConnectTimeoutError is a TimeoutError, which is an
# OSError, and an SSLCertVerificationError is an SSLError and a ValueError.
_TRANSLATIONS: tuple[tuple[type[Exception], type[RequestException]], ...] = (
    (errors.ProxyError, ProxyError),
    (errors.ConnectTimeoutError, ConnectTimeout),
    # a WriteTimeoutError too, for which requests has no class of its own
    (TimeoutError, ReadTimeout),
    (ssl.SSLError, SSLError),
    (errors.MissingSchemeError, MissingSchema),
    (errors.UnsupportedSchemeError, InvalidSchema),
    (errors.UnsupportedRedirectSchemeError, InvalidSchema),
    (errors.InvalidURL, InvalidURL),
    (errors.UnrewoundBodyError, UnrewindableBodyError),
    # like the ClosedPoolError of urllib3 in requests
    (errors.PoolClosedError, ConnectionError),
    # a broken response; the builtin ConnectionError, like a refused or a
    # reset connection; a failed name resolution, HostResolutionError included
    (errors.HTTPParseError, ConnectionError),
    (OSError, ConnectionError),
)


def _is_redirect_limit(error: errors.RetriesExceeded) -> bool:
    """Return whether error is the redirect limit of UserAgent.urlopen rather
    than the end of the retries of a request."""
    return "Redirection limit" in str(error)


def _copy_proxy_error_fields(error: BaseException, translated: BaseException) -> None:
    """Give translated, the ProxyError of a surface, the url, message and
    proxy answer of error, the ProxyError of the pool it translates; any other
    pair of errors is left as it is."""
    if isinstance(error, errors.ProxyError) and isinstance(translated, errors.ProxyError):
        translated.url = error.url
        translated.text = error.text
        translated.kw_text = error.kw_text
        translated.status_code = error.status_code
        translated.status_line = error.status_line


def _translate(error: Exception, response: "RequestsResponse | None" = None) -> RequestException:
    """Return the requests exception for one of the _TRANSLATED_ERRORS, with
    the error as its __cause__.

    response is the response whose body was accessed; without it the error
    comes from sending the request. A requests exception is returned as it
    is, with the request and response filled in where they are missing.
    """
    if isinstance(error, RequestException):
        if error.response is None and response is not None:
            error.response = response
        if error.request is None and error.response is not None:
            error.request = error.response.request
        return error
    request = getattr(error, "request", None)
    translated: RequestException
    if isinstance(error, jsonlib.JSONDecodeError):
        translated = JSONDecodeError(error.msg, error.doc, error.pos, response=response)
    elif isinstance(error, errors.RetriesExceeded) and _is_redirect_limit(error):
        translated = TooManyRedirects(
            f"{type(error).__name__}: {error}",
            request=request,
            response=getattr(error, "response", None),
        )
    elif isinstance(error, errors.RetriesExceeded) and getattr(error, "original", None) is not None:
        # the error of the last attempt says what went wrong
        translated = _translate(error.original, response)  # type: ignore[attr-defined]
    else:
        target = next(
            (target for base, target in _TRANSLATIONS if isinstance(error, base)),
            RequestException,
        )
        if target is ConnectionError and response is not None:
            # like requests: the connection broke while the body was read
            target = ChunkedEncodingError
        translated = target(f"{type(error).__name__}: {error}", request=request, response=response)
        _copy_proxy_error_fields(error, translated)
    translated.__cause__ = error
    return translated


@contextmanager
def _raising_translated_errors(response: "RequestsResponse | None") -> Iterator[None]:
    """Raise the _TRANSLATED_ERRORS as the requests exceptions; response is
    the one whose body is accessed, if any."""
    try:
        yield
    except _TRANSLATED_ERRORS as error:
        translated = _translate(error, response)
        raise translated from translated.__cause__


_T = TypeVar("_T")


class RequestsResponse(useragent.CompatResponse):
    stream_consumed_error: ClassVar[type[errors.StreamConsumedError]] = StreamConsumedError
    content_decoding_error: ClassVar[type[errors.ContentDecodingError]] = ContentDecodingError

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Raise the errors of a body access as the requests exceptions."""
        return _raising_translated_errors(self)

    def _iter_translating_errors(self, chunks: Iterator[_T]) -> Iterator[_T]:
        """Iterate over chunks, raising their errors as the requests
        exceptions."""
        with self._translating_errors():
            yield from chunks

    @property
    def content(self) -> bytes:
        """The body with its Content-Encoding undone, read from the stream
        and kept on first access."""
        with self._translating_errors():
            return super().content

    @property
    def request(self) -> useragent.CompatRequest | None:
        return self._request

    @property
    def ok(self) -> bool:
        return 100 <= self.status_code < 400

    def __bool__(self) -> bool:
        """A Response is truthy when its status code is below 400."""
        return self.ok

    @property
    def reason(self) -> str | None:
        return self._response.status_message

    @property
    def url(self) -> str:
        return self._request.url  # type: ignore[union-attr]

    @property
    def is_redirect(self) -> bool:
        """True if this Response is a well-formed HTTP redirect that
        :meth:`UserAgent.urlopen` would have followed.
        """
        return "location" in self.headers and self.status_code in useragent.REDIRECT_RESPONSE_CODES

    @property
    def is_permanent_redirect(self) -> bool:
        """True if this Response is one of the permanent redirect codes (301 or 308)."""
        return (
            "location" in self.headers
            and self.status_code in useragent.PERMANENT_REDIRECT_RESPONSE_CODES
        )

    @property
    def raw(self) -> HTTPSocketResponse:
        return self.stream

    def close(self) -> None:
        """Release the connection back to the pool. Alias for :meth:`release`."""
        self.release()

    @property
    def encoding(self) -> str | None:
        """The character set declared in the Content-Type header, if any.

        Mirrors the read side of ``requests.Response.encoding``; no automatic
        chardet / charset-normalizer fallback, since we have no such dep.
        """
        content_type = self.headers.get("content-type")
        if not content_type:
            return None
        # multiple Content-Type lines only happen for malformed responses,
        # use the first one and narrow away the list branch mypy would complain
        # about otherwise
        header = content_type if isinstance(content_type, str) else content_type[0]
        return parse_content_type_charset(header)

    @property
    def links(self) -> dict[str, dict[str, str]]:
        """The parsed ``Link`` header, keyed by the ``rel`` value of each link."""
        out: dict[str, dict[str, str]] = {}
        raw = self.headers.get("link")
        if not raw:
            return out
        # ``headers.get`` joins duplicates into a single str; in the unlikely
        # case of multiple Link header lines we still get a list back, narrow
        # it here so the per-header parser only ever sees a str
        headers_list: list[str]
        if isinstance(raw, list):
            headers_list = raw
        else:
            headers_list = [raw]
        for header in headers_list:
            for link in _parse_link_header(header):
                key = link.get("rel") or link.get("url")
                if key:
                    out[key] = link
        return out

    def raise_for_status(self) -> None:
        """Raise HTTPError, with this response and its request, for a 4xx or
        5xx status."""
        if 400 <= self.status_code < 500:
            raise HTTPError(
                f"{self.status_code} Client Error: {self.reason} for url: {self.url}",
                response=self,
            )
        if 500 <= self.status_code < 600:
            raise HTTPError(
                f"{self.status_code} Server Error: {self.reason} for url: {self.url}",
                response=self,
            )

    @property
    def cookies(self) -> CookieJar:
        """The cookies set by this response (its Set-Cookie headers) as a
        fresh ``http.cookiejar.CookieJar``."""
        jar = CookieJar()
        request = self._request
        if request is not None:
            jar.extract_cookies(_CookieJarResponse(self.headers), request)  # type: ignore[arg-type]
        return jar

    def iter_content(
        self,
        chunk_size: int = 1,
        decode_unicode: bool = False,
    ) -> Iterator[bytes | str]:
        """Iterate over the body in chunks of ``chunk_size`` bytes.

        The Content-Encoding is undone, like in requests: once the content
        was read, the chunks are slices of it, otherwise they are decoded from
        chunks of ``chunk_size`` received bytes and their size varies. With
        ``decode_unicode=True`` the chunks are also decoded to str with the
        charset of the Content-Type header, falling back to utf-8.

        The body is read from the stream without being kept: a second
        iteration and ``.content`` afterwards raise StreamConsumedError,
        unless ``.content`` was read before.
        """
        chunks: Iterator[bytes | str]
        if decode_unicode:
            chunks = self._iter_content_decoded(chunk_size)
        else:
            chunks = self._iter_content_bytes(chunk_size)
        return self._iter_translating_errors(chunks)

    def _iter_content_bytes(self, chunk_size: int) -> Iterator[bytes]:
        return self._iter_decoded(max(int(chunk_size), 1))

    def _iter_content_decoded(self, chunk_size: int, encoding: str | None = None) -> Iterator[str]:
        """Decoded variant of ``iter_content``, with the charset ``encoding``
        or else the one of the Content-Type header.

        An incremental decoder reassembles multibyte characters that straddle
        chunk boundaries, the way requests does; undecodable bytes are
        replaced.
        """
        decoder = _getincrementaldecoder(encoding or self.encoding or "utf-8")(errors="replace")
        for chunk in self._iter_decoded(max(int(chunk_size), 1)):
            yield decoder.decode(chunk)

    def iter_lines(
        self,
        chunk_size: int = _ITER_LINES_CHUNK_SIZE,
        decode_unicode: bool = False,
        delimiter: bytes | None = None,
    ) -> Iterator[bytes | str]:
        """Iterate over the body split on ``delimiter``.

        Without a delimiter, lines terminate on \r\n, \r or \n. Lines that
        straddle chunk boundaries are reassembled; the last partial line,
        if any, is yielded at end-of-stream. The two modes (raw bytes and
        decoded str) split into helpers so each can keep its own clean types.
        """
        lines: Iterator[bytes | str]
        if decode_unicode:
            lines = self._iter_lines_decoded(chunk_size, delimiter)
        else:
            lines = self._iter_lines_bytes(chunk_size, delimiter)
        return self._iter_translating_errors(lines)

    def _iter_lines_bytes(self, chunk_size: int, delimiter: bytes | None) -> Iterator[bytes]:
        pending = b""
        for chunk in self._iter_decoded(max(int(chunk_size), 1)):
            combined = pending + chunk
            hold = delimiter is None and combined.endswith(b"\r")
            if hold:
                # a trailing \r may be the first half of a \r\n pair that
                # straddles the chunk boundary; hold it back and decide in
                # the next round
                combined = combined[:-1]
            lines = (
                _LINE_TERMINATORS_BYTES.split(combined)
                if delimiter is None
                else combined.split(delimiter)
            )
            yield from lines[:-1]
            pending = (lines[-1] if lines else b"") + (b"\r" if hold else b"")
        if pending:
            # a held-back \r at end of stream terminates the pending line
            yield pending[:-1] if pending.endswith(b"\r") else pending

    def _iter_lines_decoded(self, chunk_size: int, delimiter: bytes | None) -> Iterator[str]:
        pending = ""
        for chunk in self._iter_content_decoded(chunk_size):
            combined = pending + chunk
            hold = delimiter is None and combined.endswith("\r")
            if hold:
                combined = combined[:-1]
            lines = (
                _LINE_TERMINATORS_STR.split(combined)
                if delimiter is None
                else combined.split(delimiter.decode("ascii"))
            )
            yield from lines[:-1]
            pending = (lines[-1] if lines else "") + ("\r" if hold else "")
        if pending:
            yield pending.removesuffix("\r")

    def json(self, **kw: Any) -> Any:
        """Decode the body as JSON.

        Like the parent :meth:`useragent.CompatResponse.json` but forwards
        ``**kw`` to ``json.loads`` (object_hook, parse_float, ...) and reads
        from the cached ``self.content`` rather than streaming through the
        socket response. ``json.loads`` auto-detects UTF-8/16/32, a charset
        declared in the Content-Type is not applied. Raises JSONDecodeError
        on bad input, which is a ``json.JSONDecodeError`` too, like in
        requests.
        """
        content = self.content
        with self._translating_errors():
            return jsonlib.loads(content, **kw)


class Session(useragent.UserAgent):
    """This class mimics and blatantly borrows with all due respect
    from the excellent and rightfully popular Requests API.

    Copyright of the original requests project:

    :copyright: (c) 2012 by Kenneth Reitz.
    :license: Apache2, see LICENSE for more details.
    """

    request_type = RequestsRequest
    response_type = RequestsResponse

    #: A header whose value is ``None`` is left out, like in ``requests``.
    drop_none_headers = True

    def get(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a GET request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        kw.setdefault("allow_redirects", True)
        return self.request("GET", url, **kw)

    def options(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a OPTIONS request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        kw.setdefault("allow_redirects", True)
        return self.request("OPTIONS", url, **kw)

    def head(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a HEAD request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        kw.setdefault("allow_redirects", False)
        return self.request("HEAD", url, **kw)

    def post(
        self, url: str | URL, data: useragent.Payload = None, json: Any = None, **kw: Any
    ) -> RequestsResponse:
        r"""Sends a POST request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the HTTP Request.
        :param json: (optional) json to send in the body of the HTTP Request.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("POST", url, data=data, json=json, **kw)

    def put(self, url: str | URL, data: useragent.Payload = None, **kw: Any) -> RequestsResponse:
        r"""Sends a PUT request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the HTTP Request.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("PUT", url, data=data, **kw)

    def patch(self, url: str | URL, data: useragent.Payload = None, **kw: Any) -> RequestsResponse:
        r"""Sends a PATCH request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the HTTP Request.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("PATCH", url, data=data, **kw)

    def delete(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a DELETE request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("DELETE", url, **kw)

    def request(
        self,
        method: str,
        url: str | URL,
        params: ParamsDataType | None = None,
        data: useragent.Payload = None,
        headers: HeadersDataType | None = None,
        cookies: None = None,
        files: useragent.FilesInput | None = None,
        auth: None = None,
        timeout: float | tuple[float, float] | None = None,
        allow_redirects: bool = True,
        proxies: None = None,
        hooks: None = None,
        stream: bool | None = None,
        verify: bool | str | None = None,
        cert: str | tuple[str, str] | None = None,
        json: Any = None,
    ) -> RequestsResponse:
        """Constructs and sends a HTTP request, returns a HTTP Response object.

        NOTE: Only a subset of these parameters is currently (fully) supported.
        And it's also not

        :param method: method for the new request object.
        :param url: URL for the new request object.
        :param params: (optional) Dictionary or bytes to be sent in the query
            string for the request.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the request.
        :param json: (optional) json to send in the body of the
            HTTP Request.
        :param headers: (optional) Dictionary of HTTP Headers to send with the
            HTTP Request.
        :param cookies: (optional) Dict or CookieJar object to send with the
            HTTP Request.
        :param files: (optional) Dictionary of ``'filename': file-like-objects``
            for multipart encoding upload.
        :param auth: (optional) Auth tuple or callable to enable
            Basic/Digest/Custom HTTP Auth.
        :param timeout: (optional) How long to wait for the server to send
            data before giving up, as a float, or a :ref:`(connect timeout,
            read timeout) <timeouts>` tuple.
        :type timeout: float or tuple
        :param allow_redirects: (optional) Set to True by default.
        :type allow_redirects: bool
        :param proxies: (optional) Dictionary mapping protocol or protocol and
            hostname to the URL of the proxy.
        :param stream: (optional) whether to immediately download the response
            content. Defaults to ``False``.
        :param verify: (optional) Either a boolean, in which case it controls whether we verify
            the server's TLS certificate, or a string, in which case it must be a path
            to a CA bundle to use. Defaults to ``True``. When set to
            ``False``, requests will accept any TLS certificate presented by
            the server, and will ignore hostname mismatches and/or expired
            certificates, which will make your application vulnerable to
            man-in-the-middle (MitM) attacks. Setting verify to ``False``
            may be useful during local development or testing.
        :param cert: (optional) if String, path to ssl client cert file (.pem).
            If Tuple, ('cert', 'key') pair.
        :rtype: CompatResponse
        """
        # only ever used to report which keyword is unsupported, so the loops
        # below share one deliberately wide annotation
        param: Any
        for param in (timeout, cert, verify):
            if param is not None:
                raise ValueError(
                    f"{param} can not be set on a per-request basis. Please configure the UserAgent instead."
                )
        for param in (cookies, proxies, hooks):
            if param is not None:
                raise NotImplementedError(
                    f"{param} is currently unsupported as a keyword argument."
                )
        # auth: per-request value wins; falls back to the session-level
        # auth set on ``Session(...)``; non-BasicAuth/tuple/string values
        # are rejected with a NotImplementedError.
        try:
            request_auth = resolve_auth(auth)
        except NotImplementedError as error:
            raise NotImplementedError(f"per-request auth: {error}") from error
        if request_auth is None:
            request_auth = self._default_auth
        if request_auth is not None:
            # work on a copy, the caller keeps their own headers
            headers = copy_headers(headers)
            headers.setdefault("Authorization", request_auth)

        if json is not None:
            if data:
                raise ValueError("Can send either data or json, not both at once")
            data = jsonlib.dumps(json)
            headers = copy_headers(headers)
            headers["Content-Type"] = "application/json"

        started = time.monotonic()
        with self._translating_errors():
            response = self.urlopen(
                url,
                method=method.upper(),
                headers=headers,
                files=files,
                payload=data or None,
                params=params,
                max_redirects=None if allow_redirects else 0,
            )
            response._elapsed = time.monotonic() - started
            if stream is False:
                # preload the data
                _ = response.content
        # to_string is False on every overload this surface accepts, so the
        # bytes overload of urlopen cannot reach us; response_type is declared
        # as type[CompatResponse] on the base class, but here it is
        # type[RequestsResponse].
        return cast(RequestsResponse, response)

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Raise the errors of sending a request, its redirects and retries
        included, as the requests exceptions."""
        return _raising_translated_errors(None)

    def __init__(self, *args: Any, **kw: Any) -> None:
        """
        requests.Session has no arguments at all. Unfortunately, we're relying way more
        on configuring the Session / UserAgent, while requests focuses more on
        configuring the single requests.
        """
        # session-level auth: a ``BasicAuth`` instance, a 2-tuple, or an
        # already-built Authorization header value. Per-request ``auth=``
        # overrides this; ``auth=None`` (the default) uses it.
        self._default_auth = resolve_auth(kw.pop("auth", None))
        kw.setdefault("max_redirects", 30)
        super().__init__(*args, **kw)
        if self.cookiejar is None:
            self.cookiejar = CookieJar()

    def _verify_status(self, status_code: int, url: str | URL | None = None) -> None:
        # Don't raise, whatever the status is
        pass
