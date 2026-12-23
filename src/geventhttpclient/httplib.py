"""
Provide HTTPConnection, HTTPSConnection and HTTPResponse implementations ready
to use as drop-in replacements for their counterparts in http.client.
"""

import http.client
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import gevent.socket
import gevent.ssl

from geventhttpclient import connectionpool, header, response
from geventhttpclient.errors import HTTPConnectionClosed

_UNKNOWN = getattr(http.client, "_UNKNOWN", "UNKNOWN")
# taken before patch() replaces it with ours
_HTTP_CLIENT_RESPONSE = http.client.HTTPResponse
# the sentinel http.client uses for "inherit the global default timeout"
_GLOBAL_DEFAULT_TIMEOUT: Any = getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None)


class HTTPLibHeaders(header.Headers):
    def __getitem__(self, key: str) -> str:  # type: ignore[override]
        """http.client messages join duplicate fields into one line."""
        value = super().__getitem__(key)
        if isinstance(value, list):
            return ", ".join(value)
        return value

    def items(self) -> list[tuple[str, str]]:  # type: ignore[override]
        """http.client.HTTPMessage.items() returns a re-iterable list.

        urllib3 walks msg.items() twice when rebuilding its header dict
        (normalize, then consume): a one-shot iterator would exhaust on the
        first walk and silently drop every header, including
        Content-Encoding.
        """
        return list(super().items())


class RemoteDisconnected(HTTPConnectionClosed, http.client.RemoteDisconnected):
    """The server closed the connection before it sent a response.

    http.client raises RemoteDisconnected here, and httplib2 retries a request
    on it when an idle keep-alive connection went stale.
    """


class HTTPResponse(response.HTTPSocketResponse):
    # declared (annotation only) to break the getter/setter inference cycle
    _msg: HTTPLibHeaders | str
    _headers: HTTPLibHeaders

    def __init__(
        self,
        sock: gevent.socket.socket,
        debuglevel: int = 0,
        method: str | None = None,
        url: str | None = None,
        **kw: Any,
    ) -> None:
        method = "GET" if method is None else method.upper()
        try:
            super().__init__(sock, method=method, **kw)
        except HTTPConnectionClosed as e:
            # raised only before the status line, while the headers are read
            raise RemoteDisconnected(*e.args) from e
        # urllib3's read_chunked() inspects the request method through
        # is_response_to_head(self._original_response)
        self._method = method
        self.url = url
        self.chunked = _UNKNOWN
        self.chunk_left = _UNKNOWN

    @property
    def headers(self) -> HTTPLibHeaders:
        """Return the header fields, what http.client keeps in an HTTPMessage."""
        if not hasattr(self, "_headers"):
            self._headers = HTTPLibHeaders(self._headers_index)
        return self._headers

    def info(self) -> HTTPLibHeaders:
        return self.headers

    @property
    def msg(self) -> HTTPLibHeaders | str:
        """Return the header fields, unless something else was assigned.

        urllib's do_open() assigns the reason phrase, as on http.client's
        response.
        """
        if hasattr(self, "_msg"):
            return self._msg
        return self.headers

    @msg.setter
    def msg(self, value: HTTPLibHeaders | str) -> None:
        self._msg = value

    # NOTE: deliberately no `fp` attribute. urllib3's supports_chunked_reads()
    # only checks hasattr(fp, "fp") and would then read our already-dechunked
    # payload as raw chunked wire format through read_chunked(). Without it,
    # urllib3 falls back to plain read() calls, which is the contract our
    # parser fulfills. HTTPConnection._tunnel() reads the proxy response with
    # http.client's response instead. Nothing else reads it: httplib2 never
    # touches it, the modern urllib.request paths do not, and the only
    # remaining consumer is the deprecated URLopener's non-2xx error body on
    # Python 3.11-3.13, which loses that error body (it used to receive the
    # response itself).

    @property
    def version(self) -> int:  # type: ignore[override]
        # http.client reports the version as an int, our python base as a string
        v = self.get_http_version()
        if v == "HTTP/1.1":
            return 11
        return 10

    @property
    def status(self) -> int:
        return self.status_code

    @property
    def code(self) -> int:
        return self.status_code

    @property
    def reason(self) -> str:
        return self.status_message or ""

    def _read_status(self) -> tuple[int, int, str]:
        return (self.version, self.status_code, self.reason)

    def begin(self) -> None:
        pass

    def flush(self) -> None:
        """Do nothing, a response has no write buffer to flush."""

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        self.release()

    def isclosed(self) -> bool:
        # urllib3's is_fp_closed() calls isclosed() first. The underlying
        # socket is handed back to the pool as soon as the message completes,
        # while the body stays readable from the buffer - report the response
        # as closed only once nothing is left to read, so consumers draining
        # the stream (urllib3/requests) do not stop at an empty body.
        return self._sock is None and not self._body_buffer

    @property
    def closed(self) -> bool:
        # io.IOBase-style convenience attribute, kept consistent with isclosed()
        return self.isclosed()

    def read(self, amt: int | None = None) -> bytes:
        # the parameter is named amt to match http.client.HTTPResponse, our
        # python base class calls it length
        return super().read(amt)

    def readline(self, limit: int | None = -1) -> bytes:  # type: ignore[override]
        """Return the next line of the body, ending with b"\n", at most limit bytes.

        Like http.client, the generic io readline() takes a size limit, where
        our python base class takes a separator.
        """
        if limit is None or limit < 0:
            return super().readline(b"\n")
        line = bytearray()
        while len(line) < limit and not line.endswith(b"\n"):
            byte = self.read(1)
            if not byte:
                break
            line += byte
        return bytes(line)

    def readlines(self, hint: int | None = -1) -> list[bytes]:
        """Return the lines of the body, stopping once they exceed hint bytes."""
        lines = []
        size = 0
        for line in self:
            lines.append(line)
            size += len(line)
            if hint is not None and 0 < hint <= size:
                break
        return lines

    def __next__(self) -> bytes:
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def readinto(self, b: bytearray) -> int:
        raise NotImplementedError()

    def read1(self, n: int = -1) -> bytes:
        raise NotImplementedError()

    def peek(self, n: int = -1) -> bytes:
        raise NotImplementedError()

    def fileno(self) -> int:
        raise NotImplementedError()

    def getheader(self, name: str, default: str | None = None) -> str | None:
        value = self.get(name)
        if value is None:
            return default
        if isinstance(value, list):
            return ", ".join(value)
        return value

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers_index.items())

    @property
    def will_close(self) -> bool:
        return self.message_complete and not self.should_keep_alive()

    def _check_close(self) -> bool:
        return not self.should_keep_alive()

    def items(self) -> Iterator[tuple[str, Any]]:
        # Responses that are not stdlib http.client.HTTPResponse instances lose
        # their status when code like httplib2.Response copies them from the
        # items: it then defaults to 200 and never follows redirects or raises
        # for error statuses. Yield the status line as a pseudo header so the
        # status survives the copy.
        yield "status", self.status_code
        yield from super().items()

    # For compatibility with old-style urllib responses. cookielib etc.

    def geturl(self) -> str | None:
        return self.url

    def getcode(self) -> int:
        return self.status_code


def _has_close_option(field: str | bytes, values: tuple[Any, ...]) -> bool:
    """Return whether a header field is a Connection field with the "close" option.

    See RFC 9112 section 9.6.
    """
    name = field.decode("ascii") if isinstance(field, bytes) else field
    if name.lower() != "connection":
        return False
    for value in values:
        text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
        if any(option.strip().lower() == "close" for option in text.split(",")):
            return True
    return False


class HTTPConnection(http.client.HTTPConnection):
    # HTTPResponse here is ours, not http.client's, so no shared type
    response_class: Any = HTTPResponse
    source_address: Any = None
    _hidden_socket: gevent.socket.socket | None = None
    #: whether the request being sent carries the "close" connection option
    _request_closes_connection = False

    def connect(self) -> None:
        self.sock = gevent.socket.create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        # private stdlib attributes, not covered by the typeshed declaration
        if self._tunnel_host:  # type: ignore[attr-defined]
            self._tunnel()

    def putrequest(
        self,
        method: str,
        url: str,
        skip_host: bool = False,
        skip_accept_encoding: bool = False,
    ) -> None:
        self._request_closes_connection = False
        super().putrequest(method, url, skip_host, skip_accept_encoding)

    def putheader(self, header: str | bytes, *values: Any) -> None:
        super().putheader(header, *values)
        if _has_close_option(header, values):
            self._request_closes_connection = True

    def _tunnel(self) -> None:
        """Set up the CONNECT tunnel, reading the proxy response with http.client's response.

        http.client's _tunnel() reads the header fields of the proxy response
        from response.fp, which our response has not (see the NOTE on it), and
        our parser would wait for the end of a body after the 200 response.
        """
        response_class = self.response_class
        self.response_class = _HTTP_CLIENT_RESPONSE
        try:
            super()._tunnel()  # type: ignore[misc]
        finally:
            self.response_class = response_class

    def getresponse(self) -> HTTPResponse:  # type: ignore[override]
        """Return the response, keeping the socket for the next request.

        The socket stays on the connection unless the request or the response
        closes the connection. Then it is handed over to the response, which
        reads its body from it, like http.client hands its socket over to a
        response that closes the connection. urllib's do_open() sends
        "Connection: close" and closes the socket of the connection right
        after getresponse(), before the body is read.
        """
        resp: HTTPResponse = super().getresponse()  # type: ignore[assignment]
        if self._request_closes_connection or not resp.should_keep_alive():
            self._hidden_socket = self.sock
            self.sock = None
        return resp

    def close(self) -> None:
        if not self.sock and self._hidden_socket is not None:
            self.sock = self._hidden_socket
        super().close()


def _create_https_context(http_vsn: int) -> gevent.ssl.SSLContext:
    """Build the context a connection uses when the caller brings none.

    Mirrors ``http.client._create_https_context``, which 3.12 and newer keep as
    a module function while 3.10 and 3.11 built the same context inline.  The
    one deviation is the trust store: ours points the context at
    ``connectionpool._CA_CERTS``, which is the system bundle where there is one
    and certifi where there is not.
    """
    context = connectionpool.init_ssl_context(
        gevent.ssl.create_default_context,
        connectionpool._CA_CERTS,
        check_hostname=True,
    )
    # send ALPN extension to indicate HTTP/1.1 protocol
    if http_vsn == 11:
        context.set_alpn_protocols(["http/1.1"])
    # enable PHA for TLS 1.3 connections if available
    if context.post_handshake_auth is not None:
        context.post_handshake_auth = True
    return context


class HTTPSConnection(HTTPConnection):
    """A gevent powered ``http.client.HTTPSConnection``.

    The keyword arguments and the attributes follow http.client as closely as
    the supported CPython versions allow.  3.10 and 3.11 take ``key_file``,
    ``cert_file`` and ``check_hostname`` here and deprecated them; 3.12 dropped
    all three in favour of a context.  We accept every one of them, working, so
    that code written against either shape keeps going once http.client is
    patched, and behaves the same on every version in between.
    """

    default_port = 443

    def __init__(
        self,
        host: str,
        port: int | None = None,
        key_file: str | None = None,
        cert_file: str | None = None,
        timeout: Any = _GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        *,
        context: gevent.ssl.SSLContext | None = None,
        check_hostname: bool | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(
            host,
            port,
            timeout=timeout,
            source_address=source_address,
            **kw,
        )
        if key_file is not None or cert_file is not None or check_hostname is not None:
            import warnings

            warnings.warn(
                "key_file, cert_file and check_hostname are "
                "deprecated, use a custom context instead.",
                DeprecationWarning,
                2,
            )
        self.key_file = key_file
        self.cert_file = cert_file
        if context is None:
            context = _create_https_context(self._http_vsn)  # type: ignore[attr-defined]
        will_verify = context.verify_mode != gevent.ssl.CERT_NONE
        if check_hostname is None:
            check_hostname = context.check_hostname
        if check_hostname and not will_verify:
            raise ValueError(
                "check_hostname needs a SSL context with either CERT_OPTIONAL or CERT_REQUIRED"
            )
        if key_file or cert_file:
            context.load_cert_chain(cert_file, key_file)
            # cert and key file means the user wants to authenticate.
            # enable TLS 1.3 PHA implicitly even for custom contexts.
            if context.post_handshake_auth is not None:
                context.post_handshake_auth = True
        self._context = context
        if check_hostname is not None:
            self._context.check_hostname = check_hostname

    def connect(self) -> None:
        """Connect to a host on a given (SSL) port."""

        sock = gevent.socket.create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        if self._tunnel_host:  # type: ignore[attr-defined]
            self.sock = sock
            self._tunnel()
        # through a proxy the tunnel is what the certificate has to name
        server_hostname: str = self._tunnel_host or self.host  # type: ignore[attr-defined]
        self.sock = gevent.ssl.SSLSocket(
            sock, _context=self._context, server_hostname=server_hostname
        )


def patch() -> None:
    http.client.HTTPConnection = HTTPConnection  # type: ignore[misc]
    http.client.HTTPResponse = HTTPResponse  # type: ignore[misc,assignment]
    try:
        http.client.HTTPSConnection = HTTPSConnection  # type: ignore[misc,assignment]
    except NameError:
        pass


@contextmanager
def patched() -> Iterator[None]:
    """Temporarily patch http.client."""
    http_client_HTTPConnection = http.client.HTTPConnection
    http_client_HTTPResponse = http.client.HTTPResponse
    try:
        http_client_HTTPSConnection = http.client.HTTPSConnection
    except NameError:
        pass
    try:
        http.client.HTTPConnection = HTTPConnection  # type: ignore[misc]
        http.client.HTTPResponse = HTTPResponse  # type: ignore[misc,assignment]
        try:
            http.client.HTTPSConnection = HTTPSConnection  # type: ignore[misc,assignment]
        except NameError:
            pass
        yield
    finally:
        http.client.HTTPConnection = http_client_HTTPConnection  # type: ignore[misc]
        http.client.HTTPResponse = http_client_HTTPResponse  # type: ignore[misc]
        try:
            # no incompatible type error here, the saved value is a subclass
            http.client.HTTPSConnection = http_client_HTTPSConnection  # type: ignore[misc]
        except NameError:
            pass
