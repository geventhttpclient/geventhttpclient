"""The Session of the requests interface, like ``requests.sessions``."""

import json as jsonlib
import time
from contextlib import AbstractContextManager
from http.cookiejar import CookieJar
from typing import Any, cast

from geventhttpclient import useragent
from geventhttpclient.auth import AuthValue, resolve_auth
from geventhttpclient.header import HeadersDataType, copy_headers
from geventhttpclient.requests._translate import _raising_translated_errors
from geventhttpclient.requests.models import RequestsRequest, RequestsResponse
from geventhttpclient.url import URL, ParamsDataType


class Session(useragent.UserAgent):
    """This class mimics and blatantly borrows with all due respect
    from the excellent and rightfully popular Requests API.

    Unlike requests, which waits without limit when no timeout is given, a
    Session uses the timeouts of the engine: ``connection_timeout`` and
    ``network_timeout``, 5 seconds each unless configured in the
    constructor.

    Copyright of the original requests project:

    :copyright: (c) 2012 by Kenneth Reitz.
    :license: Apache2, see LICENSE for more details.
    """

    request_type = RequestsRequest
    response_type = RequestsResponse

    #: A header whose value is ``None`` is left out, like in ``requests``.
    drop_none_headers = True

    def get(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a GET request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        kw.setdefault("allow_redirects", True)
        return self.request("GET", url, **kw)

    def options(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a OPTIONS request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        kw.setdefault("allow_redirects", True)
        return self.request("OPTIONS", url, **kw)

    def head(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a HEAD request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        kw.setdefault("allow_redirects", False)
        return self.request("HEAD", url, **kw)

    def post(
        self, url: str | URL, data: useragent.Payload = None, json: Any = None, **kw: Any
    ) -> RequestsResponse:
        r"""Sends a POST request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the HTTP Request.
        :param json: (optional) json to send in the body of the HTTP Request.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("POST", url, data=data, json=json, **kw)

    def put(self, url: str | URL, data: useragent.Payload = None, **kw: Any) -> RequestsResponse:
        r"""Sends a PUT request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the HTTP Request.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("PUT", url, data=data, **kw)

    def patch(self, url: str | URL, data: useragent.Payload = None, **kw: Any) -> RequestsResponse:
        r"""Sends a PATCH request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the HTTP Request.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("PATCH", url, data=data, **kw)

    def delete(self, url: str | URL, **kw: Any) -> RequestsResponse:
        r"""Sends a DELETE request. Returns a HTTP Response object.

        :param url: URL for the new a HTTP Request object.
        :param \*\*kw: Optional arguments that ``request`` takes.
        :rtype: CompatResponse
        """

        return self.request("DELETE", url, **kw)

    def request(
        self,
        method: str,
        url: str | URL,
        params: ParamsDataType | None = None,
        data: useragent.Payload = None,
        headers: HeadersDataType | None = None,
        cookies: None = None,
        files: useragent.FilesInput | None = None,
        auth: AuthValue = None,
        timeout: float | tuple[float, float] | None = None,
        allow_redirects: bool = True,
        proxies: None = None,
        hooks: None = None,
        stream: bool | None = None,
        verify: bool | str | None = None,
        cert: str | tuple[str, str] | None = None,
        json: Any = None,
    ) -> RequestsResponse:
        """Constructs and sends a HTTP request, returns a HTTP Response object.

        NOTE: Only a subset of these parameters is currently (fully) supported.
        And it's also not

        :param method: method for the new request object.
        :param url: URL for the new request object.
        :param params: (optional) Dictionary or bytes to be sent in the query
            string for the request.
        :param data: (optional) Dictionary, list of tuples, bytes, or file-like
            object to send in the body of the request.
        :param json: (optional) json to send in the body of the
            HTTP Request.
        :param headers: (optional) Dictionary of HTTP Headers to send with the
            HTTP Request.
        :param cookies: (optional) Dict or CookieJar object to send with the
            HTTP Request.
        :param files: (optional) Dictionary of ``'filename': file-like-objects``
            for multipart encoding upload.
        :param auth: (optional) Auth tuple or callable to enable
            Basic/Digest/Custom HTTP Auth.
        :param timeout: (optional) How long to wait for the server to send
            data before giving up, as a float, or a :ref:`(connect timeout,
            read timeout) <timeouts>` tuple.
        :type timeout: float or tuple
        :param allow_redirects: (optional) Set to True by default.
        :type allow_redirects: bool
        :param proxies: (optional) Dictionary mapping protocol or protocol and
            hostname to the URL of the proxy.
        :param stream: (optional) whether to immediately download the response
            content. Defaults to ``False``.
        :param verify: (optional) Either a boolean, in which case it controls whether we verify
            the server's TLS certificate, or a string, in which case it must be a path
            to a CA bundle to use. Defaults to ``True``. When set to
            ``False``, requests will accept any TLS certificate presented by
            the server, and will ignore hostname mismatches and/or expired
            certificates, which will make your application vulnerable to
            man-in-the-middle (MitM) attacks. Setting verify to ``False``
            may be useful during local development or testing.
        :param cert: (optional) if String, path to ssl client cert file (.pem).
            If Tuple, ('cert', 'key') pair.
        :rtype: CompatResponse
        """
        # only ever used to report which keyword is unsupported, so the loops
        # below share one deliberately wide annotation
        param: Any
        for param in (timeout, cert, verify):
            if param is not None:
                raise ValueError(
                    f"{param} can not be set on a per-request basis. Please configure the UserAgent instead."
                )
        for param in (cookies, proxies, hooks):
            if param is not None:
                raise NotImplementedError(
                    f"{param} is currently unsupported as a keyword argument."
                )
        # auth: per-request value wins; falls back to the session-level
        # auth set on ``Session(...)``; non-BasicAuth/tuple/string values
        # are rejected with a NotImplementedError. Like in requests and
        # httpx, auth replaces an Authorization header of the session and of
        # the request.
        try:
            request_auth = resolve_auth(auth)
        except NotImplementedError as error:
            raise NotImplementedError(f"per-request auth: {error}") from error
        if request_auth is None:
            request_auth = self._default_auth
        if request_auth is not None:
            # work on a copy, the caller keeps their own headers
            headers = copy_headers(headers)
            headers["Authorization"] = request_auth

        if json is not None:
            if data:
                raise ValueError("Can send either data or json, not both at once")
            data = jsonlib.dumps(json)
            headers = copy_headers(headers)
            headers["Content-Type"] = "application/json"

        started = time.monotonic()
        with self._translating_errors():
            response = self.urlopen(
                url,
                method=method.upper(),
                headers=headers,
                files=files,
                payload=data or None,
                params=params,
                max_redirects=None if allow_redirects else 0,
            )
            response._elapsed = time.monotonic() - started
            if not stream:
                # like requests, read the body unless stream=True, which
                # releases the connection
                _ = response.content
        # to_string is False on every overload this surface accepts, so the
        # bytes overload of urlopen cannot reach us; response_type is declared
        # as type[CompatResponse] on the base class, but here it is
        # type[RequestsResponse].
        return cast(RequestsResponse, response)

    def _translating_errors(self) -> AbstractContextManager[None]:
        """Raise the errors of sending a request, its redirects and retries
        included, as the requests exceptions."""
        return _raising_translated_errors(None)

    def __init__(self, *args: Any, **kw: Any) -> None:
        """
        requests.Session has no arguments at all. Unfortunately, we're relying way more
        on configuring the Session / UserAgent, while requests focuses more on
        configuring the single requests.
        """
        # session-level auth: a ``BasicAuth`` instance, a 2-tuple, or an
        # already-built Authorization header value. Per-request ``auth=``
        # overrides this; ``auth=None`` (the default) uses it.
        self._default_auth = resolve_auth(kw.pop("auth", None))
        kw.setdefault("max_redirects", 30)
        # like requests, whose HTTPAdapter does not retry by default
        kw.setdefault("max_retries", 0)
        super().__init__(*args, **kw)
        if self.cookiejar is None:
            self.cookiejar = CookieJar()

    def _verify_status(self, status_code: int, url: str | URL | None = None) -> None:
        # Don't raise, whatever the status is
        pass


def session() -> Session:
    """Return a new Session, like ``requests.session()``."""
    return Session()
