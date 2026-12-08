"""Issue #494: which processes `end` may signal, on a made-up process table, clock and kill, so no signal leaves this
test; and whose answer on the host's socket counts, on a real socket."""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_acp_host as h  # noqa: E402

HOST, AGENT, CHILD, OTHER = 900001, 900002, 900003, 900004  # above any real pid: {pid: (ppid, pgid, start)}


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="acpp", dir="/tmp")  # short: a socket path has a limit
        self.addCleanup(shutil.rmtree, self.dir)
        self.patch(mock.patch.dict(os.environ, {"FLEET_STATE": self.dir, "FLEET_STOP_WAIT": "1", "FLEET_ACP_STOP_WAIT": "1"}))
        os.makedirs(h.acp_dir())

    def patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def put(self, what, d):
        with open(h.paths("L")[what], "w") as f:
            json.dump(d, f)


class WhoIsSignalled(Scratch):
    def end(self, tables, answer=None):
        """Run end() while the process table goes through tables (the last one stays). Returns (code, {signalled})."""
        clock, looks, hit = [1000.0], [0], set()

        def table():
            looks[0] += 1
            return dict(tables[min(looks[0], len(tables)) - 1])

        def ask(name, req, timeout=30.0, confirm=False):
            if answer is None:
                raise OSError("no host")
            return answer

        def sleep(s):
            clock[0] += s

        with mock.patch.object(h, "proc_table", table), mock.patch.object(h, "request", ask), \
                mock.patch.object(h.time, "time", lambda: clock[0]), mock.patch.object(h.time, "sleep", sleep), \
                mock.patch.object(h.os, "kill", lambda p, s: hit.add(p) if s else None), \
                mock.patch.object(h.os, "killpg", lambda g, s: hit.add(-g) if s else None):
            return h.end("L")[0], hit

    SAID = {"ok": True, "name": "L", "hostPid": HOST, "agentPid": AGENT, "hostStart": 10, "agentStart": 11}

    def test_the_agents_group_is_signalled(self):  # control: the fake kills are the ones end() uses
        t = {HOST: (1, HOST, 10), AGENT: (HOST, AGENT, 11), CHILD: (AGENT, AGENT, 12)}
        code, hit = self.end([t, t, {CHILD: (1, AGENT, 12)}], self.SAID)
        self.assertEqual((code, hit), (1, {-AGENT}))

    def test_a_group_whose_leader_is_another_process_now_is_left_alone(self):
        t = {HOST: (1, HOST, 10), AGENT: (HOST, AGENT, 11)}
        code, hit = self.end([t, {AGENT: (1, AGENT, 99), CHILD: (AGENT, AGENT, 99)}], self.SAID)
        self.assertEqual((code, hit), (0, set()))

    def test_a_group_that_stays_keeps_its_host(self):
        t = {HOST: (1, HOST, 10), AGENT: (HOST, AGENT, 11)}
        code, hit = self.end([t], dict(self.SAID))
        self.assertEqual((code, hit), (1, {-AGENT}))
        self.put("status", dict(self.SAID, sessionId=None))
        self.assertEqual(self.end([t])[0], 1)  # and the next call says the same, not "nothing was running"

    def lock(self, **w):
        self.put("status", {"sessionId": "s"})
        with mock.patch.object(h, "writer_info", lambda sid: dict({"held": True, "kind": "host", "name": "L", "pid": OTHER}, **w)):
            return self.end([{OTHER: (1, OTHER, 5)}])

    def test_the_holder_of_the_lanes_writer_lock_is_its_host(self):
        self.assertEqual(self.lock(), (1, {OTHER}))  # it stays in the table, so end() can't say 0

    def test_another_lanes_host_is_left_alone(self):
        self.assertEqual(self.lock(name="M"), (3, set()))

    def test_a_writer_that_is_no_host_is_left_alone(self):
        self.assertEqual(self.lock(kind="tui"), (3, set()))

    def test_a_lock_nobody_holds_names_no_host(self):
        self.assertEqual(self.lock(held=False), (3, set()))


    def record(self, **d):
        """A host that is gone and its agent, which still runs, from the record alone."""
        self.put("status", dict({"name": "L", "hostPid": HOST, "agentPid": AGENT, "hostStart": 10, "agentStart": 11}, **d))
        return self.end([{AGENT: (1, AGENT, 11)}])

    def test_the_agent_in_this_lanes_record_is_signalled(self):
        self.assertEqual(self.record(stateDir=os.path.realpath(self.dir)), (1, {-AGENT}))

    def test_a_record_from_before_the_state_directory_was_saved_counts(self):
        self.assertEqual(self.record(), (1, {-AGENT}))

    def test_another_spelling_of_the_state_directory_counts(self):
        link = self.dir + ".link"
        os.symlink(self.dir, link)
        self.addCleanup(os.unlink, link)
        self.assertEqual(self.record(stateDir=link), (1, {-AGENT}))
        with mock.patch.dict(os.environ, {"FLEET_STATE": link}):
            self.assertEqual(self.record(stateDir=os.path.realpath(self.dir)), (1, {-AGENT}))

    def test_a_record_copied_from_another_state_directory_is_left_alone(self):
        for d in ("/", "/nonexistent/state", "/a\0b"):
            self.assertEqual(self.record(stateDir=d), (1, set()), d)

    def test_another_lanes_record_is_left_alone(self):
        self.assertEqual(self.record(name="M"), (1, set()))

    def test_a_copied_record_whose_processes_are_gone_stops_nothing(self):
        self.assertEqual(self.record(stateDir="/", agentStart=99), (3, set()))


class WhoAnswers(Scratch):
    def answer(self, d):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(srv.close)
        srv.bind(h.paths("L")["sock"])
        srv.listen(1)

        def serve():
            c, _ = srv.accept()
            c.recv(4096)
            c.sendall((json.dumps(d) + "\n").encode())
            c.close()
        threading.Thread(target=serve, daemon=True).start()

    def found(self, **d):
        self.answer(dict({"ok": True, "name": "L", "hostPid": os.getpid(), "hostStart": h.proc_start(os.getpid())}, **d))
        return h.find_procs("L")[2]

    def test_the_process_that_answers_is_the_host(self):
        self.assertEqual(self.found(), os.getpid())

    def test_a_host_without_a_start_counts(self):
        self.assertEqual(self.found(hostStart=None), os.getpid())

    def test_a_pid_that_did_not_answer_does_not_count(self):
        self.assertIsNone(self.found(hostPid=os.getppid(), hostStart=None))

    def test_another_lanes_answer_does_not_count(self):
        self.assertIsNone(self.found(name="M"))

    def test_the_answer_from_another_state_directory_does_not_count(self):  # a copied link leads to the original's socket
        self.assertIsNone(self.found(stateDir="/"))

    def test_another_start_does_not_count(self):
        self.assertIsNone(self.found(hostStart=1))

    def test_another_users_answer_does_not_count(self):
        with mock.patch.object(h.os, "getuid", lambda: 54321):
            self.assertIsNone(self.found())

    def test_an_answer_that_is_no_record_does_not_count(self):
        self.answer([1])
        self.assertIsNone(h.find_procs("L")[2])


class Waits(unittest.TestCase):
    def test_bad_waits_are_the_default(self):
        for v in (None, "", "5s", "x", "nan", "inf", "-inf", "-1", [1]):
            self.assertEqual(h.secs(v), 5.0, v)
        self.assertEqual(h.secs("nan", 0.0), 0.0)

    def test_good_waits_count(self):
        for v, want in (("0", 0.0), ("0.5", 0.5), ("7", 7.0), (2, 2.0)):
            self.assertEqual(h.secs(v), want)


if __name__ == "__main__":
    unittest.main()
