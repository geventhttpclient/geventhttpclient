"""
Drop-in replacement for httplib2. Make sure to monkey patch everything first!

import gevent.monkey
gevent.monkey.patch_all()

from geventhttpclient import httplib
httplib.patch()

from geventhttpclient import httplib2

http = httplib2.Http(concurrency=5)
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

import gevent.queue

import geventhttpclient.httplib


class _HttpClientLike(Protocol):
    """Whatever the wrapped library hands out has to be closeable."""

    def close(self) -> None: ...

    def request(self, *args: Any, **kw: Any) -> Any: ...


class ClientPool:
    """
    Pool implementation for HTTP clients, that weren't designed with concurrency in mind.
    Usage example:

    pool = ClientPool(MyHttpClient)
    with pool.get() as client:
        response = client.request("127.0.0.1")
    """

    def __init__(self, factory: Callable[[], _HttpClientLike], concurrency: int = 5) -> None:
        self.factory = factory
        self.queue: gevent.queue.Queue[_HttpClientLike] = gevent.queue.Queue(concurrency)
        for _ in range(concurrency):
            self.queue.put(factory())

    @contextmanager
    def get(self) -> Iterator[_HttpClientLike]:
        client = self.queue.get()
        try:
            yield client
        finally:
            # also after an error: a client which is not given back is lost
            # for the pool, and once all are lost, get() blocks forever
            self.queue.put(client)

    def close(self) -> None:
        # close the connections of the idle clients, but keep them in the
        # pool: like httplib2.Http, the pool stays usable after close().
        # Iterating over the gevent queue itself would wait for more items.
        for client in list(self.queue.queue):
            client.close()


with geventhttpclient.httplib.patched():
    import httplib2

    class Response(httplib2.Response):
        """httplib2.Response that takes a response of the httplib shim like a stdlib one.

        httplib2.Response takes the merged header fields, the status as str, the
        reason and the version only in its branch for an
        http.client.HTTPResponse. http.client is not patched at request time,
        so that isinstance check fails for the shim response, and the generic
        branch keeps the last line of each field and no reason or version.
        These are the steps of that http.client branch.
        """

        def __init__(self, info: Any) -> None:
            super().__init__(info)
            if isinstance(info, geventhttpclient.httplib.HTTPResponse):
                self.update((field.lower(), value) for field, value in info.headers.itermerged())
                self["status"] = str(info.status)
                self.reason = info.reason
                self.version = info.version

    httplib2.Response = Response

    class Http:
        """Imitate a httplib2.Http client. Except that it is now run concurrently."""

        def __init__(self, *args: Any, **kw: Any) -> None:
            self.concurrency = max(kw.pop("concurrency", 0), 2)  # never smaller than 2
            self.args = args
            self.kw = kw
            self.pool = ClientPool(self._http_factory, concurrency=self.concurrency)

        def _http_factory(self) -> Any:
            # httplib2.Http itself ships no annotations
            return httplib2.Http(*self.args, **self.kw)

        def request(self, *args: Any, **kw: Any) -> Any:
            with self.pool.get() as client:
                return client.request(*args, **kw)

        def close(self) -> None:
            self.pool.close()
