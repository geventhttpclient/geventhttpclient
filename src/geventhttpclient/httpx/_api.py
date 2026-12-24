"""The module functions of the httpx module, each sending its request with a
client of its own."""

from __future__ import annotations

import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from geventhttpclient.auth import AuthValue
from geventhttpclient.header import HeadersDataType
from geventhttpclient.httpx._client import Client, CookieTypes
from geventhttpclient.httpx._config import DEFAULT_TIMEOUT_CONFIG, TimeoutTypes
from geventhttpclient.httpx._models import Response
from geventhttpclient.url import URL as _URL
from geventhttpclient.url import ParamsDataType
from geventhttpclient.useragent import FilesInput, Payload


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
