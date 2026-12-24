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

import json as jsonlib
import ssl
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.cookiejar import Cookie, CookieJar
from typing import Any, Union, cast
from urllib.parse import unquote, urljoin

import gevent.ssl

from geventhttpclient.auth import AuthValue, BasicAuth, resolve_auth
from geventhttpclient.header import HeadersDataType, copy_headers
from geventhttpclient.httpx._exceptions import (
    _ENGINE_ERRORS,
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
    _raise_translated,
)
from geventhttpclient.httpx._models import Response
from geventhttpclient.httpx._status_codes import codes
from geventhttpclient.requests import Session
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


#: Like httpx, a client follows at most 20 redirects.
DEFAULT_MAX_REDIRECTS = 20

CookieTypes = CookieJar | Mapping[str, str] | list[tuple[str, str]]


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class UseClientDefault:
    """The type of USE_CLIENT_DEFAULT, the default of the parameters of a
    request that the client configures, like httpx: ``auth=None`` on a
    request means no auth, ``auth=USE_CLIENT_DEFAULT`` the auth of the
    client."""


USE_CLIENT_DEFAULT = UseClientDefault()


class _Unset:
    """The type of the default of a Timeout parameter that is not given."""


_UNSET = _Unset()

TimeoutTypes = Union[float, None, tuple[float | None, ...], "Timeout"]


class Timeout:
    """The timeouts of a client, with the constructor of httpx.

    The engine applies ``connect`` to establishing a connection and ``read``
    to every wait on the connection after that, sending included; ``write``
    and ``pool`` are kept but not applied: there is no separate write
    timeout, and the wait for a free connection is not limited.
    """

    connect: float | None
    read: float | None
    write: float | None
    pool: float | None

    def __init__(
        self,
        timeout: TimeoutTypes | _Unset = _UNSET,
        *,
        connect: float | None | _Unset = _UNSET,
        read: float | None | _Unset = _UNSET,
        write: float | None | _Unset = _UNSET,
        pool: float | None | _Unset = _UNSET,
    ) -> None:
        if isinstance(timeout, Timeout):
            if not all(value is _UNSET for value in (connect, read, write, pool)):
                raise ValueError("a Timeout given as the default takes no other timeouts")
            connect, read, write, pool = timeout.connect, timeout.read, timeout.write, timeout.pool
        elif isinstance(timeout, tuple):
            # (connect, read), optionally followed by write and pool
            connect, read, write, pool = (*timeout, None, None)[:4]
        elif timeout is _UNSET and _UNSET in (connect, read, write, pool):
            raise ValueError(
                "httpx.Timeout must either include a default, or set all four parameters explicitly."
            )
        # the timeout of every phase that is not given on its own
        default = timeout if timeout is None or isinstance(timeout, (int, float)) else None
        self.connect = default if isinstance(connect, _Unset) else connect
        self.read = default if isinstance(read, _Unset) else read
        self.write = default if isinstance(write, _Unset) else write
        self.pool = default if isinstance(pool, _Unset) else pool

    def as_dict(self) -> dict[str, float | None]:
        return {"connect": self.connect, "read": self.read, "write": self.write, "pool": self.pool}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Timeout) and self.as_dict() == other.as_dict()

    def __repr__(self) -> str:
        if len({self.connect, self.read, self.write, self.pool}) == 1:
            return f"Timeout(timeout={self.connect})"
        return (
            f"Timeout(connect={self.connect}, read={self.read}, "
            f"write={self.write}, pool={self.pool})"
        )


DEFAULT_TIMEOUT_CONFIG = Timeout(5.0)


def _create_unverified_context(cafile: str | None = None) -> ssl.SSLContext:
    """Return a TLS context that verifies neither the certificate nor the
    host name, for ``verify=False``."""
    context = gevent.ssl.create_default_context(cafile=cafile)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _make_cookiejar(cookies: CookieTypes) -> CookieJar:
    """Return a CookieJar with cookies, sent to every host like the cookies
    httpx makes of a dict; a CookieJar is used as it is."""
    if isinstance(cookies, CookieJar):
        return cookies
    jar = CookieJar()
    pairs = cookies.items() if isinstance(cookies, Mapping) else cookies
    for name, value in pairs:
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain="",
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=False,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None},  # type: ignore[dict-item]  # how httpx sets it
                rfc2109=False,
            )
        )
    return jar


def _get_verify_options(verify: bool | str | ssl.SSLContext) -> dict[str, Any]:
    """Return the engine options for the ``verify`` argument of httpx."""
    if isinstance(verify, ssl.SSLContext):
        raise NotImplementedError(
            "verify=<SSLContext> is not supported; pass ssl_context_factory or ssl_options"
        )
    if verify is True:
        return {}
    if verify is False:
        return {"insecure": True, "ssl_context_factory": _create_unverified_context}
    if isinstance(verify, str):
        return {"ssl_options": {"ca_certs": verify}}
    raise TypeError(f"verify must be a bool, a str or an SSLContext, not {type(verify).__name__}")


def _get_proxy_options(proxy: str | None) -> dict[str, Any]:
    """Return the engine options for a proxy URL; the engine talks plain
    HTTP to the proxy and tunnels https requests with CONNECT."""
    if proxy is None:
        return {}
    proxy_url = _URL(proxy)
    if proxy_url.scheme != "http":
        raise NotImplementedError(f"only an http proxy is supported, not {proxy!r}")
    return {
        "proxy_host": proxy_url.host,
        "proxy_port": proxy_url.port,
        "proxy_user": unquote(proxy_url.username) if proxy_url.username else None,
        "proxy_password": unquote(proxy_url.password) if proxy_url.password else None,
    }


class Client(Session):
    """httpx-style synchronous client on the geventhttpclient engine.

    The parameters of httpx that the engine supports, with the defaults of
    httpx: a timeout of 5 seconds, no redirects followed, at most 20
    redirects, a request sent only once. The other keyword arguments are
    the options of the engine, like ``network_timeout`` or ``concurrency``,
    and win over the httpx parameters. ``trust_env`` is accepted, but the
    environment is not read. Per-request ``cookies`` and ``timeout`` are
    not implemented; configure them on the client.
    """

    response_type = Response
    session_params: ParamsDataType | None
    follow_redirects: bool
    base_url: str | None
    auth_header: str | None
    timeout: Timeout
    trust_env: bool

    #: A header whose value is ``None`` is rejected, like in ``httpx``.
    drop_none_headers = False

    def __init__(
        self,
        *,
        auth: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        verify: bool | str | ssl.SSLContext = True,
        trust_env: bool = True,
        proxy: str | None = None,
        timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
        follow_redirects: bool = False,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        base_url: str = "",
        **kw: Any,
    ) -> None:
        self.base_url = base_url.rstrip("/") if base_url else None
        self.auth_header = resolve_auth(auth)
        if params is None:
            self.session_params = None
        elif isinstance(params, Mapping):
            self.session_params = dict(params)
        else:
            # ParamsDataType also covers query-string / bytes /
            # iterable-of-tuples; carry them through unchanged.
            self.session_params = params
        self.follow_redirects = follow_redirects
        self.trust_env = trust_env
        self.timeout = Timeout(timeout)
        if cookies is not None:
            kw.setdefault("cookiejar", _make_cookiejar(cookies))
        kw = {
            "connection_timeout": self.timeout.connect,
            "network_timeout": self.timeout.read,
            # httpx sends a request only once
            "max_retries": 0,
            **_get_verify_options(verify),
            **_get_proxy_options(proxy),
            **kw,
        }
        super().__init__(headers=headers, max_redirects=max_redirects, **kw)

    def _resolve_url(self, url: str | _URL) -> str:
        resolved = str(url)
        if self.base_url and not resolved.lower().startswith(("http://", "https://", "//")):
            resolved = urljoin(self.base_url + "/", resolved.lstrip("/"))
        return resolved

    def _merge_params(
        self,
        request_params: ParamsDataType | None,
    ) -> ParamsDataType | None:
        if self.session_params and request_params:
            # ``ParamsDataType`` is too wide for ``dict.update`` (it
            # includes ``str`` / ``bytes`` / ``Iterable[tuple]`` which
            # have no ``__getitem__``); we only merge when both sides
            # are mappings.
            if isinstance(self.session_params, Mapping) and isinstance(request_params, Mapping):
                merged = dict(self.session_params)
                merged.update(request_params)
                return merged
            return request_params or self.session_params
        return request_params or self.session_params

    def request(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        method: str,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        """Send a request and read the body of its response, like httpx;
        :meth:`stream` leaves the body to the caller."""
        response = self._send(
            method,
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )
        try:
            response.read()
        except BaseException:
            response.close()
            raise
        return response

    @contextmanager
    def stream(
        self,
        method: str,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Iterator[Response]:
        """Send a request and leave the body of its response unread; the
        response is closed on context exit."""
        response = self._send(
            method,
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )
        try:
            yield response
        finally:
            response.close()

    def _send(
        self,
        method: str,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        """Send a request and return its response with the body unread.

        Like in httpx, ``auth=None`` sends no Authorization header, also
        when the client has auth.
        """
        if cookies is not None:
            raise NotImplementedError(
                "per-request cookies are not supported; configure them on the client"
            )
        if not isinstance(timeout, UseClientDefault):
            raise NotImplementedError(
                "per-request timeouts are not supported; configure a timeout on the client"
            )
        auth_header = self.auth_header if isinstance(auth, UseClientDefault) else resolve_auth(auth)
        if isinstance(follow_redirects, UseClientDefault):
            follow_redirects = self.follow_redirects

        payload: Payload | None = data if data is not None else content
        if json is not None:
            if payload is not None:
                raise ValueError("Can send either data/content or json, not both at once")
            payload = jsonlib.dumps(json)
            headers = copy_headers(headers)
            headers["Content-Type"] = "application/json"

        if auth_header:
            headers = copy_headers(headers)
            headers.setdefault("Authorization", auth_header)

        return cast(
            Response,
            super().request(
                method,
                self._resolve_url(url),
                params=self._merge_params(params),
                headers=headers,
                files=files,
                json=None,
                data=payload,
                allow_redirects=follow_redirects,
                # the httpx surface decides about reading the body itself
                stream=True,
            ),
        )

    @contextmanager
    def _translating_errors(self) -> Iterator[None]:
        """Raise the errors of sending a request, its redirects and retries
        included, as the httpx exceptions."""
        try:
            yield
        except _ENGINE_ERRORS as error:
            _raise_translated(error, None)

    def get(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "GET",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def options(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "OPTIONS",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def head(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "HEAD",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def post(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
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
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def put(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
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
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def patch(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        content: Payload = None,
        data: Payload = None,
        files: FilesInput | None = None,
        json: Any = None,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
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
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    def delete(  # type: ignore[override]  # httpx takes keyword-only arguments
        self,
        url: str | _URL,
        *,
        params: ParamsDataType | None = None,
        headers: HeadersDataType | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthValue | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        return self.request(
            "DELETE",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    @property
    def is_closed(self) -> bool:
        return self._closed if hasattr(self, "_closed") else False

    def close(self) -> None:
        self._closed = True
        super().close()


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
