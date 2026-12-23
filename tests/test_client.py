import io
import json
import os
import socket
import sys
from contextlib import contextmanager

import gevent.pool
import gevent.queue
import gevent.server
import gevent.socket
import pytest

from geventhttpclient import __version__
from geventhttpclient.client import (
    IDEMPOTENT_METHODS,
    METHOD_GET,
    HTTPClient,
    HTTPClientPool,
    _rewind_body,
    is_idempotent,
)
from geventhttpclient.connectionpool import ConnectionPool
from geventhttpclient.header import Headers
from geventhttpclient.response import HTTPConnectionClosed
from tests.common import (
    HTTPBIN_HOST,
    LISTENER,
    assert_pool_slot_is_free,
    check_upload,
    header_echo_server,
    parse_request_headers,
    read_headers,
    server,
    wsgiserver,
)


def httpbin_client(
    host=HTTPBIN_HOST,
    port=None,
    headers=None,
    block_size=HTTPClient.BLOCK_SIZE,
    connection_timeout=30.0,
    network_timeout=30.0,
    disable_ipv6=True,
    concurrency=1,
    ssl=False,
    ssl_options=None,
    ssl_context_factory=None,
    insecure=False,
    proxy_host=None,
    proxy_port=None,
    version=HTTPClient.HTTP_11,
):
    """Client factory for httpbin with higher timeout values"""

    return HTTPClient(
        host,
        port=port,
        headers=headers,
        block_size=block_size,
        connection_timeout=connection_timeout,
        network_timeout=network_timeout,
        disable_ipv6=disable_ipv6,
        concurrency=concurrency,
        ssl=ssl,
        ssl_options=ssl_options,
        ssl_context_factory=ssl_context_factory,
        insecure=insecure,
        proxy_host=proxy_host,
        proxy_port=proxy_port,
        version=version,
    )


@pytest.fixture
def httpbin():
    return httpbin_client()


def _httpbin_client_from_url():
    return HTTPClient.from_url(f"http://{HTTPBIN_HOST}/")


@pytest.mark.parametrize(
    ("make_client", "request_uri", "path"),
    [
        pytest.param(httpbin_client, "/tp/", "/tp/", id="origin-form"),
        pytest.param(httpbin_client, "tp/", "/tp/", id="relative"),
        pytest.param(httpbin_client, "httpdocs/tp/", "/httpdocs/tp/", id="relative-http-prefix"),
        pytest.param(httpbin_client, f"http://{HTTPBIN_HOST}/tp/", "/tp/", id="absolute"),
        pytest.param(
            httpbin_client, f"http://{HTTPBIN_HOST}:80/tp/", "/tp/", id="absolute-default-port"
        ),
        pytest.param(
            _httpbin_client_from_url, f"http://{HTTPBIN_HOST}/tp/", "/tp/", id="from-url-absolute"
        ),
        pytest.param(
            _httpbin_client_from_url,
            f"http://{HTTPBIN_HOST}:80/tp/",
            "/tp/",
            id="from-url-absolute-default-port",
        ),
    ],
)
def test_build_request(make_client, request_uri, path):
    request_ref = f"GET {path} HTTP/1.1\r\nUser-Agent: python/gevent-http-client-{__version__}\r\nHost: {HTTPBIN_HOST}\r\n\r\n"
    assert make_client()._build_request(METHOD_GET, request_uri) == request_ref


def test_build_request_invalid_host(httpbin):
    with pytest.raises(ValueError):
        httpbin._build_request(METHOD_GET, "http://someunrelatedhost.com/")


@pytest.mark.parametrize("port", [None, 1234])
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", "[::1]"])
def test_build_request_host(host, port):
    client = HTTPClient(host, port)
    host_ref = (
        f"host: {f'[{host}]' if host.startswith(':') else host}{f':{port}' if port else ''}\r\n"
    )
    assert host_ref in client._build_request(METHOD_GET, "").lower()


test_url_client_args = [
    ("http://python.org", ("python.org", 80)),
    ("http://python.org:333", ("python.org", 333)),
]


@pytest.mark.parametrize(["url", "client_args"], test_url_client_args)
def test_from_url(url, client_args):
    from_url = HTTPClient.from_url(url)
    from_args = HTTPClient(*client_args)
    assert from_args.host == from_url.host
    assert from_args.port == from_url.port


def test_client_pool_keeps_one_client_per_scheme_host_and_port():
    pool = HTTPClientPool()
    plain = pool.get_client("http://127.0.0.1:8443/")
    tls = pool.get_client("https://127.0.0.1:8443/")
    assert plain is not tls
    assert not plain.ssl
    assert tls.ssl
    assert pool.get_client("https://127.0.0.1:8443/other") is tls
    pool.close()


class StreamTestIterator:
    def __init__(self, sep, count):
        lines = [json.dumps({"index": i, "title": f"this is line {i}"}) for i in range(count)]
        self.buf = (sep.join(lines) + sep).encode()

    def __len__(self):
        return len(self.buf)

    def __iter__(self):
        self.cursor = 0
        return self

    def next(self):
        if self.cursor >= len(self.buf):
            raise StopIteration()

        gevent.sleep(0)
        pos = self.cursor + 10
        data = self.buf[self.cursor : pos]
        self.cursor = pos

        return data

    def __next__(self):
        return self.next()


def readline_iter(sock, addr):
    sock.recv(1024)
    iterator = StreamTestIterator("\n", 100)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nConnection: close\r\n\r\n")
    for block in iterator:
        sock.sendall(block)


def test_readline():
    with server(readline_iter):
        client = HTTPClient(*LISTENER, block_size=1)
        response = client.get("/")
        lines = []
        while True:
            line = response.readline(b"\n")
            if not line:
                break
            data = json.loads(line[:-1].decode())
            lines.append(data)
        assert len(lines) == 100
        assert [x["index"] for x in lines] == [x for x in range(100)]


@pytest.mark.parametrize("sep", [b"\r\n", b"\n"])
@pytest.mark.parametrize("block_size", [1, 1024])
def test_readline_returns_the_last_line_without_separator(sep, block_size):
    body = b"line" + sep + b"partial"

    def handler(sock, addr):
        sock.recv(1024)
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))

    with server(handler):
        response = HTTPClient(*LISTENER, block_size=block_size).get("/")
        lines = [response.readline(sep) for _ in range(3)]
    assert lines == [b"line" + sep, b"partial", b""]


def chunks_iter(sock, addr):
    sock.recv(1024)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 10\r\nConnection: close\r\n\r\n0123456789")


def test_response_chunks_iter():
    with server(chunks_iter):
        client = HTTPClient(*LISTENER, block_size=4)
        response = client.get("/")
        chunks = [next(response), *response]
        assert b"".join(chunks) == b"0123456789"


@pytest.mark.parametrize("length", [None, -1, -2], ids=["none", "minus-one", "minus-two"])
@pytest.mark.parametrize("body", [b"a\nb\n", b"x" * 65536], ids=["small", "multi-packet"])
def test_read_without_length_reads_the_whole_body(body, length):
    def handler(sock, addr):
        read_headers(sock)
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    with server(handler):
        assert HTTPClient(*LISTENER).get("/").read(length) == body


@pytest.mark.parametrize(
    "read",
    [lambda r: r.read(), lambda r: r.read(1024), lambda r: r.readline(), lambda r: b"".join(r)],
    ids=["read", "read-length", "readline", "iteration"],
)
def test_reading_a_released_incomplete_response_raises(read):
    def handler(sock, addr):
        read_headers(sock)
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 10240\r\n\r\n" + b"x" * 100)
        sock.recv(1)

    with server(handler):
        response = HTTPClient(*LISTENER).get("/")
        response.release()
        with pytest.raises(HTTPConnectionClosed):
            read(response)


@pytest.mark.parametrize("status", [100, 102, 103], ids=["continue", "processing", "early-hints"])
def test_body_after_interim_response_is_complete(status):
    body = b"x" * 65536

    def handler(sock, addr):
        read_headers(sock)
        sock.sendall(b"HTTP/1.1 %d Interim\r\n\r\n" % status)
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: %d\r\n\r\n" % len(body))
        sock.sendall(body)

    with server(handler):
        response = HTTPClient(*LISTENER).get("/")
        assert response.status_code == 200
        assert response.read() == body


def test_head_response_with_a_body_does_not_reuse_the_connection():
    connections = []

    def handler(sock, addr):
        connections.append(addr)
        while sock.recv(4096):
            sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 4\r\n\r\ndone")

    with server(handler):
        client = HTTPClient(*LISTENER)
        assert client.head("/").status_code == 200
        assert client.head("/").status_code == 200
    assert len(connections) == 2


def early_reject_handler(sock, addr):
    # read only the request headers, then reject and close the connection
    # without reading the request body
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(1024)
    sock.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    sock.close()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows discards received data on RST, the pending response "
    "is not readable after the connection reset",
)
def test_early_server_rejection_returns_response():
    # https://github.com/geventhttpclient/geventhttpclient/issues/234
    # A server rejecting a request with a large body before the body has been
    # sent completely must not hide its response behind a broken pipe error.
    with server(early_reject_handler):
        client = HTTPClient(*LISTENER, block_size=1024)
        response = client.post("/", body=b"x" * (16 * 1024 * 1024))
        assert response.status_code == 401


def chunked_echo_handler(body):
    """Verify that the received request is correctly chunk-encoded and that the
    de-chunked body matches `body`."""

    def handler(sock, addr):
        data = b""
        while not data.endswith(b"0\r\n\r\n"):
            block = sock.recv(4096)
            assert block, "connection closed before final chunk"
            data += block
        header, _, chunks = data.partition(b"\r\n\r\n")
        assert b"transfer-encoding: chunked" in header.lower()
        assert b"content-length" not in header.lower()
        received = b""
        while True:
            size, _, chunks = chunks.partition(b"\r\n")
            chunk_size = int(size, 16)
            if not chunk_size:
                break
            received += chunks[:chunk_size]
            chunks = chunks[chunk_size + 2 :]
        assert received == body
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    return handler


def test_post_chunked_request_with_header():
    body = b"x" * (2 * HTTPClient.BLOCK_SIZE + 123)
    with server(chunked_echo_handler(body)):
        client = HTTPClient(*LISTENER)
        response = client.post("/", body=body, headers={"Transfer-Encoding": "chunked"})
        assert response.status_code == 200


def _pipe_body(data):
    read_fd, write_fd = os.pipe()
    os.write(write_fd, data)
    os.close(write_fd)
    return os.fdopen(read_fd, "rb")


def _socket_body(data):
    reader, writer = socket.socketpair()
    writer.sendall(data)
    writer.close()
    body = reader.makefile("rb")
    reader.close()  # the file keeps the socket open
    return body


@pytest.mark.parametrize(
    "make_body",
    [
        pytest.param(
            lambda data: (data[i : i + 100] for i in range(0, len(data), 100)), id="generator"
        ),
        pytest.param(io.BytesIO, id="file-without-fileno"),
        pytest.param(_pipe_body, id="pipe"),
        pytest.param(_socket_body, id="socket"),
        pytest.param(lambda data: [data[:100], data[100:]], id="list"),
        pytest.param(lambda data: (data[:100], data[100:]), id="tuple"),
    ],
)
def test_post_chunked_request_auto_for_body_of_unknown_length(make_body):
    # small enough for the buffer of a pipe nobody reads from yet
    body = b"0123456789" * 300
    request_body = make_body(body)
    with server(chunked_echo_handler(body)):
        client = HTTPClient(*LISTENER, block_size=1024)
        response = client.post("/", body=request_body)
        assert response.status_code == 200
    if hasattr(request_body, "close"):
        request_body.close()


def test_post_chunked_request_empty_body_with_header():
    with server(chunked_echo_handler(b"")):
        client = HTTPClient(*LISTENER)
        response = client.post("/", body=b"", headers={"Transfer-Encoding": "chunked"})
        assert response.status_code == 200


def test_request_body_none_is_not_chunked():
    """Regression: body=None means "no body", not an unknown-length body (#248)."""

    def handler(sock, addr):
        # The request is complete after the headers; chunked would add `0\r\n\r\n`.
        data = b""
        while b"\r\n\r\n" not in data:
            block = sock.recv(4096)
            assert block, "connection closed before request was complete"
            data += block
        header, _, rest = data.partition(b"\r\n\r\n")
        assert header.lower().startswith(b"get / http/1.1")
        assert b"transfer-encoding" not in header.lower()
        assert b"content-length" not in header.lower()
        assert rest == b"", f"unexpected body bytes after headers: {rest!r}"
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    with server(handler):
        client = HTTPClient(*LISTENER)
        response = client.request(METHOD_GET, "/", body=None)
        assert response.status_code == 200


def test_chunked_empty_body_single_write(monkeypatch):
    """An explicit chunked request without body must go out in a single write
    (a second small write stalls on Nagle until the delayed ACK)."""

    def handler(sock, addr):
        data = b""
        while not data.endswith(b"0\r\n\r\n"):
            block = sock.recv(4096)
            assert block, "connection closed before final chunk"
            data += block
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    client_writes = []
    original_sendall = gevent.socket.socket.sendall

    def recording_sendall(sock, data):
        if data.startswith(b"POST"):
            client_writes.append(bytes(data))
        return original_sendall(sock, data)

    monkeypatch.setattr(gevent.socket.socket, "sendall", recording_sendall)
    with server(handler):
        client = HTTPClient(*LISTENER)
        response = client.post("/", body=b"", headers={"Transfer-Encoding": "chunked"})
        assert response.status_code == 200

    assert len(client_writes) == 1
    assert client_writes[0].startswith(b"POST / HTTP/1.1\r\n")
    assert client_writes[0].endswith(b"\r\n\r\n0\r\n\r\n")


def test_chunked_request_rejects_http_1_0():
    client = HTTPClient(*LISTENER, version=HTTPClient.HTTP_10)
    with pytest.raises(ValueError):
        client.post("/", body=(b"chunk" for _ in range(3)))


def test_post_chunked_request_drops_content_length():
    """Content-Length must not be sent alongside Transfer-Encoding: chunked."""
    body = b"x" * 10
    with server(chunked_echo_handler(body)):
        client = HTTPClient(*LISTENER)
        response = client.post(
            "/",
            body=body,
            headers={"Transfer-Encoding": "chunked", "Content-Length": str(len(body))},
        )
        assert response.status_code == 200


def test_delete_with_body():
    """Regression test: delete() must keep accepting a request body."""

    def handler(sock, addr):
        data = b""
        while b"\r\n\r\n" not in data:
            block = sock.recv(4096)
            assert block, "connection closed before request was complete"
            data += block
        header, _, body = data.partition(b"\r\n\r\n")
        assert header.lower().startswith(b"delete / http/1.1")
        assert b"content-length: 4" in header.lower()
        assert body == b"data"
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    with server(handler):
        client = HTTPClient(*LISTENER)
        response = client.delete("/", body=b"data")
        assert response.status_code == 200


def test_chunked_transfer_header_override():
    """A request-level Transfer-Encoding: identity switches off the client
    default chunked; identity is sent as no Transfer-Encoding at all."""

    def handler(sock, addr):
        data = b""
        while b"\r\n\r\n" not in data:
            block = sock.recv(4096)
            assert block, "connection closed before request was complete"
            data += block
        header = data.split(b"\r\n\r\n", 1)[0].lower()
        assert b"transfer-encoding" not in header
        assert b"content-length: 4" in header
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    with server(handler):
        client = HTTPClient(*LISTENER, headers={"Transfer-Encoding": "chunked"})
        response = client.post("/", body=b"data", headers={"Transfer-Encoding": "identity"})
        assert response.status_code == 200


def test_mapping_body_is_refused():
    with header_echo_server() as received, pytest.raises(TypeError):
        HTTPClient(*LISTENER).post("/", body={"a": "1"})
    assert received == []


def test_body_of_unknown_length_is_chunked_despite_transfer_encoding_identity():
    body = b"0123456789"
    with server(chunked_echo_handler(body)):
        client = HTTPClient(*LISTENER)
        response = client.post("/", body=iter([body]), headers={"Transfer-Encoding": "identity"})
        assert response.status_code == 200


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        pytest.param(b"hello", {"Content-Length": "3"}, id="content-length-too-short"),
        pytest.param(b"hello", {"Content-Length": "9"}, id="content-length-too-long"),
        pytest.param(b"", {"Content-Length": "5"}, id="content-length-without-body"),
        pytest.param(b"hello", {"Content-Length": ["5", "5"]}, id="content-length-twice"),
        pytest.param(b"hello", {"Transfer-Encoding": "gzip"}, id="transfer-encoding-gzip"),
        pytest.param(
            b"hello",
            {"Transfer-Encoding": "chunked, gzip"},
            id="transfer-encoding-chunked-not-last",
        ),
    ],
)
def test_framing_headers_not_matching_the_body_are_refused(body, headers):
    """RFC 9112 sections 6.1 and 6.3: chunked is the final transfer coding of
    a request, and a Content-Length is the length of the body."""
    with header_echo_server() as received, pytest.raises(ValueError):
        HTTPClient(*LISTENER).post("/", body=body, headers=headers)
    assert received == []


def readline_multibyte_sep(sock, addr):
    sock.recv(1024)
    iterator = StreamTestIterator("\r\n", 100)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nConnection: close\r\n\r\n")
    for block in iterator:
        sock.sendall(block)


def test_readline_multibyte_sep():
    with server(readline_multibyte_sep):
        client = HTTPClient(*LISTENER, block_size=1)
        response = client.get("/")
        lines = []
        while True:
            line = response.readline(b"\r\n")
            if not line:
                break
            data = json.loads(line[:-1].decode())
            lines.append(data)
        assert len(lines) == 100
        assert [x["index"] for x in lines] == [x for x in range(100)]


def readline_multibyte_splitsep(sock, addr):
    sock.recv(1024)
    sock.sendall(b"HTTP/1.1 200 Ok\r\nConnection: close\r\n\r\n")
    sock.sendall(b'{"a": 1}\r')
    gevent.sleep(0)
    sock.sendall(b'\n{"a": 2}\r\n{"a": 3}\r\n')


def test_readline_multibyte_splitsep():
    with server(readline_multibyte_splitsep):
        client = HTTPClient(*LISTENER, block_size=1)
        response = client.get("/")
        lines = []
        last_index = 0
        while True:
            line = response.readline(b"\r\n")
            if not line:
                break
            data = json.loads(line[:-2].decode())
            lines.append(data)
            assert data["a"] == last_index + 1
            last_index = data["a"]
        assert len(lines) == 3


@pytest.mark.parametrize(
    "body", [bytearray(b"12345678"), memoryview(b"12345678"), memoryview(b"12345678").cast("I")]
)
def test_bytes_like_bodies_are_sent(body):
    with wsgiserver(check_upload(b"12345678", length=8)):
        assert HTTPClient(*LISTENER).post("/", body=body).status_code == 200


def internal_server_error(sock, addr):
    sock.recv(1024)
    head = (
        "HTTP/1.1 500 Internal Server Error\r\n"
        "Connection: close\r\n"
        "Content-Type: text/html\r\n"
        "Content-Length: 135\r\n\r\n"
    )

    body = (
        "<html>\n  <head>\n    <title>Internal Server Error</title>\n  "
        "</head>\n  <body>\n    <h1>Internal Server Error</h1>\n    \n  "
        "</body>\n</html>\n\n"
    )

    sock.sendall((head + body).encode())
    sock.close()


def test_internal_server_error():
    with server(internal_server_error):
        client = HTTPClient(*LISTENER)
        response = client.get("/")
        assert not response.should_keep_alive()
        assert response.should_close()
        body = response.read()
        assert len(body) == response.content_length


def test_file_post(tmp_path):
    fpath = tmp_path / "tmp_body.txt"
    with open(fpath, "wb") as body:
        body.write(b"123456789")
    with wsgiserver(check_upload(b"123456789", length=9)):
        client = HTTPClient(*LISTENER)
        with open(fpath, "rb") as body:
            client.post("/", body)


class _GrowingFile(io.FileIO):
    """A regular file to which more data is appended once it is being sent."""

    grown = False

    def read(self, size=-1):
        if not self.grown:
            self.grown = True
            with open(self.name, "ab") as appender:
                appender.write(b"GET /smuggled HTTP/1.1\r\n\r\n")
        return super().read(size)


def test_file_body_is_sent_up_to_its_announced_length(tmp_path):
    uploads = []

    def handler(sock, addr):
        head, _, data = read_headers(sock).partition(b"\r\n\r\n")
        length = int(parse_request_headers(head.decode("latin-1"))["content-length"])
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        # the client closes the connection after the response
        while block := sock.recv(4096):
            data += block
        uploads.append((length, data))

    path = tmp_path / "body"
    path.write_bytes(b"0123456789")
    with server(handler), _GrowingFile(path) as body:
        assert HTTPClient(*LISTENER).post("/", body=body).status_code == 200
    assert uploads == [(10, b"0123456789")]


def test_bytes_post():
    with wsgiserver(check_upload(b"12345", length=5)):
        client = HTTPClient(*LISTENER)
        client.post("/", b"12345")


def test_string_post():
    with wsgiserver(check_upload(b"12345", length=5)):
        client = HTTPClient(*LISTENER)
        client.post("/", "12345")


def test_unicode_post():
    byte_string = b"\xc8\xb9\xc8\xbc\xc9\x85"
    unicode_string = byte_string.decode("utf-8")
    with wsgiserver(check_upload(byte_string, length=len(byte_string))):
        client = HTTPClient(*LISTENER)
        client.post("/", unicode_string)


# The tests below require online access. We should try to replace them at least
# partly with local testing solutions and have the online tests as an extra on top.


@pytest.mark.network
def test_client_simple(httpbin):
    assert httpbin.port == 80
    response = httpbin.get("/")
    assert response.status_code == 200
    body = response.read()
    assert len(body)


@pytest.mark.network
def test_client_without_leading_slash(httpbin):
    with httpbin.get("") as response:
        assert response.status_code == 200
    with httpbin.get("base64/test") as response:
        assert response.status_code in (200, 301, 302)


FIREFOX_USER_AGENT = (
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:124.0) Gecko/20100101 Firefox/124.0"
)
FIREFOX_HEADERS = {"User-Agent": FIREFOX_USER_AGENT}


def check_user_agent_header(ua_header, ua_header_ref):
    """
    Unlike original httpbin, httpbingo.org sends back a list of header
    strings instead of a simple string. So we need to be a bit flexible
    with the answer.
    """
    if isinstance(ua_header, list):
        assert len(ua_header) == 1
        assert ua_header[0] == ua_header_ref
        return
    assert ua_header == ua_header_ref


@pytest.mark.network
def test_client_with_default_headers():
    httpbin = httpbin_client(headers=FIREFOX_HEADERS)
    response = httpbin.get("/headers")
    assert response.status_code == 200
    sent_headers = json.loads(response.read().decode())["headers"]
    check_user_agent_header(sent_headers["User-Agent"], FIREFOX_USER_AGENT)


@pytest.mark.network
def test_request_with_headers(httpbin):
    response = httpbin.get("/headers", headers=FIREFOX_HEADERS)
    assert response.status_code == 200
    sent_headers = json.loads(response.read().decode())["headers"]
    check_user_agent_header(sent_headers["User-Agent"], FIREFOX_USER_AGENT)


@pytest.mark.network
def test_response_context_manager(httpbin):
    r = None
    with httpbin.get("/") as response:
        assert response.status_code == 200
        r = response
    assert r._sock is None  # released


def test_closed_client_refuses_requests_and_frees_the_pool_slot():
    def handler(sock, addr):
        read_headers(sock)
        # the body is never sent, the response holds the only pool slot
        sock.sendall(b"HTTP/1.1 200 Ok\r\nContent-Length: 2\r\n\r\n")
        sock.recv(1)

    with server(handler), gevent.Timeout(2):
        client = HTTPClient(*LISTENER)
        response = client.get("/")
        waiting = gevent.spawn(client.get, "/")
        gevent.sleep(0)  # let it wait for the slot
        assert not waiting.ready()
        client.close()
        response.release()
        with pytest.raises(RuntimeError):
            waiting.get()
        for _ in range(2):
            with pytest.raises(RuntimeError):
                client.get("/")
        assert_pool_slot_is_free(client)


@pytest.mark.network
def test_multi_queries_greenlet_safe():
    httpbin = httpbin_client(concurrency=3)
    group = gevent.pool.Group()
    event = gevent.event.Event()

    def run(i):
        event.wait()
        response = httpbin.get("/")
        return response, response.read()

    count = 0
    ok_count = 0

    gevent.spawn_later(0.2, event.set)
    for response, content in group.imap_unordered(run, range(5)):
        # occasionally remotely hosted httpbin does return server errors :-/
        assert response.status_code in {200, 502, 504}
        if response.status_code == 200:
            ok_count += 1
        assert len(content)
        count += 1
    assert count == 5
    # ensure at least 3 of requests got 200
    assert ok_count >= 3


def _read_request(sock):
    """Read a request with a Content-Length or chunked body."""

    def receive():
        block = sock.recv(4096)
        assert block, "connection closed before the request was complete"
        return block

    head, body = read_headers(sock).split(b"\r\n\r\n", 1)
    if b"transfer-encoding: chunked" in head.lower():
        while not body.endswith(b"0\r\n\r\n"):
            body += receive()
    else:
        length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
        while len(body) < length:
            body += receive()
    return body


@contextmanager
def _server_dropping_the_first_request():
    """Close the first connection after the request was read, answer the second."""
    bodies = []

    def handler(sock, addr):
        bodies.append(_read_request(sock))
        if len(bodies) > 1:
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        sock.close()

    with server(handler):
        yield bodies


@pytest.mark.parametrize("headers", [{}, {"Transfer-Encoding": "chunked"}])
def test_retry_sends_the_whole_file_again(tmp_path, headers):
    path = tmp_path / "body"
    path.write_bytes(b"0123456789")
    with _server_dropping_the_first_request() as bodies, open(path, "rb") as body:
        client = HTTPClient(*LISTENER, network_timeout=1)
        assert client.put("/", body=body, headers=headers).status_code == 200
    assert b"0123456789" in bodies[0]
    assert bodies[1] == bodies[0]


def test_body_which_can_not_be_sent_again_is_not_retried():
    with _server_dropping_the_first_request() as bodies, pytest.raises(HTTPConnectionClosed):
        HTTPClient(*LISTENER).put("/", body=iter([b"0123456789"]))
    assert len(bodies) == 1


def test_file_is_sent_from_its_current_position(tmp_path):
    path = tmp_path / "body"
    path.write_bytes(b"0123456789")
    with open(path, "rb") as body:
        body.seek(4)
        with wsgiserver(check_upload(b"456789", length=6)):
            client = HTTPClient(*LISTENER, network_timeout=1)
            assert client.post("/", body=body).status_code == 200


class _Unseekable(io.RawIOBase):
    def readable(self):
        return True

    def seek(self, offset, whence=0):
        raise OSError(29, "Illegal seek")


class _ReadOnly:
    def read(self, n=-1):
        return b""


class _Chunks:
    def __iter__(self):
        yield b"abc"


def _generator():
    yield b"abc"


_REWIND_CASES = [
    (None, True),
    (b"abc", True),
    ("abc", True),
    (memoryview(b"abc"), True),
    ({"a": "1"}, True),
    (_Chunks(), True),
    (io.BytesIO(b"abc"), True),
    (iter([b"abc"]), False),
    (_generator(), False),
    (_Unseekable(), False),
    (_ReadOnly(), False),
]


@pytest.mark.parametrize(
    ("body", "expected"), _REWIND_CASES, ids=[type(body).__name__ for body, _ in _REWIND_CASES]
)
def test_rewind_body(body, expected):
    assert _rewind_body(body, None) is expected


def test_rewind_body_returns_to_the_start_position():
    body = io.BytesIO(b"0123456789")
    body.seek(4)
    body.read()
    assert _rewind_body(body, 4)
    assert body.read() == b"456789"


class TestIsSocketAlive:
    """Unit tests for ConnectionPool._is_socket_alive()"""

    def test_closed_socket_returns_false(self):
        sock = socket.socket()
        sock.close()
        pool = ConnectionPool("127.0.0.1", 80, "127.0.0.1", 80)
        assert sock.fileno() < 0
        assert pool._is_socket_alive(sock) is False

    def test_healthy_socket_returns_true(self):
        s1, s2 = socket.socketpair()
        try:
            pool = ConnectionPool("127.0.0.1", 80, "127.0.0.1", 80)
            assert pool._is_socket_alive(s1) is True
        finally:
            s1.close()
            s2.close()

    def test_peer_orderly_close_returns_false(self):
        s1, s2 = socket.socketpair()
        try:
            s2.close()
            pool = ConnectionPool("127.0.0.1", 80, "127.0.0.1", 80)
            assert pool._is_socket_alive(s1) is False
        finally:
            s1.close()


def test_build_request_splits_list_header_values_into_field_lines():
    client = HTTPClient("localhost", port=1)  # never connects
    request = client._build_request("GET", "/", b"", {"X-Multi": ["a", "b"]})
    assert "X-Multi: a\r\nX-Multi: b\r\n" in request
    assert "['a', 'b']" not in request


def test_build_request_allows_empty_and_tab_header_values():
    client = HTTPClient("localhost", port=1)  # never connects
    request = client._build_request("GET", "/", b"", {"X-Empty": "", "X-Tab": "a\tb"})
    assert "X-Empty: \r\n" in request
    assert "X-Tab: a\tb\r\n" in request


@pytest.mark.parametrize(
    "value",
    [
        "bar\r\nX-Evil: injected",
        "bar\nX-Evil: injected",
        "bar\rX-Evil: injected",
        "foo\x00bar",
        b"bar\r\nX-Evil: injected",
    ],
    ids=["crlf", "lf", "cr", "nul", "bytes-crlf"],
)
def test_build_request_rejects_header_value_injection(value):
    """RFC 9110 section 5.5: field values carry no CR/LF; without the check
    a value smuggles extra headers into the request head."""
    client = HTTPClient("localhost", port=1)  # never connects
    with pytest.raises(ValueError):
        client._build_request("GET", "/", b"", {"X-Foo": value})


class _ValueWithLineBreak:
    def __str__(self):
        return "bar\r\nX-Evil: injected"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(_ValueWithLineBreak(), id="object-with-line-break"),
        pytest.param(1.5, id="float"),
        pytest.param({"a": "b"}, id="dict"),
    ],
)
def test_build_request_rejects_header_value_of_other_type(value):
    """Like http.client, a header value is a str, bytes or an int; the
    str() of anything else is not checked and not sent."""
    client = HTTPClient("localhost", port=1)  # never connects
    with pytest.raises(TypeError):
        client._build_request("GET", "/", b"", {"X-Foo": value})


@pytest.mark.parametrize("field", ["X-Foo\r\nBar", "X-Foo\nBar", "X: Foo", "X Foo"])
def test_build_request_rejects_header_field_name_injection(field):
    """RFC 9110 section 5.1: a header field name is a token."""
    client = HTTPClient("localhost", port=1)  # never connects
    with pytest.raises(ValueError):
        client._build_request("GET", "/", b"", {field: "a"})


@pytest.mark.parametrize("method", ["GET\r\nX-Smuggled: 1", "GET\n", "GE T", "GET:"])
def test_build_request_rejects_method_injection(method):
    """RFC 9110 section 9.1: methods are tokens; injection into the request
    line smuggles a second request onto the connection."""
    client = HTTPClient("localhost", port=1)  # never connects
    with pytest.raises(ValueError):
        client._build_request(method, "/", b"", {})


@pytest.mark.parametrize("request_uri", ["/a\r\nX-Smuggled: 1", "/a\n", "/a b", "/a\x00"])
def test_build_request_rejects_request_uri_injection(request_uri):
    """RFC 9112 section 3: request targets carry no whitespace and no
    control characters."""
    client = HTTPClient("localhost", port=1)  # never connects
    with pytest.raises(ValueError):
        client._build_request("GET", request_uri, b"", {})


def test_build_request_rejects_protocol_relative_request_uri():
    """RFC 9112 section 3.2: origin-form has exactly one leading slash; a
    '//host/path' target is a protocol-relative reference, not a path, and
    used to be sent literally with an empty first segment."""
    client = HTTPClient("localhost", port=1)  # never connects
    with pytest.raises(ValueError):
        client._build_request("GET", "//other.example.com/p", b"", {})


def test_send_retry_is_limited_to_idempotent_methods():
    """RFC 9110 section 9.2.1: exactly these methods are idempotent."""
    assert IDEMPOTENT_METHODS == {"GET", "HEAD", "OPTIONS", "TRACE", "PUT", "DELETE"}
    assert is_idempotent("GET")
    assert is_idempotent("put")
    assert not is_idempotent("POST")
    assert not is_idempotent("PATCH")


def test_broken_connection_after_full_send_is_not_retried_for_post():
    """The body reached the server in full: a connection that dies at
    response read time may not trigger a resend for non-idempotent
    methods (RFC 9110 section 9.2.2)."""
    connections: list = []

    def handle(sock, address):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
        connections.append(1)
        if len(connections) == 1:
            # request received, but the server closes without a response
            sock.close()
            return
        body = b"ok"
        sock.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )

    with server(handle):
        client = HTTPClient(LISTENER[0], port=LISTENER[1])
        with pytest.raises(HTTPConnectionClosed):
            client.request("POST", "/", body=b"payload")
    assert len(connections) == 1


def test_broken_connection_after_full_send_is_retried_for_get():
    connections = []

    def handle(sock, address):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
        connections.append(1)
        if len(connections) == 1:
            sock.close()
            return
        body = b"ok"
        sock.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )

    with server(handle):
        client = HTTPClient(LISTENER[0], port=LISTENER[1])
        resp = client.request("GET", "/")
        assert resp.status_code == 200
    assert len(connections) == 2


def test_bodyless_post_and_put_send_content_length_zero():
    """RFC 9112 section 6.3: body-carrying methods SHOULD send
    Content-Length. An empty or absent body is a zero, like curl and
    http.client send it."""
    client = HTTPClient("localhost", port=1)  # never connects
    for method in ("POST", "PUT", "PATCH"):
        for body in (None, b""):
            request = client._build_request(method, "/", body, {})
            assert "Content-Length: 0\r\n" in request


def test_requests_without_body_semantics_send_no_content_length():
    client = HTTPClient("localhost", port=1)  # never connects
    for method in ("GET", "HEAD", "OPTIONS", "DELETE", "TRACE"):
        for body in (None, b""):
            request = client._build_request(method, "/", body, {})
            assert "Content-Length" not in request


def test_request_head_is_encoded_as_latin1():
    """Header values are latin-1 on the wire, symmetric with the response
    header decoding and http.client - not UTF-8 mojibake."""
    received = []

    def handle(sock, address):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
        received.append(data)
        body = b"ok"
        sock.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )

    with server(handle):
        client = HTTPClient(LISTENER[0], port=LISTENER[1])
        resp = client.request("GET", "/", headers={"X-City": "Köln"})
        assert resp.status_code == 200
    assert b"X-City: K\xf6ln\r\n" in received[0]
    assert "Köln".encode() not in received[0]


# ---------------------------------------------------------------------------
# Headers whose value is None
# ---------------------------------------------------------------------------


def test_client_rejects_a_none_header_value():
    with header_echo_server():
        client = HTTPClient(*LISTENER)
        with pytest.raises(TypeError):
            client.get("/", headers={"X-None": None})
        client.close()


def test_client_rejects_a_none_default_header_value():
    with pytest.raises(TypeError):
        HTTPClient(*LISTENER, headers={"X-None": None})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(7, "7", id="int"),
        pytest.param(b"abc", "abc", id="bytes"),
        pytest.param(b"K\xf6ln", "K\xf6ln", id="bytes-latin-1"),
    ],
)
def test_client_sends_other_value_types_as_strings(value, expected):
    with header_echo_server() as received:
        client = HTTPClient(*LISTENER)
        client.get("/", headers={"X-Value": value})
        client.close()
    headers = parse_request_headers(received[0])
    assert headers["x-value"] == expected


def test_request_head_rejects_a_none_header_value():
    # the last guard before the wire: a value that entered the headers
    # without going through the checks (Headers.add does not check) must
    # not end up on the wire as the literal string "None"
    headers = Headers()
    headers.add("X-None", None)
    client = HTTPClient(*LISTENER)
    with pytest.raises(TypeError):
        client._build_request("GET", "/", headers=headers)
    client.close()


@pytest.mark.skipif(sys.platform == "win32", reason="there is no fd limit in select()")
def test_keep_alive_with_high_file_descriptors():
    import resource

    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    if limits[1] != resource.RLIM_INFINITY and limits[1] < 2048:
        pytest.skip("not enough file descriptors")
    connections = []

    def handler(sock, addr):
        connections.append(addr)
        while sock.recv(4096):
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

    resource.setrlimit(resource.RLIMIT_NOFILE, (2048, limits[1]))
    fds = []
    try:
        while not fds or fds[-1] < 1024:
            fds.append(os.open(os.devnull, os.O_RDONLY))
        with server(handler):
            client = HTTPClient(*LISTENER)
            for _ in range(3):
                assert client.get("/").status_code == 200
            client.close()
    finally:
        for fd in fds:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)
    assert len(connections) == 1
