"""A per-test bound for unittest files (#366).

Subclass BoundedCase instead of unittest.TestCase. Each test (setUp, body, tearDown and cleanups) gets BOUND
seconds (env FLEET_TEST_BOUND, default 240). Over it, SIGALRM raises BoundExceeded in the main thread: the test
errors by name, its tearDown and cleanups still run (no agent or server left behind), and the file goes on. If the
cleanup is stuck too, a second alarm after FLEET_TEST_BOUND_GRACE seconds (default 60) prints the name and every
thread's stack and ends the file with exit code 70, still long before run_all's per-file timeout.

Every test also prints `TIME <secs>s <test id> (setUp Xs, test Ys, tearDown Zs)` to stderr as it finishes (tearDown
counts the cleanups too), so a slow but green file's log shows where
its time goes (unittest's --durations prints only at the end, which a killed file never reaches).

Main thread only, POSIX only (SIGALRM); elsewhere the bound is off and only the TIME line remains.
"""
import faulthandler
import os
import signal
import sys
import threading
import time
import unittest


class BoundExceeded(Exception):
    pass


def _env_secs(name, default):
    try:
        v = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if v > 0 else default


class BoundedCase(unittest.TestCase):
    BOUND = None  # seconds; None reads FLEET_TEST_BOUND (default 240)

    def run(self, result=None):
        bound = self.BOUND or _env_secs("FLEET_TEST_BOUND", 240.0)
        grace = _env_secs("FLEET_TEST_BOUND_GRACE", 60.0)
        armed = hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()
        name = self.id()
        hits = []

        def on_alarm(_signum, _frame):
            hits.append(time.monotonic())
            if len(hits) == 1:
                sys.stderr.write("BOUND %s ran over its %gs bound; running its cleanups\n" % (name, bound))
                sys.stderr.flush()
                signal.setitimer(signal.ITIMER_REAL, grace)  # the cleanups get a bound too
                raise BoundExceeded("%s ran over its %gs bound (FLEET_TEST_BOUND)" % (name, bound))
            sys.stderr.write("BOUND %s stuck in its cleanup %gs after its bound; stacks:\n" % (name, grace))
            sys.stderr.flush()
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            sys.stderr.flush()
            os._exit(70)

        old = None
        if armed:
            old = signal.signal(signal.SIGALRM, on_alarm)
            signal.setitimer(signal.ITIMER_REAL, bound)
        phases = {}

        def timed(key, fn):
            def wrapper(*a, **k):
                s = time.monotonic()
                try:
                    return fn(*a, **k)
                finally:
                    phases[key] = phases.get(key, 0.0) + time.monotonic() - s
            return wrapper

        self.setUp = timed("setUp", self.setUp)
        self.tearDown = timed("tearDown", self.tearDown)
        self.doCleanups = timed("tearDown", self.doCleanups)
        t0 = time.monotonic()
        try:
            return super().run(result)
        finally:
            if armed:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, old)
            total = time.monotonic() - t0
            body = max(0.0, total - phases.get("setUp", 0.0) - phases.get("tearDown", 0.0))
            sys.stderr.write("TIME %.1fs %s (setUp %.1fs, test %.1fs, tearDown %.1fs)\n"
                             % (total, name, phases.get("setUp", 0.0), body, phases.get("tearDown", 0.0)))
            sys.stderr.flush()
