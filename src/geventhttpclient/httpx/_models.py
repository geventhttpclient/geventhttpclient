"""The Response of the httpx module."""

from __future__ import annotations

import codecs
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, nullcontext
from datetime import timedelta
from typing import Any, TypeVar

from geventhttpclient.httpx._exceptions import (
    _ENGINE_ERRORS,
    DecodingError,
    HTTPStatusError,
    StreamConsumed,
    _raise_translated,
)
from geventhttpclient.httpx._status_codes import codes
from geventhttpclient.response import HTTPSocketResponse
from geventhttpclient.useragent import (
    PERMANENT_REDIRECT_RESPONSE_CODES,
    CompatRequest,
    CompatResponse,
    Payload,
)


class _RequestWithBody(CompatRequest):
    """The request of an httpx response, with the ``body`` it had when the
    httpx surface was built on the requests surface."""

    @property
    def body(self) -> Payload:
        return self.payload


class Response(CompatResponse):
    """httpx-flavored response: status predicates, httpx iterators and
    an httpx-style ``raise_for_status``.

    Unlike in httpx, there is no ``next_request``: the client cannot send a
    request built in advance, and the engine builds the request of a redirect
    only when it follows it.
    """

    _num_bytes_downloaded = 0
    # the encoding set by the caller, which wins over the Content-Type header
    _set_encoding: str | None = None
    _text: str
    stream_consumed_error = StreamConsumed
    content_decoding_error = DecodingError

    #: True once the response is closed, which reading the body to its end
    #: does too, like in httpx.
    is_closed = False
    #: The encoding of the text when the Content-Type header names none that
    #: Python knows: a codec name, or a function that returns one for the
    #: content, like in httpx.
    default_encoding: str | Callable[[bytes], str] = "utf-8"
    #: What the transport of httpx reports about the response and the engine
    #: knows too: ``http_version`` and ``reason_phrase`` as bytes; there is no
    #: ``network_stream``.
    extensions: dict[str, Any]
    # the seconds from sending the request until the response was closed
    _elapsed_until_closed: float | None = None

    def __init__(
        self,
        ghc_response: HTTPSocketResponse,
        request: CompatRequest | None = None,
        sent_request: str | None = None,
    ) -> None:
        super().__init__(ghc_response, request, sent_request)
        # the parser decodes the reason phrase as latin-1, which encodes back
        # to the bytes received
        self.extensions = {
            "http_version": self.http_version.encode("ascii"),
            "reason_phrase": self.reason_phrase.encode("latin-1"),
        }

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Raise the errors of a body access as they are: _read_body() and
        readline(), which every body access goes through, translate them."""
        return nullcontext()

    # The names of requests.Response this response had when the httpx surface
    # was built on the requests surface.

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
    def is_permanent_redirect(self) -> bool:
        """True if this Response is one of the permanent redirect codes (301 or 308)."""
        return "location" in self.headers and self.status_code in PERMANENT_REDIRECT_RESPONSE_CODES

    @property
    def raw(self) -> HTTPSocketResponse:
        return self.stream

    def iter_content(
        self,
        chunk_size: int = 1,
        decode_unicode: bool = False,
    ) -> Iterator[bytes | str]:
        """Iterate over the body in chunks of ``chunk_size`` bytes, like
        ``requests.Response.iter_content``; with ``decode_unicode=True``
        decoded with :attr:`encoding`."""
        if decode_unicode:
            return self._iter_content_decoded(chunk_size, self.encoding)
        return self._iter_content_bytes(chunk_size)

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
        return self._has_redirect_location()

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
        return self._get_charset()

    @property
    def encoding(self) -> str:
        """The encoding of ``.text`` and the text iterators: the one set on
        the response, else the charset of the Content-Type header if Python
        knows it, else :attr:`default_encoding`, like httpx; a function there
        is applied once the content is read, before that it is utf-8."""
        if self._set_encoding is not None:
            return self._set_encoding
        charset = self.charset_encoding
        if charset is not None and _is_known_encoding(charset):
            return charset
        if isinstance(self.default_encoding, str):
            return self.default_encoding
        if hasattr(self, "_cached_content"):
            return self.default_encoding(self._cached_content)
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

    @property
    def is_stream_consumed(self) -> bool:
        """True once the body was read from the stream, by ``read()``,
        ``.content`` or an iterator, like in httpx."""
        return self._is_stream_consumed

    @property
    def elapsed(self) -> timedelta:
        """The time from sending the request until the response was closed,
        which reading the body to its end does too, like in httpx.

        Like in httpx, this raises RuntimeError before the response is closed.
        """
        if self._elapsed_until_closed is None:
            raise RuntimeError(
                "'.elapsed' may only be accessed after the response has been read or closed."
            )
        return timedelta(seconds=self._elapsed_until_closed)

    def release(self) -> None:
        """Release the connection and mark the response closed, like closing
        a response in httpx; the first call takes the time of
        :attr:`elapsed`."""
        if not self.is_closed:
            self.is_closed = True
            if self._started is not None:
                self._elapsed_until_closed = time.monotonic() - self._started
        super().release()

    # every body access goes through _read_body() or readline(), so counting
    # and translating the errors there covers read(), .content and all
    # iterators; the count is in received (still encoded) bytes like httpx.
    # Like in httpx, reading the body to its end closes the response.

    def _read_body(self, n: int | None = None) -> bytes:
        try:
            data = super()._read_body(n)
        except _ENGINE_ERRORS as error:
            _raise_translated(error, self.request, is_body_access=True)
        self._num_bytes_downloaded += len(data)
        if n is None or not data:
            self.release()
        return data

    def readline(self) -> bytes:
        try:
            data = super().readline()
        except _ENGINE_ERRORS as error:
            _raise_translated(error, self.request, is_body_access=True)
        self._num_bytes_downloaded += len(data)
        if not data:
            self.release()
        return data

    def read(self) -> bytes:  # type: ignore[override]  # httpx reads the whole body
        """Read the whole body with its Content-Encoding undone and return
        it; it is kept, so read() can be called again, like in httpx."""
        return self.content

    def _get_chunk_size(self, chunk_size: int | None) -> int:
        """Return chunk_size, or the block size of the connection for None."""
        return self._response.block_size if chunk_size is None else chunk_size

    def iter_bytes(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """Iterate over the body with its Content-Encoding undone, in chunks
        of chunk_size bytes but the last, like httpx; :meth:`iter_raw`
        iterates over the bytes as received."""
        chunks = self._iter_content_bytes(self._get_chunk_size(chunk_size))
        return _iter_rechunked(chunks, chunk_size)

    def iter_raw(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """Iterate over the raw received bytes, exactly as they arrived.

        Like in httpx, this raises StreamConsumed once the body was read from
        the stream, also by ``.content``.
        """
        return self._iter_received(max(self._get_chunk_size(chunk_size), 1))

    def iter_text(self, chunk_size: int | None = None) -> Iterator[str]:
        """Iterate over the body decoded with :attr:`encoding`, in chunks of
        chunk_size characters but the last, like httpx."""
        chunks = self._iter_content_decoded(self._get_chunk_size(chunk_size), self.encoding)
        return _iter_rechunked(chunks, chunk_size)

    def iter_lines(self) -> Iterator[str]:
        """Iterate over the lines of the body decoded with :attr:`encoding`,
        without their line breaks, split like ``str.splitlines``, like httpx."""
        return _iter_split_lines(self.iter_text())

    def raise_for_status(self) -> Response:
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


_Chunk = TypeVar("_Chunk", bytes, str)


def _iter_rechunked(chunks: Iterable[_Chunk], chunk_size: int | None) -> Iterator[_Chunk]:
    """Iterate over the joined chunks in chunks of chunk_size, the last one
    shorter, like the ByteChunker and TextChunker of httpx; for None, over the
    chunks that are not empty."""
    if chunk_size is None:
        yield from filter(None, chunks)
        return
    chunk_size = max(chunk_size, 1)
    pending: list[_Chunk] = []  # the chunks not yielded yet
    pending_size = 0
    for chunk in chunks:
        pending.append(chunk)
        pending_size += len(chunk)
        if pending_size >= chunk_size:
            joined = chunk[:0].join(pending)
            end = pending_size - pending_size % chunk_size
            for start in range(0, end, chunk_size):
                yield joined[start : start + chunk_size]
            pending = [joined[end:]]
            pending_size -= end
    if pending_size:
        yield pending[0][:0].join(pending)


# the line breaks of str.splitlines
_LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def _iter_split_lines(texts: Iterable[str]) -> Iterator[str]:
    r"""Iterate over the lines of the joined texts without their line breaks,
    like str.splitlines, as the LineDecoder of httpx does.

    A line may continue in the next text, and a \r at the end of a text
    waits for it, as it may be the first half of a \r\n.
    """
    pending: list[str] = []  # the parts of a line that is not complete yet
    has_trailing_cr = False
    for text in texts:
        if has_trailing_cr:
            text = "\r" + text
        has_trailing_cr = text.endswith("\r")
        if has_trailing_cr:
            text = text[:-1]
        if not text:
            continue
        has_trailing_line_break = text[-1] in _LINE_BREAKS
        lines = text.splitlines()
        if len(lines) == 1 and not has_trailing_line_break:
            pending.append(lines[0])
            continue
        if pending:
            lines[0] = "".join(pending) + lines[0]
            pending = []
        if not has_trailing_line_break:
            pending = [lines.pop()]
        yield from lines
    if pending or has_trailing_cr:
        yield "".join(pending)


def _is_known_encoding(encoding: str) -> bool:
    """Return True if Python has a codec for encoding."""
    try:
        codecs.lookup(encoding)
    except LookupError:
        return False
    return True
