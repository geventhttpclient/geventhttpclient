"""The configuration of the Client of the httpx module: the defaults of
httpx, Timeout, and the engine options for its verify and proxy arguments."""

from __future__ import annotations

import ssl
from typing import Any, Union
from urllib.parse import unquote

import gevent.ssl

from geventhttpclient.url import URL as _URL

#: Like httpx, a client follows at most 20 redirects.
DEFAULT_MAX_REDIRECTS = 20


class _Unset:
    """The type of the default of a Timeout parameter that is not given."""


_UNSET = _Unset()

TimeoutTypes = Union[float, None, tuple[float | None, ...], "Timeout"]


class Timeout:
    """The timeouts of a client, with the constructor of httpx.

    The engine applies ``connect`` to establishing a connection and ``read``
    to every wait on the connection after that, sending included; ``write``
    and ``pool`` are kept but not applied: there is no separate write
    timeout, and the wait for a free connection is not limited.
    """

    connect: float | None
    read: float | None
    write: float | None
    pool: float | None

    def __init__(
        self,
        timeout: TimeoutTypes | _Unset = _UNSET,
        *,
        connect: float | None | _Unset = _UNSET,
        read: float | None | _Unset = _UNSET,
        write: float | None | _Unset = _UNSET,
        pool: float | None | _Unset = _UNSET,
    ) -> None:
        if isinstance(timeout, Timeout):
            if not all(value is _UNSET for value in (connect, read, write, pool)):
                raise ValueError("a Timeout given as the default takes no other timeouts")
            connect, read, write, pool = timeout.connect, timeout.read, timeout.write, timeout.pool
        elif isinstance(timeout, tuple):
            # (connect, read), optionally followed by write and pool
            connect, read, write, pool = (*timeout, None, None)[:4]
        elif timeout is _UNSET and _UNSET in (connect, read, write, pool):
            raise ValueError(
                "httpx.Timeout must either include a default, or set all four parameters explicitly."
            )
        # the timeout of every phase that is not given on its own
        default = timeout if timeout is None or isinstance(timeout, (int, float)) else None
        self.connect = default if isinstance(connect, _Unset) else connect
        self.read = default if isinstance(read, _Unset) else read
        self.write = default if isinstance(write, _Unset) else write
        self.pool = default if isinstance(pool, _Unset) else pool

    def as_dict(self) -> dict[str, float | None]:
        return {"connect": self.connect, "read": self.read, "write": self.write, "pool": self.pool}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Timeout) and self.as_dict() == other.as_dict()

    def __repr__(self) -> str:
        if len({self.connect, self.read, self.write, self.pool}) == 1:
            return f"Timeout(timeout={self.connect})"
        return (
            f"Timeout(connect={self.connect}, read={self.read}, "
            f"write={self.write}, pool={self.pool})"
        )


DEFAULT_TIMEOUT_CONFIG = Timeout(5.0)


def _create_unverified_context(cafile: str | None = None) -> ssl.SSLContext:
    """Return a TLS context that verifies neither the certificate nor the
    host name, for ``verify=False``."""
    context = gevent.ssl.create_default_context(cafile=cafile)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _get_verify_options(verify: bool | str | ssl.SSLContext) -> dict[str, Any]:
    """Return the engine options for the ``verify`` argument of httpx."""
    if isinstance(verify, ssl.SSLContext):
        raise NotImplementedError(
            "verify=<SSLContext> is not supported; pass ssl_context_factory or ssl_options"
        )
    if verify is True:
        return {}
    if verify is False:
        return {"insecure": True, "ssl_context_factory": _create_unverified_context}
    if isinstance(verify, str):
        return {"ssl_options": {"ca_certs": verify}}
    raise TypeError(f"verify must be a bool, a str or an SSLContext, not {type(verify).__name__}")


def _get_proxy_options(proxy: str | None) -> dict[str, Any]:
    """Return the engine options for a proxy URL; the engine talks plain
    HTTP to the proxy and tunnels https requests with CONNECT."""
    if proxy is None:
        return {}
    proxy_url = _URL(proxy)
    if proxy_url.scheme != "http":
        raise NotImplementedError(f"only an http proxy is supported, not {proxy!r}")
    return {
        "proxy_host": proxy_url.host,
        "proxy_port": proxy_url.port,
        "proxy_user": unquote(proxy_url.username) if proxy_url.username else None,
        "proxy_password": unquote(proxy_url.password) if proxy_url.password else None,
    }
