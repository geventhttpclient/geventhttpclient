import gc
import time

import gevent.testing as greentest
import gevent
import gevent.timeout
from gevent.hub import get_hub


SHOULD_EXPIRE = 0.01
if not greentest.RUNNING_ON_CI:
    SHOULD_NOT_EXPIRE = SHOULD_EXPIRE * 2.0
else:
    SHOULD_NOT_EXPIRE = SHOULD_EXPIRE * 20.0


class TestDirectRaise(greentest.TestCase):
    switch_expected = False

    def test_direct_raise_class(self):
        try:
            raise gevent.Timeout
        except gevent.Timeout as t:
            assert not t.pending, repr(t)

    def test_direct_raise_instance(self):
        timeout = gevent.Timeout()
        try:
            raise timeout
        except gevent.Timeout as t:
            assert timeout is t, (timeout, t)
            assert not t.pending, repr(t)


class Test(greentest.TestCase):

    def _test(self, timeout, close):
        try:
            get_hub().switch()
            self.fail('Must raise Timeout')
        except gevent.Timeout as ex:
            if ex is not timeout:
                raise
            if close:
                ex.close()
            return ex

    def _check_expires(self, timeout):
        timeout.start()
        self._test(timeout, False)
        # Restart
        timeout.start()
        return self._test(timeout, True)

    def test_expires(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        self._check_expires(timeout)

    def test_expires_false(self):
        # A False exception value only matters to a
        # context manager
        timeout = gevent.Timeout(SHOULD_EXPIRE, False)
        self._check_expires(timeout)

    def test_expires_str(self):
        # str values are accepted but not documented; they change
        # the message
        timeout = gevent.Timeout(SHOULD_EXPIRE, 'XXX')
        ex = self._check_expires(timeout)
        self.assertTrue(str(ex).endswith('XXX'))

    def assert_type_err(self, ex):
        # PyPy3 uses 'exceptions must derive', everyone else uses "exceptions must be"
        self.assertTrue("exceptions must be" in str(ex) or "exceptions must derive" in str(ex), str(ex))

    def test_expires_non_exception(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE, object())
        timeout.start()
        try:
            get_hub().switch()
            self.fail("Must raise TypeError")
        except TypeError as ex:
            self.assert_type_err(ex)
        timeout.close()

        class OldStyle:
            pass
        timeout = gevent.Timeout(SHOULD_EXPIRE, OldStyle) # Type
        timeout.start()
        try:
            get_hub().switch()
            self.fail("Must raise OldStyle")
        except TypeError as ex:
            self.assert_type_err(ex)
        timeout.close()

        timeout = gevent.Timeout(SHOULD_EXPIRE, OldStyle()) # instance
        timeout.start()
        try:
            get_hub().switch()
            self.fail("Must raise OldStyle")
        except TypeError as ex:
            self.assert_type_err(ex)

        timeout.close()

    def _check_context_manager_expires(self, timeout, raises=True):
        try:
            with timeout:
                get_hub().switch()
        except gevent.Timeout as ex:
            if ex is not timeout:
                raise
            return ex

        if raises:
            self.fail("Must raise Timeout")

    def test_context_manager(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        self._check_context_manager_expires(timeout)

    def test_context_manager_false(self):
        # Suppress the exception
        timeout = gevent.Timeout(SHOULD_EXPIRE, False)
        self._check_context_manager_expires(timeout, raises=False)
        self.assertTrue(str(timeout).endswith('(silent)'), str(timeout))

    def test_context_manager_str(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE, 'XXX')
        ex = self._check_context_manager_expires(timeout)
        self.assertTrue(str(ex).endswith('XXX'), str(ex))

    def test_cancel(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        timeout.start()
        timeout.cancel()
        gevent.sleep(SHOULD_NOT_EXPIRE)
        self.assertFalse(timeout.pending, timeout)
        timeout.close()

    @greentest.ignores_leakcheck
    def test_with_timeout(self):
        with self.assertRaises(gevent.Timeout):
            gevent.with_timeout(SHOULD_EXPIRE, gevent.sleep, SHOULD_NOT_EXPIRE)
        X = object()
        r = gevent.with_timeout(SHOULD_EXPIRE, gevent.sleep, SHOULD_NOT_EXPIRE, timeout_value=X)
        self.assertIs(r, X)
        r = gevent.with_timeout(SHOULD_NOT_EXPIRE, gevent.sleep, SHOULD_EXPIRE, timeout_value=X)
        self.assertIsNone(r)


class _TrackedTimer(object):
    # Wraps a native timer to record whether it was closed.

    def __init__(self, timer, start_error=None):
        self._timer = timer
        self._start_error = start_error
        self.closed = False

    def start(self, *args, **kwargs):
        if self._start_error is not None:
            raise self._start_error
        return self._timer.start(*args, **kwargs)

    def stop(self):
        return self._timer.stop()

    def close(self):
        self.closed = True
        return self._timer.close()

    @property
    def pending(self):
        return self._timer.pending

    @property
    def active(self):
        return self._timer.active


class _TrackingHub(object):
    # Stands in for the hub in ``gevent.timeout`` and records the
    # native timers that Timeout objects create.

    def __init__(self):
        self.loop = self
        self.created = []
        self.start_error = None
        self._real_loop = get_hub().loop

    def timer(self, *args, **kwargs):
        timer = _TrackedTimer(self._real_loop.timer(*args, **kwargs), self.start_error)
        self.created.append(timer)
        return timer


class TestNativeTimerLifetime(greentest.TestCase):
    # A native timer has to be closed before the object that owns it
    # goes away: the loop still refers to its memory otherwise, and
    # under libuv the next timer to be created writes into it after
    # it was freed. A Timeout is an exception too, and user code
    # routinely drops those without closing them, so it must not own
    # a timer longer than it needs one.
    # https://github.com/gevent/gevent/issues/1805

    def setUp(self):
        super(TestNativeTimerLifetime, self).setUp()
        self.hub = _TrackingHub()
        self._get_hub = gevent.timeout.get_hub
        gevent.timeout.get_hub = lambda: self.hub

    def tearDown(self):
        gevent.timeout.get_hub = self._get_hub
        for timer in self.hub.created:
            if not timer.closed:
                timer.close()
        super(TestNativeTimerLifetime, self).tearDown()

    def ignore_timers_so_far(self):
        # The test case itself runs each test method under a Timeout.
        del self.hub.created[:]

    def assertAllTimersClosed(self, count):
        self.assertEqual(count, len(self.hub.created))
        self.assertEqual([True] * count, [timer.closed for timer in self.hub.created])

    def test_never_started(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        self.assertFalse(timeout.pending)
        del timeout
        self.assertAllTimersClosed(0)

    def test_raised_by_hand(self):
        self.ignore_timers_so_far()
        with self.assertRaises(gevent.Timeout):
            raise gevent.Timeout(SHOULD_EXPIRE)
        self.assertAllTimersClosed(0)

    def test_invalid_seconds_rejected_on_creation(self):
        self.ignore_timers_so_far()
        for seconds in 'abc', b'1', [1], object():
            with self.assertRaises(TypeError):
                gevent.Timeout(seconds)
        self.assertAllTimersClosed(0)

    def test_numbers_accepted_on_creation(self):
        self.ignore_timers_so_far()
        from decimal import Decimal
        from fractions import Fraction
        for seconds in 1, 0.5, True, Decimal('0.5'), Fraction(1, 2), -1:
            timeout = gevent.Timeout(seconds)
            self.assertEqual(seconds, timeout.seconds)
        self.assertAllTimersClosed(0)

    def test_cancelled_never_closed(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_NOT_EXPIRE)
        timeout.start()
        self.assertTrue(timeout.pending)
        timeout.cancel()
        self.assertFalse(timeout.pending)
        self.assertAllTimersClosed(1)

    def test_expired_never_closed(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        timeout.start()
        with self.assertRaises(gevent.Timeout) as exc:
            get_hub().switch()
        self.assertIs(exc.exception, timeout)
        self.assertFalse(timeout.pending)
        self.assertAllTimersClosed(1)

    def test_closed(self):
        self.ignore_timers_so_far()
        with gevent.Timeout(SHOULD_NOT_EXPIRE):
            pass
        self.assertAllTimersClosed(1)

    def test_start_again_after_cancel(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        timeout.start()
        timeout.cancel()
        timeout.start()
        self.assertTrue(timeout.pending)
        with self.assertRaises(gevent.Timeout) as exc:
            get_hub().switch()
        self.assertIs(exc.exception, timeout)
        self.assertAllTimersClosed(2)

    def test_start_again_after_expiration(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        for _ in range(2):
            timeout.start()
            with self.assertRaises(gevent.Timeout):
                get_hub().switch()
        timeout.close()
        self.assertAllTimersClosed(2)

    def test_start_again_before_expiration_is_delivered(self):
        # libuv stops a timer when it expires and runs our callback
        # later in the same iteration of the loop. A timeout that is
        # started again in between is neither pending nor active, but
        # still has its timer.
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_EXPIRE * 5)
        restarted = []

        def restart():
            try:
                timeout.start()
            except AssertionError:
                # Other loops still consider the timeout pending.
                restarted.append(False)
            else:
                restarted.append(True)

        timeout.start()
        # Expires first, so its callback runs first.
        earlier = get_hub().loop.timer(SHOULD_EXPIRE)
        earlier.start(restart)
        try:
            # Block the loop until both timers are overdue.
            time.sleep(SHOULD_EXPIRE * 10)
            with self.assertRaises(gevent.Timeout) as exc:
                get_hub().switch()
        finally:
            earlier.close()
        self.assertIs(exc.exception, timeout)
        self.assertEqual(1, len(restarted))
        timeout.close()
        self.assertAllTimersClosed(2 if restarted[0] else 1)

    def test_start_fails(self):
        self.ignore_timers_so_far()
        self.hub.start_error = RuntimeError("cannot start")
        timeout = gevent.Timeout(SHOULD_NOT_EXPIRE)
        with self.assertRaises(RuntimeError):
            timeout.start()
        self.assertFalse(timeout.pending)
        self.assertAllTimersClosed(1)

    def test_start_new_cancelled(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout.start_new(SHOULD_NOT_EXPIRE)
        self.assertTrue(timeout.pending)
        timeout.cancel()
        self.assertAllTimersClosed(1)

    def test_internal_one_shot_cancelled(self):
        self.ignore_timers_so_far()
        # pylint:disable-next=protected-access
        timeout = gevent.Timeout._start_new_or_dummy(SHOULD_NOT_EXPIRE)
        self.assertTrue(timeout.pending)
        timeout.cancel()
        self.assertAllTimersClosed(1)
        with self.assertRaises(AssertionError):
            timeout.start()

    def test_with_timeout(self):
        self.ignore_timers_so_far()
        gevent.with_timeout(SHOULD_NOT_EXPIRE, gevent.sleep, 0)
        with self.assertRaises(gevent.Timeout):
            gevent.with_timeout(SHOULD_EXPIRE, get_hub().switch)
        self.assertAllTimersClosed(2)

    def test_cannot_start_after_close(self):
        self.ignore_timers_so_far()
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        timeout.start()
        timeout.close()
        with self.assertRaises(AssertionError):
            timeout.start()
        self.assertFalse(timeout.pending)
        self.assertAllTimersClosed(1)


@greentest.skipUnless(greentest.LIBUV, "Counts the handles of the libuv loop")
class TestLibuvHandles(greentest.TestCase):

    def _count_handles(self):
        # Closing a handle completes on the next iteration of the loop.
        gevent.sleep(0.001)
        gc.collect()
        gevent.sleep(0.001)
        return len(get_hub().loop.debug())

    def test_dropped_timeouts_leave_no_handles(self):
        before = self._count_handles()
        # Few enough to stay well within the time allowed for a test
        # where timers are coarse; every leaked timer is a handle.
        for _ in range(20):
            gevent.Timeout(SHOULD_NOT_EXPIRE)

            timeout = gevent.Timeout(SHOULD_NOT_EXPIRE)
            timeout.start()
            timeout.cancel()

            timeout = gevent.Timeout(0.001)
            timeout.start()
            try:
                get_hub().switch()
            except gevent.Timeout:
                pass
            del timeout
        self.assertEqual(before, self._count_handles())


if __name__ == '__main__':
    greentest.main()
