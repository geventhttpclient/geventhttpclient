"""The Client of the httpx module."""

from __future__ import annotations

import json as jsonlib
import ssl
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from http.cookiejar import Cookie, CookieJar
from typing import Any, cast
from urllib.parse import urljoin

from geventhttpclient.auth import AuthValue, resolve_auth
from geventhttpclient.header import Headers, HeadersDataType, copy_headers
from geventhttpclient.httpx._config import (
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_CONFIG,
    Timeout,
    TimeoutTypes,
    _get_proxy_options,
    _get_verify_options,
)
from geventhttpclient.httpx._exceptions import _ENGINE_ERRORS, _raise_translated
from geventhttpclient.httpx._models import Response
from geventhttpclient.requests import Session
from geventhttpclient.url import URL as _URL
from geventhttpclient.url import ParamsDataType
from geventhttpclient.useragent import FilesInput, Payload

CookieTypes = CookieJar | Mapping[str, str] | list[tuple[str, str]]


class UseClientDefault:
    """The type of USE_CLIENT_DEFAULT, the default of the parameters of a
    request that the client configures, like httpx: ``auth=None`` on a
    request means no auth, ``auth=USE_CLIENT_DEFAULT`` the auth of the
    client."""


USE_CLIENT_DEFAULT = UseClientDefault()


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


class Client(Session):
    """httpx-style synchronous client on the geventhttpclient engine.

    The parameters of httpx that the engine supports, with the defaults of
    httpx: a timeout of 5 seconds, no redirects followed, at most 20
    redirects, a request sent only once. The other keyword arguments are
    the options of the engine, like ``network_timeout`` or ``concurrency``,
    and win over the httpx parameters. ``trust_env`` is accepted, but the
    environment is not read. Per-request ``cookies`` and ``timeout`` are
    not implemented; configure them on the client.

    Like in httpx, :attr:`headers`, :attr:`cookies` and :attr:`params` are
    sent with every request and can be changed or set; they are the Headers
    and the CookieJar of the engine and a dict, not the Headers, Cookies and
    QueryParams of httpx.
    """

    response_type = Response
    session_params: ParamsDataType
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
        self.params = params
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

    @property
    def headers(self) -> Headers:
        """The headers sent with every request, the default headers of the
        engine included; like in httpx, setting them keeps the default
        headers they do not replace."""
        return self.default_headers

    @headers.setter
    def headers(self, headers: HeadersDataType | None) -> None:
        self._set_default_headers(headers)

    @property
    def cookies(self) -> CookieJar:
        """The cookies sent with every request and set by the responses."""
        # Session always has a CookieJar
        return cast(CookieJar, self.cookiejar)

    @cookies.setter
    def cookies(self, cookies: CookieTypes) -> None:
        self.cookiejar = _make_cookiejar(cookies)

    @property
    def params(self) -> ParamsDataType:
        """The query parameters sent with every request: a dict, unless they
        were given as a query string, bytes or pairs, which are kept as
        given."""
        return self.session_params

    @params.setter
    def params(self, params: ParamsDataType | None) -> None:
        if params is None:
            self.session_params = {}
        elif isinstance(params, Mapping):
            self.session_params = dict(params)
        else:
            self.session_params = params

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
        when the client has auth, and auth replaces an Authorization header.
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

        return cast(
            Response,
            super().request(
                method,
                self._resolve_url(url),
                params=self._merge_params(params),
                headers=headers,
                files=files,
                auth=auth_header,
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
