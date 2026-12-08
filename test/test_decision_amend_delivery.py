"""Run real desk and recovery commands with faults at the answer delivery boundary."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "bin/fleet"
DESK = ROOT / "skills/running-the-decisions-desk/desk.sh"
QUESTION = "Choose a widget colour?"
ADDENDUM = "no, withdraw it"
ANSWER = "a: Yes"
AMENDED = ANSWER + " | amended: " + ADDENDUM


class AmendmentDelivery(unittest.TestCase):
    def invoke(self, *args, env=None, ok=0, input=None):
        out = subprocess.run(args, env=env or self.env, text=True, input=input, capture_output=True, timeout=30)
        if ok is not None:
            self.assertEqual(out.returncode, ok, out.stdout + out.stderr)
        return out

    def fixture(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "TMUX", "CODEX_", "CLAUDE_"))}
        self.env.update(HOME=tmp.name, FLEET_STATE=tmp.name, FLEET_NAME="DECIDE",
                        FLEET_ROLE="decide", FLEET_DECIDE="DECIDE", FLEET_NO_DESKS="1",
                        FLEET_TMUX_SOCKET="amend-fixture-%d" % os.getpid(),
                        FLEET_GOAL_BIN=str(ROOT / "bin/fleet-goal"))
        roster = {name: {"name": name, "role": role, "status": "live", "cli": "claude", "pane": ""}
                  for name, role in (("DECIDE", "decide"), ("ASK", "worker"))}
        (self.state / "roster.json").write_text(json.dumps(roster))
        self.goal = self.state / "desk.goal.json"
        self.inbox = self.state / "inbox/ASK.jsonl"
        self.store = self.state / "decisions.jsonl"
        self.log = self.state / "decisions-log.jsonl"
        self.invoke(ROOT / "bin/fleet-goal", "new", self.goal, "--goal", "Run the decisions desk")
        opened = self.invoke(FLEET, "decisions", "ask", QUESTION, "--options", "Yes,No",
                             env={**self.env, "FLEET_NAME": "ASK", "FLEET_ROLE": "worker"})
        self.cid = re.search(r"opened (Q\d+)", opened.stdout).group(1)

    def read_rows(self, path):
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def answer(self, route, fault, cid=None):
        hook = {
            "die-before": "m.deliver=lambda *a,**k: os._exit(17)",
            "die-wake": "m.wake=lambda *a,**k: os._exit(17)",
            "inbox-fail": """original=m._append_record
def fail_inbox(stream, line):
    if str(stream.name).endswith("/inbox/ASK.jsonl"):
        raise OSError("injected inbox failure")
    return original(stream, line)
m._append_record=fail_inbox""",
            "slow-wake": "m.wake=delay(m.wake)",
            "slow-before": "m.deliver=delay(m.deliver)",
        }.get(fault, "")
        action = {
            "pick": "raise SystemExit(d.main(['decisions', 'pick', cid, 'a']))",
            "mcp": "m.t_decision_answer({'id': cid, 'answer': 'a'})",
        }[route]
        return [sys.executable, "-c", f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'lib')!r})
import fleet_mesh as m
import fleet_decisions as d
cid = {cid or self.cid!r}
root = Path(os.environ["FLEET_STATE"])
def delay(fn):
    def wrapped(*args, **kwargs):
        (root / "answer-blocked").touch()
        deadline = time.monotonic() + 20
        while not (root / "answer-release").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("test did not release answer")
            time.sleep(0.01)
        return fn(*args, **kwargs)
    return wrapped
{hook}
{action}
"""]

    def amend(self):
        self.invoke(DESK, "amend", self.cid, ADDENDUM)
        self.invoke(FLEET, "send", "ASK", "[answer %s] amended: %s" % (self.cid, ADDENDUM))

    def start(self, args):
        process = subprocess.Popen(args, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def clean():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
        self.addCleanup(clean)
        return process

    def finish(self, process):
        out, err = process.communicate(timeout=25)
        self.assertEqual(process.returncode, 0, out + err)

    def assert_amended(self, sent_before):
        answer, = self.read_rows(self.store)
        self.assertEqual(answer["answer"], AMENDED)
        self.assertNotIn("answerDelivery", answer)
        self.assertNotIn("shownVersion", answer)
        log = self.read_rows(self.log)
        self.assertTrue(log[-1]["amend"], log)
        self.assertEqual(log[-1]["verbatim"], AMENDED)
        self.assertNotIn("deliveryId", log[-1])
        self.assertNotIn("shownVersion", log[-1])
        texts = [row["text"] for row in self.read_rows(self.inbox)]
        expected = ["[answer %s] %s" % (self.cid, ANSWER)] * sent_before
        self.assertEqual(texts, expected + ["[answer %s] amended: %s" % (self.cid, ADDENDUM)])
        self.assertEqual(json.loads(self.goal.read_text())["openCalls"][0]["answer"], AMENDED)
        found = self.invoke(FLEET, "decisions", "find", QUESTION).stdout
        self.assertIn(AMENDED, found)

    def recover(self, recovery):
        cmd = ("queue", "--receipt") if recovery == "queue" else ("retry", self.cid)
        self.invoke(FLEET, "decisions", *cmd)
        self.invoke(FLEET, "decisions", *cmd)

    def test_amendment_wins_after_pick_and_mcp_faults(self):
        cases = [
            ("pick", "die-before", 0), ("pick", "inbox-fail", 0), ("pick", "die-wake", 1),
            ("mcp", "die-before", 0), ("mcp", "die-wake", 1), ("mcp", "slow-wake", 1),
            ("pick", "finished", 1), ("pick", "slow-before", 1), ("pick", "slow-wake", 1),
        ]
        for route, fault, sent_before in cases:
            for recovery in ("queue", "retry"):
                with self.subTest(route=route, fault=fault, recovery=recovery):
                    self.fixture()
                    args = self.answer(route, fault)
                    if fault.startswith("slow"):
                        running = self.start(args)
                        deadline = time.monotonic() + 10
                        while not (self.state / "answer-blocked").exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue((self.state / "answer-blocked").exists())
                        self.invoke(DESK, "take", self.cid)
                        amend = self.start([DESK, "amend", self.cid, ADDENDUM])
                        # A real disk write failure or a death does not block amend. A running
                        # send, by contrast, owns the lock until the delay is released.
                        try:
                            with self.assertRaises(subprocess.TimeoutExpired):
                                amend.wait(timeout=1)
                        finally:
                            (self.state / "answer-release").touch()
                        self.finish(running)
                        self.finish(amend)
                        self.invoke(FLEET, "send", "ASK", "[answer %s] amended: %s" % (self.cid, ADDENDUM))
                    else:
                        self.invoke(*args, ok=17 if fault.startswith("die") else 0)
                        self.invoke(DESK, "take", self.cid)
                        self.amend()
                    self.recover(recovery)
                    self.assert_amended(sent_before)

    def test_legacy_amend_log_suppresses_recovery_and_repairs_last_row(self):
        for recovery in ("queue", "retry"):
            with self.subTest(recovery=recovery):
                self.fixture()
                self.invoke(*self.answer("pick", "die-before"), ok=17)
                self.invoke(DESK, "take", self.cid)
                row, = self.read_rows(self.store)
                goal = json.loads(self.goal.read_text())
                goal["openCalls"][0]["answer"] = AMENDED
                self.goal.write_text(json.dumps(goal))
                # Model the old desk writing an amendment without modifying the store.
                # A pre-fix late logger then writes the original answer behind it.
                self.log.write_text("\n".join(json.dumps(line) for line in (
                    {"id": self.cid, "amend": True, "amended": ADDENDUM, "at": row["answeredAt"],
                     "verbatim": AMENDED},
                    {"id": self.cid, "at": row["answeredAt"], "verbatim": ANSWER,
                     "deliveryId": row["answerDelivery"]["key"]},
                )) + "\n")
                self.invoke(FLEET, "send", "ASK", "[answer %s] amended: %s" % (self.cid, ADDENDUM))
                self.recover(recovery)
                self.assert_amended(0)

    def owed_answer(self):
        self.invoke(*self.answer("pick", "inbox-fail"))
        self.invoke(DESK, "take", self.cid)
        self.assertEqual(self.read_rows(self.inbox), [])
        self.assertIn("answerDelivery", self.read_rows(self.store)[-1])

    def test_read_only_store_records_the_withdrawal_in_the_log(self):
        self.fixture()
        self.owed_answer()
        before = [path.read_bytes() for path in (self.store, self.goal)]
        self.store.chmod(0o400)
        try:
            amended = self.invoke(DESK, "amend", self.cid, ADDENDUM)
            self.assertIn("saved only in the decisions log", amended.stdout + amended.stderr)
            self.assertEqual([path.read_bytes() for path in (self.store, self.goal)], before)
            self.assertEqual(self.read_rows(self.log)[-1]["verbatim"], AMENDED)
            self.recover("queue")
            self.recover("retry")
            self.assertEqual(self.read_rows(self.inbox), [])
        finally:
            self.store.chmod(0o600)
        self.recover("queue")
        self.recover("retry")
        self.assertEqual(self.read_rows(self.inbox), [])
        self.assertEqual(self.read_rows(self.store)[-1]["answer"], AMENDED)
        self.assertEqual(self.read_rows(self.log)[-1]["verbatim"], AMENDED)

    def test_bad_delivery_lock_records_the_withdrawal_in_the_log(self):
        self.fixture()
        self.owed_answer()
        lock = self.state / (".decision-delivery-%s.lock" % self.cid)
        lock.unlink()
        lock.mkdir()
        amended = self.invoke(DESK, "amend", self.cid, ADDENDUM)
        self.assertIn("saved only in the decisions log", amended.stdout + amended.stderr)
        self.assertEqual(self.read_rows(self.log)[-1]["verbatim"], AMENDED)
        lock.rmdir()
        self.recover("queue")
        self.recover("retry")
        self.assertEqual(self.read_rows(self.inbox), [])
        self.assertEqual(self.read_rows(self.store)[-1]["answer"], AMENDED)

    def test_a_log_only_addendum_supersedes_an_earlier_store_amendment(self):
        self.fixture()
        self.owed_answer()
        self.invoke(DESK, "amend", self.cid, ADDENDUM)
        self.assertEqual(self.read_rows(self.store)[-1]["answer"], AMENDED)
        last = "keep it withdrawn"
        self.store.chmod(0o400)
        try:
            self.invoke(DESK, "amend", self.cid, last)
            expected = AMENDED + " | amended: " + last
            self.assertEqual(self.read_rows(self.log)[-1]["verbatim"], expected)
            found = self.invoke(FLEET, "decisions", "find", QUESTION).stdout
            self.assertIn(expected, found)
        finally:
            self.store.chmod(0o600)
        self.recover("queue")
        self.recover("retry")
        self.assertEqual(self.read_rows(self.store)[-1]["answer"], expected)
        amendments = [line["verbatim"] for line in self.read_rows(self.log) if line.get("amend")]
        self.assertEqual(amendments, [AMENDED, expected])
        self.assertEqual(self.read_rows(self.inbox), [])

    def test_failed_store_and_log_warn_that_the_original_is_still_live(self):
        self.fixture()
        self.owed_answer()
        before = [path.read_bytes() for path in (self.store, self.log, self.goal)]
        for path in (self.store, self.log):
            path.chmod(0o400)
        try:
            out = self.invoke(DESK, "amend", self.cid, ADDENDUM, ok=4)
            self.assertRegex(out.stderr.splitlines()[0], r"nothing was saved.*old answer can still go out")
            self.assertEqual([path.read_bytes() for path in (self.store, self.log, self.goal)], before)
        finally:
            for path in (self.store, self.log):
                path.chmod(0o600)

    def test_read_only_store_cannot_send_an_owed_answer(self):
        self.fixture()
        self.owed_answer()
        self.store.chmod(0o400)
        try:
            self.recover("queue")
            retry = self.invoke(FLEET, "decisions", "retry", self.cid, ok=None)
            self.assertIn("Permission denied", retry.stdout + retry.stderr)
            self.assertEqual(self.read_rows(self.inbox), [])
        finally:
            self.store.chmod(0o600)
        self.recover("retry")
        self.assertEqual(len(self.read_rows(self.inbox)), 1)

    def test_queue_recovers_later_answers_when_one_delivery_lock_is_bad(self):
        self.fixture()
        self.owed_answer()
        lock = self.state / (".decision-delivery-%s.lock" % self.cid)
        lock.unlink()
        lock.mkdir()
        opened = self.invoke(FLEET, "decisions", "ask", "A separate question?", "--options", "Yes,No",
                             env={**self.env, "FLEET_NAME": "ASK", "FLEET_ROLE": "worker"})
        second = re.search(r"opened (Q\d+)", opened.stdout).group(1)
        self.invoke(*self.answer("pick", "inbox-fail", cid=second))
        out = self.invoke(FLEET, "decisions", "queue", "--receipt")
        self.assertEqual([row["text"] for row in self.read_rows(self.inbox)], ["[answer %s] %s" % (second, ANSWER)])
        self.assertIn(self.cid + " answer recovery", out.stderr)
        self.assertEqual(self.read_rows(self.log)[-1]["id"], second)

    def test_old_log_ingress_cannot_append_a_superseded_answer(self):
        self.fixture()
        self.invoke(*self.answer("pick", "finished"))
        self.invoke(DESK, "take", self.cid)
        original = self.read_rows(self.log)[-1]
        self.amend()
        out = self.invoke(sys.executable, ROOT / "lib/fleet_mesh.py", "decision", "append-log",
                          input=json.dumps(original), ok=None)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("has an amended answer", out.stderr)
        self.assert_amended(1)

    def test_pending_amendment_visible_before_log_recovery(self):
        self.fixture()
        self.invoke(*self.answer("pick", "finished"))
        self.invoke(DESK, "take", self.cid)
        shim = self.state / "fail-log.py"
        shim.write_text(f"""
import sys
sys.path.insert(0, {str(ROOT / 'lib')!r})
import fleet_mesh as m
def fail(*args, **kwargs):
    raise OSError("injected amendment log failure")
m._flush_amendment = fail
raise SystemExit(m.main(sys.argv))
""")
        out = self.invoke(DESK, "amend", self.cid, ADDENDUM, ok=None,
                          env={**self.env, "FLEET_MESH_PY": str(shim)})
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("amendment saved in the store", out.stderr)
        self.assertFalse(self.read_rows(self.log)[-1].get("amend"))
        board = self.invoke(sys.executable, "-c", f"""
import sys
sys.path.insert(0, {str(ROOT / 'lib')!r})
import fleet_ui
print(fleet_ui.route_state()["log"][0]["verbatim"])
""")
        self.assertEqual(board.stdout.strip(), AMENDED)
        self.recover("queue")
        rows = self.read_rows(self.log)
        self.assertEqual(rows[-1]["verbatim"], AMENDED)
        self.assertEqual(sum(bool(row.get("amend")) for row in rows), 1)
        self.assertEqual(len(self.read_rows(self.inbox)), 1)

    def test_doctor_does_not_reopen_amended_answer_if_desk_missed_it(self):
        self.fixture()
        self.invoke(*self.answer("pick", "finished"))
        self.invoke(DESK, "take", self.cid)
        self.amend()
        goal = json.loads(self.goal.read_text())
        goal["openCalls"][0].update(status="open", answer=None, answeredAt=None)
        self.goal.write_text(json.dumps(goal))
        self.invoke(FLEET, "decisions", "doctor", "--apply")
        self.recover("queue")
        self.assert_amended(1)


if __name__ == "__main__":
    unittest.main()
