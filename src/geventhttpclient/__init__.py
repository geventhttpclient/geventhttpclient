# package

# The version is derived from git tags by setuptools-scm. The version file
# is generated at build time; never edit or commit it.
try:
    from geventhttpclient._version import __version__ as __version__
except ImportError:  # source tree without a build step
    __version__ = "0.0.0+unknown"
# geventhttpclient.api, like requests.api at the top level of requests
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
)

# the names of the top level of requests; where one is also the name of an
# exception of the package, the one of requests wins here, and the one of the
# package stays in geventhttpclient.errors. So the attribute auth is
# geventhttpclient.requests.auth, like requests.auth; the core module
# geventhttpclient.auth is still imported with "from geventhttpclient.auth
# import ...".
from geventhttpclient.requests import RequestsResponse as Response
from geventhttpclient.requests import Session, auth, exceptions, session, status_codes
from geventhttpclient.requests.api import delete, get, head, options, patch, post, put, request
from geventhttpclient.requests.exceptions import (
    ConnectionError,
    ConnectTimeout,
    FileModeWarning,
    HTTPError,
    JSONDecodeError,
    ReadTimeout,
    RequestException,
    RequestsDependencyWarning,
    Timeout,
    TooManyRedirects,
    URLRequired,
)
from geventhttpclient.requests.status_codes import codes
from geventhttpclient.url import URL
from geventhttpclient.useragent import UserAgent

__all__ = [
    "URL",
    "BadStatusCode",
    "BasicAuth",
    "ConnectTimeout",
    "ConnectTimeoutError",
    "ConnectionError",
    "ContentDecodingError",
    "EmptyResponse",
    "HTTPClient",
    "HTTPConnectionClosed",
    "HTTPError",
    "HTTPParseError",
    "HTTPProtocolViolationError",
    "HostResolutionError",
    "InvalidURL",
    "JSONDecodeError",
    "MissingSchemeError",
    "PoolClosedError",
    "ProxyError",
    "ReadTimeout",
    "RequestError",
    "RequestException",
    "Response",
    "RetriesExceeded",
    "Session",
    "StreamConsumedError",
    "Timeout",
    "TooManyRedirects",
    "TooManyRedirectsError",
    "URLRequired",
    "UnrewoundBodyError",
    "UnsupportedRedirectSchemeError",
    "UnsupportedSchemeError",
    "UserAgent",
    "WriteTimeoutError",
    "__version__",
    "codes",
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
