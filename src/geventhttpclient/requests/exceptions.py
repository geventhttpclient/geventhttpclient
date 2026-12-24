"""The exceptions of requests, mirroring ``requests.exceptions``: the same
names, bases and attributes.

``import geventhttpclient as requests`` exports the ones that requests exports
at its top level, and ``geventhttpclient.requests`` all of them. Where an
exception of the package is the natural base too, a class derives from both,
so that one except clause covers every surface. The exceptions of the package
itself live in ``geventhttpclient.errors``.
"""

import json as jsonlib
from typing import TYPE_CHECKING, Any

from geventhttpclient import errors

if TYPE_CHECKING:
    from geventhttpclient.requests.models import RequestsResponse
    from geventhttpclient.useragent import CompatRequest

__all__ = [
    "ChunkedEncodingError",
    "ConnectTimeout",
    "ConnectionError",
    "ContentDecodingError",
    "FileModeWarning",
    "HTTPError",
    "InvalidJSONError",
    "InvalidSchema",
    "InvalidURL",
    "JSONDecodeError",
    "MissingSchema",
    "ProxyError",
    "ReadTimeout",
    "RequestException",
    "RequestsDependencyWarning",
    "RequestsWarning",
    "SSLError",
    "StreamConsumedError",
    "Timeout",
    "TooManyRedirects",
    "URLRequired",
    "UnrewindableBodyError",
]


class RequestException(IOError):
    """There was an ambiguous exception that occurred while handling your
    request.

    Carries the ``request`` and the ``response`` where there is one; the
    request defaults to the one of the response.
    """

    request: "CompatRequest | None"
    response: "RequestsResponse | None"

    def __init__(
        self,
        *args: Any,
        request: "CompatRequest | None" = None,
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
        request: "CompatRequest | None" = None,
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
    status_line of the error it translates.

    Unlike requests, which raises a ConnectionError, a proxy that closes the
    connection without answering raises this error too.
    """

    def __str__(self) -> str:
        # the message in args, like requests, not the one of errors.ProxyError
        return OSError.__str__(self)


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


class URLRequired(RequestException):
    """A valid URL is required to make a request. Like requests, nothing
    raises it; a URL without a scheme raises MissingSchema."""


class RequestsWarning(Warning):
    """Base warning for Requests."""


class FileModeWarning(RequestsWarning, DeprecationWarning):
    """A file was opened in text mode, but Requests determined its binary
    length. Unlike requests, nothing issues it."""


class RequestsDependencyWarning(RequestsWarning):
    """An imported dependency doesn't match the expected version range.
    Unlike requests, nothing issues it; the package has no such dependency."""
