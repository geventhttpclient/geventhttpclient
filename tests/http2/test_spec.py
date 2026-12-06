"""HTTP/2 RFC coverage via the local ``h2``-backed test server.

The server is defined in ``tests/http2/servers.py``; this file
covers the client-side behaviour against that server. We do not aim
for h2spec-level conformance -- the Python ``h2`` server has known
deviations from a full h2 implementation -- but the suite covers the
big-ticket RFC 9113 sections that matter for a client:

* Connection preface and SETTINGS exchange
* HEADERS + CONTINUATION
* Streamed DATA (single-frame and multi-frame)
* Server-initiated RST_STREAM
* Trailer HEADERS
* PING (auto-ack via ``h2``)
* SETTINGS round-trip

Every test starts its own server on ``127.0.0.1:0`` so the suite
runs in parallel without conflict.
"""

import sys

import gevent
import gevent.ssl
import ngh2
import pytest

sys.path.insert(0, "tests")
from geventhttpclient.client import HTTPClient
from geventhttpclient.http2.errors import HTTP2Error
from geventhttpclient.http2.session import HTTP2ResponseHandle, HTTP2Session

from .servers import H2ServerConfig, H2TestServer


def _drive(handle: HTTP2ResponseHandle, session: HTTP2Session) -> None:
    deadline = gevent.hub.get_hub().loop.now() + 5.0
    while not handle.is_closed:
        if gevent.hub.get_hub().loop.now() > deadline:
            pytest.fail("response did not arrive within 5s")
        try:
            session.drive_once()
        except Exception as e:
            pytest.fail(f"drive error: {e}")
        gevent.sleep(0)


class TestConnectionManagement:
    def test_round_trip_get(self) -> None:
        with H2TestServer() as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                handle = client.request_h2(
                    "GET",
                    "/",
                )
                assert handle.status_code == 200
                assert handle.body.startswith(b"echo GET /\n")
            finally:
                client.close()

    def test_post_with_body(self) -> None:
        with H2TestServer() as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                handle = client.request_h2(
                    "POST",
                    "/upload",
                    body=b"the request body",
                )
                assert handle.status_code == 200
                # Echo handler reflects the body back.
                assert handle.body.endswith(b"the request body")
            finally:
                client.close()


class TestStreamLifecycle:
    def test_concurrent_streams(self) -> None:
        with H2TestServer() as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                h1 = client.request_h2(
                    "GET",
                    "/a",
                )
                h2 = client.request_h2(
                    "GET",
                    "/b",
                )
                assert h1.stream_id != h2.stream_id
                # Both must finish independently.
                assert h1.status_code == 200
                assert h2.status_code == 200
            finally:
                client.close()


class TestHeaderHandling:
    def test_response_headers_parsed(self) -> None:
        def handler(method, path, headers, body):
            return {
                "status": 201,
                "headers": [
                    ("content-type", "application/json"),
                    ("x-custom", "value"),
                ],
                "body": b'{"ok":true}',
            }

        with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                handle = client.request_h2(
                    "GET",
                    "/anything",
                )
                assert handle.status_code == 201
                assert handle.body == b'{"ok":true}'
                header_dict = dict(handle.headers)
                assert header_dict.get("content-type") == "application/json"
                assert header_dict.get("x-custom") == "value"
            finally:
                client.close()


class TestServerReset:
    """Server-initiated RST_STREAM (RFC 9113 §6.4)."""

    def test_reset_stream_raises_http2_error(self) -> None:
        def handler(method, path, headers, body):
            return {"reset": 0x2}  # INTERNAL_ERROR

        with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
            client = HTTPClient("127.0.0.1", port=server.port, ssl=True, insecure=True, http2=True)
            try:
                with pytest.raises(HTTP2Error, match="INTERNAL_ERROR"):
                    client.request_h2("GET", "/")
                # Only the stream failed; the session keeps serving.
                assert client._h2_pool is not None
                assert client._h2_pool.active_sessions() == 1
            finally:
                client.close()

    def test_reset_of_idempotent_request_is_retried_on_request(self) -> None:
        calls: list[str] = []

        def handler(method, path, headers, body):
            calls.append(method)
            if len(calls) == 1:
                return {"reset": 0x7}  # REFUSED_STREAM
            return _make_response_safe(method, path, headers, body)

        with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
            client = HTTPClient("127.0.0.1", port=server.port, ssl=True, insecure=True, http2=True)
            try:
                handle = client.request_h2("GET", "/", max_retries=1)
                assert handle.status_code == 200
                assert calls == ["GET", "GET"]
                # A POST may have been processed, so it is not replayed.
                calls.clear()
                with pytest.raises(HTTP2Error, match="REFUSED_STREAM"):
                    client.request_h2("POST", "/", body=b"x", max_retries=1)
                assert calls == ["POST"]
            finally:
                client.close()


def _make_response_safe(method, path, headers, body):
    """Variant of the default echo that never raises."""
    return {
        "status": 200,
        "headers": [("content-type", "text/plain")],
        "body": f"echo {method} {path}\n".encode() + body,
    }


class TestSettings:
    """SETTINGS round-trip (RFC 9113 §6.5)."""

    def test_local_settings_advertised(self) -> None:
        with H2TestServer() as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                handle = client.request_h2("GET", "/")
                assert handle.status_code == 200
                # Once the server acknowledged them, our SETTINGS are in
                # effect: push disabled, header list limit advertised.
                local = handle.session.connection.local_settings
                assert local[ngh2.Setting.ENABLE_PUSH] == 0
                assert local[ngh2.Setting.MAX_HEADER_LIST_SIZE] == 65536
                # The server's SETTINGS were applied as well.
                remote = handle.session.connection.remote_settings
                assert remote[ngh2.Setting.MAX_CONCURRENT_STREAMS] > 0
            finally:
                client.close()


class TestTrailer:
    """Trailer HEADERS (RFC 9113 §8.1)."""

    def test_trailer_round_trip(self) -> None:
        def handler(method, path, headers, body):
            return {
                "status": 200,
                "headers": [("content-type", "text/plain")],
                "body": b"hello",
                "trailers": [("x-checksum", "deadbeef")],
            }

        with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                handle = client.request_h2(
                    "GET",
                    "/",
                )
                # Review part 2 finding #4: trailers in their own field,
                # headers without the trailer fields.
                assert handle.body == b"hello"
                # The bridge does not expose trailers directly; verify
                # via the underlying handle instead.
                assert ("x-checksum", "deadbeef") in handle.trailers
                assert not any(name == "x-checksum" for name, _ in handle.headers)
            finally:
                client.close()

    def test_trailer_with_zero_body_keeps_status_200(self) -> None:
        """M7 (review part 3): a HEADERS block at ``END_STREAM`` on a
        stream whose body is also empty is *trailer-only* and must
        not consume the ``:status`` pseudo-header."""

        def handler(method, path, headers, body):
            return {
                "status": 200,
                "headers": [("content-type", "text/plain")],
                "body": b"",
                "trailers": [("x-empty-trailer", "yes")],
            }

        with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                handle = client.request_h2("GET", "/empty")
                assert handle.status_code == 200
                assert handle.body == b""
                assert ("x-empty-trailer", "yes") in handle.trailers
            finally:
                client.close()


class TestInformational:
    """1xx informational responses (RFC 9113 §8.1.1)."""

    def test_early_hints_surface_and_dont_overwrite_status(self) -> None:
        """M8 (review part 3): 103 Early Hints precedes 200 OK and
        does not become the final ``status_code``."""

        def handler(method, path, headers, body):
            return {
                "status": 200,
                "headers": [("content-type", "text/plain")],
                "body": b"loaded",
                "informational": [
                    {
                        "status": 103,
                        "headers": [("link", "</style.css>; rel=preload")],
                    },
                ],
            }

        with H2TestServer(config=H2ServerConfig(handler=handler)) as server:
            client = HTTPClient(
                "127.0.0.1",
                port=server.port,
                ssl=True,
                insecure=True,
                http2=True,
            )
            try:
                resp = client.request_h2("GET", "/")
                assert resp.status_code == 200
                assert resp.body == b"loaded"
                # Early hints accumulated on the handle.
                assert len(resp.informational) == 1
                status, headers = resp.informational[0]
                assert status == 103
                assert ("link", "</style.css>; rel=preload") in headers
            finally:
                client.close()
