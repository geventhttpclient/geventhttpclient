"""The requests interface, laid out like the requests package:
``geventhttpclient.requests.sessions``, ``models``, ``exceptions``,
``status_codes``, ``auth`` and ``api``, with the names of the top level of
requests. ``import geventhttpclient as requests`` gives only Session,
session() and the request functions of it."""

from geventhttpclient.requests import api, auth, exceptions, models, sessions, status_codes
from geventhttpclient.requests.api import delete, get, head, options, patch, post, put, request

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
from geventhttpclient.requests.models import RequestsResponse as Response
from geventhttpclient.requests.sessions import Session, session
from geventhttpclient.requests.status_codes import codes
