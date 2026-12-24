[![CI](https://img.shields.io/github/actions/workflow/status/geventhttpclient/geventhttpclient/test.yml?branch=master&logo=github&style=flat)](https://github.com/geventhttpclient/geventhttpclient/actions)
[![PyPI](https://img.shields.io/pypi/v/geventhttpclient.svg?style=flat)](https://pypi.org/project/geventhttpclient/)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fgeventhttpclient%2Fgeventhttpclient%2Fmaster%2Fpyproject.toml)](https://pypi.org/project/geventhttpclient/)
[![Downloads](https://img.shields.io/pypi/dm/geventhttpclient)](https://pypi.org/project/geventhttpclient/)

# geventhttpclient

**A fast, gevent-native HTTP client for Python with a low-overhead C parser, and drop-in APIs for
`requests`, `httpx` and `http.client`.**

```python
import geventhttpclient as requests

requests.get("https://github.com").text
```

## Why geventhttpclient?

- **Low per-request overhead.** HTTP parsing is done by the C-based
  [llhttp](https://github.com/nodejs/llhttp) parser, which reduces client-side CPU cost. This does
  not make transfers faster; see [Benchmarks](#benchmarks) for what is measured.
- **Built for concurrency.** A greenlet-safe connection pool with HTTP/1.1 keep-alive. Share one
  client across thousands of greenlets.
- **Streaming first.** Read bodies incrementally, line by line or in chunks, and send chunked
  request bodies from generators. Memory stays flat.
- **Drop-in compatible.** Switch from `requests`, `httpx`, `http.client`, `httplib2` or `urllib` by
  changing an import or adding one patch line. See [Choose your interface](#choose-your-interface).
- **Secure by default.** SSL verification against the CA file of the system, as OpenSSL finds it,
  or the `certifi` CA bundle (the one `requests` ships) where the system has no CA file.
- **Modern packaging.** Python 3.11-3.15, wheels for common platforms, fully type annotated
  (`py.typed`).

> **What it is not:** a full replacement for `requests` or `httpx`. It covers the common cases
> (cookies, form data, compressed bodies, proxies), but is not as feature rich.

## Installation

```bash
pip install geventhttpclient
```

Requires `gevent>=25.9`. Wheels are provided for common platforms; otherwise the package builds from
source and needs a C compiler.

## Quick start

```python
from geventhttpclient import Session

with Session() as s:
    r = s.get("https://httpbingo.org/get")
    r.raise_for_status()
    print(r.json())
```

Running many requests concurrently:

```python
import gevent.pool
from geventhttpclient import HTTPClient, URL

url = URL("https://httpbingo.org/")
client = HTTPClient.from_url(url, concurrency=10)  # pool of up to 10 connections


def fetch(i):
    return client.get(f"/get?i={i}").status_code


pool = gevent.pool.Pool(50)  # more greenlets than connections is fine, they wait for a free one
print(pool.map(fetch, range(100)))
client.close()
```

## Choose your interface

`geventhttpclient` offers several entry points, depending on what your code uses today.

| You currently use...                | Switch to                                                         | Effort                      |
|-------------------------------------|-------------------------------------------------------------------|-----------------------------|
| `requests`                          | [`from geventhttpclient import requests`](#requests-compatible)   | change one import           |
| `httpx`                             | [`from geventhttpclient import httpx`](#httpx-compatible)         | change one import           |
| `http.client`                       | [`geventhttpclient.httplib`](#httpclient--httplib)                | change one import           |
| `httplib2`, `urllib.request`        | [`geventhttpclient.httplib.patch()`](#httplib2-and-urllib-monkey-patching) | one line, before the import |
| Nothing yet / maximum control       | [`HTTPClient`](#low-level-httpclient)                             | native API                  |

### requests-compatible

`import geventhttpclient as requests` gives the essentials of `requests`: `Session`, `session()`
and the request functions `request`, `get`, `post`, `put`, `patch`, `delete`, `head` and
`options`. For the full API of `requests`, use `from geventhttpclient import requests`: it also has
`Response`, `codes`, the modules `exceptions`, `status_codes`, `auth` (with `HTTPBasicAuth`),
`api`, `models` and `sessions`, and the exceptions `requests` exports at its top level, like
`RequestException`, `ConnectionError`, `HTTPError` and `Timeout`. Code like the examples of the
requests documentation runs unchanged with it:

```python
from geventhttpclient import requests

try:
    r = requests.get("https://httpbingo.org/status/404", timeout=5)
    r.raise_for_status()
except requests.exceptions.HTTPError as error:
    print(error.response.status_code)
except (requests.ConnectionError, requests.Timeout) as error:
    print(error.request.url, error.__cause__)

with requests.Session() as s:
    s.get("https://httpbingo.org/headers").json()
```

Like in `requests`, the body of a response is read at once unless `stream=True`, a request is not
retried unless the `Session` gets `max_retries`, and a header whose value is `None` is left out; in
the request headers it also drops the session header of the same name, the default `User-Agent`
included. `auth`, of the request or else of the `Session`, replaces an `Authorization` header.
The exceptions, in `geventhttpclient.requests.exceptions` and `geventhttpclient.requests`, have the
names, bases and attributes of `requests.exceptions`. The error of the engine is the
`__cause__`; a send timeout, `ConnectionError(('Connection aborted.', error))`, has it also in its
args, where `requests` has a urllib3 error. A class for which the package has an exception of its
own, like `ContentDecodingError`, `InvalidURL` or `ProxyError`, derives from that one too;
`raise_for_status()` raises `HTTPError`, which is a `BadStatusCode`.

The deliberate differences:

- `Request`, `PreparedRequest`, `Session.prepare_request()` and `Session.send()` do not exist: a
  request is built and sent in one call. Neither do `requests.utils`, `adapters`, `packages`,
  `cookies`, hooks, nor the exceptions `InvalidHeader`, `InvalidProxyURL` and `RetryError`.
- A `Session` is configured in its constructor, like `UserAgent`: `connection_timeout`,
  `network_timeout`, `max_retries`, `proxy_host`, `proxy_port`, `ssl_options`, `insecure`, ...
  Its `request()` refuses `timeout`, `verify` and `cert` with a `ValueError`, and `cookies`,
  `proxies` and `hooks` with a `NotImplementedError`. The functions like `get` take `timeout`.
- Without a timeout, `requests` waits without limit; a `Session` and the functions like `get` use
  the timeouts of the engine instead, 5 seconds to connect (`connection_timeout`) and 5 seconds for
  every wait on the connection (`network_timeout`).
- `requests.auth` has `HTTPBasicAuth` only, which is a `BasicAuth`; its credentials are fixed at
  construction, and it is not called on a request. `AuthBase`, `HTTPDigestAuth` and `HTTPProxyAuth`
  do not exist: `auth` takes a `BasicAuth`, an `HTTPBasicAuth` or a `(user, password)` tuple and
  turns it into the `Authorization` header. The credentials of a proxy are `proxy_user` and
  `proxy_password` of the `Session`.
- `Response` takes the response of the engine; it is not created empty.
- `data` and `json` together raise a `ValueError`.
- A timeout while the body is read raises `ReadTimeout`, not `ConnectionError`.
  `ContentDecodingError` is a `ValueError`, not an error of urllib3. `StreamConsumedError` is a
  `RuntimeError` too. A proxy that closes the connection without answering raises `ProxyError`.
  The message of `ProxyError` is `('Unable to connect to proxy', OSError('Tunnel connection
  failed: 403 Forbidden'))`, without the `Max retries exceeded` of urllib3 around it.

### httpx-compatible

`from geventhttpclient import httpx` stands in for `import httpx`: the module functions (`request`,
`get`, `post`, ..., `stream`), `Client`, `Response`, `codes`, `Timeout`, `BasicAuth`,
`USE_CLIENT_DEFAULT` and the exceptions of `httpx`, with the signatures, defaults and behaviour of
`httpx`. Same engine and gevent concurrency, with lower HTTP parsing overhead than the `httpx`
default.

```python
from geventhttpclient import httpx

with httpx.Client() as client:
    response = client.get("https://github.com")
    response.raise_for_status()
    for chunk in response.iter_text(64):
        ...
```

Like in `httpx`, a client follows no redirects by default and at most 20, has a timeout of 5
seconds, sends a request only once, and `request()` reads the body while `stream()` leaves it to
the caller. Reading the body to its end or closing the response ends its `elapsed` time, which
raises a `RuntimeError` before. A header whose value is `None` raises a `TypeError`. `auth`, of the
request or else of the client, replaces an `Authorization` header; `auth=None` on a request sends no
auth.
`Client(http2=True)` opts into HTTP/2, as in `httpx`; see [HTTP/2](#http2-experimental).

Deliberate differences, as the engine cannot support them:

- Not provided: `AsyncClient` and the other async names, the transports, `Auth`, `DigestAuth`,
  `FunctionAuth`, `NetRCAuth`, `Cookies`, `Headers`, `URL`, `QueryParams`, `Request`, `Limits`,
  `Proxy`, `create_ssl_context` and `main`. `Client` takes no `cert`, `http1`, `mounts`,
  `transport`, `limits`, `event_hooks` or `default_encoding` and has no `build_request` and `send`;
  a request takes no `extensions`. Other keyword arguments of `Client` are options of the engine.
  `Response` has no `next_request`, as there is no `send`, and its `extensions` hold
  `http_version` and `reason_phrase`, no `network_stream`.
- `Response.url` is a `str`, `Response.headers` the `Headers` of the engine (a repeated field is a
  list), `Response.cookies` a `CookieJar` and `Response.request` the request of the engine.
  `Client.headers` are the `Headers` of the engine, `Client.cookies` a `CookieJar` and
  `Client.params` a `dict`, or the query string or pairs they were given as.
- Per-request `cookies` and `timeout` raise `NotImplementedError`; configure them on the client.
- A timeout applies `connect` and `read`, which bounds sending too; `write` and `pool` are not
  applied separately. `verify` takes `True`, `False` or a CA file; an `SSLContext` raises
  `NotImplementedError`. `proxy` takes an `http://` URL. `trust_env` is accepted, but the
  environment is not read.

Errors are raised as the exceptions of `httpx`, from `geventhttpclient.httpx`, with the same names
and bases: `HTTPError`, `RequestError`, `TransportError`, `NetworkError` (`ConnectError`,
`ReadError`, `WriteError`, `CloseError`), `ProtocolError` (`LocalProtocolError`,
`RemoteProtocolError`), `ProxyError`, `UnsupportedProtocol`, `TimeoutException` (`ConnectTimeout`,
`ReadTimeout`, `WriteTimeout`, `PoolTimeout`), `TooManyRedirects`, `DecodingError`,
`HTTPStatusError`, `InvalidURL` (no `HTTPError`, like in `httpx`), `StreamError` (`StreamConsumed`,
`StreamClosed`, `ResponseNotRead`). The error of the engine is the `__cause__`. Like in `httpx`, a
URL without a scheme or with one other than `http` and `https`, also in a redirect, raises
`UnsupportedProtocol`, and a URL that cannot be parsed `InvalidURL`. A failed TLS handshake raises
`ConnectError`, a malformed or cut off response `RemoteProtocolError`, a request that the server
does not read in time `WriteTimeout`. The body accesses, `read()`, `.content`, `.text`, `.json()`
and the iterators, raise these exceptions too: a timeout `ReadTimeout`, a broken connection
`ReadError`. `LocalProtocolError`, `PoolTimeout`, `CloseError`, `StreamClosed` and
`ResponseNotRead` are not raised.

### http.client / httplib

`geventhttpclient.httplib` contains drop-in replacements for the `http.client` connection and
response classes:

```python
# from http.client import HTTPConnection
from geventhttpclient.httplib import HTTPConnection
```

### httplib2 and urllib monkey patching

Libraries built on `http.client` (`httplib2`, `urllib.request`) can be patched to use the
`geventhttpclient` wrappers. For `httplib2`, patch **before** importing it, otherwise its `super()`
calls will fail.

```python
import geventhttpclient.httplib

geventhttpclient.httplib.patch()

import httplib2
```

> `gevent.httplib` support for patching `http.client` was removed in
> [gevent 1.0](https://github.com/surfly/gevent/commit/b45b83b1bc4de14e3c4859362825044b8e3df7d6).
> `geventhttpclient` provides that missing functionality.

## HTTP/2 (experimental)

HTTP/2 is opt-in per client, mirroring `httpx`: pass `http2=True`. Nothing changes until you ask
for it. The protocol is handled by the optional [ngh2](https://pypi.org/project/ngh2/) package
(libnghttp2 bindings), which the `http2` extra installs:

```bash
pip install "geventhttpclient[http2]"
```

```python
from geventhttpclient import Session

with Session(http2=True) as s:
    r = s.get("https://nghttp2.org/")
    print(r.status_code, r.content)
```

The client then advertises ALPN `h2` and `http/1.1`, multiplexes requests over one connection when
the server picks `h2`, and falls back to HTTP/1.1 transparently when it does not. Failures on the
h2 path, like a stream reset by the server or a lost connection, raise `HTTP2Error` from
`geventhttpclient.http2`, a subclass of the built-in `ConnectionError` like a reset connection on
HTTP/1.1; a timeout is an `HTTP2TimeoutError`, which is a `TimeoutError` as well. The
requests-compatible `Session` raises its `ConnectionError` and `ReadTimeout` for them,
`geventhttpclient.httpx` raises `httpx.RemoteProtocolError` and `httpx.ReadTimeout`, like httpx.
Connecting and the TLS handshake fail as on HTTP/1.1. Without ngh2, `http2=True` raises an
`ImportError`.

Certificates are verified as for HTTP/1.1, and `insecure`, `ssl_options` and `ssl_context_factory`
apply to both protocols. An `ssl_context_factory` has to return a new context on every call, as
the two protocols need different ALPN settings. `network_timeout` limits the time without progress
on a request, as it does for HTTP/1.1. Plain `http://` URLs and requests through a proxy stay on
HTTP/1.1.

Request and response bodies are held in memory as a whole; HTTP/2 is not the right choice yet for
very large transfers.

ngh2 ships wheels for Linux (x86_64, aarch64), macOS and 64-bit Windows. On other platforms, such
as Linux ppc64le or 32-bit Windows, pip builds it from source, which needs a C compiler and CMake.

## Low-level HTTPClient

`HTTPClient` is the building block all the interfaces above are built on. It has a built-in
connection pool and is greenlet safe by design, so a single instance can be shared among many
greenlets.

```python
from geventhttpclient import HTTPClient
from geventhttpclient.url import URL

url = URL("http://gevent.org/")
client = HTTPClient(url.host)
response = client.get(url.request_uri)
print(response.status_code)
body = response.read()
client.close()
```

The `headers` given to `HTTPClient` are sent with every request; a `None` value there leaves out the
default header of that name, like `HTTPClient(host, headers={"User-Agent": None})`.

### Concurrency

```python
import gevent.pool
from geventhttpclient import HTTPClient, URL

url = URL("https://httpbingo.org/")
client = HTTPClient.from_url(url, concurrency=10)


def fetch(i):
    response = client.get(f"/delay/1?i={i}")  # blocks until a connection is free
    return response.status_code


pool = gevent.pool.Pool(20)
results = pool.map(fetch, range(100))
client.close()
```

`concurrency` limits the number of connections in the pool. Greenlets beyond that limit wait for a
free connection.

### Streaming responses

Response bodies are read incrementally from the socket, so large responses never have to be held in
memory.

- `read(n)` returns up to `n` bytes.
- `readline(sep)` returns one line. Pass `b"\n"` for line-oriented payloads; the default separator
  is the one that terminates HTTP headers.
- Iterating a response yields `block_size`-sized chunks, **not** lines.

Line by line:

```python
import json
from geventhttpclient import HTTPClient, URL

url = URL("http://httpbingo.org/stream/6")
client = HTTPClient.from_url(url)
response = client.get(url.request_uri)
assert response.status_code == 200

line = response.readline(b"\n")
while line:
    print(json.loads(line)["id"])
    line = response.readline(b"\n")
```

Chunk by chunk (flat memory usage):

```python
from geventhttpclient import HTTPClient, URL

url = URL("https://proof.ovh.net/files/1Mb.dat")
client = HTTPClient.from_url(url)
response = client.get(url.request_uri)
assert response.status_code == 200

CHUNK_SIZE = 1024 * 16  # 16 KB
with open("1Mb.dat", "wb") as f:
    data = response.read(CHUNK_SIZE)
    while data:
        f.write(data)
        data = response.read(CHUNK_SIZE)
```

See [examples/oauth2.py](examples/oauth2.py) for an OAuth 2.0 client-credentials example that
consumes a line-delimited response while it streams.

### Chunked request bodies

Add the `Transfer-Encoding: chunked` header to have the body chunk-encoded automatically:

```python
from geventhttpclient import HTTPClient, URL

url = URL("http://httpbingo.org/")
client = HTTPClient.from_url(url)
data = b"some data block\n" * 100

response = client.post(
    "/post",
    body=data,
    headers={"Transfer-Encoding": "chunked"},
)
```

Bodies of unknown length are chunk-encoded automatically, so generators and iterables of bytes work
too:

```python
# continuing from the snippet above
def generate_data():
    for i in range(100):
        yield b"some data block\n"


response = client.post("/post", body=generate_data())
```

Chunked encoding requires HTTP/1.1; HTTP/1.0 requests raise a `ValueError`. A user-provided
`Content-Length` header is dropped when chunked encoding is used. Otherwise it has to match the
length of the body, and a user-provided `Transfer-Encoding` has to end in `chunked` and name it only
once, or the request raises a `ValueError` before anything is sent. `Transfer-Encoding: identity`
as the whole value means no transfer coding and is not sent; within a list of codings it raises a
`ValueError`.

### Proxy support

Plain HTTP requests are forwarded with an absolute request URI. HTTPS requests are tunneled via
`CONNECT`, optionally with `Basic` proxy authentication:

```python
client = HTTPClient(
    "target.example.com",
    port=443,
    ssl=True,
    proxy_host="proxy.example.com",
    proxy_port=3128,
    proxy_user="user",
    proxy_password="pass",
)
```

The same keyword arguments are accepted by `UserAgent` and `HTTPClientPool`. Any 2xx answer to
the `CONNECT` request opens the tunnel; any other answer raises `ProxyError`.

### TLS

`insecure=True` (on `HTTPClient`, `UserAgent`, `HTTPClientPool` and the `Session` of the requests
surface) switches off only the check of the host name. With the default context, the certificate
chain is still verified, against `ssl_options={"ca_certs": ...}` or the default CA bundle, so a
self-signed certificate is refused unless it is in `ca_certs`. With an `ssl_context_factory`, the
context it returns decides whether the chain is verified.

The name sent as SNI and checked against the certificate is `ssl_options["server_hostname"]`;
without it, the host of the `Host` header given to `HTTPClient` when there is an
`ssl_context_factory`, and the host of the client otherwise.

## Exceptions

The exceptions of the package live in `geventhttpclient.errors` and are exported from the package
root as well:

- `HTTPParseError` (an `http.client.HTTPException`): the response could not be parsed
  - `HTTPConnectionClosed`: the connection was closed before the response was complete
  - `HTTPProtocolViolationError`: the server sent data after the end of the response
- `ConnectTimeoutError` (a `TimeoutError`): connecting, including a proxy tunnel and the TLS
  handshake, timed out
- `WriteTimeoutError` (a `TimeoutError`): sending the request, its body included, timed out;
  `geventhttpclient.httpx` raises `httpx.WriteTimeout`, and the requests-compatible `Session`, like
  requests, `ConnectionError(('Connection aborted.', error))`
- `HostResolutionError` (a `socket.gaierror`): the host or the proxy resolved to no address; the
  requests-compatible `Session` raises its `ConnectionError`, `geventhttpclient.httpx` raises
  `httpx.ConnectError`, as for any failed name resolution
- `PoolClosedError` (a `RuntimeError`): a request on a closed client, also one that waited for a
  connection while the client was closed; the requests-compatible `Session` raises its
  `ConnectionError`, `geventhttpclient.httpx` raises it as it is, like httpx a `RuntimeError`
- `InvalidURL` (a `ValueError`): a URL cannot be requested: it has no host, a bad port or IPv6
  address, or an invalid percent-escape sequence. It is raised before anything is sent
  - `MissingSchemeError`, `UnsupportedSchemeError`: the URL has no scheme, or one other than `http`
    and `https`
- `RequestError`: raised by `UserAgent` and `Session`; carries the `url`
  - `RetriesExceeded`, `BadStatusCode`, `EmptyResponse`, `UnrewoundBodyError`,
    `UnsupportedRedirectSchemeError`
  - `TooManyRedirectsError` (a `RetriesExceeded`): a request was redirected more often than its
    `max_redirects` allow; the requests-compatible `Session` raises its `TooManyRedirects` and
    `geventhttpclient.httpx` raises `httpx.TooManyRedirects`
  - `ProxyError` (a `ConnectionError` and, as before, a `RuntimeError`): the proxy answered the
    `CONNECT` request with a status other than 2xx, or closed the connection before answering; its
    `status_code` and `status_line` are those of the answer, `None` without one. The
    requests-compatible `Session` raises its `ProxyError` and `geventhttpclient.httpx` raises
    `httpx.ProxyError`, both subclasses
- `ContentDecodingError` (a `ValueError`): the body of a response cannot be decoded from its gzip,
  deflate or br content coding; `geventhttpclient.httpx` raises `httpx.DecodingError` and
  `geventhttpclient.requests` its `ContentDecodingError`. A body with an unknown content coding is
  not decoded, and comes back as received
- `StreamConsumedError` (a `RuntimeError`): an iterator already read the body of a response from
  the stream, without keeping it; read `.content` before iterating to iterate more than once. The
  requests-compatible `Session` raises a subclass that is a `TypeError` too, like in `requests`,
  and `geventhttpclient.httpx` raises `httpx.StreamConsumed`

`geventhttpclient.requests.ConnectionError` is the `ConnectionError` of requests. In the package
root, `geventhttpclient.errors` and `geventhttpclient.useragent`, `ConnectionError` is a deprecated
alias of `RequestError`; it warns on use and is not part of `import *`, so it does not shadow the
builtin `ConnectionError`.

The modules that defined them before, like `geventhttpclient.useragent`, still export them. The
shims keep their stdlib-mirroring exceptions: `geventhttpclient.requests.exceptions` has the
requests hierarchy, `geventhttpclient.httpx` the httpx hierarchy and `geventhttpclient.httplib` has
`RemoteDisconnected`.

## Benchmarks

**These numbers measure client-side CPU efficiency (HTTP parsing and per-request overhead), not
transfer speed.**

The benchmark sends 10,000 `GET` requests to a local nginx in its default configuration, with
concurrency 10. The loopback server answers in microseconds, so the run is bound by the client's
CPU. It therefore shows how much work each client spends per request, and nothing about how fast
data moves over a network.

| HTTP Client        | Requests/s |
|--------------------|-----------:|
| GeventHTTPClient   |       5600 |
| Httplib2 (patched) |       1990 |
| Urllib3            |       1630 |
| Requests           |        957 |
| Httpx              |        757 |

*Linux (x86_64), Python 3.14.7, gevent 26.9.0, gevent-monkey-patched*

Over real network connections, latency and bandwidth dominate, and the differences between clients
largely disappear. The lower overhead matters mainly when a client has to handle very many small
requests or responses on limited CPU. Note also that `httpx` is better used with `asyncio` than with
`gevent`.

Details and instructions to reproduce: [benchmarks/README.md](benchmarks/README.md).

## Development

The `llhttp` parser is vendored as a git submodule. Clone with `--recurse-submodules` (or run
`git submodule update --init`), then:

```bash
uv sync                      # the dev group: pytest, mypy, requests, …
uv run pytest                # gevent-monkey-patched (default)
NON_GEVENT=1 uv run pytest   # without patching (see issue #241)
```

The benchmark harness needs the extra on top: `uv sync --extra benchmarks`.

How to contribute, and the conventions code and tests hold to: [CONTRIBUTING.md](CONTRIBUTING.md).
See also [CHANGELOG.md](CHANGELOG.md), [RELEASING.md](RELEASING.md) and [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE-MIT)
