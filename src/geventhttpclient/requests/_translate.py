"""The translation of the errors of the engine into the exceptions of requests."""

import json as jsonlib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from geventhttpclient import errors
from geventhttpclient.requests.exceptions import (
    ChunkedEncodingError,
    ConnectionError,
    ConnectTimeout,
    InvalidSchema,
    InvalidURL,
    JSONDecodeError,
    MissingSchema,
    ProxyError,
    ReadTimeout,
    RequestException,
    SSLError,
    TooManyRedirects,
    UnrewindableBodyError,
)

if TYPE_CHECKING:
    from geventhttpclient.requests.models import RequestsResponse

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
    # like requests, which aborts the connection when sending times out
    (errors.WriteTimeoutError, ConnectionError),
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


def _get_translated_args(error: Exception) -> tuple[Any, ...]:
    """Return the args of the requests exception that error translates to.

    For a send timeout and a refused proxy tunnel they are those of requests,
    without the urllib3 errors that requests wraps them in, and with the error
    of the engine for a send timeout; otherwise they are the type and the
    message of error.
    """
    if isinstance(error, errors.WriteTimeoutError):
        # requests: ConnectionError(ProtocolError("Connection aborted.",
        # TimeoutError("timed out")))
        return (("Connection aborted.", error),)
    if isinstance(error, errors.ProxyError):
        # requests: ProxyError(MaxRetryError("...: Max retries exceeded ...
        # (Caused by ProxyError("Unable to connect to proxy",
        # OSError("Tunnel connection failed: 403 Forbidden")))"))
        if error.status_line is None:
            failure = "proxy closed the connection without answering"
        else:
            failure = error.status_line.partition(" ")[2]
        return (("Unable to connect to proxy", OSError(f"Tunnel connection failed: {failure}")),)
    return (f"{type(error).__name__}: {error}",)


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
        translated = target(*_get_translated_args(error), request=request, response=response)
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
