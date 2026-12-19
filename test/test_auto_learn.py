#!/usr/bin/env python3
"""test_auto_learn.py: issue #142, the LEARN side of `fleet auto`. `fleet learn sync` is LEARN's source mining; while
LEARN is off (its default, with lessons off: #977) it changes nothing on disk, says why and exits 0; --force runs it; --for expires on the injected clock.
Fixtures only (acme/widget names). Run: python3 -m unittest test/test_auto_learn.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")

import fleet_auto  # noqa: E402

NOW = "2026-03-01T10:00:00Z"
LOG = ('{"id":"Q1","at":"2026-03-01T09:00:00Z","asker":"lane-a","verbatim":"a: cap widget retries at 3",'
       '"relayedTo":["lane-a"]}\n')


def tree(d):
    out = {}
    for base, _, files in os.walk(d):
        for f in files:
            p = os.path.join(base, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, d)] = fh.read()
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="autolearn-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "decisions-log.jsonl"), "w") as f:
            f.write(LOG)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lessons_on(self):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith("FLEET_") and not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"}
        e.update({"FLEET_STATE": self.state, "FLEET_LEARN_NOW": NOW, "FLEET_AUTO_NOW": NOW})
        e.update(extra)
        return e

    def learn(self, *args, **extra):
        return subprocess.run([FLEARN] + list(args), env=self.env(**extra), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def auto_off(self, for_=None, now=NOW):
        old = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_AUTO_NOW")}
        os.environ["FLEET_STATE"], os.environ["FLEET_AUTO_NOW"] = self.state, now
        try:
            fleet_auto.set_auto("learn", False, for_=for_, by="human")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def ledger_rows(self):
        p = os.path.join(self.state, "learn", "ledger.jsonl")
        return [json.loads(x) for x in open(p)] if os.path.exists(p) else []


class TestAutoLearn(Base):
    def test_no_auto_json_sync_runs_only_with_lessons_on(self):
        self.assertFalse(os.path.exists(os.path.join(self.state, "auto.json")))
        before = tree(self.state)
        p = self.learn("sync")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("sync skipped: LEARN auto: off (lessons are off) (`fleet decisions lessons on`", p.stdout)
        self.assertEqual(tree(self.state), before)
        self.lessons_on()
        p = self.learn("sync", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(json.loads(p.stdout)["added"]), 1)
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_off_sync_changes_nothing_and_says_why(self):
        self.auto_off()
        before = tree(self.state)
        p = self.learn("sync")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("sync skipped: LEARN auto: off", p.stdout)
        self.assertIn("`fleet learn sync --force` runs it anyway", p.stdout)
        self.assertEqual(tree(self.state), before)
        self.assertFalse(os.path.exists(os.path.join(self.state, "learn")))

    def test_off_sync_json_is_skipped(self):
        self.auto_off()
        before = tree(self.state)
        p = self.learn("sync", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual(d["skipped"], "auto off")
        self.assertFalse(d["auto"]["on"])
        self.assertTrue(d["auto"]["text"].startswith("auto: off"))
        self.assertEqual(tree(self.state), before)

    def test_force_runs_while_off(self):
        self.auto_off()
        p = self.learn("sync", "--force", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("skipped", json.loads(p.stdout))
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_for_expiry_on_the_injected_clock(self):
        self.lessons_on()
        self.auto_off(for_="2h")
        p = self.learn("sync", "--json", FLEET_AUTO_NOW="2026-03-01T11:00:00Z")
        self.assertEqual(json.loads(p.stdout).get("skipped"), "auto off")
        self.assertEqual(self.ledger_rows(), [])
        p = self.learn("sync", "--json", FLEET_AUTO_NOW="2026-03-01T12:30:00Z")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("skipped", json.loads(p.stdout))
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_snapshot_carries_auto(self):
        self.assertEqual(json.loads(self.learn("snapshot").stdout)["auto"]["text"], "auto: off (lessons are off)")
        self.lessons_on()
        d = json.loads(self.learn("snapshot").stdout)
        self.assertTrue(d["auto"]["on"])
        self.assertEqual(d["auto"]["text"], "auto: on")
        self.auto_off()
        d = json.loads(self.learn("snapshot").stdout)
        self.assertFalse(d["auto"]["on"])
        self.assertTrue(d["auto"]["text"].startswith("auto: off"))

    def test_auto_rows_in_decisions_log_are_skipped_by_sync(self):
        self.auto_off()  # appends a {"kind": "auto"} row, no id, no verbatim
        rows = [json.loads(x) for x in open(os.path.join(self.state, "decisions-log.jsonl"))]
        self.assertEqual([r.get("kind") for r in rows if "kind" in r], ["auto"])
        p = self.learn("sync", "--force", "--json")
        d = json.loads(p.stdout)
        self.assertEqual(d["decisionsLog"]["read"], 2)
        self.assertEqual(d["decisionsLog"]["skipped"], 1)
        self.assertEqual(len(d["added"]), 1)  # only Q1; the auto row made nothing


if __name__ == "__main__":
    unittest.main()
