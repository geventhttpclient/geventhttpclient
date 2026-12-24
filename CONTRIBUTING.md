# Contributing

The way from a finding to a merged pull request, in the order it is gone, followed by the
[conventions](#conventions) that code and tests hold to.

## 1. Open an issue

- **No pull request without an issue.** Every change starts as an issue that says what is wrong or
  missing.
- **A bug is best reported as a detailed issue, not as a pull request.** State the call, its result
  and the result expected, with the versions of Python, gevent and geventhttpclient, and whether
  gevent is monkey patched. Where the surfaces differ (`HTTPClient`, `UserAgent`,
  `geventhttpclient.requests`, `geventhttpclient.httpx`, the `httplib` and `httplib2` shims), show
  each of them. What went over the wire helps most: the output of `debug_stream`, a packet capture
  or a minimal server that reproduces it. Such a report is worth more than a fix, because the right
  behaviour is often a decision that touches other surfaces.
- A question of behaviour is decided in its issue by the maintainer, before anything is written for
  it.
- An issue is for a finding that matters: a wrong request or response, a hang, a raw error, a
  missing feature, a performance problem. A minor remark (wording, naming, a missing test case)
  needs no issue: name it in the issue or pull request at hand.
- **A security vulnerability is not reported as an issue**, but privately, as described in
  [SECURITY.md](SECURITY.md).

## 2. Set up

The `llhttp` parser is vendored as a git submodule, and the dev tools are managed with
[uv](https://docs.astral.sh/uv/):

```sh
git clone --recurse-submodules https://github.com/geventhttpclient/geventhttpclient
cd geventhttpclient
uv sync                  # the dev group: pytest, mypy, requests, httplib2, ...
uvx pre-commit install
```

The [pre-commit](https://pre-commit.com/) hooks run on every commit: ruff formats and checks the
code, mypy the types, codespell the spelling and rumdl the markdown files (lines of at most 100
characters).

## 3. Make the change

- Follow the [conventions](#conventions) below.
- One pull request is for one issue, or for a group of issues that belong together. Anything else
  found on the way becomes an issue of its own.
- A change of behaviour comes with the tests that show it, and with its line in the
  [README](README.md) where it changes what the README says. The [CHANGELOG](CHANGELOG.md) is
  written at the release; the pull request says what changes for users.

## 4. AI usage

Coding assistants are common place nowadays and are welcome to be used.

- Work with a recent AI model, one of the most capable available.
- Make sure that your agent found and follows the [conventions](#conventions) of this project.
- Have the change reviewed by at least one other model than the one that wrote it.
- Review every line you hand in yourself, and understand it.

## 5. Run the tests

```sh
uv run pytest tests/test_client.py      # one file
uv run pytest -k redirect -x            # a selection
uv run pytest -m "not network"          # without the tests that need the internet
uv run pytest                           # the whole suite, monkey patched
NON_GEVENT=1 uv run pytest              # the whole suite without monkey patching
```

- Before a pull request is opened, the test files the change touches have run and pass, monkey
  patched and with `NON_GEVENT=1`.
- The test servers listen on one fixed local port (`tests/common.py`). The suite runs in one
  process, without `pytest -n`, and only one test run at a time on a machine.
- The continuous integration runs on every push to a pull request: Python 3.11 to 3.15 on Linux,
  Python 3.15 on Windows, a run without monkey patching, and mypy. macOS is not tested at the
  moment, as GitHub's hosted macOS runners are short of machines.
- A change to the hot path (the parser, `HTTPClient.request`, the connection pool, the response) is
  measured against master with the harness in [benchmarks](benchmarks/README.md).

## 6. Open the pull request

- It names the issue it closes and says what changed.
- It is merged when the continuous integration passes and no benchmark got slower by more than 5 %
  against master; a regression beyond that makes it unmergeable.
- **A pull request of a new contributor may be closed without a comment,** above all one that has
  no issue, solves what was not asked for, decides a question of behaviour by itself or comes
  without tests.

## Conventions

What the code of this package holds to, in three parts: the [behaviour](#behaviour) all surfaces
have in common, and how [code](#code) and [tests](#tests) are written.

### Behaviour

1. **Correct or refused.** A request goes out as asked, and a response comes back as received, or
   the call raises. Nothing is sent or returned that only looks right: a header value that would
   split the request head, a `None` sent as the string `None`, a body that does not match its
   `Content-Length`, a body that failed to decode and comes back empty.
2. **The standards first, then the library a surface stands in for.** HTTP behaviour follows RFC
   9110 and RFC 9112: a request is retried automatically only for an idempotent method, a redirect
   is resolved within the HTTP context. Where the standards leave room, a surface behaves like the
   library it stands in for: `geventhttpclient.requests` like requests, `geventhttpclient.httpx`
   like httpx, the `httplib` shim like `http.client`. Bugs and quirks of those libraries are not
   rebuilt.
3. **Nothing is lost silently.** What the server sent is not dropped, also not when the connection
   breaks afterwards. A request that is sent again carries its whole body, or it is not sent again.
4. **One rule for every surface.** A behaviour is implemented once, in the lowest layer it belongs
   to, and the surfaces on top use it. Where a surface deliberately differs, because the library it
   stands in for does, the code says so at that place.
5. **Refuse before sending.** A refusal comes before anything goes on the wire, wherever possible.
6. **The error says what is wrong:** a `TypeError` for a value of the wrong kind, a `ValueError` for
   a value that is not allowed.

### Code

- The core modules (`client`, `response`, `connectionpool`, `header`, `url`, `auth`) import nothing
  from the surfaces (`useragent`, `requests`, `httpx`, `api`, `httplib`, `httplib2`). The surfaces
  build on the core: `useragent` on the core modules, `requests` and `httpx` each on `useragent`;
  `httpx` never builds on `requests`.
- One central function per rule; no logic is duplicated between surfaces or code paths.
- A class does not change the private state of another object, and reads it through methods where
  they exist: the body of a response is read only through `_read_body()` and `readline()`.
- Functions start with a verb, checks with `is_`, `has_` or `should_`.
- The package is typed throughout and checked by mypy with `disallow_untyped_defs`.
- Docstrings: the first sentence says what the function does or returns. A behaviour taken from a
  standard names its RFC section. No issue numbers in docstrings.
- An optimization that is hard to read needs a clear win: more than 5 % of the run time of the
  function, or a large saving of memory. The code it replaces stays beside it as a comment where it
  shows what is computed.

### Tests

- Add a row, not a function: one test per rule and per path that can really differ, with the paths
  as parameters of `pytest.mark.parametrize`.
- A test of a fix fails without the fix.
- Tests talk to a real local server (`server`, `wsgiserver`, `header_echo_server` in
  `tests/common.py`) instead of mocks. Only what cannot be produced reliably, like a connect
  timeout, is patched.
- Helpers are reused from `tests/common.py`; a helper that a second test module needs moves there.
- Where the order of events matters, a test synchronizes with events, not with sleeps.
- A test that needs the internet is marked `network`. A test that relies on monkey patching lives
  in `tests/gevent_only`; every other test passes with and without `NON_GEVENT=1`.
