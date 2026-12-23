import gevent
import gevent.pool
import pytest

import geventhttpclient.httplib

httplib2 = pytest.importorskip("geventhttpclient.httplib2")


def job(client, url):
    response, content = client.request(url)
    assert content
    assert b"body" in content


@pytest.mark.network
def test_request_parallel():
    with geventhttpclient.httplib.patched():
        errors = []

        client = httplib2.Http(concurrency=5)
        group = gevent.pool.Pool(size=5)

        urls = ["https://google.com", "http://gevent.org", "https://github.com"]
        for url in urls:
            g = group.spawn(job, client, url)
            g.link_exception(lambda g: errors.append(g.exception))
        group.join()
        if errors:
            for e in errors:
                print(e)
            raise errors[0]


class _FakeClient:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    def request(self, *args, **kw):
        raise ConnectionRefusedError("nobody listens")


def test_client_pool_gets_clients_back_after_errors():
    pool = httplib2.ClientPool(_FakeClient, concurrency=2)
    for _ in range(3):
        with gevent.Timeout(1), pytest.raises(ConnectionRefusedError), pool.get() as client:
            client.request("http://127.0.0.1/")


def test_client_pool_close_closes_all_clients():
    clients = []

    def factory():
        clients.append(_FakeClient())
        return clients[-1]

    pool = httplib2.ClientPool(factory, concurrency=2)
    with gevent.Timeout(1):
        pool.close()
    assert [client.closed for client in clients] == [True, True]
