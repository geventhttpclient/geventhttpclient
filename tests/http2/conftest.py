"""Decide whether the HTTP/2 tests are collected at all.

They are left out as a whole in two cases, so the remaining suite still
runs:

* The optional ngh2 backend (or the h2 library the test servers are
  built on) is not installed.
* ``NON_GEVENT=1``: the tests need gevent's cooperative scheduling.
  H2TestServer serves from greenlets and the client's pump loop yields
  via gevent.sleep; unpatched, blocking SSL handshakes starve the server
  greenlet (CI showed handshake timeouts in the non-gevent job).
"""

import os
from importlib.util import find_spec

has_backends = find_spec("ngh2") is not None and find_spec("h2") is not None
is_gevent_patched = os.environ.get("NON_GEVENT") != "1"

collect_ignore_glob = [] if has_backends and is_gevent_patched else ["test_*.py"]

import gc  # noqa: E402

import pytest  # noqa: E402

_GC_MODE = os.environ.get("GHC_GC", "")


@pytest.fixture(autouse=True)
def _debug_gc(request):
    yield
    if _GC_MODE and any(part in request.node.nodeid for part in _GC_MODE.split(",")):
        gc.collect()
