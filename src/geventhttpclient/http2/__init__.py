"""HTTP/2 (RFC 9113) client support.

The protocol itself (framing, HPACK, flow control, validation) is
handled by the optional `ngh2 <https://pypi.org/project/ngh2/>`_
package, a sans-IO binding of libnghttp2. Install it with
``pip install 'geventhttpclient[http2]'``. This package adds the
gevent glue: the socket pump, per-stream response handles, the session
pool and the response wrappers used by
:mod:`geventhttpclient.useragent`.

Public API:

* :class:`HTTP2Error`, :class:`HTTP2TimeoutError`,
  :class:`HTTP2WireError`, :class:`HTTP2ConnectionPoolError` --
  failure types, all subclasses of the builtin ``ConnectionError``.
  Available without ngh2.
* :class:`HTTP2ConnectionPool` -- multiplexed session manager.
* :class:`HTTP2Session`, :class:`HTTP2ResponseHandle`,
  :class:`HTTP2Wire` -- socket pump plus per-stream handles.
* :class:`HTTP2Response`, :class:`HTTP2ResponseError`,
  :class:`HTTP2SocketResponseBridge` -- response wrappers.

Everything except the error types is imported on first access, so
``import geventhttpclient.http2`` works without ngh2; touching one of
the other names without it raises :class:`ImportError`.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from geventhttpclient.http2.errors import (
    HTTP2ConnectionPoolError,
    HTTP2Error,
    HTTP2TimeoutError,
    HTTP2WireError,
)

if TYPE_CHECKING:
    from geventhttpclient.http2.pool import HTTP2ConnectionPool
    from geventhttpclient.http2.response import (
        HTTP2Response,
        HTTP2ResponseError,
        HTTP2SocketResponseBridge,
    )
    from geventhttpclient.http2.session import HTTP2ResponseHandle, HTTP2Session, HTTP2Wire

# Names resolved lazily (PEP 562), mapped to the submodule defining them.
_LAZY_EXPORTS = {
    "HTTP2ConnectionPool": "pool",
    "HTTP2Response": "response",
    "HTTP2ResponseError": "response",
    "HTTP2SocketResponseBridge": "response",
    "HTTP2ResponseHandle": "session",
    "HTTP2Session": "session",
    "HTTP2Wire": "session",
}


def __getattr__(name: str) -> Any:
    submodule = _LAZY_EXPORTS.get(name)
    if submodule is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f"{__name__}.{submodule}"), name)


def is_available() -> bool:
    """Return whether the optional ngh2 backend can be imported."""
    try:
        import_module("ngh2")
    except ImportError:
        return False
    return True


__all__ = [
    "HTTP2ConnectionPool",
    "HTTP2ConnectionPoolError",
    "HTTP2Error",
    "HTTP2Response",
    "HTTP2ResponseError",
    "HTTP2ResponseHandle",
    "HTTP2Session",
    "HTTP2SocketResponseBridge",
    "HTTP2TimeoutError",
    "HTTP2Wire",
    "HTTP2WireError",
    "is_available",
]
