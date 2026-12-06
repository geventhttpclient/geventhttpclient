import binascii
import copy
import errno
import json as jsonlib
import os
import re
import socket
import ssl
import time
import urllib.request
import zlib
from codecs import getincrementaldecoder
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import timedelta
from http.cookiejar import CookieJar
from types import TracebackType
from typing import IO, TYPE_CHECKING, Any, ClassVar, Final, Literal, Never, Self, cast, overload

import brotli
import gevent

from geventhttpclient.client import (
    HTTPClient,
    HTTPClientPool,
    _get_body_position,
    _rewind_body,
    is_idempotent,
)
from geventhttpclient.errors import BadStatusCode as BadStatusCode  # noqa: PLC0414
from geventhttpclient.errors import (
    ContentDecodingError,
    StreamConsumedError,
    TooManyRedirectsError,
    _resolve_deprecated_name,
)
from geventhttpclient.errors import EmptyResponse as EmptyResponse  # noqa: PLC0414
from geventhttpclient.errors import RequestError as RequestError  # noqa: PLC0414
from geventhttpclient.errors import RetriesExceeded as RetriesExceeded  # noqa: PLC0414
from geventhttpclient.errors import UnrewoundBodyError as UnrewoundBodyError  # noqa: PLC0414
from geventhttpclient.errors import (
    UnsupportedRedirectSchemeError as UnsupportedRedirectSchemeError,  # noqa: PLC0414
)
from geventhttpclient.header import (
    Headers,
    HeadersDataType,
    check_header_values,
    copy_headers,
    filter_invalid_fields,
    parse_content_type_charset,
)
from geventhttpclient.http2.response import HTTP2Response, HTTP2SocketResponseBridge
from geventhttpclient.response import HTTPSocketPoolResponse, HTTPSocketResponse
from geventhttpclient.url import URL, ParamsDataType, encode_params, to_key_val_list

# Request payloads are form data (a mapping or a list of 2-tuples), strings,
# bytes, file like objects or iterables of bytes. _make_request normalises form
# data and strings into bytes before the client ever sees them.
Payload = (
    str
    | bytes
    | bytearray
    | memoryview
    | Mapping[str, Any]
    | list[tuple[str, Any]]
    | tuple[tuple[str, Any], ...]
    | IO[bytes]
    | Iterable[bytes]
    | None
)

FilesInput = Mapping[str, Any] | Iterable[tuple[str, Any]]

# The stdlib jar, fed our own urllib.request compatible request and response
# objects, which the stdlib annotations do not accept.
CookieJarLike = CookieJar | None


if TYPE_CHECKING:
    # the deprecated name for type checkers; a module level __getattr__
    # would make every unknown attribute of this module look valid
    ConnectionError = RequestError
else:

    def __getattr__(name: str) -> type[RequestError]:
        return _resolve_deprecated_name(__name__, name)


class CompatRequest(urllib.request.Request):
    """urllib.request.Request compatible request class.
    See also: http://docs.python.org/library/cookielib.html

    Deliberate deviations from the base class: headers is our case-insensitive
    Headers mapping instead of a plain dict, add_unredirected_header merges
    into it so that cookies survive our in-place redirects, header_items reads
    the joined values instead of the raw dict internals, and payload is the
    single body store that data exposes.
    """

    url_split: URL
    original_host: str
    original_origin: tuple[str, str, int | None]
    headers: Headers  # type: ignore[assignment]
    payload: Payload
    # where the payload was when it was sent, if it is a seekable file
    _payload_position: int | None = None
    # the base class allows None until the opener picks a method, ours is final
    method: str

    def __init__(
        self,
        url: str | URL,
        method: str = "GET",
        headers: Headers | None = None,
        payload: Payload = None,
        params: ParamsDataType | None = None,
    ) -> None:
        self.set_url(url, params=params)
        self.original_host = self.url_split.host
        self.original_origin = (
            self.url_split.scheme,
            self.url_split.host,
            self.url_split.port,
        )
        self.method = method.upper()
        # None is accepted for backwards compatibility with callers which never
        # touch the headers. Every path reading them requires a Headers object.
        self.headers = headers  # type: ignore[assignment]
        self.unredirected_hdrs = {}
        self.origin_req_host = self.original_host
        self.unverifiable = False
        self._tunnel_host = None
        self.payload = payload

    @property
    def full_url(self) -> str:
        return self.url

    @full_url.setter
    def full_url(self, url: str) -> None:
        self.set_url(url)

    @property  # type: ignore[override]
    def data(self) -> Payload:
        return self.payload

    @data.setter
    def data(self, value: Payload) -> None:
        self.payload = value

    def set_url(self, url: str | URL, params: ParamsDataType | None = None) -> None:
        if params:
            url = URL(str(url), params=params)
        if isinstance(url, URL):
            self.url = str(url)
            self.url_split = url
        else:
            self.url = url
            self.url_split = URL(url)
        # the base class keeps these as plain attributes, parsed from the URL;
        # host is the netloc there, port and userinfo included, get_host is our
        # own reading and stays without both
        self.type = self.url_split.scheme
        self.host = self.url_split.netloc
        self.selector = self.url_split.request_uri or "/"

    def get_host(self) -> str:
        return self.url_split.host

    def get_type(self) -> str:
        return self.url_split.scheme

    def get_origin_req_host(self) -> str:
        return self.original_host

    def is_unverifiable(self) -> bool:
        """RFC 2965 section 3.3: True once the request has been through a
        redirect. urllib.request marks redirected requests the same way, so
        the stdlib cookie policy treats cookies set along the chain as
        unverifiable - blocked by strict policies, ignored by the
        permissive defaults."""
        return self.unverifiable

    def add_unredirected_header(self, key: str, val: str) -> None:
        # the base class parks these in a dict our client never reads, so they
        # would silently vanish; ours go into the headers proper
        self.headers.add(key, val)

    def header_items(self) -> list[tuple[str, str]]:
        # the base class merges the raw dict internals of Headers, which would
        # leak the lowercased keys and the internal tuples
        return list(self.headers.items())

    def _snapshot(self) -> Self:
        """A copy which is not affected by later redirects."""
        snapshot = copy.copy(self)
        if self.headers is not None:
            snapshot.headers = self.headers.copy()
        return snapshot

    def _should_redirect_as_get(self, code: int) -> bool:
        """Whether a redirect with this status code is followed with GET.

        RFC 9110 section 15.4.4: a 303 is followed with GET, HEAD stays HEAD.
        Sections 15.4.2 and 15.4.3: on a 301 or 302 a user agent may change
        POST to GET for historical reasons; every other method is kept with
        its payload, like on 307 and 308. requests and httpx also turn the
        other methods into GET on a 302; that quirk is not rebuilt.
        """
        if code == 303:
            return self.method != "HEAD"
        return code in (301, 302) and self.method == "POST"

    def _drop_payload(self) -> None:
        """Turn the request into a GET without a payload."""
        self.method = "GET"
        self.payload = None
        for item in ("content-length", "content-type", "content-encoding", "transfer-encoding"):
            self.headers.discard(item)

    def _rewind_payload(self) -> None:
        """A redirect which keeps the method keeps the payload: it is rewound
        so the resent request carries the full body again. After the first
        send the stream sits at its end and the redirected request would ship
        an empty body under the original length, leaving the server waiting
        for bytes that never arrive."""
        if not _rewind_body(self.payload, self._payload_position):
            raise UnrewoundBodyError(
                self.url, "payload cannot be rewound and resent after a redirect"
            )

    def _drop_cookies(self) -> None:
        for item in ("cookie", "cookie2"):
            self.headers.discard(item)

    def redirect(self, code: int, location: str) -> None:
        """Modify the request inplace to point to the new location"""
        new_url = self.url_split.redirect(location)
        # RFC 9110 section 15.4 has the user agent resolve Location within
        # the HTTP context it is already in; a redirect to ftp:, data: or a
        # custom scheme is outside of it. HTTPClient.from_url refuses such a
        # URL as well; this check comes first and keeps the error of a
        # redirect, a RequestError with the URL that redirected.
        if new_url.scheme not in ("http", "https"):
            raise UnsupportedRedirectSchemeError(
                self.url, f"refusing to follow redirect to {new_url.scheme!r} URL"
            )
        self.set_url(new_url)
        if self._should_redirect_as_get(code):
            self._drop_payload()
        else:
            # the method is kept, and with it the payload: rewind what was
            # sent so far, the whole body belongs to the redirected request
            # again
            self._rewind_payload()
        self._drop_cookies()
        if not self._is_same_origin():
            self.headers.discard("authorization")
        # RFC 2965 section 3.3: a request produced by a server redirect is
        # unverifiable from the user's perspective. urllib.request marks
        # redirected requests the same way, and strict cookie policies use
        # the flag to refuse cookies set along the chain. Cookies of the
        # redirecting response itself were extracted before this point and
        # stay verifiable.
        self.unverifiable = True

    def _is_same_origin(self) -> bool:
        """The RFC 6454 origin (scheme, host, port) of the redirect target
        against the origin this request was created with."""
        url = self.url_split
        return (url.scheme, url.host, url.port) == self.original_origin


def _iter_slices(data: bytes, size: int) -> Iterator[bytes]:
    """Iterate over data in slices of size bytes."""
    for start in range(0, len(data), size):
        yield data[start : start + size]


class _CodingDecoder:
    """Undoes one content coding of a body chunk by chunk, RFC 9110 section
    8.4.1: gzip, deflate or br.

    A body without any bytes decodes to nothing, whatever its encoding: HEAD
    and 304 responses describe the encoding of a body which is not sent.
    """

    def __init__(self, content_encoding: str) -> None:
        self.content_encoding = content_encoding
        self._is_started = False
        # the bytes of a deflate body as long as it is undecided whether they
        # are raw deflate data or the zlib format
        self._undecided_deflate: bytes | None = None
        self._zlib: zlib._Decompress | None = None
        self._brotli: Any = None
        if content_encoding == "gzip":
            self._zlib = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif content_encoding == "deflate":
            # RFC 9110 section 8.4.1.2 names the zlib format, but servers also
            # send raw deflate data; that is tried first. A zlib stream fails
            # as raw deflate data before anything is decoded.
            self._zlib = zlib.decompressobj(-zlib.MAX_WBITS)
            self._undecided_deflate = b""
        elif content_encoding == "br":
            self._brotli = brotli.Decompressor()

    def decode(self, data: bytes) -> bytes:
        """Return the decoded bytes of the next chunk of the body."""
        if not data:
            return b""
        self._is_started = True
        if self._brotli is not None:
            return cast(bytes, self._brotli.process(data))
        assert self._zlib is not None
        if self._undecided_deflate is None:
            return self._zlib.decompress(data)
        self._undecided_deflate += data
        try:
            decoded = self._zlib.decompress(data)
        except zlib.error:
            # no raw deflate data: start over in the zlib format
            undecided, self._undecided_deflate = self._undecided_deflate, None
            self._zlib = zlib.decompressobj()
            return self._zlib.decompress(undecided)
        if decoded:
            self._undecided_deflate = None
        return decoded

    def finish(self) -> bytes:
        """Return the rest of the decoded body; raise if the body ended
        before its encoded data did."""
        if not self._is_started:
            return b""
        if self._brotli is not None:
            if not self._brotli.is_finished():
                raise brotli.error("incomplete or truncated stream")
            return b""
        assert self._zlib is not None
        rest = self._zlib.flush()
        if not self._zlib.eof:
            raise zlib.error("incomplete or truncated stream")
        return rest


class _ContentDecoder:
    """Undoes the content codings of a body chunk by chunk, in the reverse
    order of their application, RFC 9110 section 8.4: gzip, deflate and br.

    A body with any other coding, compress included, is passed through as
    received, like requests and httpx do; its Content-Encoding header shows
    that it was not decoded.
    """

    def __init__(
        self, content_codings: list[str], decoding_error: type[ContentDecodingError]
    ) -> None:
        self._decoding_error = decoding_error
        if all(coding in ("gzip", "deflate", "br") for coding in content_codings):
            self._decoders = [_CodingDecoder(coding) for coding in reversed(content_codings)]
        else:
            # one unknown coding leaves the whole list undone: undoing only
            # the known codings around it would give neither the received
            # nor the original body
            self._decoders = []

    def decode(self, data: bytes) -> bytes:
        """Return the decoded bytes of the next chunk of the body."""
        for decoder in self._decoders:
            with self._raising_decoding_error(decoder.content_encoding):
                data = decoder.decode(data)
        return data

    def finish(self) -> bytes:
        """Return the rest of the decoded body; raise if the body ended
        before its encoded data did."""
        rest = b""
        for decoder in self._decoders:
            with self._raising_decoding_error(decoder.content_encoding):
                # the rest of the outer coding is data of the inner one
                rest = decoder.decode(rest) + decoder.finish()
        return rest

    @contextmanager
    def _raising_decoding_error(self, content_encoding: str) -> Iterator[None]:
        """Raise decoding_error, naming the content coding, for an error of
        zlib or brotli."""
        try:
            yield
        except (zlib.error, brotli.error) as error:
            raise self._decoding_error(
                f"The body cannot be decoded from the {content_encoding} content coding: {error}"
            ) from error


_STREAM_CONSUMED_MESSAGE = (
    "The body of this response was already streamed; "
    "to iterate over it more than once, read .content before iterating"
)

# Split a Link header on commas that are not inside angle brackets. requests
# uses the same shortcut; it is good enough for the headers servers actually
# send, where link targets are always bracketed and relation attributes never
# contain commas of their own.
_LINK_HEADER_SPLIT = re.compile(r",\s*<")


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


class CompatResponse:
    """Adapter for urllib3-style responses."""

    __slots__ = (
        "_cached_content",
        "_cached_raw_content",
        "_elapsed",
        "_history",
        "_is_stream_consumed",
        "_request",
        "_response",
        "_sent_request",
        "_started",
        "headers",
    )

    _response: HTTPSocketResponse
    _request: CompatRequest | None
    _sent_request: str | None
    headers: Headers
    _cached_content: bytes
    _cached_raw_content: bytes
    _elapsed: float | None
    # the time.monotonic() when the request of this response was sent
    _started: float | None
    _history: list["CompatResponse"]
    # set once an iterator or .content starts to read the body from the
    # stream; iterators keep nothing of it, as a body may be large
    _is_stream_consumed: bool

    #: The error raised when the body is read from the stream once more; a
    #: surface raises the one of the library it stands in for.
    stream_consumed_error: ClassVar[type[StreamConsumedError]] = StreamConsumedError
    #: The error raised when the body cannot be decoded from its content
    #: coding; a surface raises the one of the library it stands in for.
    content_decoding_error: ClassVar[type[ContentDecodingError]] = ContentDecodingError

    def __init__(
        self,
        ghc_response: HTTPSocketResponse,
        request: CompatRequest | None = None,
        sent_request: str | None = None,
    ) -> None:
        self._response = ghc_response
        self._request = request
        self._sent_request = sent_request
        self.headers = self._response._headers_index
        self._elapsed = None
        self._started = None
        self._history = []
        self._is_stream_consumed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.release()

    @property
    def status_code(self) -> int:
        """HTTP status code as plain integer"""
        return self._response.get_code()

    @property
    def elapsed(self) -> timedelta | None:
        """Time between sending the request and receiving the response
        headers, as measured by the session layer (``None`` when unset)."""
        if self._elapsed is None:
            return None
        return timedelta(seconds=self._elapsed)

    @property
    def history(self) -> list["CompatResponse"]:
        """The responses of the redirect chain that led to this response,
        oldest first (empty when the request was served directly)."""
        return self._history

    def __len__(self) -> int:
        """The content lengths as declared from the headers"""
        # a chunked response declares no length at all; the protocol level check
        # in len() still raises for it, as it always did
        return self._response.length  # type: ignore[return-value]

    def info(self) -> Headers:
        """Adaption to http.client."""
        return self.headers

    @property
    def request(self) -> CompatRequest | None:
        """The request this response answers."""
        return self._request

    @property
    def url(self) -> str:
        """The URL of the request this response answers."""
        return self._request.url  # type: ignore[union-attr]

    def close(self) -> None:
        """Release the connection back to the pool. Alias for :meth:`release`."""
        self.release()

    def _get_charset(self) -> str | None:
        """Return the character set declared in the Content-Type header, if any."""
        content_type = self.headers.get("content-type")
        if not content_type:
            return None
        # multiple Content-Type lines only happen for malformed responses,
        # use the first one and narrow away the list branch mypy would complain
        # about otherwise
        header = content_type if isinstance(content_type, str) else content_type[0]
        return parse_content_type_charset(header)

    def _has_redirect_location(self) -> bool:
        """Return True if this response is a well-formed HTTP redirect that
        :meth:`UserAgent.urlopen` would have followed."""
        return "location" in self.headers and self.status_code in REDIRECT_RESPONSE_CODES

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
        headers_list: list[str] = raw if isinstance(raw, list) else [raw]
        for header in headers_list:
            for link in _parse_link_header(header):
                key = link.get("rel") or link.get("url")
                if key:
                    out[key] = link
        return out

    @property
    def cookies(self) -> CookieJar:
        """The cookies set by this response (its Set-Cookie headers) as a
        fresh ``http.cookiejar.CookieJar``."""
        jar = CookieJar()
        request = self._request
        if request is not None:
            jar.extract_cookies(_CookieJarResponse(self.headers), request)  # type: ignore[arg-type]
        return jar

    def __iter__(self) -> Iterator[bytes]:
        """Iterate over the body with its Content-Encoding undone, block_size
        bytes at a time."""
        return self._iter_decoded(self._response.block_size)

    # _read_body() and readline() are the only accesses to the body stream
    # of the wrapped response; read(), the iterators, .content and the hooks
    # of subclasses, like num_bytes_downloaded of httpx, are built on them.
    # They are the plain file-like stream: they return what is left of the
    # body and never raise StreamConsumedError.

    def read(self, n: int | None = None) -> bytes:
        """Read n bytes from the response body"""
        return self._read_body(n)

    def _read_body(self, n: int | None = None) -> bytes:
        """Read n bytes, or the rest, of the body from the stream."""
        return self._response.read(n)

    def readline(self) -> bytes:
        # the wrapped response defaults to the header delimiter b"\r\n"
        return self._response.readline()

    def release(self) -> None:
        return self._response.release()

    def _consume_stream(self) -> None:
        """Mark the body as read from the stream; raise stream_consumed_error
        if it already was."""
        if self._is_stream_consumed:
            raise self.stream_consumed_error(_STREAM_CONSUMED_MESSAGE)
        self._is_stream_consumed = True

    def _iter_received(self, chunk_size: int) -> Iterator[bytes]:
        """Iterate over the body as received, in chunks of chunk_size bytes,
        without keeping it."""
        self._consume_stream()
        while chunk := self._read_body(chunk_size):
            yield chunk

    def _iter_decoded(self, chunk_size: int) -> Iterator[bytes]:
        """Iterate over the body with its Content-Encoding undone: slices of
        chunk_size bytes of the cached content once it was read, else the body
        decoded chunk by chunk from chunks of chunk_size received bytes,
        without buffering it."""
        try:
            content = self._cached_content
        except AttributeError:
            decoder = _ContentDecoder(self._get_content_codings(), self.content_decoding_error)
            for chunk in self._iter_received(chunk_size):
                if decoded := decoder.decode(chunk):
                    yield decoded
            if rest := decoder.finish():
                yield rest
        else:
            yield from _iter_slices(content, chunk_size)

    def _iter_content_bytes(self, chunk_size: int) -> Iterator[bytes]:
        """Iterate over the body with its Content-Encoding undone, see
        :meth:`_iter_decoded`; a chunk_size below 1 counts as 1."""
        return self._iter_decoded(max(int(chunk_size), 1))

    def _iter_content_decoded(self, chunk_size: int, encoding: str | None) -> Iterator[str]:
        """Iterate over the body with its Content-Encoding undone and decoded
        to str with the charset ``encoding``, utf-8 if it is None.

        An incremental decoder reassembles multibyte characters that straddle
        chunk boundaries, the way requests does; undecodable bytes are
        replaced, also an incomplete character at the end of the body.
        """
        decoder = getincrementaldecoder(encoding or "utf-8")(errors="replace")
        for chunk in self._iter_decoded(max(int(chunk_size), 1)):
            yield decoder.decode(chunk)
        if rest := decoder.decode(b"", final=True):
            yield rest

    def _read_raw_content(self) -> bytes:
        """The rest of the body as received, still content-encoded.

        Read from the stream only once, so a body which fails to decode fails
        again on the next attempt, instead of decoding to empty content. Once
        an iterator has read the body from the stream, this raises
        stream_consumed_error instead of returning what is left of it.
        """
        try:
            return self._cached_raw_content
        except AttributeError:
            self._consume_stream()
            self._cached_raw_content = self._read_body()
            return self._cached_raw_content

    def _decode_raw_content(self, content_codings: list[str]) -> bytes:
        """Return the rest of the body with the content_codings undone."""
        decoder = _ContentDecoder(content_codings, self.content_decoding_error)
        raw_content = self._read_raw_content()
        return decoder.decode(raw_content) + decoder.finish()

    def unzipped(self, gzip: bool = True, br: bool = False) -> bytes:
        if gzip:
            return self._decode_raw_content(["gzip"])
        elif br:
            return self._decode_raw_content(["br"])
        else:
            return self._decode_raw_content(["deflate"])

    @property
    def content(self) -> bytes:
        """Unzips if necessary and buffers the received body. Careful with large files!

        Read before any iteration, the content is kept and the iterators
        serve it as often as they are called; after an iteration this raises
        stream_consumed_error, as the iterators keep nothing of the body.
        """
        try:
            return self._cached_content
        except AttributeError:
            self._cached_content = self._content()
            return self._cached_content

    def _get_content_codings(self) -> list[str]:
        """Return the content codings of the body in the order they were
        applied, from all Content-Encoding header lines, without identity,
        RFC 9110 section 8.4."""
        return [
            coding
            for value in self.headers.getlist("content-encoding")
            for coding in (item.strip().lower() for item in value.split(","))
            if coding not in ("", "identity")
        ]

    def _content(self) -> bytes:
        ret = self._decode_raw_content(self._get_content_codings())
        self.release()
        # the decoded content supersedes the raw body
        del self._cached_raw_content
        return ret

    @property
    def text(self) -> bytes | str:
        """Decoded body for text content types, raw bytes otherwise. Unlike
        requests.Response.text this does not decode non-text responses, to
        avoid mangling binary payloads."""
        if not self.content:
            return ""

        try:
            content_type = self.headers.getlist("content-type")[0]
        except IndexError:
            # No content-type header set, let's hope for the best
            return self.content.decode()

        if content_type.lower().startswith("text"):
            codec = parse_content_type_charset(content_type) or "utf-8"
            return self.content.decode(codec)
        return self.content

    def json(self, **kw: Any) -> Any:
        """Decode the body as JSON, passing ``**kw`` on to ``json.loads``
        (object_hook, parse_float, ...).

        Reads the decoded and cached ``self.content``, not the raw stream.
        ``json.loads`` auto-detects UTF-8/16/32, a charset declared in the
        Content-Type is not applied.
        """
        return jsonlib.loads(self.content, **kw)

    # the stuff only for urllib3

    @property
    def status(self) -> str:
        """HTTP status for urllib3"""
        return str(self.status_code)

    @property
    def data(self) -> bytes:
        """Content for urllib3"""
        return self.content

    @property
    def stream(self) -> HTTPSocketResponse:
        """Readable stream for urllib3"""
        return self._response

    def isclosed(self) -> bool:
        """Closed status for urllib3"""
        return self._response.message_complete


# Status codes whose Location header the client follows. Same set requests
# calls a redirect, and the default for UserAgent.redirect_response_codes.
REDIRECT_RESPONSE_CODES: Final[frozenset[int]] = frozenset([301, 302, 303, 307, 308])

# Subset of REDIRECT_RESPONSE_CODES whose Location header marks a permanent
# move rather than a temporary one. Used by the requests-style surface for
# Response.is_permanent_redirect.
PERMANENT_REDIRECT_RESPONSE_CODES: Final[frozenset[int]] = frozenset([301, 308])


class UserAgent:
    response_type: ClassVar[type[CompatResponse]] = CompatResponse
    request_type: ClassVar[type[CompatRequest]] = CompatRequest
    valid_response_codes: ClassVar[frozenset[int]] = frozenset([200, 206, 301, 302, 303, 307, 308])
    redirect_response_codes: ClassVar[frozenset[int]] = REDIRECT_RESPONSE_CODES

    #: How a header whose value is ``None`` is handled: dropped (the
    #: requests-like surface, like ``requests``) or rejected with a
    #: TypeError (the httpx-like surface, like ``httpx``).
    drop_none_headers: ClassVar[bool] = False
    #: Whether a response whose status code is not in valid_response_codes
    #: raises BadStatusCode; the requests-like and httpx-like surfaces return
    #: every response, like ``requests`` and ``httpx``.
    verify_status_codes: ClassVar[bool] = True
    #: Whether the agent keeps cookies in a CookieJar of its own when no
    #: cookiejar is given, like ``requests`` and ``httpx``.
    keep_cookies: ClassVar[bool] = False

    max_redirects: int
    max_retries: int
    retry_delay: float
    default_headers: Headers
    cookiejar: CookieJarLike
    clientpool: HTTPClientPool

    def __init__(
        self,
        max_redirects: int = 3,
        max_retries: int = 3,
        retry_delay: float = 0,
        cookiejar: CookieJarLike = None,
        headers: HeadersDataType | None = None,
        *,
        insecure: bool = False,
        http2: bool = False,
        **kw: Any,
    ) -> None:
        self.max_redirects = int(max_redirects)
        self.max_retries = int(max_retries)
        self.retry_delay = retry_delay
        self._set_default_headers(headers)
        if cookiejar is None and self.keep_cookies:
            cookiejar = CookieJar()
        self.cookiejar = cookiejar
        # Forward the explicit args so HTTPClient / HTTPClientPool pick
        # them up; previously only ``**kw`` carried them, which made
        # ``insecure=True`` silently drop on the floor if the caller
        # did not also set the other kwargs. Higher-level clients
        # (``Session``, ``httpx.Client``) translate their own
        # ``follow_redirects=False`` into ``max_redirects=0`` on
        # this constructor.
        if insecure:
            kw["insecure"] = True
        # the default headers are sent from here only, so that a None in the
        # headers of the agent or of a request leaves them out
        kw["headers"] = dict.fromkeys(HTTPClient.DEFAULT_HEADERS)
        # httpx-style opt-in switch: when set, the HTTPClientPool
        # creates HTTPClient instances with ``http2=True``.
        # The default stays HTTP/1.1.
        self.http2 = http2
        self.clientpool = HTTPClientPool(http2=http2, **kw)

    def _set_default_headers(self, headers: HeadersDataType | None) -> None:
        """Set the headers sent with every request: the default headers of
        HTTPClient updated with headers."""
        self.default_headers = HTTPClient.DEFAULT_HEADERS.copy()
        if headers:
            self.default_headers.update(headers)
            if self.drop_none_headers:
                # requests semantics: leave out the headers whose value is
                # None
                self.default_headers = filter_invalid_fields(self.default_headers)
            else:
                check_header_values(self.default_headers)

    def close(self) -> None:
        self.clientpool.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def _prepare_retry(self, request: CompatRequest, payload_started: bool) -> bool:
        """Rewind the payload of a failed request for one more attempt. Returns
        False if the request must not or cannot be sent again.

        RFC 9110 section 9.2.2: a request with a non-idempotent method is not
        retried automatically. A request is sent again only with its whole
        payload.
        """
        return is_idempotent(request.method) and (
            not payload_started or _rewind_body(request.payload, request._payload_position)
        )

    def _verify_status(self, status_code: int, url: str | URL | None = None) -> None:
        """Hook for subclassing"""
        if self.verify_status_codes and status_code not in self.valid_response_codes:
            raise BadStatusCode(url, code=status_code)

    def _handle_error(self, e: BaseException, url: str | URL | None = None) -> BaseException:
        """Hook for subclassing. Raise the error to interrupt further retrying,
        return it to continue retries and save the error, when retries
        exceed the limit.
        Temporary errors should be swallowed here for automatic retries.
        A gevent.Timeout is the deadline of the caller and is raised.
        """
        if (
            isinstance(e, socket.timeout)
            or (
                isinstance(e, socket.error)
                and e.errno
                in {
                    errno.ETIMEDOUT,
                    errno.ENOLINK,
                    errno.ENOENT,
                    errno.EPIPE,
                }
            )
            or (isinstance(e, ssl.SSLError) and "read operation timed out" in str(e))
            or isinstance(e, EmptyResponse)
        ):
            return e
        raise e.with_traceback(e.__traceback__)

    def _handle_retries_exceeded(
        self, url: str | URL, last_error: BaseException | None = None
    ) -> Never:
        """Hook for subclassing"""
        raise RetriesExceeded(url, self.max_retries, original=last_error)

    @overload
    def urlopen(
        self,
        url: str | URL,
        method: str = "GET",
        headers: HeadersDataType | None = None,
        payload: Payload = None,
        to_string: Literal[False] = False,
        debug_stream: IO[str] | None = None,
        params: ParamsDataType | None = None,
        max_retries: int | None = None,
        max_redirects: int | None = None,
        files: FilesInput | None = None,
        **kw: Any,
    ) -> CompatResponse: ...

    @overload
    def urlopen(
        self,
        url: str | URL,
        method: str = "GET",
        headers: HeadersDataType | None = None,
        payload: Payload = None,
        to_string: Literal[True] = True,
        debug_stream: IO[str] | None = None,
        params: ParamsDataType | None = None,
        max_retries: int | None = None,
        max_redirects: int | None = None,
        files: FilesInput | None = None,
        **kw: Any,
    ) -> bytes: ...

    def urlopen(
        self,
        url: str | URL,
        method: str = "GET",
        headers: HeadersDataType | None = None,
        payload: Payload = None,
        to_string: bool = False,
        debug_stream: IO[str] | None = None,
        params: ParamsDataType | None = None,
        max_retries: int | None = None,
        max_redirects: int | None = None,
        files: FilesInput | None = None,
        **kw: Any,
    ) -> CompatResponse | bytes:
        """Open a URL, do retries and redirects and verify the status code"""
        # POST or GET parameters can be passed in **kw
        req_headers = self.default_headers.copy()
        if headers:
            req_headers.update(headers)
            if self.drop_none_headers:
                # requests semantics: a header whose value is None is not
                # sent, and it also removes the default header of the same
                # name
                req_headers = filter_invalid_fields(req_headers)
            else:
                check_header_values(req_headers)
        if kw:
            if method.upper() == "POST":
                if payload is None:
                    payload = kw
                elif isinstance(payload, dict):
                    payload.update(kw)
            else:
                if params is None:
                    params = kw
                elif isinstance(params, dict):
                    params.update(kw)
        req = _make_request(
            url,
            method,
            headers=req_headers,
            payload=payload,
            params=params,
            files=files,
            request_type=self.request_type,
        )
        max_retries = int(max_retries) if max_retries is not None else self.max_retries
        max_redirects = int(max_redirects) if max_redirects is not None else self.max_redirects
        history: list[CompatResponse] = []

        last_error: BaseException | None = None
        payload_started = False
        for retry in range(max_retries + 1):
            if retry > 0:
                if not self._prepare_retry(req, payload_started):
                    return self._handle_retries_exceeded(url, last_error=last_error)
                if self.retry_delay:
                    gevent.sleep(self.retry_delay)
            for _ in range(max_redirects + 1):
                if self.cookiejar is not None:
                    self.cookiejar.add_cookie_header(req)

                req._payload_position = _get_body_position(req.payload)
                payload_started = True
                try:
                    started = time.monotonic()
                    resp = self._urlopen(req)
                    resp._started = started
                    resp._elapsed = time.monotonic() - started
                except gevent.GreenletExit:
                    raise
                except BaseException as e:  # noqa: BLE001
                    e.request = req  # type: ignore[attr-defined]
                    last_error = self._handle_error(e, url=req.url)
                    # _handle_error returning means it wants this retried
                    payload_started = getattr(e, "body_started", True)
                    break  # Continue with next retry

                # We received a response
                payload_started = resp._response._body_started
                if debug_stream is not None:
                    debug_stream.write(
                        self._conversation_str(req.url, resp, payload=req.payload) + "\n\n"
                    )

                if self.cookiejar is not None:
                    self.cookiejar.extract_cookies(resp, req)  # type: ignore[arg-type]

                try:
                    self._verify_status(resp.status_code, url=req.url)
                except Exception as e:  # noqa: BLE001
                    # Basic transmission successful, but not the wished result
                    # Let's collect some debug info
                    e.response = resp  # type: ignore[attr-defined]
                    e.request = req  # type: ignore[attr-defined]
                    e.http_log = self._conversation_str(req.url, resp, payload=req.payload)  # type: ignore[attr-defined]
                    resp.release()
                    last_error = self._handle_error(e, url=req.url)
                    break  # Continue with next retry

                redirection = resp.headers.get("location")
                if not isinstance(redirection, str):
                    redirection = None
                if (
                    max_redirects > 0
                    and resp.status_code in self.redirect_response_codes
                    and redirection
                ):
                    # the redirect below modifies the request in place, the
                    # response keeps the request it belongs to
                    resp._request = req._snapshot()
                    history.append(resp)
                    resp.release()
                    try:
                        req.redirect(resp.status_code, redirection)
                        continue
                    except Exception as e:  # noqa: BLE001
                        last_error = self._handle_error(e, url=req.url)
                        break

                if not to_string:
                    resp._history = history
                    return resp
                else:
                    # to_string added as parameter, to handle empty response
                    # bodies as error and continue retries automatically
                    try:
                        ret = resp.content
                    except Exception as e:  # noqa: BLE001
                        last_error = self._handle_error(e, url=req.url)
                        break
                    else:
                        if not ret:
                            last_error = self._handle_error(
                                EmptyResponse(url, "Empty response body received"), url=req.url
                            )
                            break
                        else:
                            return ret
            else:
                e = TooManyRedirectsError(url, f"Redirection limit reached ({max_redirects})")  # type: ignore[misc]
                # the last redirect response, which the limit refused to follow
                e.response = resp  # type: ignore[attr-defined,misc]
                last_error = self._handle_error(e, url=url)  # type: ignore[misc]
        return self._handle_retries_exceeded(url, last_error=last_error)

    def _send_request(
        self,
        method: str,
        url: str | URL,
        *,
        params: ParamsDataType | None,
        payload: Payload,
        json: Any,
        headers: HeadersDataType | None,
        files: FilesInput | None,
        auth_header: str | None,
        follow_redirects: bool,
    ) -> CompatResponse:
        """Send a request of the requests-like and httpx-like surfaces and
        return its response with the body unread.

        A json value other than None is the body, sent with Content-Type
        application/json; auth_header replaces an Authorization header, like
        in requests and httpx. An empty payload sends no body. The errors of
        sending are raised through :meth:`_translating_errors`. The elapsed
        time of the response runs from the send, over redirects and retries.
        """
        if json is not None:
            payload = jsonlib.dumps(json)
            headers = copy_headers(headers)
            headers["Content-Type"] = "application/json"
        if auth_header is not None:
            # work on a copy, the caller keeps their own headers
            headers = copy_headers(headers)
            headers["Authorization"] = auth_header
        started = time.monotonic()
        with self._translating_errors():
            response = self.urlopen(
                url,
                method=method.upper(),
                headers=headers,
                files=files,
                payload=payload or None,
                params=params,
                max_redirects=None if follow_redirects else 0,
            )
        response._elapsed = time.monotonic() - started
        return response

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Return the context that raises the errors of sending a request, its
        redirects and retries included, as the exceptions of the surface; a
        UserAgent raises them as they are."""
        return nullcontext()

    def _urlopen(self, request: CompatRequest) -> CompatResponse:
        client = self.clientpool.get_client(request.url_split)
        # httpx-style auto-fallback (review_http2_3.md H1 + Phase 6):
        # the user opted into ``http2=True`` on the client, so
        # we route through ``_urlopen_h2`` whenever the request uses
        # TLS. The h2 path performs its own ALPN-aware fallback to
        # HTTP/1.1 when the peer did not negotiate ``h2``; no
        # per-request ``version`` knob is exposed here.
        if client.http2 and client.ssl:
            return self._urlopen_h2(request, client)
        resp = client.request(
            request.method,
            request.url_split.quoted_uri,
            # _make_request already normalised mappings and strings into bytes
            body=request.payload,  # type: ignore[arg-type]
            headers=request.headers,
        )
        return self.response_type(resp, request=request, sent_request=resp._sent_request)

    def _urlopen_h2(
        self,
        request: CompatRequest,
        client: HTTPClient,
    ) -> CompatResponse:
        """HTTP/2 path. Synchronous; uses ``HTTPClient.request_h2``.

        The h2 session lives inside ``HTTP2ConnectionPool`` so redirects
        reuse the same multiplexed connection when they target the
        same origin. Cross-origin redirects fall through to the
        HTTPClientPool and create a new h2 session.

        ``version`` controls ALPN dispatch: ``"auto"`` falls back to
        HTTP/1.1 if the peer did not negotiate ``h2``; ``"2"`` forces
        HTTP/2 and raises otherwise; ``"1.1"`` short-circuits to the
        HTTP/1.1 path before opening an h2 session.
        """
        payload = request.payload
        # Match the HTTP/1.1 path's payload normalisation in
        # :func:`_make_request`: ``str`` and ``dict`` are converted to
        # ``bytes`` (with a matching Content-Type header the caller
        # already set via ``_make_request``). Iterables are buffered
        # into a single ``bytes`` so the h2 client sends a single
        # DATA frame instead of a stream (review_http2_3.md H1).
        body: bytes | None = None
        if isinstance(payload, (bytes, bytearray, memoryview)):
            body = bytes(payload)
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        elif isinstance(payload, (Mapping, list, tuple)):
            # form data, encoded like in :func:`_make_request`
            body = cast(str, encode_params(payload)).encode()
        elif isinstance(payload, Iterable):
            buf = bytearray()
            for chunk in payload:
                if isinstance(chunk, str):
                    buf.extend(chunk.encode("utf-8"))
                else:
                    buf.extend(chunk)
            body = bytes(buf)
        elif payload is not None and hasattr(payload, "read"):
            body = payload.read()
        # Per-request timeout (review_http2_3.md H2): default to the
        # connection pool's network_timeout when the request did not
        # set one explicitly. Without a deadline, ``request_h2``'s
        # pump loop waits forever for a response that never comes.
        timeout = getattr(request, "timeout", None)
        if timeout is None:
            timeout = client._connection_pool.network_timeout
        result = client.request_h2(
            request.method,
            request.url_split.quoted_uri,
            body=body,
            headers=request.headers,
            timeout=timeout,
        )
        # ``request_h2`` returns either an ``HTTP2ResponseHandle`` (the
        # h2 path) or an ``HTTPSocketPoolResponse`` (auto-fallback
        # when the peer chose http/1.1 in the ALPN handshake).
        if isinstance(result, HTTPSocketPoolResponse):
            return self.response_type(
                result,
                request=request,
                sent_request=result._sent_request,
            )
        h2_resp = HTTP2Response(result)
        # The h2 path never sees the raw request head (the framing is
        # internal to ngh2); the bridge carries a synthesised
        # request line so ``_conversation_str`` debug output works.
        bridge = HTTP2SocketResponseBridge(
            h2_resp,
            sent_request=(f"{request.method} {request.url_split.quoted_uri} HTTP/2.0\r\n"),
        )
        return self.response_type(bridge, request=request)  # type: ignore[arg-type]

    @classmethod
    def _conversation_str(
        cls,
        url: str,
        resp: CompatResponse,
        payload: Payload = None,
        encoding: str = "utf-8",
    ) -> str:
        header_str = "\n".join(f"{key}: {val}" for key, val in resp.headers.items())
        ret = "REQUEST: " + url + "\n" + resp._sent_request  # type: ignore[operator]
        if payload:
            if isinstance(payload, bytes):
                try:
                    ret += payload.decode(encoding) + "\n\n"
                except UnicodeDecodeError:
                    ret += "UnicodeDecodeError" + "\n\n"
            elif isinstance(payload, str):
                ret += payload + "\n\n"
        try:
            body = resp.content.decode(encoding, errors="replace")
        except ContentDecodingError as e:
            # a broken content coding must not hide the error this text is
            # collected for
            body = f"{type(e).__name__}: {e}"
        ret += (
            "RESPONSE: "
            + resp._response.version
            + " "
            + str(resp.status_code)
            + "\n"
            + header_str
            + "\n\n"
            + body
        )
        return ret

    def download(
        self,
        url: str | URL,
        fpath: str | os.PathLike[str],
        chunk_size: int = 16 * 1024,
        resume: bool = False,
        **kw: Any,
    ) -> CompatResponse:
        kw.pop("to_string", None)
        headers = kw.pop("headers", {})
        headers["Connection"] = "Keep-Alive"
        offset = os.path.getsize(fpath) if resume and os.path.isfile(fpath) else 0

        for _ in range(self.max_retries + 1):
            if offset:
                headers["Range"] = f"bytes={offset}-"
                resp = self.urlopen(url, headers=headers, **kw)
                cr = resp.headers.get("Content-Range")
                if (
                    resp.status_code != 206
                    or not cr
                    or not cr.startswith("bytes")
                    or not cr.split(None, 1)[1].startswith(str(offset))
                ):
                    resp.release()
                    offset = 0
            if not offset:
                if "Range" in headers:
                    del headers["Range"]
                resp = self.urlopen(url, headers=headers, **kw)

            with open(fpath, "ab" if offset else "wb") as f:
                if offset:
                    # a failed attempt may have written beyond the offset
                    f.seek(offset)
                    f.truncate()
                try:
                    data = resp._read_body(chunk_size)
                    with resp:
                        while data:
                            f.write(data)
                            data = resp._read_body(chunk_size)
                except BaseException as e:  # noqa: BLE001
                    last_error = self._handle_error(e, url=url)
                    if resp.headers.get("accept-ranges") == "bytes":
                        # Only if this header is set, we can fall back to partial download
                        offset = f.tell()
                    continue
            # All done, break outer loop
            break
        else:
            self._handle_retries_exceeded(url, last_error=last_error)
        return cast(CompatResponse, resp)

    def _make_request(self, *args: Any, **kw: Any) -> CompatRequest:
        """Build a request for this agent, without sending it.

        The work happens in the module level :func:`_make_request`, which takes
        the very same arguments; this method only adds the request_type of the
        agent it is called on.  Packages built on top of us create requests
        through here, so these arguments have to keep working.
        """
        kw.setdefault("request_type", self.request_type)
        return _make_request(*args, **kw)


def _make_request(
    url: str | URL,
    method: str = "GET",
    headers: Headers | None = None,
    payload: Payload = None,
    params: ParamsDataType | None = None,
    files: FilesInput | None = None,
    request_type: type[CompatRequest] = CompatRequest,
) -> CompatRequest:
    # callers that have no headers at all pass None
    if headers is None:
        headers = Headers()

    # Adjust headers depending on payload content
    content_type = headers.get("content-type")
    if files:
        payload, content_type = _encode_multipart_formdata(files, payload)
        headers["content-type"] = content_type
        headers["content-length"] = str(len(payload))
    elif payload:
        if isinstance(payload, (Mapping, list, tuple)):
            # form data, like in requests: a mapping or a list of 2-tuples
            if not content_type:
                headers["content-type"] = "application/x-www-form-urlencoded; charset=utf-8"
            payload = cast(str, encode_params(payload)).encode()
            headers["content-length"] = str(len(payload))
        elif not content_type and isinstance(payload, str):
            headers["content-type"] = "text/plain; charset=utf-8"
            payload = payload.encode()
            headers["content-length"] = str(len(payload))
        elif not content_type:
            headers["content-type"] = "application/octet-stream"

    return request_type(url, method=method, headers=headers, payload=payload, params=params)


def _guess_filename(file: Any) -> str | None:  # type: ignore[return]
    """Tries to guess the filename of the given object."""
    name = getattr(file, "name", None)
    if not name or not isinstance(name, (str, bytes)):
        return  # type: ignore[return-value]
    if isinstance(name, bytes):
        name = name.decode()
    if name[0] != "<" and name[-1] != ">":
        return os.path.basename(name)


def _quote_param(value: Any) -> str:
    """Quote a Content-Disposition parameter value (HTML5 style)."""
    return str(value).replace('"', "%22")


def _multipart_part(
    boundary: bytes,
    name: str,
    data: str | bytes | bytearray,
    filename: str | None = None,
    content_type: str | None = None,
    extra_headers: HeadersDataType | None = None,
) -> bytes:
    """Render a single multipart/form-data part."""
    disposition = f'Content-Disposition: form-data; name="{_quote_param(name)}"'
    if filename is not None:
        disposition += f'; filename="{_quote_param(filename)}"'
    lines = [disposition.encode()]
    if content_type is not None:
        lines.append(f"Content-Type: {content_type}".encode())
    for key, value in to_key_val_list(extra_headers or {}):
        lines.append(f"{key}: {value}".encode())
    if isinstance(data, str):
        data = data.encode("utf-8")
    return b"".join(
        (b"--", boundary, b"\r\n", b"\r\n".join(lines), b"\r\n\r\n", bytes(data), b"\r\n")
    )


def _encode_multipart_formdata(
    files: FilesInput,
    data: Payload,
) -> tuple[bytes, str]:
    """
    Build the body for a multipart/form-data request.

    Will successfully encode files when passed as a dict or a list of
    tuples. Order is retained if data is a list of tuples but arbitrary
    if parameters are supplied as a dict.

    The tuples may be
    2-tuples (filename, fileobj),
    3-tuples (filename, fileobj, contentype),
    4-tuples (filename, fileobj, contentype, custom_headers) or
    5-tuples (filename, fileobj, contentype, custom_headers, custom boundary).

    example:
    files = {'file': ('report.xls', body, 'application/vnd.ms-excel', {'Expires': '0'}, 'custom_boundary')}

    """

    if not files:
        raise ValueError("Files must be provided.")
    elif isinstance(data, (str, bytes)):
        raise ValueError("Data must not be a string.")

    file_items = to_key_val_list(files or {})
    # a custom boundary can be given in the 5-tuple form of a file
    boundary = next(
        (item[4] for _, item in file_items if isinstance(item, (tuple, list)) and len(item) >= 5),
        None,
    )
    if boundary is None:
        boundary = binascii.hexlify(os.urandom(16)).decode("ascii")
    boundary_bytes = boundary.encode("ascii")

    parts = []
    # str and bytes payloads are rejected above, everything usable here is a
    # mapping or a list of tuples; the remaining payload kinds fail in the loop
    for field, val in to_key_val_list(data or {}):  # type: ignore[arg-type]
        if isinstance(val, (str, bytes)) or not hasattr(val, "__iter__"):
            val = [val]
        for v in val:
            if v is not None:
                if isinstance(field, bytes):
                    field = field.decode("utf-8")
                if not isinstance(v, bytes):
                    v = str(v)
                parts.append(_multipart_part(boundary_bytes, field, v))

    for k, v in file_items:
        # support for explicit filename
        ft = None
        fh = None
        if isinstance(v, (tuple, list)):
            if len(v) == 2:
                fn, fp = v
            elif len(v) == 3:
                fn, fp, ft = v
            elif len(v) == 4:
                fn, fp, ft, fh = v
            else:
                # strict unpacking keeps the ValueError for wrong lengths;
                # the boundary was already determined above and must not change
                fn, fp, ft, fh, _ = v
        else:
            fn = _guess_filename(v) or k
            fp = v

        if isinstance(fp, (str, bytes, bytearray)):
            fdata = fp
        elif hasattr(fp, "read"):
            fdata = fp.read()
        elif fp is None:
            continue
        else:
            fdata = fp

        name = k.decode("utf-8") if isinstance(k, bytes) else k
        parts.append(
            _multipart_part(
                boundary_bytes, name, fdata, filename=fn, content_type=ft, extra_headers=fh
            )
        )

    body = b"".join(parts) + b"--%s--\r\n" % boundary_bytes
    content_type = f"multipart/form-data; boundary={boundary}"

    return body, content_type
