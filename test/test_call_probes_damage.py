"""Call probes (issue #493) with damaged files and messages that can't be delivered.

The two scratch fleets and the loopback GitHub are in call_probes_base.py.

Run: python3 -m unittest test.test_call_probes_damage   (from the repo root)
"""
# own-tmux: tmux is a fake on PATH; each fleet has private state.
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from call_probes_base import FLEET, Base  # noqa: E402
import test_live_intake as live  # noqa: E402
from test_live_intake import STARTED, turn  # noqa: E402


class Damage(Base):
    def test_bad_probe_row_is_set_aside_and_the_others_go_on(self):
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        self.tick()
        p = Path(self.a.state, "decide", "probes.jsonl")
        lines = p.read_text(encoding="utf-8").splitlines()
        p.write_text(lines[0][:-9] + "\n" + lines[1] + "\n", encoding="utf-8")
        self.call("Look at acme/widget#1", "Look at acme/widget#2", "Look at acme/widget#3")
        self.tick(want=None)
        self.tick(want=None)
        self.assertEqual(self.things(), ["acme/widget#2", "acme/widget#3"])
        self.assertEqual(len({r["id"] for r in self.rows()} | {"probe-1"}), 3)  # its id is not used again
        self.assertIn(lines[0][:-9], Path(str(p) + ".damaged").read_text(encoding="utf-8"))
        self.assertEqual(len(self.got("ROUTE", "CALL-PROBE-DAMAGED")), 1)
        self.assertEqual(len(self.got("ROUTE", "CALL-PROBE-FAILED")), 1)
        self.assertEqual(self.states()["acme/widget#1"], "failed")

    def test_a_new_probe_never_gets_the_id_of_a_damaged_row(self):
        self.call("Look at acme/widget#1")
        self.tick()
        p = Path(self.a.state, "decide", "probes.jsonl")
        p.write_text(p.read_text(encoding="utf-8")[:-9] + "\n", encoding="utf-8")
        self.fleet_cmd("probe", "start", "acme/docs", role="decide", name="DECIDE")  # before the next pass
        row, = self.rows()
        self.assertEqual((row["id"], row["target"]), ("probe-2", "acme/docs"))
        self.found(row["id"], "The docs are old")
        self.tick()
        self.assertEqual(self.got("DECIDE", "CALL-FINDING "), [])  # the docs finding is not the call's
        self.assertEqual(self.states(), {"acme/widget#1": "failed"})

    def test_direction_marks_are_removed(self):
        self.call("Look at acme/widget#1")
        self.tick()
        self.found("probe-1", "The \u200ecache\u200f is \u061cfull")
        line, = self.got("DECIDE", "CALL-FINDING ")
        self.assertIn("The cache is full", line)

    def test_bad_ledger_starts_nothing_twice(self):
        self.call("Look at acme/widget#1")
        self.tick()
        ledger, = Path(self.a.state, "call-probes", "calls").glob("*.json")
        ledger.write_text('{"version": 1', encoding="utf-8")
        other = live.TestLiveIntake.new_id(self)
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        self.tick()
        self.tick()
        self.assertEqual(self.things(), ["acme/widget#1"])
        told, = self.got("ROUTE", "CALL-PROBE-DAMAGED")
        self.assertIn(other, told)
        aside, = Path(self.a.state, "call-probes", "aside").iterdir()
        self.assertEqual(aside.read_text(encoding="utf-8"), '{"version": 1')
        self.found(self.rows()[0]["id"])  # its probe goes on
        self.assertEqual(len(self.got("DECIDE", "CALL-FINDING ")), 1)

    def test_row_that_is_no_text_is_set_aside(self):
        self.call("Look at acme/widget#1")
        self.tick()
        bad = b'{"id":"probe-x","status":"done","what":"\xff\xfe"}'
        p = Path(self.a.state, "decide", "probes.jsonl")
        with open(p, "ab") as f:
            f.write(bad + b"\n")
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        self.tick()
        self.tick()
        self.assertEqual(self.things(), ["acme/widget#1", "acme/widget#2"])
        self.assertIn(bad, Path(str(p) + ".damaged").read_bytes())
        self.assertEqual(len(self.got("ROUTE", "CALL-PROBE-DAMAGED")), 1)

    def test_damaged_transcript_stops_only_its_own_call(self):
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        self.tick(inboxProbesParallel=1)
        bad, = self.calls_dir().glob("*.jsonl")
        self.source = self.source.with_name("other-" + self.source.name)
        self.write_source(turn(0, 3, "Look at acme/gadget#3"), started=STARTED + 5)
        self.intake()
        self.assertEqual(len(list(self.calls_dir().glob("*.jsonl"))), 2)
        bad.write_bytes(bad.read_bytes()[:-20])
        self.tick(want=1)
        self.tick(want=1)
        self.assertEqual(self.things(), ["acme/widget#1", "acme/gadget#3"])
        told, = self.got("ROUTE", "CALL-PROBE-DAMAGED")
        self.assertIn(bad.stem, told)
        self.found(self.rows()[0]["id"])  # its probe goes on
        self.assertEqual(len(self.got("DECIDE", "CALL-FINDING ")), 1)

    def test_every_damaged_key_is_set_aside_and_the_others_go_on(self):
        self.call("Look at acme/widget#1", "Look at acme/gadget#2")
        self.tick()
        self.found(self.rows()[0]["id"])
        good = json.loads(self.ledger().read_text(encoding="utf-8"))
        saved = Path(self.tmp, "kept")
        shutil.copytree(self.a.state, saved)
        cases = [("item", k, None) for k in good["items"][0] if k != "settled"] + [("ledger", k, None) for k in good]
        cases += [("finding", k, None) for k in good["items"][0]["finding"]]
        cases += [("item", "finding", {}), ("item", "n", True), ("item", "texts", []), ("item", "sent", 1),
                  ("item", "candidates", ["../x"]), ("item", "held", {}), ("item", "at", "now"),
                  ("ledger", "lists", [1]),
                  ("ledger", "end", "x"), ("ledger", "items", {}), ("item", "thing", "a\x1bb")]
        for where, key, value in cases:
            with self.subTest(where=where, key=key, value=value):
                shutil.rmtree(self.a.state)
                shutil.copytree(saved, self.a.state)
                doc = json.loads(json.dumps(good))
                at = {"item": doc["items"][0], "ledger": doc, "finding": doc["items"][0]["finding"]}[where]
                if value is None:
                    del at[key]
                else:
                    at[key] = value
                bad = json.dumps(doc)
                self.ledger().write_text(bad, encoding="utf-8")
                self.fleet_cmd("probe", "call", "status")
                self.fleet_cmd("probe", "call", "findings")
                self.tick()
                self.tick()
                self.assertEqual(len(self.got("ROUTE", "CALL-PROBE-DAMAGED")), 1)
                aside, = Path(self.a.state, "call-probes", "aside").iterdir()
                self.assertEqual(aside.read_text(encoding="utf-8"), bad)
                self.assertEqual(len(self.rows()), 2)
                self.found(self.rows()[1]["id"], "The other one")
                self.assertEqual(len([x for x in self.got("DECIDE", "CALL-FINDING ") if "The other one" in x]), 1)

    def test_a_start_that_always_fails_is_given_up_and_frees_its_slot(self):
        self.call("Look at acme/widget#1", "Look at acme/gadget#2")
        brief = Path(self.a.state, "decide", "probe-briefs", "probe-1.md")
        brief.mkdir(parents=True)  # the brief of the first one can't be written
        for n in range(11):
            self.set_clock(31 * n)
            self.tick(want=None, inboxProbesParallel=1)
        self.assertEqual(self.states(), {"acme/widget#1": "failed", "acme/gadget#2": "running"})
        self.assertEqual([r["status"] for r in self.rows()], ["failed", "queued"])
        self.assertEqual(len(self.got("ROUTE", "CALL-PROBE-FAILED")), 1)
        self.assertEqual(len(self.got("ROUTE", "PROBE-REQUEST")), 1)
        self.tick(inboxProbesParallel=1)  # nothing is left of it

    def test_a_stray_file_is_no_call(self):
        self.call("Look at acme/widget#1")
        self.tick()
        self.call("Look at acme/widget#1", "Look at acme/widget#2")
        (self.calls_dir() / "notes.jsonl").write_text("made up\n", encoding="utf-8")
        Path(self.a.state, "call-probes", "calls", "notes.json").write_text("{", encoding="utf-8")
        self.tick()
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.got("ROUTE", "CALL-PROBE-DAMAGED"), [])

    def test_intake_goes_on_when_the_pass_cannot_start(self):
        Path(self.a.state, "call-probes").write_text("", encoding="utf-8")
        self.write_source(turn(0, 3, "Look at acme/widget#1"))
        self.switch_on(inbox=True)
        p = subprocess.Popen([FLEET, "watch", "live-nudge", "intake", "--poll", "1"], env=self.env(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            lines = []
            t = threading.Thread(target=lambda: lines.extend(iter(p.stderr.readline, "")), daemon=True)
            t.start()
            until = time.monotonic() + 30
            while sum("call probes" in x for x in lines) < 2 and p.poll() is None and time.monotonic() < until:
                time.sleep(0.05)
            self.assertIsNone(p.poll(), "".join(lines))
            self.assertGreaterEqual(sum("call probes" in x for x in lines), 2)  # it came round again
            self.assertEqual(len(list(self.calls_dir().glob("*.jsonl"))), 1)  # and stored the call
        finally:
            p.terminate()
            p.wait(timeout=30)
            t.join(timeout=30)
            p.stderr.close()

    def test_busy_lock_holds(self):
        self.call("Look at acme/widget#1")
        root = Path(self.a.state, "call-probes")
        root.mkdir()
        with open(root / "tick.lock", "a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            self.tick()
            self.assertEqual(self.rows(), [])
        self.tick()
        self.assertEqual(len(self.rows()), 1)

    def test_route_missing_keeps_the_request(self):
        """Without a ROUTE lane the request waits in its inbox."""
        del self.a.roster["ROUTE"]
        self.a.write_roster()
        self.call("Look at acme/widget#1")
        self.tick()
        self.tick()
        self.assertEqual(len(self.got("ROUTE", "PROBE-REQUEST")), 1)

    def blocked(self, lane):
        """The lane's inbox can't be written until the returned function is called."""
        p = Path(self.a.state, "inbox", lane + ".jsonl")
        kept = p.read_bytes() if p.exists() else b""
        p.parent.mkdir(exist_ok=True)
        p.unlink() if p.exists() else None
        p.mkdir()

        def clear():
            p.rmdir()
            p.write_bytes(kept)
        return clear

    def test_request_that_cannot_be_delivered_is_held_and_retried(self):
        self.call("Look at acme/widget#1")
        clear = self.blocked("ROUTE")
        for _ in range(2):
            self.assertIn("call-probes:", self.tick(want=1).stderr)
            self.assertEqual([r["status"] for r in self.rows()], ["queued"])  # one row, and no second one
        clear()
        self.assertEqual(self.got("ROUTE", "PROBE-REQUEST"), [])
        self.tick()
        self.tick()
        self.assertEqual(len(self.got("ROUTE", "PROBE-REQUEST")), 1)
        self.assertEqual((self.things(), self.states()), (["acme/widget#1"], {"acme/widget#1": "running"}))

    def test_finding_that_cannot_be_delivered_is_held_and_retried(self):
        self.call("Look at acme/widget#1")
        self.tick()
        clear = self.blocked("DECIDE")
        self.found(self.rows()[0]["id"], want=None)
        self.tick(want=1)
        clear()
        self.assertEqual(self.got("DECIDE", "CALL-FINDING "), [])
        self.tick()
        self.tick()
        self.assertEqual(len(self.got("DECIDE", "CALL-FINDING ")), 1)
        self.assertEqual(len(self.got("ROUTE", "PROBE-DONE")), 1)


if __name__ == "__main__":
    unittest.main()
