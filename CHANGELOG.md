# Changelog

API changes, deprecations and notable fixes. CI and packaging noise is
left out unless it affects users of the package.

## 2.7.1 (2026-12-26)

### Security

- A CR or LF in a multipart field or file name ended the `Content-Disposition` header of its part,
  so an untrusted name could add headers to the part. CR and LF are now percent-encoded as `%0D` and
  `%0A`, like the double quote, as in the HTML standard. Reported by Marco

### Changed

- The content type and the extra headers of a multipart part are checked like request headers: a
  line break in a value or a field name that is not a token raises `ValueError` before anything is
  sent, and a list value is sent as one line per item
- A custom multipart boundary must be one of RFC 2046, and part content that contains the delimiter
  of the boundary raises `ValueError`, as it would add parts of its own

## 2.7.0 (2026-12-24)

### Added

- `geventhttpclient.errors`, which holds all exceptions of the package; they are also exported from
  the package root, and the old import paths still work
- New exceptions: `ConnectTimeoutError`, `WriteTimeoutError`, `HostResolutionError`,
  `PoolClosedError`, `ProxyError`, `TooManyRedirectsError`, `MissingSchemeError`,
  `UnsupportedSchemeError`, `ContentDecodingError` and `StreamConsumedError`; the README says when
  each is raised
- `from geventhttpclient import requests` has the requests API: `Response`, `codes`, the request
  functions, the exceptions of requests and the modules `exceptions`, `status_codes`, `api` and
  `auth`, with `HTTPBasicAuth`
- `geventhttpclient.session()`, and a `timeout` for the request functions like
  `geventhttpclient.get()`: a number or a `(connect, read)` tuple, like in requests
- `geventhttpclient.httpx` has `Timeout`, `codes`, `USE_CLIENT_DEFAULT` and the missing exception
  classes of httpx. `httpx.Client` takes `cookies`, `verify`, `proxy`, `trust_env` and `headers`,
  has `headers`, `cookies` and `params` attributes, and takes `auth` per request. `httpx.Response`
  has `reason_phrase`, `is_closed`, `is_stream_consumed`, `default_encoding` and `extensions`
- A `None` value in the `headers` of `HTTPClient` leaves out the default header of that name
- `geventhttpclient.header.copy_headers()`, a case-insensitive copy of request headers

### Changed

- `Session`, the request functions like `geventhttpclient.get()`, `httpx.Client` and the httpx
  module functions no longer retry a request by default, like requests and httpx; before, an
  idempotent request was sent up to 4 times. `Session(max_retries=...)` still retries, and
  `UserAgent` keeps its default of 3 retries
- `Session.request` reads the body unless `stream=True`, and the request methods of `httpx.Client`
  read it unless `stream()` is used, like requests and httpx. Before, an unread response kept its
  connection, and the next request to the same host could hang
- The httpx module functions like `httpx.get()` follow redirects only with
  `follow_redirects=True`, like httpx, and each call has a client and cookie jar of its own
  instead of one shared by all calls
- `Session`, the request functions and the body accesses of their responses raise the exceptions
  of requests, from `geventhttpclient.requests.exceptions`, instead of engine errors like
  `RetriesExceeded`, `TimeoutError`, `ConnectionRefusedError` or `HTTPParseError`. Code that
  catches the engine errors around `Session` calls has to catch the requests classes; the engine
  error is the `__cause__`
- The httpx surface raises the exceptions of httpx, with the hierarchy of httpx: `ConnectTimeout`,
  `ReadTimeout` or `WriteTimeout` for a timeout, `ConnectError` for a failed TLS handshake or name
  resolution, `RemoteProtocolError` for a malformed or cut off response, also while the body is
  read. Errors that do not come from the transport, like `KeyboardInterrupt` or a `ValueError`,
  are no longer turned into `NetworkError`
- `httpx.InvalidURL` is no longer an `httpx.HTTPError`, like in httpx, and a URL without a scheme
  or with one other than `http` and `https` raises `httpx.UnsupportedProtocol`
- `raise_for_status()` of the requests surface raises `HTTPError` with the message of requests; it
  is still a `BadStatusCode`. `httpx.Response.raise_for_status()` raises for every status other
  than 2xx, like httpx
- `auth=`, of the request or else of the `Session` or `httpx.Client`, replaces an `Authorization`
  header, like in requests and httpx; before, the header won
- An unknown `ssl_options` key raises `ValueError` instead of being ignored. The keys that older
  versions passed to `ssl.wrap_socket`, like `cert_reqs`, are still accepted, with a `UserWarning`
  when their value is ignored
- `iter_content()`, `httpx.Response.iter_bytes()` and iterating a `UserAgent` response return the
  body with its gzip, deflate or br `Content-Encoding` undone, like requests and httpx;
  `iter_raw()`, `num_bytes_downloaded` and `UserAgent.download()` keep the bytes as received
- Reading the body of a response a second time from the stream, by iterating again or by
  `.content` after an iteration, raises `StreamConsumedError` instead of returning nothing or the
  rest of the body; `Session` responses raise a subclass that is also a `TypeError`, httpx
  responses `httpx.StreamConsumed`. Read `.content` first to iterate more than once
- `geventhttpclient.requests` and `geventhttpclient.httpx` are subpackages laid out like requests
  and httpx. `import geventhttpclient as requests` gives `Session`, `session()` and the request
  functions; use `from geventhttpclient import requests` for the whole requests API.
  `geventhttpclient.api` stays importable
- `useragent.ConnectionError` is renamed to `RequestError`, as the old name shadowed the builtin
  `ConnectionError`
- A URL without an `http` or `https` scheme or without a host raises `MissingSchemeError`,
  `UnsupportedSchemeError` or `InvalidURL` before anything is sent, instead of going out as plain
  HTTP or failing in the DNS lookup. `InvalidURL` is now a `ValueError`
- A failed proxy tunnel raises `ProxyError` and a request on a closed client `PoolClosedError`,
  both still a `RuntimeError`; a host without addresses raises `HostResolutionError`, a
  `socket.gaierror` and no longer a `RuntimeError`
- A corrupt or truncated gzip, deflate or br body raises `ContentDecodingError` (a `ValueError`)
  instead of a `zlib.error` or `brotli.error`. A body with several content codings is decoded in
  reverse order, and a body with an unknown coding comes back as received instead of raising
- A 301 or 302 redirect keeps the method and body of the request unless it is a POST, as RFC 9110
  says; requests and httpx turn every method into GET there
- `data=` given as a mapping or a list of pairs is form-encoded like a dict; list values become
  repeated fields, and fields whose value is `None` are left out
- `httpx.Client` follows at most 20 redirects, like httpx, instead of 30, and its `timeout` also
  applies to connecting
- `httpx.Response` behaves like the one of httpx: `read()` returns the whole body, `.text` is
  always a `str`, `iter_lines()` yields `str` and splits on all line breaks, `iter_bytes(n)` and
  `iter_text(n)` yield chunks of exactly `n`, `is_redirect` is true for every 3xx, and `elapsed`
  runs until the body is read or the response closed
- A caller `Content-Length` that does not match the body, a `Transfer-Encoding` that does not end
  in `chunked` or names it more than once, and `identity` within a list of codings raise
  `ValueError` before anything is sent
- `bytes` header values are sent decoded as latin-1 instead of as `b'...'`, and header values of
  types other than `str`, `int` and `bytes` raise `TypeError`
- `dict(headers)` and `{**headers}` of a `Headers` instance return the header values instead of
  the internally stored field and value tuples
- `params` are part of `request.url` and `response.url`, like in `requests`. They therefore also
  show up in error messages and in the `debug_stream` output, which contain the URL
- A request whose body can be read only once, like a generator or a pipe, is no longer sent again
  once the body has started, neither on a retry nor on a redirect that keeps the body. A file is
  sent again from the position it was first sent from, and its `Content-Length` counts from there
- `num_bytes_downloaded` of `geventhttpclient.httpx` responses counts the bytes as received, before
  decoding, for `.content` and all iterators
- `httpx.Response` no longer has the names it inherited from the requests surface (`ok`, `reason`,
  `raw`, `is_permanent_redirect`, `iter_content`, `request.body`), and it is always true in a
  boolean context, like in httpx
- The vendored llhttp parser is updated to 9.5.0; it accepts tabs around `Transfer-Encoding` and
  keeps a `Connection: close` after whitespace
- macOS is not tested in CI at the moment; macOS wheels are still built

### Deprecated

- `ConnectionError` in `geventhttpclient`, `geventhttpclient.errors` and
  `geventhttpclient.useragent`, an alias of `RequestError` that warns on use

### Fixed

- `HTTPClientPool`, and so `UserAgent` and the surfaces on top of it, could send an `https://`
  request over the plain-text connection of an `http://` URL to the same host and port
- A header value whose `str()` contains CR or LF no longer bypasses the header injection check
- List and tuple bodies, pipes, sockets and text-mode files are sent chunked, text as UTF-8,
  instead of failing or going out without framing; a mapping body raises `TypeError`
- A file body is sent only up to its announced length, and an empty one of POST, PUT or PATCH gets
  `Content-Length: 0`
- `ssl_options={"certfile": ...}` without `keyfile` was ignored; the certificate chain is now
  loaded, and `ssl_options["password"]` decrypts an encrypted key
- With an `ssl_context_factory`, the SNI name is taken from a `Host` header in any letter case and
  without its port, and a `TypeError` inside the factory is no longer swallowed
- A caller's `gevent.Timeout` propagates from `UserAgent` at once instead of being retried, and a
  non-idempotent request is no longer retried after a timeout while reading the body
- After an interim response like `103 Early Hints`, the final response is read in full instead of
  coming back empty or cut short
- Data after a complete response or a body sent to a HEAD request no longer replace the response;
  the connection is closed, and data after the response raises `HTTPProtocolViolationError`
- A connection whose server answered `Expect: 100-continue` with a final status is closed instead
  of being reused, which made the next request hang
- Requests on a closed `HTTPClient`, also those waiting for a connection, fail at once instead of
  hanging
- `read(-1)` no longer drops the last byte, and `read()` of a response whose connection was
  released early raises `HTTPConnectionClosed` instead of returning a partial body
- The iterators of a response yield the body after `.content` was read, instead of nothing, and
  text iterators decode compressed bodies; a text body cut inside a character ends with U+FFFD
- `Session(cookiejar=jar)` keeps an empty jar instead of replacing it
- `headers={"User-Agent": None}` on a `Session` or a request removes the default User-Agent
- Any 2xx answer of a proxy to `CONNECT` opens the tunnel, as RFC 9110 says, not only 200
- The `httplib` shim keeps connections alive, raises `RemoteDisconnected` when the server closes
  before answering, returns the reason phrase from `reason`, reads lines and has `readlines()`
  like `http.client`, no longer discards the body on `flush()`, and supports `CONNECT` tunnels
- A retried or redirected request sends its whole body again, instead of a truncated or empty one
- The connection pool slot is released when sending a request fails, also on an error of the body
  iterable, a `gevent.Timeout` or a killed greenlet; before, the pool ran dry and requests hung
- A response the server sends together with `100 Continue` is no longer lost when the sending of
  the body breaks afterwards, also on Windows
- `httplib2.Http` gives a client back to its pool after a failed request, instead of hanging once
  as many requests failed as it has clients, and `close()` returns and keeps it usable
- Headers given as a `Headers` instance together with `auth` or `json` are no longer sent twice,
  once with the field name as value
- Empty `params` no longer append a `&` to the query, `bytes` params work, and the params of a
  `URL` object are no longer dropped
- The responses in `history` keep the URL and request they belong to, instead of the ones of the
  last redirect
- An error response whose body cannot be decoded raises `BadStatusCode` instead of a decoding
  error; a body which fails to decode fails again on the next access instead of coming back empty;
  a HEAD or 304 response with a `Content-Encoding` has empty content
- `json()` of `UserAgent` responses decodes compressed bodies, also after `.content` was read
- `readline()` returns the last line of a body when it lacks the separator, instead of dropping it
- `bytearray` and `memoryview` bodies are sent, with the length of their bytes as `Content-Length`
- Connections with file descriptors above 1023 are reused instead of being dropped as dead
- A retried resumed download no longer duplicates data in the file, and `download()` raises
  `RetriesExceeded` instead of `UnboundLocalError` when all attempts fail

### Removed

- `geventhttpclient.httpx.URL`, which was the `URL` class of the engine, not that of httpx; use
  `geventhttpclient.URL`

## 2.6.3 (2026-12-20)

### Fixed

- Falsy JSON values are sent as JSON bodies by `requests.Session.request`:
  `json={}`, `json=[]`, `json=0`, `json=False` and `json=""` are now encoded
  instead of being treated as "no JSON body". `json=None` still means no
  JSON body, matching `requests`.

## 2.6.2 (2026-11-17)

### Changed

- A header whose value is `None` is no longer sent as the literal string
  `None`. `geventhttpclient.requests` leaves such a header out, like
  `requests` does, and a `None` in the request headers also drops the
  session header of the same name. Every other surface (`HTTPClient`,
  `geventhttpclient.httpx`) raises a `TypeError`, like `httpx` does.

## 2.6.1 (2026-10-09)

### Added

- Python 3.15 is supported explicitly

## 2.6.0 (2026-10-05)

### Added

- Type annotations across the package, with a `py.typed` marker
- Basic auth added: `BasicAuth("user", "pass")`, or the `requests`-style
  `("user", "pass")` tuple, on a `Session` or a single request
- `geventhttpclient.httpx`, an httpx-compatible client on the same engine
- Requests compatibility improved: `history`, `elapsed`, `cookies`,
  `links`, `encoding`, `iter_content()`, `iter_lines()`, `json()`,
  `bool()`, `close()` and `raise_for_status` with the response attached
- `insecure` on `UserAgent`, for TLS targets without a verified chain
- `CompatRequest` derives from `urllib.request.Request`, so cookie jars
  work without workarounds

### Changed

- Header field names and values are `str` instead of `bytes`
- Multi-value headers send one field line per element (RFC 9110)
- Redirect resolution follows RFC 3986; other schemes raise
  `UnsupportedRedirectSchemeError`
- Retries after a transmission error are limited to idempotent methods
- Empty bodies on POST, PUT and PATCH send `Content-Length: 0`
- `check_hostname`, `cert_file` and `key_file` are deprecated in favour of
  a custom SSL context; `check_hostname` now defaults to `True`
- Require `gevent>=25.9`

### Fixed

- The request head is validated and encoded as latin-1, like
  `http.client`, instead of allowing header smuggling
- `requests` and `urllib3` work again through the `httplib` shim
- Error statuses and redirects come through the httplib2 wrapper
- 307/308 redirects resend the body, and `Authorization` is dropped when
  a redirect leaves the origin
- `URL.redirect` keeps the base path and query
- Requests retain semicolon path parameters, including after redirects
- `follow_redirects=False` is honoured by the `httpx.Client` shortcuts

### Removed

- `Headers.iteroriginal()` and `Headers.iget()`; use `items()` and
  `getlist()`
- The unmaintained `oauth2` extra

## 2.5.1 (2026-09-30)

### Fixed

- Requests with `body=None` sent an empty chunked body

## 2.5.0 (2026-09-28)

### Added

- Type annotations for the core modules, checked by `mypy` in CI

### Changed

- Require Python 3.11 or newer and a working `ssl` module; `urllib3` is
  no longer a dependency
- `read()` and `readline()` return `bytes` instead of `bytearray`,
  `readline()` on a released response raises `HTTPConnectionClosed`
- Header fragments decode as latin-1; the previous UTF-8 decoding
  crashed the interpreter on non-UTF-8 header bytes

### Fixed

- The body parameter of `delete()` and `trace()` works again

## 2.4.0 (2026-09-28)

### Added

- `Expect: 100-continue` handling and interim 1xx responses
- CONNECT tunneling with Basic proxy authentication via `proxy_user` and
  `proxy_password`
- Chunked transfer encoding for request bodies, used automatically for
  bodies of unknown length
- 308 redirects

### Changed

- The llhttp parser moved to v9.4.3, including the CVE-2024-27982 fix

## 2.3.9 (2026-03-03)

### Fixed

- Stale-connection validation works with the stdlib SSL implementation

## 2.3.8 (2026-02-22)

### Added

- Connection validation before reuse, so pooled connections closed by
  the server are no longer handed out

## 2.3.6 (2025-12-07)

### Changed

- Python 3.13 and 3.14 are supported explicitly

## 2.3.5 (2025-10-26)

### Fixed

- `Headers.extend()` overwrote values of duplicate fields instead of
  appending them

## 2.3.4 (2025-06-11)

### Fixed

- URL quoting for path and query components

## 2.3.3 (2024-11-24)

### Fixed

- `ssl_options` handling in the connection pool

## 2.3.1 (2024-04-18)

### Fixed

- Backwards compatibility with locust after the 2.3.0 restructuring

## 2.3.0 (2024-04-18)

### Added

- A thin `requests` compatibility layer (`geventhttpclient.requests`)
  with a `Session` speaking the requests-style API subset

## 2.2.1 (2024-04-16)

### Changed

- URL parsing is delegated to the standard library
- `max_retries` and `max_redirects` no longer count the initial attempt

## 2.2.0 (2024-04-12)

### Fixed

- `Headers` preserves the original case even for headers with duplicate
  field names
- Patching `http.client` worked only partially
