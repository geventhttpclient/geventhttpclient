"""The exceptions of geventhttpclient.

The modules that raise them import them from here; their old import paths,
like ``geventhttpclient.useragent.RetriesExceeded``, name the same classes.
The surfaces that mirror another library keep the exceptions of that library
in their own module: ``geventhttpclient.httpx`` and ``geventhttpclient.httplib``.
"""

import builtins
import socket
import warnings
from typing import TYPE_CHECKING, Any

from geventhttpclient._parser import HTTPParseError

if TYPE_CHECKING:
    from geventhttpclient.url import URL
    from geventhttpclient.useragent import CompatRequest, CompatResponse

__all__ = [
    "BadStatusCode",
    "ConnectTimeoutError",
    "ContentDecodingError",
    "EmptyResponse",
    "HTTPConnectionClosed",
    "HTTPParseError",
    "HTTPProtocolViolationError",
    "HostResolutionError",
    "InvalidURL",
    "MissingSchemeError",
    "PoolClosedError",
    "ProxyError",
    "RequestError",
    "RetriesExceeded",
    "StreamConsumedError",
    "TooManyRedirectsError",
    "UnrewoundBodyError",
    "UnsupportedRedirectSchemeError",
    "UnsupportedSchemeError",
    "WriteTimeoutError",
]


class HTTPConnectionClosed(HTTPParseError):
    pass


class HTTPProtocolViolationError(HTTPParseError):
    pass


class ConnectTimeoutError(TimeoutError):
    """Connecting to the server, including a proxy tunnel and the TLS
    handshake, timed out."""


class HostResolutionError(socket.gaierror):
    """The host to connect to, the proxy if there is one, resolved to no
    address. It is a socket.gaierror, like a failed lookup of getaddrinfo."""


class PoolClosedError(RuntimeError):
    """The connection pool of a client is closed, also while a request waited
    for a connection from it. It is a RuntimeError, which it was before."""


class WriteTimeoutError(TimeoutError):
    """Sending the request, its body included, timed out."""


class InvalidURL(ValueError):
    """A URL cannot be parsed or requested: a bad port, a bad IPv6 address,
    no host, or an invalid percent-escape sequence. The ValueError of
    urllib.parse, if any, is its __cause__."""


class MissingSchemeError(InvalidURL):
    """A URL to request has no scheme; http or https is required."""


class UnsupportedSchemeError(InvalidURL):
    """A URL to request has a scheme other than http or https."""


class ContentDecodingError(ValueError):
    """The body of a response cannot be decoded from its gzip, deflate or br
    content coding: the data is corrupt or ends too early. The error of zlib
    or brotli is its __cause__."""


class StreamConsumedError(RuntimeError):
    """The body of a response was already read from the stream, by an
    iterator or by ``.content``, and cannot be read from it again."""


class RequestError(Exception):
    url: "str | URL | None"
    text: str
    kw_text: str

    def __init__(self, url: "str | URL | None", *args: Any, **kw: Any) -> None:
        self.url = url
        self.__dict__.update(kw)
        if args and isinstance(args[0], str):
            self.text = args[0] if len(args) == 1 else args[0] + ": " + str(args[1:])
        else:
            self.text = str(args[0]) if len(args) == 1 else ""
        if kw:
            self.text += ", " if self.text else ""
            self.kw_text = ", ".join(f"{key}={val}" for key, val in kw.items())
            self.text += self.kw_text
        else:
            # keep a message carried in args intact; only the kw appendix is empty
            self.kw_text = ""

    def __str__(self) -> str:
        if self.text:
            return f"URL {self.url}: {self.text}"
        else:
            return f"URL {self.url}"

    def __repr__(self) -> str:
        repr_str = super().__repr__()
        if self.kw_text:
            return repr_str.replace(")", f", {self.kw_text})")
        return repr_str


class RetriesExceeded(RequestError):
    pass


class TooManyRedirectsError(RetriesExceeded):
    """A request was redirected more often than its max_redirects allow;
    response is the last redirect response, which was not followed."""


class BadStatusCode(RequestError):
    # populated by raise_for_status() and the urlopen status check: the
    # failing status code plus the response/request that caused it.
    # The annotations are only for documentation; mypy cannot see
    # the dynamic attribute writes inside the except branches, so
    # the assignments in useragent keep a # type: ignore marker.
    code: int = 0
    response: "CompatResponse | None"
    request: "CompatRequest | None"


# the builtin, as type checkers take ConnectionError in this module for the
# deprecated alias of RequestError
class ProxyError(RequestError, builtins.ConnectionError, RuntimeError):
    """The proxy did not open the tunnel of a CONNECT request: it answered
    with a status other than 2xx (RFC 9110 section 9.3.6), or it closed the
    connection before answering.

    url is the host and port the tunnel was for, status_code and status_line
    are those of the answer of the proxy, None without one. The error is a
    RuntimeError too, which a failed tunnel raised before.
    """

    status_code: int | None = None
    status_line: str | None = None

    def __init__(
        self,
        url: "str | URL | None",
        *args: Any,
        status_code: int | None = None,
        status_line: str | None = None,
    ) -> None:
        super().__init__(url, *args)
        # RequestError.__init__ does not reach OSError.__init__, which sets them
        self.args = (url, *args)
        self.status_code = status_code
        self.status_line = status_line

    def copy_answer_to(self, other: "ProxyError") -> None:
        """Give other, the ProxyError of a surface that translates this one,
        the url, the message and the answer of the proxy of this error."""
        other.url = self.url
        other.text = self.text
        other.kw_text = self.kw_text
        other.status_code = self.status_code
        other.status_line = self.status_line


class EmptyResponse(RequestError):
    pass


class UnrewoundBodyError(RequestError):
    pass


class UnsupportedRedirectSchemeError(RequestError):
    pass


def _resolve_deprecated_name(module_name: str, name: str) -> type[RequestError]:
    """Return the class a deprecated name in module_name stands for, with a
    DeprecationWarning, or raise the AttributeError of a missing attribute.

    Called by the module level __getattr__ of the modules that exported the old
    name, so that only using the name warns, not importing the module.
    """
    if name == "ConnectionError":
        warnings.warn(
            f"{module_name}.ConnectionError is deprecated, use RequestError",
            DeprecationWarning,
            stacklevel=3,
        )
        return RequestError
    raise AttributeError(f"module {module_name!r} has no attribute {name!r}")


if TYPE_CHECKING:
    # the deprecated name for type checkers; a module level __getattr__
    # would make every unknown attribute of this module look valid
    ConnectionError = RequestError
else:

    def __getattr__(name: str) -> type[RequestError]:
        return _resolve_deprecated_name(__name__, name)
