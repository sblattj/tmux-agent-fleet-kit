"""Which repo a call probe (issue #493) may read: unreadable, private, renamed and nuked ones, tokens and faults.

The two scratch fleets and the loopback GitHub are in call_probes_base.py.

Run: python3 -m unittest test.test_call_probes_repos   (from the repo root)
"""
# own-tmux: tmux is a fake on PATH; each fleet has private state.
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from call_probes_base import FLEET, MINUTE, Base, GitHub  # noqa: E402


class Repos(Base):
    def test_no_accepting_first_and_unreadable_starts_nothing(self):
        self.call("Look at acme/secret#1", "Look at acme/secret#2")
        self.tick()
        self.assertEqual(self.rows(), [])
        self.tick()
        self.assertEqual(len(self.got("DECIDE", "CALL-PROBE-NONE")), 1)
        GitHub.status["acme/other"] = 200  # control: readable, on no accepted list
        self.call("Look at acme/secret#1", "Look at acme/secret#2", "Look at acme/other#3")
        self.tick()
        self.assertEqual(self.things(), ["acme/other#3"])

    def test_host_fault_holds_and_retries(self):
        GitHub.status["acme/widget"] = 503
        self.call("Look at acme/widget#1", "Look at acme/gadget#2")
        self.tick(want=1)
        self.assertEqual(self.things(), ["acme/gadget#2"])  # the other one goes on
        self.assertEqual(self.states()["acme/widget#1"], "waiting")
        GitHub.status["acme/widget"] = 200
        self.tick()
        self.assertEqual(len(self.rows()), 1)  # control: not before the retry time
        self.set_clock(31)
        self.tick()
        self.assertEqual(self.things(), ["acme/gadget#2", "acme/widget#1"])
        self.assertEqual(self.got("DECIDE", "CALL-PROBE-NONE"), [])

    def test_private_account_stays_out(self):
        GitHub.status.update({"hidden/thing": 200, "shared/listed": 200})
        watch = Path(self.a.state, "watch")
        watch.mkdir()
        (watch / "suggested.json").write_text(json.dumps({"accounts": {
            "hidden": {"private": True, "repos": [{"repo": "shared/listed"}]}}}), encoding="utf-8")
        self.call("Look at hidden/thing#1", "Look at shared/listed#2", "Look at acme/widget#3")
        self.tick()
        self.assertEqual(self.things(), ["acme/widget#3"])
        self.assertFalse([p for p in GitHub.seen if "hidden" in p or "listed" in p])
        (watch / "suggested.json").write_text("{", encoding="utf-8")  # not known: nothing starts
        self.call("Look at hidden/thing#1", "Look at shared/listed#2", "Look at acme/widget#3", "Look at acme/widget#4")
        r = self.tick(want=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.rows()), 1)

    def test_problem_uses_named_repos_and_says_where_it_looked(self):
        self.call("Look at acme/widget#1", "The nightly import keeps failing with a timeout")
        self.tick()
        rows = self.rows()
        self.assertEqual([r.get("kind") for r in rows], [None, "problem"])
        self.assertEqual(rows[1]["candidates"], ["acme/widget"])
        self.fleet_cmd("probe", "gh-get", "--id", rows[1]["id"], "--path", "/repos/acme/gadget/issues", role="probe",
                       name=rows[1]["id"])
        self.found(rows[1]["id"])
        f, = json.loads(self.fleet_cmd("probe", "call", "findings", "--json").stdout)
        self.assertEqual(f["lookedAt"], ["acme/gadget"])

    def test_problem_without_any_repo_is_not_guessed(self):
        self.call("The nightly import keeps failing with a timeout")
        self.tick()
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.got("DECIDE", "CALL-PROBE-NONE")), 1)

    def bad_owner_first(self, want="waiting", **tick):
        """bad/one is named before acme/gadget, and its fault is its own."""
        self.call("Look at bad/one#1", "Look at bad/two#2", "Look at acme/gadget#3")
        out = self.tick(want=1, **tick).stderr
        self.assertEqual(self.things(), ["acme/gadget#3"])
        self.assertEqual(self.states()["bad/one#1"], want)
        return out

    def test_answer_that_is_no_http_holds_only_its_item(self):
        GitHub.status["bad/one"] = 200
        GitHub.broken = {"bad/one"}
        self.bad_owner_first()
        GitHub.broken = set()
        self.set_clock(31)
        self.tick()  # control: it starts when the host is well again
        self.assertEqual(self.things(), ["acme/gadget#3", "bad/one#1"])

    def test_token_command_that_hangs_costs_one_wait_for_its_owner(self):
        GitHub.status.update({"bad/one": 200, "bad/two": 200})
        mark = Path(self.tmp, "asked")
        self.tokens(bad="cmd:echo x >> '%s'; sleep 30" % mark)
        self.bad_owner_first()
        self.assertEqual(mark.read_text(encoding="utf-8"), "x\n")  # two items, one wait
        self.tokens(bad="cmd:echo made-up-token")
        self.set_clock(31)
        self.tick()
        self.assertEqual(self.things(), ["acme/gadget#3", "bad/one#1", "bad/two#2"])

    def test_a_bad_token_is_never_shown(self):
        GitHub.status.update({"bad/one": 200, "bad/two": 200})
        self.tokens(bad="cmd:printf 'CANARY%s\\nCANARY%s\\n' ONE TWO")
        err = self.bad_owner_first()
        self.assertIn("bad", err)  # control: it says whose credential it is
        self.assertFalse([x for x in GitHub.seen if "bad" in x])
        self.switch_on(inbox=True)
        self.set_clock(31)
        r = subprocess.run([FLEET, "watch", "live-nudge", "intake", "--once"], env=self.env(), capture_output=True,
                           text=True, timeout=60)
        log = Path(self.a.state, "call-probes", "last-tick.log")
        until = time.monotonic() + 30
        while not (log.exists() and "bad/one" in log.read_text(encoding="utf-8")) and time.monotonic() < until:
            time.sleep(0.05)
        with open(Path(self.a.state, "call-probes", "tick.lock"), "a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        self.assertIn("bad", log.read_text(encoding="utf-8"))
        for said in (err.encode(), (r.stdout + r.stderr).encode(), self.everything_said()):
            self.assertNotIn(b"CANARYONE", said)
            self.assertNotIn(b"CANARYTWO", said)

    def test_rate_limits_hold_and_an_unclear_403_is_a_no_only_after_ten(self):
        GitHub.status.update({"acme/widget": 429, "acme/gadget": 403, "acme/docs": 403})
        GitHub.body.update({"acme/gadget": b'{"message":"API rate limit exceeded"}'})
        self.call("Look at acme/widget#1", "Look at acme/gadget#2", "Look at acme/docs#3")
        for n in range(11):
            self.set_clock(31 * n)
            self.assertEqual(set(self.states().values()) or {"waiting"}, {"waiting"})
            self.tick(want=1)
        self.assertEqual(self.states(), {"acme/widget#1": "waiting", "acme/gadget#2": "waiting",
                                         "acme/docs#3": "unreadable"})
        GitHub.status.update({"acme/widget": 200, "acme/gadget": 200})
        GitHub.body = {}
        self.set_clock(31 * 11)
        self.tick()
        self.assertEqual(self.things(), ["acme/widget#1", "acme/gadget#2"])

    def test_private_repo_under_its_old_name_stays_out(self):
        self.marks()
        GitHub.status.update({"hidden/thing": 200})
        GitHub.moved = {"oldname/thing": "hidden/thing", "oldname/listed": "Shared/Listed", "oldname/open": "acme/open"}
        self.call("Look at oldname/thing#1", "Look at hidden/thing#2", "Look at oldname/listed#3",
                  "Look at oldname/open#4", "The nightly import keeps failing with a timeout")
        self.tick()
        self.assertEqual(self.things()[0], "oldname/open#4")  # control: renamed, and not private
        self.assertEqual([r["candidates"] for r in self.rows()], [["oldname/open"]] * 2)  # the problem's too

    def test_private_repo_stays_out_of_every_list_a_problem_uses(self):
        self.marks()
        GitHub.status.update({"hidden/thing": 200, "shared/listed": 200})
        GitHub.moved = {"oldname/thing": "hidden/thing"}
        Path(self.a.state, "listener.json").write_text(json.dumps({"probe": {
            "problemRepos": ["hidden/thing", "shared/listed", "oldname/thing", "acme/docs"]}}), encoding="utf-8")
        self.call("The nightly import keeps failing with a timeout")
        self.tick()
        self.assertEqual([r["candidates"] for r in self.rows()], [["acme/docs"]])  # control: the last one
        self.assertFalse([x for x in GitHub.seen if x.startswith(("/repos/hidden", "/repos/shared"))])

    def test_answer_that_names_no_repo_holds(self):
        GitHub.body = {"acme/widget": b'{"full_name": "acme/wid'}
        self.call("Look at acme/widget#1", "Look at acme/gadget#2")
        self.tick(want=1)
        self.assertEqual((self.things(), self.states()["acme/widget#1"]), (["acme/gadget#2"], "waiting"))

    def test_nuked_in_any_case_and_under_its_old_name(self):
        GitHub.moved = {"oldname/thing": "acme/widget"}
        self.fleet_cmd("probe", "nuke", "acme/widget", role="decide", name="DECIDE")
        self.call("Look at Acme/Widget#1", "Look at oldname/thing#2", "Look at acme/gadget#3")
        self.tick()
        self.assertEqual(self.things(), ["acme/gadget#3"])
        self.assertEqual({k.lower(): v for k, v in self.states().items()}, {
            "acme/widget#1": "nuked", "oldname/thing#2": "nuked", "acme/gadget#3": "running"})

    def test_nuked_repo_stays_out_of_the_lists_a_problem_uses(self):
        GitHub.moved = {"oldname/thing": "acme/widget", "acme/gadget": "acme/newname"}
        for r in ("acme/widget", "acme/gadget"):
            self.fleet_cmd("probe", "nuke", r, role="decide", name="DECIDE")
        Path(self.a.state, "listener.json").write_text(json.dumps({"probe": {
            "problemRepos": ["oldname/thing", "acme/gadget", "acme/docs"]}}), encoding="utf-8")
        self.call("The nightly import keeps failing with a timeout")
        self.tick()
        self.assertEqual([r["candidates"] for r in self.rows()], [["acme/docs"]])  # control: the last one

    def test_unreadable_private_marks_stop_only_new_starts(self):
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        self.tick()
        one, two = [r["id"] for r in self.rows()]
        self.found(two)
        self.lanes({one: self.clock})
        for text in ("{", '{"accounts": {"hidden": {"private": true, "repos": 5}}}'):
            self.marks(text)
            self.call("Look at acme/widget#1", "Look at acme/widget#2", "Look at acme/widget#3")
            self.set_clock(11 * MINUTE)
            self.assertIn("nothing new starts", self.tick(want=1).stderr)
            self.assertEqual([r["status"] for r in self.rows()], ["stalled", "done"])
            self.assertEqual(len(self.got("DECIDE", "CALL-PROBE-STOPPED")), 1)
        self.call("Look at acme/widget#1", "Look at acme/widget#2", ended=True)
        self.tick(want=1)
        self.assertEqual(len(self.got("DECIDE", "CALL-FINDINGS")), 1)

    def test_bad_parallel_setting_stops_only_new_starts(self):
        self.call("Look at acme/widget#1")
        self.tick()
        self.lanes({self.rows()[0]["id"]: self.clock})
        self.set_clock(11 * MINUTE)
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        self.tick(want=1, inboxProbesParallel="many")
        self.assertEqual([r["status"] for r in self.rows()], ["stalled"])
        self.tick()  # control
        self.assertEqual(len(self.rows()), 2)


if __name__ == "__main__":
    unittest.main()
