# package

# The version is derived from git tags by setuptools-scm. The version file
# is generated at build time; never edit or commit it.
try:
    from geventhttpclient._version import __version__ as __version__
except ImportError:  # source tree without a build step
    __version__ = "0.0.0+unknown"
from typing import TYPE_CHECKING

# the module of the request functions released in 2.6
from geventhttpclient import api
from geventhttpclient.auth import BasicAuth
from geventhttpclient.client import HTTPClient
from geventhttpclient.errors import (
    BadStatusCode,
    ConnectTimeoutError,
    ContentDecodingError,
    EmptyResponse,
    HostResolutionError,
    HTTPConnectionClosed,
    HTTPParseError,
    HTTPProtocolViolationError,
    InvalidURL,
    MissingSchemeError,
    PoolClosedError,
    ProxyError,
    RequestError,
    RetriesExceeded,
    StreamConsumedError,
    TooManyRedirectsError,
    UnrewoundBodyError,
    UnsupportedRedirectSchemeError,
    UnsupportedSchemeError,
    WriteTimeoutError,
    _resolve_deprecated_name,
)

# the essentials of requests, for "import geventhttpclient as requests"; the
# whole requests interface, with its exceptions, codes and auth, is
# geventhttpclient.requests
from geventhttpclient.requests import Session, session
from geventhttpclient.requests.api import delete, get, head, options, patch, post, put, request
from geventhttpclient.url import URL
from geventhttpclient.useragent import UserAgent

__all__ = [
    "URL",
    "BadStatusCode",
    "BasicAuth",
    "ConnectTimeoutError",
    "ContentDecodingError",
    "EmptyResponse",
    "HTTPClient",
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
    "Session",
    "StreamConsumedError",
    "TooManyRedirectsError",
    "UnrewoundBodyError",
    "UnsupportedRedirectSchemeError",
    "UnsupportedSchemeError",
    "UserAgent",
    "WriteTimeoutError",
    "__version__",
    "delete",
    "get",
    "head",
    "options",
    "patch",
    "post",
    "put",
    "request",
    "session",
]


if TYPE_CHECKING:
    # the deprecated name for type checkers; a module level __getattr__
    # would make every unknown attribute of this module look valid
    ConnectionError = RequestError
else:

    def __getattr__(name: str) -> type[RequestError]:
        return _resolve_deprecated_name(__name__, name)
