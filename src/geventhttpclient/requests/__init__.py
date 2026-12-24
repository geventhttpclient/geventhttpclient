"""The requests interface, laid out like the requests package:
``geventhttpclient.requests.sessions``, ``models``, ``exceptions``,
``status_codes`` and ``api``."""

# the exceptions of requests, importable from this module too
from geventhttpclient.requests.exceptions import (
    ChunkedEncodingError,
    ConnectionError,
    ConnectTimeout,
    ContentDecodingError,
    FileModeWarning,
    HTTPError,
    InvalidJSONError,
    InvalidSchema,
    InvalidURL,
    JSONDecodeError,
    MissingSchema,
    ProxyError,
    ReadTimeout,
    RequestException,
    RequestsDependencyWarning,
    RequestsWarning,
    SSLError,
    StreamConsumedError,
    Timeout,
    TooManyRedirects,
    UnrewindableBodyError,
    URLRequired,
)
from geventhttpclient.requests.models import RequestsRequest, RequestsResponse
from geventhttpclient.requests.sessions import Session, session
