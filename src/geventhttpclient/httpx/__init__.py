"""The httpx module on top of the geventhttpclient engine.

``from geventhttpclient import httpx`` gives the names of ``import httpx``
that the engine can support, with the signatures and the behaviour of
httpx: the module functions, ``Client``, ``Response``, ``codes``,
``Timeout``, ``BasicAuth`` and the exceptions. Concurrency comes from
gevent, not from asyncio. The names the engine cannot support, like
``AsyncClient``, the transports or ``URL``, are not there; the README lists
them with the other differences.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from geventhttpclient.auth import AuthValue, BasicAuth
from geventhttpclient.header import HeadersDataType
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
from geventhttpclient.url import URL as _URL
from geventhttpclient.url import ParamsDataType
from geventhttpclient.useragent import FilesInput, Payload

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


# ---------------------------------------------------------------------------
# Top-level API, mirroring httpx.get & friends
# ---------------------------------------------------------------------------


def request(
    method: str,
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = True,
) -> Response:
    """Send a request with a client of its own, like httpx: nothing, cookies
    included, is shared with other calls, and redirects are followed only
    with ``follow_redirects=True``. The cookies, proxy, verify, timeout and
    trust_env arguments configure that client."""
    with Client(
        cookies=cookies,
        proxy=proxy,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    ) as client:
        return client.request(
            method,
            url,
            params=params,
            content=content,
            data=data,
            files=files,
            json=json,
            headers=headers,
            auth=auth,
            follow_redirects=follow_redirects,
        )


def get(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "GET",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def options(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "OPTIONS",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def head(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "HEAD",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def post(
    url: str | _URL,
    *,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "POST",
        url,
        content=content,
        data=data,
        files=files,
        json=json,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def put(
    url: str | _URL,
    *,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "PUT",
        url,
        content=content,
        data=data,
        files=files,
        json=json,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def patch(
    url: str | _URL,
    *,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    trust_env: bool = True,
) -> Response:
    return request(
        "PATCH",
        url,
        content=content,
        data=data,
        files=files,
        json=json,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        verify=verify,
        timeout=timeout,
        trust_env=trust_env,
    )


def delete(
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = True,
) -> Response:
    return request(
        "DELETE",
        url,
        params=params,
        headers=headers,
        cookies=cookies,
        auth=auth,
        proxy=proxy,
        follow_redirects=follow_redirects,
        timeout=timeout,
        verify=verify,
        trust_env=trust_env,
    )


@contextmanager
def stream(
    method: str,
    url: str | _URL,
    *,
    params: ParamsDataType | None = None,
    content: Payload = None,
    data: Payload = None,
    files: FilesInput | None = None,
    json: Any = None,
    headers: HeadersDataType | None = None,
    cookies: CookieTypes | None = None,
    auth: AuthValue = None,
    proxy: str | None = None,
    timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
    follow_redirects: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = True,
) -> Iterator[Response]:
    """Stream a response with a client of its own, closed together with the
    response when the context exits. Redirects are followed only with
    ``follow_redirects=True``, like in httpx."""
    with (
        Client(
            cookies=cookies,
            proxy=proxy,
            verify=verify,
            timeout=timeout,
            trust_env=trust_env,
        ) as client,
        client.stream(
            method,
            url,
            params=params,
            content=content,
            data=data,
            files=files,
            json=json,
            headers=headers,
            auth=auth,
            follow_redirects=follow_redirects,
        ) as response,
    ):
        yield response


# like httpx, the names show as names of this package, not of the private
# modules that define them
for _name in __all__:
    _value = globals()[_name]
    if getattr(_value, "__module__", "").startswith(f"{__name__}."):
        _value.__module__ = __name__
