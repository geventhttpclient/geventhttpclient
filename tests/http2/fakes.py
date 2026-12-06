"""In-memory HTTP/2 peer for the session tests.

:class:`FakeServerSession` is the server end of a connection, driven by
hand: feed it the bytes the client wrote, and write the bytes it returns
back to the client. It is built on ``ngh2`` as well, which keeps these
tests free of sockets; interoperability with an independent HTTP/2
implementation is covered by the tests using :mod:`tests.http2.servers`.
"""

import ngh2

HeaderList = list[tuple[str, str]]


def encode_headers(headers: HeaderList) -> list[tuple[bytes, bytes]]:
    return [(name.encode("latin-1"), value.encode("latin-1")) for name, value in headers]


def decode_headers(headers: tuple[tuple[bytes, bytes], ...]) -> HeaderList:
    return [(name.decode("latin-1"), value.decode("latin-1")) for name, value in headers]


class FakeServerSession:
    """Sans-IO HTTP/2 server; every method returns the bytes to send."""

    def __init__(self, settings: dict[ngh2.Setting, int] | None = None) -> None:
        self.connection = ngh2.Connection(ngh2.Role.SERVER)
        self.connection.initiate_connection(settings)

    def recv(self, data: bytes) -> tuple[list[ngh2.Event], bytes]:
        """Process client bytes; returns ``(events, bytes_to_send)``."""
        if data:
            self.connection.receive_data(data)
        outbound = self.connection.data_to_send()
        return self.connection.events(), outbound

    def submit_response(
        self, stream_id: int, headers: HeaderList, *, with_body: bool = False
    ) -> bytes:
        self.connection.send_response(stream_id, encode_headers(headers), end_stream=not with_body)
        return self.connection.data_to_send()

    def submit_informational(self, stream_id: int, headers: HeaderList) -> bytes:
        self.connection.send_informational_response(stream_id, encode_headers(headers))
        return self.connection.data_to_send()

    def submit_data(self, stream_id: int, data: bytes, *, end_stream: bool = False) -> bytes:
        self.connection.send_data(stream_id, data, end_stream=end_stream)
        return self.connection.data_to_send()

    def submit_trailer(self, stream_id: int, headers: HeaderList) -> bytes:
        self.connection.send_trailers(stream_id, encode_headers(headers))
        return self.connection.data_to_send()

    def submit_rst_stream(self, stream_id: int, error_code: int) -> bytes:
        self.connection.reset_stream(stream_id, error_code)
        return self.connection.data_to_send()

    def submit_goaway(self, last_stream_id: int, error_code: int = 0) -> bytes:
        self.connection.send_goaway(error_code, last_stream_id=last_stream_id)
        return self.connection.data_to_send()
