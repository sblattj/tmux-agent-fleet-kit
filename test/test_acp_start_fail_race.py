"""An agent that answers session/new with an error and exits at once must leave a failed start, not a quiet stop
(issue #601). The host's reader thread saw stdout close and ran shutdown("agent exited") before the start path
logged its FAIL line and set state failed: the status said stopped, host.log had no FAIL line, and the launcher
could not see "Authentication required", so an unsigned-in agy over ACP was never routed to AUTH. On a loaded
runner the start path loses that race now and then; here it is made to lose every time by holding it 1 s before it
records the failure. A real host runs (serve), so its own threads and os._exit count."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib")
sys.path.insert(0, LIB)
import fleet_acp_host as h  # noqa: E402

# mode noauth: session/new gets agy's -32000 Authentication required and the agent exits, as agy does.
# mode exit-after-start: session/new works, then the agent exits: the host must still end on its own.
AGENT = r"""
import json, sys
mode = sys.argv[1]
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m.get("method") == "initialize":
        res = {"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": 1}}
    elif m.get("method") == "session/new" and mode == "noauth":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"],
                                     "error": {"code": -32000, "message": "Authentication required"}}) + "\n")
        sys.stdout.flush()
        sys.exit(1)
    elif m.get("method") == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"sessionId": "s-1"}}) + "\n")
        sys.stdout.flush()
        sys.exit(0)
    else:
        res = {"jsonrpc": "2.0", "id": m["id"], "result": {}}
    sys.stdout.write(json.dumps(res) + "\n")
    sys.stdout.flush()
"""

# serve, with the start path held 1 s after start_session raises and before run() records the failure
SLOW_SERVE = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import fleet_acp_host as h
real = h.Host.start_session
def slow(self):
    try:
        return real(self)
    except Exception:
        time.sleep(1.0)
        raise
h.Host.start_session = slow
sys.exit(h.main(["serve", sys.argv[2]]) or 0)
"""


# serve, with the start path's shutdown("start failed") held until the reader's shutdown("agent exited") has begun,
# and the reader's shutdown held in kill_agent, so the reader always wins that race and is still stopping when the
# start path's shutdown returns (issue #816: the start path then fell through and wrote state ready)
READER_WINS_SERVE = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import fleet_acp_host as h
real = h.Host.shutdown
def held(self, why):
    if why == "start failed":
        end = time.time() + 10
        while not self.stopping and time.time() < end:
            time.sleep(0.01)
    return real(self, why)
h.Host.shutdown = held
real_kill = h.Host.kill_agent
def slow_kill(self, *a, **k):  # keep the reader's shutdown going, as a loaded runner does, while the start path runs on
    time.sleep(1.0)
    return real_kill(self, *a, **k)
h.Host.kill_agent = slow_kill
sys.exit(h.main(["serve", sys.argv[2]]) or 0)
"""


class StartFailRace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_STATE": tmp.name, "FLEET_ACP_STOP_WAIT": "1", "FLEET_STOP_WAIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.makedirs(h.acp_dir())

    def serve(self, name, mode, serve=SLOW_SERVE):
        with open(h.paths(name)["config"], "w") as f:
            json.dump({"name": name, "cli": "agy", "cwd": h.acp_dir(), "argv": [sys.executable, "-c", AGENT, mode]}, f)
        p = subprocess.Popen([sys.executable, "-c", serve, LIB, name],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        try:
            p.wait(20)  # the host ends itself (os._exit) once the agent is gone; a hang is a failure, not a pass
        except subprocess.TimeoutExpired:
            self.fail("the host for %s did not end within 20 s of its agent exiting" % name)
        with open(h.paths(name)["status"]) as f:
            st = json.load(f)
        with open(h.paths(name)["log"]) as f:
            log = f.read()
        return st, log

    def test_auth_error_then_exit_is_a_failed_start_with_its_fail_line(self):
        st, log = self.serve("noauth", "noauth")
        self.assertEqual(st.get("state"), "failed", "status: %s\nhost.log:\n%s" % (st, log))
        self.assertIn("Authentication required", log, "the launcher reads the sign-in error from host.log")
        self.assertRegex(log, r"FAIL session/new gave no sessionId: .*Authentication required")
        self.assertNotIn("agent exited", log, "the reader must leave a failing start to the start path")

    def test_failed_start_stays_failed_when_the_reader_ends_the_host_first(self):
        st, log = self.serve("readerwins", "noauth", READER_WINS_SERVE)
        self.assertIn("stopping: agent exited", log, "the race this test forces did not happen:\n%s" % log)
        self.assertEqual(st.get("state"), "failed", "status: %s\nhost.log:\n%s" % (st, log))
        self.assertNotIn("ready session", log, "a failed start must never reach the ready path (#816)")
        self.assertRegex(log, r"FAIL session/new gave no sessionId: .*Authentication required")

    def test_agent_exit_after_a_good_start_still_ends_the_host(self):
        st, log = self.serve("late", "exit-after-start")
        self.assertEqual(st.get("state"), "stopped", "status: %s\nhost.log:\n%s" % (st, log))
        self.assertIn("ready session=s-1", log)
        self.assertIn("agent exited", log, "after a good start the reader still ends the host when the agent goes")


if __name__ == "__main__":
    unittest.main()
