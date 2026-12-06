"""Pure gevent: a Timeout that is created but never started or closed."""
import gc
import sys
import threading

import gevent

mode = sys.argv[1]
print("gevent", gevent.__version__, gevent.get_hub().loop.__class__.__module__, flush=True)
if mode == "unstarted":
    for _ in range(50):
        timeout = gevent.Timeout(0.1)
        del timeout
elif mode == "closed":
    for _ in range(50):
        timeout = gevent.Timeout(0.1)
        timeout.close()
        del timeout
gc.collect()
print("created and dropped", flush=True)
# What pytest-timeout does for the next test: a timer in another thread.
timer = threading.Timer(0.2, lambda: None)
timer.start()
gevent.sleep(0.05)
for _ in range(20):
    with gevent.Timeout(1.0, False):
        gevent.sleep(0.001)
timer.cancel()
timer.join()
gc.collect()
gevent.sleep(0.05)
print("ok", mode, flush=True)
