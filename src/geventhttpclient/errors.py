"""The exceptions of geventhttpclient.

The modules that raise them import them from here; their old import paths,
like ``geventhttpclient.useragent.RetriesExceeded``, name the same classes.
The surfaces that mirror another library keep the exceptions of that library
in their own module: ``geventhttpclient.httpx`` and ``geventhttpclient.httplib``.
"""

from typing import TYPE_CHECKING, Any

from geventhttpclient._parser import HTTPParseError

if TYPE_CHECKING:
    from geventhttpclient.url import URL
    from geventhttpclient.useragent import CompatRequest, CompatResponse

__all__ = [
    "BadStatusCode",
    "ConnectTimeoutError",
    "ConnectionError",
    "EmptyResponse",
    "HTTPConnectionClosed",
    "HTTPParseError",
    "HTTPProtocolViolationError",
    "InvalidURL",
    "RetriesExceeded",
    "UnrewoundBodyError",
    "UnsupportedRedirectSchemeError",
]


class HTTPConnectionClosed(HTTPParseError):
    pass


class HTTPProtocolViolationError(HTTPParseError):
    pass


class ConnectTimeoutError(TimeoutError):
    """Connecting to the server, including a proxy tunnel and the TLS
    handshake, timed out."""


class InvalidURL(Exception):
    pass


class ConnectionError(Exception):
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


class RetriesExceeded(ConnectionError):
    pass


class BadStatusCode(ConnectionError):
    # populated by raise_for_status() and the urlopen status check: the
    # failing status code plus the response/request that caused it.
    # The annotations are only for documentation; mypy cannot see
    # the dynamic attribute writes inside the except branches, so
    # the assignments in useragent keep a # type: ignore marker.
    code: int = 0
    response: "CompatResponse | None"
    request: "CompatRequest | None"


class EmptyResponse(ConnectionError):
    pass


class UnrewoundBodyError(ConnectionError):
    pass


class UnsupportedRedirectSchemeError(ConnectionError):
    pass
