# Changelog

API changes, deprecations and notable fixes. CI and packaging noise is
left out unless it affects users of the package.

## 2.7.0 (2026-12-23)

### Added

- `geventhttpclient.header.copy_headers()`, a case-insensitive copy of request headers

### Changed

- `dict(headers)` and `{**headers}` of a `Headers` instance return the header values instead of
  the internally stored field and value tuples
- `params` are part of `request.url` and `response.url`, like in `requests`. They therefore also
  show up in error messages and in the `debug_stream` output, which contain the URL
- A request whose body can be read only once, like a generator or a pipe, is no longer sent again
  once the body has started, neither on a retry nor on a 307/308 redirect. A file is sent again from
  the position it was first sent from, and its `Content-Length` counts from that position
- `num_bytes_downloaded` of `geventhttpclient.httpx` responses counts the bytes as received, before
  decoding, for `.content` and all iterators

### Fixed

- A retried or redirected request sends its whole body again, instead of a truncated or empty one
- The connection pool slot is released when sending a request fails, also on an error of the body
  iterable, a `gevent.Timeout` or a killed greenlet; before, the pool ran dry and requests hung
- A response the server sends together with `100 Continue` is no longer lost when the sending of
  the body breaks afterwards, also on Windows
- `httplib2.Http` gives a client back to its pool after a failed request, instead of hanging once
  as many requests failed as it has clients, and `close()` returns and keeps it usable
- Headers given as a `Headers` instance together with `auth` or `json` are no longer sent twice,
  once with the field name as value; an `authorization` header in any case wins over the auth of
  the session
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
