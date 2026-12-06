"""gevent on libuv: dropping a Timeout that was never started corrupts the loop.

Run on Windows (or anywhere with GEVENT_LOOP=libuv):

    python gevent_repro.py
"""
import gevent

print("gevent", gevent.__version__, type(gevent.get_hub().loop).__module__)

for i in range(200_000):
    # Created, never started, never closed, dropped right away.
    gevent.Timeout(0.1)

# Any use of the loop afterwards works on freed timer handles.
for i in range(1000):
    with gevent.Timeout(1.0):
        gevent.sleep(0.001)

print("survived")
