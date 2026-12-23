"""Compatibility tests for the httplib2 wrapper.

The wrapper pools real httplib2.Http clients, so httplib2 itself is
installed as a dev dependency and these tests skip without it. The
binding of httplib2 onto our gevent connection classes happens at the
import of geventhttpclient.httplib2.
"""

import http.client
import time

import gevent
import gevent.pool
import pytest

import geventhttpclient.httplib
from geventhttpclient import httplib2
from tests.common import LISTENER_URL, keep_alive_server, wsgiserver

httplib2_module = pytest.importorskip("httplib2")


def echo_handler(env, start_response):
    if env["PATH_INFO"] == "/redirect":
        start_response("302 Found", [("Location", "/target")])
        return []
    body = env["wsgi.input"].read() if env["REQUEST_METHOD"] == "POST" else b""
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [body if body else b"body of " + env["PATH_INFO"].encode()]


def slow_echo_handler(env, start_response):
    gevent.sleep(0.3)
    start_response("200 OK", [])
    return [b"body of " + env["PATH_INFO"].encode()]


def assert_same_result(expected_path, response, content):
    assert isinstance(response, httplib2_module.Response)
    assert response.status == 200
    assert response.fromcache is False
    assert response["content-type"] == "text/plain"
    assert content == b"body of " + expected_path.encode()


class StockHTTPConnection(http.client.HTTPConnection):
    """The connection of httplib2 on http.client, which the wrapper replaces."""

    def __init__(self, host, timeout=None, proxy_info=None):
        super().__init__(host, timeout=timeout)


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        ("200 OK", [("Content-Type", "text/plain")]),
        ("404 Not Found", [("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]),
    ],
    ids=["ok", "not-found-with-cookies"],
)
def test_request_matches_a_plain_httplib2_client(status, headers):
    def handler(env, start_response):
        start_response(status, headers)
        return [b"body of " + env["PATH_INFO"].encode()]

    with wsgiserver(handler):
        plain = httplib2_module.Http()
        reference = plain.request(LISTENER_URL + "some/path", connection_type=StockHTTPConnection)
        pooled = httplib2.Http(concurrency=3).request(LISTENER_URL + "some/path")
    results = []
    for response, content in (reference, pooled):
        assert isinstance(response, httplib2_module.Response)
        # the clock may tick between the two requests
        response.pop("date", None)
        results.append((dict(response), response.reason, response.version, content))
    assert results[0] == results[1]


def test_post_sends_body_and_headers():
    with wsgiserver(echo_handler):
        for client in (httplib2_module.Http(), httplib2.Http()):
            response, content = client.request(
                LISTENER_URL + "upload",
                method="POST",
                body=b"payload",
                headers={"X-Custom": "present"},
            )
            assert response.status == 200
            assert content == b"payload"


def test_redirects_are_followed_and_kept_in_previous():
    with wsgiserver(echo_handler):
        for client in (httplib2_module.Http(), httplib2.Http()):
            response, content = client.request(LISTENER_URL + "redirect")
            assert response.status == 200
            assert content == b"body of /target"
            assert response.previous.status == 302


def test_not_found_comes_back_as_a_response():
    def not_found_handler(env, start_response):
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"gone"]

    with wsgiserver(not_found_handler):
        for client in (httplib2_module.Http(), httplib2.Http()):
            response, content = client.request(LISTENER_URL + "missing")
            assert response.status == 404
            assert content == b"gone"


@pytest.mark.parametrize(
    ("close_after_response", "connections"),
    [(False, 1), (True, 2)],
    ids=["keep-alive", "closed-by-server"],
)
def test_connection_is_kept_alive_until_the_server_closes_it(close_after_response, connections):
    """httplib2 sends a request again on a new connection when the server
    closed the kept alive one."""
    keep_alive = keep_alive_server(close_after_response=close_after_response)
    with keep_alive as accepted, gevent.Timeout(5):
        client = httplib2_module.Http()
        for _ in range(2):
            response, content = client.request(LISTENER_URL)
            assert (response.status, content) == (200, b"ok")
        client.close()
    assert len(accepted) == connections


def test_constructor_kwargs_reach_the_pooled_clients():
    with wsgiserver(echo_handler):
        response, content = httplib2.Http(timeout=5, concurrency=2).request(LISTENER_URL + "kwargs")
        assert_same_result("/kwargs", response, content)


def test_pooled_requests_run_concurrently():
    with wsgiserver(slow_echo_handler):
        client = httplib2.Http(concurrency=3)
        group = gevent.pool.Pool(size=3)
        started = time.monotonic()
        jobs = [
            group.spawn(client.request, LISTENER_URL + path) for path in ("one", "two", "three")
        ]
        group.join()
        duration = time.monotonic() - started
    assert [job.value[1] for job in jobs] == [
        b"body of /one",
        b"body of /two",
        b"body of /three",
    ]
    # three sequential requests would take about 0.9s, concurrency must
    # keep the wall time clearly below it even on slow runners
    assert duration < 0.8, f"requests were serialized ({duration:.2f}s)"


def test_the_binding_runs_httplib2_on_the_gevent_connections():
    assert issubclass(
        httplib2_module.HTTPConnectionWithTimeout,
        geventhttpclient.httplib.HTTPConnection,
    )
    assert issubclass(
        httplib2_module.HTTPSConnectionWithTimeout,
        geventhttpclient.httplib.HTTPSConnection,
    )
    # the http.client patch is scoped to the import of the wrapper module
    import http.client

    assert http.client.HTTPConnection is not geventhttpclient.httplib.HTTPConnection


def test_configuration_boundary_of_the_pool():
    """Mutating configuration attributes cannot be spread over the pooled
    clients, configuration belongs into the constructor."""
    client = httplib2.Http(concurrency=2)
    assert not hasattr(client, "add_credentials")
    assert not hasattr(client, "follow_redirects")


def test_failed_requests_give_the_client_back_to_the_pool():
    client = httplib2.Http(concurrency=2)
    # nobody listens: more failures than pooled clients
    for _ in range(3):
        with gevent.Timeout(5), pytest.raises(ConnectionRefusedError):
            client.request(LISTENER_URL + "refused")


def test_close_keeps_the_client_usable():
    with wsgiserver(echo_handler):
        client = httplib2.Http(concurrency=2)
        assert_same_result("/before", *client.request(LISTENER_URL + "before"))
        with gevent.Timeout(5):
            client.close()
        pooled = list(client.pool.queue.queue)
        assert len(pooled) == 2
        assert all(not pooled_client.connections for pooled_client in pooled)
        with gevent.Timeout(5):
            assert_same_result("/after", *client.request(LISTENER_URL + "after"))
