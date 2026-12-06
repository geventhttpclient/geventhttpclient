"""The httpx module on top of the geventhttpclient engine.

``from geventhttpclient import httpx`` gives the names of ``import httpx``
that the engine can support, with the signatures and the behaviour of
httpx: the module functions, ``Client``, ``Response``, ``codes``,
``Timeout``, ``BasicAuth`` and the exceptions. Concurrency comes from
gevent, not from asyncio. HTTP/2 is available with ``Client(http2=True)``
and the optional ngh2 package. The names the engine cannot support, like
``AsyncClient``, the transports or ``URL``, are not there; the README lists
them with the other differences.
"""

from geventhttpclient.auth import BasicAuth
from geventhttpclient.httpx._api import (
    delete,
    get,
    head,
    options,
    patch,
    post,
    put,
    request,
    stream,
)
from geventhttpclient.httpx._client import USE_CLIENT_DEFAULT, Client, CookieTypes, UseClientDefault
from geventhttpclient.httpx._config import (
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_CONFIG,
    Timeout,
    TimeoutTypes,
)
from geventhttpclient.httpx._exceptions import (
    CloseError,
    ConnectError,
    ConnectTimeout,
    DecodingError,
    HTTPError,
    HTTPStatusError,
    InvalidURL,
    LocalProtocolError,
    NetworkError,
    PoolTimeout,
    ProtocolError,
    ProxyError,
    ReadError,
    ReadTimeout,
    RemoteProtocolError,
    RequestError,
    ResponseNotRead,
    StreamClosed,
    StreamConsumed,
    StreamError,
    TimeoutException,
    TooManyRedirects,
    TransportError,
    UnsupportedProtocol,
    WriteError,
    WriteTimeout,
)
from geventhttpclient.httpx._models import Response
from geventhttpclient.httpx._status_codes import codes

__all__ = [
    "USE_CLIENT_DEFAULT",
    "BasicAuth",
    "Client",
    "CloseError",
    "ConnectError",
    "ConnectTimeout",
    "DecodingError",
    "HTTPError",
    "HTTPStatusError",
    "InvalidURL",
    "LocalProtocolError",
    "NetworkError",
    "PoolTimeout",
    "ProtocolError",
    "ProxyError",
    "ReadError",
    "ReadTimeout",
    "RemoteProtocolError",
    "RequestError",
    "Response",
    "ResponseNotRead",
    "StreamClosed",
    "StreamConsumed",
    "StreamError",
    "Timeout",
    "TimeoutException",
    "TooManyRedirects",
    "TransportError",
    "UnsupportedProtocol",
    "WriteError",
    "WriteTimeout",
    "codes",
    "delete",
    "get",
    "head",
    "options",
    "patch",
    "post",
    "put",
    "request",
    "stream",
]


# like httpx, the names show as names of this package, not of the private
# modules that define them
for _name in __all__:
    _value = globals()[_name]
    if getattr(_value, "__module__", "").startswith(f"{__name__}."):
        _value.__module__ = __name__
