import gevent
import pytest

from tests.common import server, wsgiserver


def count_io_watchers():
    """The number of io watchers the libuv loop holds per socket handle, None
    on another loop."""
    io_watchers = getattr(gevent.get_hub().loop, "_io_watchers", None)
    if io_watchers is None:
        return None
    return {fd: len(watcher._multiplex_watchers) for fd, watcher in io_watchers.items()}


@pytest.mark.parametrize("serve", [server, wsgiserver], ids=["server", "wsgiserver"])
def test_a_stopped_server_leaves_no_io_watcher_behind(serve):
    """The libuv loop hands the io watcher of a socket handle to the next
    socket with the same handle. On Windows one left by a stopped listener
    stops polling the next listener on that handle, which then never accepts
    (see stop_server)."""
    before = count_io_watchers()
    if before is None:
        pytest.skip("only the libuv loop keeps io watchers per socket handle")
    with serve(None):
        pass
    # watchers of earlier tests may be retired meanwhile, none may be added
    after = count_io_watchers()
    assert {fd: count for fd, count in after.items() if count > before.get(fd, 0)} == {}
