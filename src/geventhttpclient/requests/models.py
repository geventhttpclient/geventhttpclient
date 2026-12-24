"""The response and the request of the requests interface, like
``requests.models``."""

import re
from collections.abc import Iterator
from contextlib import AbstractContextManager
from typing import Any, ClassVar, TypeVar

from geventhttpclient import errors, useragent
from geventhttpclient.requests._translate import _raising_translated_errors
from geventhttpclient.requests.exceptions import (
    ContentDecodingError,
    HTTPError,
    StreamConsumedError,
)
from geventhttpclient.response import HTTPSocketResponse

# Default read chunk for ``iter_lines``; requests reads 512 at a time, we
# take a socket block worth of bytes.
_ITER_LINES_CHUNK_SIZE = 8192

# Line terminators for ``iter_lines``. HTTP allows \r\n, \r and \n; unlike
# bytes.splitlines we do not split on exotic control characters.
_LINE_TERMINATORS_BYTES = re.compile(rb"\r\n|\r|\n")
_LINE_TERMINATORS_STR = re.compile(r"\r\n|\r|\n")


class RequestsRequest(useragent.CompatRequest):
    @property
    def body(self) -> useragent.Payload:
        return self.payload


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
    def ok(self) -> bool:
        return 100 <= self.status_code < 400

    def __bool__(self) -> bool:
        """A Response is truthy when its status code is below 400."""
        return self.ok

    @property
    def reason(self) -> str | None:
        return self._response.status_message

    @property
    def is_redirect(self) -> bool:
        """True if this Response is a well-formed HTTP redirect that
        :meth:`UserAgent.urlopen` would have followed.
        """
        return self._has_redirect_location()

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

    @property
    def encoding(self) -> str | None:
        """The character set declared in the Content-Type header, if any.

        Mirrors the read side of ``requests.Response.encoding``; no automatic
        chardet / charset-normalizer fallback, since we have no such dep.
        """
        return self._get_charset()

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
            chunks = self._iter_content_decoded(chunk_size, self.encoding)
        else:
            chunks = self._iter_content_bytes(chunk_size)
        return self._iter_translating_errors(chunks)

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
        for chunk in self._iter_content_decoded(chunk_size, self.encoding):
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
        """Decode the body as JSON, like :meth:`useragent.CompatResponse.json`.

        Raises JSONDecodeError on bad input, which is a
        ``json.JSONDecodeError`` too, like in requests.
        """
        with self._translating_errors():
            return super().json(**kw)
