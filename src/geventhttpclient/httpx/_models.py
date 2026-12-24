"""The Response of the httpx module."""

from __future__ import annotations

import codecs
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext

from geventhttpclient.httpx._exceptions import (
    _ENGINE_ERRORS,
    DecodingError,
    HTTPStatusError,
    StreamConsumed,
    _raise_translated,
)
from geventhttpclient.httpx._status_codes import codes
from geventhttpclient.requests import RequestsResponse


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
