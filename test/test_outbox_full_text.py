#!/usr/bin/env python3
"""Issue #997: `fleet outbox text ID --json` gives the person one draft in full, and changes nothing.

Only the human's own shell or app reads it: a lane (the draft's owner too), a desk, a caller with a fleet launch env or a
forged name, and a caller the kit can't identify get a reason and none of the text. The version it gives is the version
of the card a typed send would mean, and there is none once that card no longer fits the text. The whole state and config
dirs are hashed around a read. Made-up state, no tmux; callers run under test/fleet_as.py.
OUTBOX_TEST_FLEET: run against an older tree for a red run.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
FLEET = os.environ.get("OUTBOX_TEST_FLEET") or str(HERE.parent / "bin" / "fleet")
AS = str(HERE / "fleet_as.py")
sys.path.insert(0, str(HERE))
from lane_env import LANE_ENV  # noqa: E402

KEYS = {"id", "state", "text", "sha", "maskedCount", "number", "version", "way", "cardWhy", "withheld"}
BODY = "first line here\n\nsecond line here\nlast line here"
DECIDE = "lane:decide:DECIDE"
NOT_PERSON = ("lane:worker:LFT1", "lane:worker:LFT2", "roster:worker:LFT3", "env:worker", "lane:outbox:OUTBOX", DECIDE)


def tree(path):
    out = {}
    for p in sorted(Path(path).rglob("*")):
        st = p.lstat()
        out[str(p.relative_to(path))] = (st.st_mode, st.st_mtime_ns,
                                         hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
    return out


class FullText(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="outbox-full-text-")
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if k not in LANE_ENV and k not in (
            "TMUX", "TMUX_PANE", "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "FLEET_BIN")}
        self.env.update(FLEET_STATE=str(self.t / "state"), FLEET_CONFIG_DIR=str(self.t / "config"),
                        FLEET_SIDE_WATCH_SPAWN="0", FLEET_TMUX_SOCKET="outbox-full-text-%d" % os.getpid())
        (self.t / "state").mkdir()
        (self.t / "config").mkdir()
        self.config()
        self.add(BODY)

    def config(self, on=True, **more):
        argv = [sys.executable, "-c", "pass", "{id}", "{approval_file}"]
        read = [sys.executable, "-c", "import json,sys,time;print(json.dumps({'chat': sys.argv[1], 'as_of': "
                "time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'messages': []}))", "{thread}"]
        (self.t / "config" / "outbox.json").write_text(json.dumps({
            "switches": {"teams": on}, "replies": {"teams": {"command": read}},
            "send": {"enabled": True, "snapshot": True, "command": argv, "apps": ["teams"]}, **more}))

    def run_(self, *argv, mode="human", env=None):
        return subprocess.run([sys.executable, AS, mode, "--", FLEET, "outbox", *argv], env=dict(self.env, **(env or {})),
                              capture_output=True, text=True, timeout=60)

    def ok(self, *argv, **kw):
        p = self.run_(*argv, **kw)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def add(self, text, *more):
        (self.t / "body.md").write_text(text)
        self.ok("add", "d1", "--app", "teams", "--chat", "chat-1", "--thread", "thread-1", "--text-file",
                str(self.t / "body.md"), "--from", "LFT1", *more)

    def text(self, mid="d1", **kw):
        out = json.loads(self.ok("text", mid, "--json", **kw))
        self.assertEqual(set(out), KEYS)
        return out

    def card(self):
        self.ok("verify", "d1")
        return json.loads(self.ok("preview", "d1", mode=DECIDE))

    def ledger(self, edit):
        p = self.t / "state" / "outbox" / "ledger.json"
        d = json.loads(p.read_text())
        edit(d["d1"])
        p.write_text(json.dumps(d))

    def test_person_reads_the_whole_text_before_any_card(self):
        listed = json.loads(self.ok("ll", "--json"))[0]
        self.assertNotIn("last line here", json.dumps(listed))  # control: the list has the first line only
        out = self.text()
        self.assertEqual((out["state"], out["text"], out["maskedCount"], out["withheld"]), ("drafted", BODY, 0, None))
        self.assertEqual(out["sha"], hashlib.sha256(BODY.encode()).hexdigest())
        self.assertEqual((out["number"], out["version"], out["way"]), (None, None, None))
        self.assertIn("drafted", out["cardWhy"])
        self.ok("verify", "d1")
        self.assertIn("hasn't been shown", self.text()["cardWhy"])

    def test_nobody_but_the_person_reads_it(self):
        self.card()
        for mode in NOT_PERSON:
            for env in ({}, {"FLEET_NAME": "LFT1", "FLEET_ROLE": ""}, {"FLEET_ROLE": "human"}):
                with self.subTest(mode=mode, env=env):
                    p = self.run_("text", "d1", "--json", mode=mode, env=env)
                    self.assertNotIn("line here", p.stdout + p.stderr)
                    out = json.loads(p.stdout)
                    self.assertEqual(out["withheld"]["code"], "caller")
                    self.assertTrue(out["withheld"]["why"])
                    self.assertTrue(all(out[k] is None for k in KEYS - {"id", "withheld"}), out)
                    p = self.run_("text", "d1", mode=mode, env=env)
                    self.assertNotEqual(p.returncode, 0)
                    self.assertNotIn("line here", p.stdout + p.stderr)
        # a lane can't tell a draft that exists from one that doesn't
        gone = self.text("no-such", mode="lane:worker:LFT1")
        self.assertEqual((gone["withheld"]["code"], gone["state"]), ("caller", None))
        self.assertEqual(self.text(env={"FLEET_ROLE": "worker"})["withheld"]["code"], "caller")

    def test_caller_that_cannot_be_identified_gets_nothing(self):
        code = ("import sys; sys.path.insert(0, %r); import fleet_outbox as o\n"
                "def gone(): raise OSError('ps')\n"
                "o.resolve_caller_lane = gone\nsys.exit(o.main(['text', 'd1', '--json']))"
                % str(Path(FLEET).resolve().parent.parent / "lib"))
        p = subprocess.run([sys.executable, AS, "human", "--", sys.executable, "-c", code], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(p.stdout)["withheld"]["code"], "caller", p.stdout + p.stderr)
        self.assertNotIn("line here", p.stdout + p.stderr)

    def test_version_is_the_one_a_typed_send_means(self):
        shown = self.card()
        out = self.text()
        self.assertEqual((out["number"], out["version"], out["way"], out["cardWhy"]),
                         (shown["label"], shown["version"], "send", None))
        self.assertEqual(out["text"], shown["text"])
        self.ok("approve", "d1", "--version", out["version"], "--words", "send " + out["number"], mode=DECIDE)

    def test_no_version_once_the_card_no_longer_fits(self):
        def changed_text():
            self.add(BODY + "\nanother text")
            self.ok("verify", "d1")

        def outdated(*edit):
            return lambda: self.ledger(lambda m: m["sendPreview"].update(*edit))

        cases = {
            "text": changed_text,
            "age": outdated({"at": "2026-01-02T03:04:05Z"}),
            "way": lambda: self.config(on=False),
            "fingerprint": outdated({"fingerprint": "0" * 64}),
            "mask": outdated({"maskedCount": 1}),
            "chat not read": outdated({"replies": None}),
            "state": lambda: self.ledger(lambda m: m.update(state="stale")),
            "config": lambda: (self.t / "config" / "outbox.json").write_text("{"),
            "approvals": lambda: (self.t / "state" / "outbox" / "approvals.jsonl").write_text("junk\n"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.config()
                self.add(BODY + "\n" + name)
                (self.t / "state" / "outbox" / "approvals.jsonl").unlink(missing_ok=True)
                shown = self.card()
                self.assertEqual(self.text()["version"], shown["version"])  # control: the card was live
                change()
                out = self.text()
                self.assertEqual((out["number"], out["version"], out["way"]), (None, None, None))
                self.assertTrue(out["cardWhy"])
                self.assertIn(name, out["text"])  # the person still reads the text

    def test_reading_changes_nothing(self):
        for ready in (False, True):
            if ready:
                self.card()
                self.ledger(lambda m: m.update(state="staged", stagedSha=m["sha"]))
            (self.t / "state" / "outbox" / ".lock").unlink(missing_ok=True)
            before = {d: tree(self.t / d) for d in ("state", "config")}
            self.assertIn("last line here", self.text()["text"])
            self.ok("text", "d1")
            self.text("no-such")
            self.assertEqual({d: tree(self.t / d) for d in ("state", "config")}, before)
        self.assertIsNotNone(self.text()["version"])  # control: the second round read a live card

    def test_an_empty_state_dir_stays_empty(self):
        (self.t / "none").mkdir()
        out = self.text(env={"FLEET_STATE": str(self.t / "none")})
        self.assertEqual(out["withheld"]["code"], "unknown")
        self.assertEqual(tree(self.t / "none"), {})

    def test_reasons_when_the_text_cannot_be_trusted(self):
        self.assertEqual(self.text("no-such")["withheld"]["code"], "unknown")
        self.assertEqual(self.text("../x")["withheld"]["code"], "unknown")
        body = self.t / "state" / "outbox" / "bodies" / "d1.md"
        body.write_text("not the text that was added")
        out = self.text()
        self.assertEqual((out["withheld"]["code"], out["text"]), ("changed", None))
        body.unlink()
        self.assertEqual(self.text()["withheld"]["code"], "unreadable")
        p = self.t / "state" / "outbox" / "ledger.json"
        p.write_text("{")
        self.assertEqual(self.text()["withheld"]["code"], "unreadable")

    def test_credentials_are_masked_as_on_the_card(self):
        secret = "hunter2" + "Zq81xkT"
        self.add("log in with password: %s please" % secret)
        shown = self.card()
        out = self.text()
        self.assertEqual((out["text"], out["maskedCount"]), (shown["text"], 1))
        self.assertNotIn(secret, json.dumps(out))
        self.assertEqual(out["version"], shown["version"])

    def test_a_draft_kept_in_whosaid_is_read_from_there(self):
        row = {"id": "d1", "state": "verified", "to": "chat-1", "thread_id": "thread-1", "content_hash": "h1",
               "text": BODY, "pages": [], "mentions": []}
        held = self.t / "held.json"
        held.write_text(json.dumps(row))
        show = [sys.executable, "-c", "import sys;print(open(sys.argv[1]).read())", str(held), "{id}"]
        self.config(adapter={"format": "whosaid", "show": show})
        self.ledger(lambda m: m.update(source="adapter", sha="h1", state="verified"))
        self.assertEqual(self.text()["text"], BODY)
        held.write_text(json.dumps(dict(row, content_hash="h2")))
        self.assertEqual(self.text()["withheld"]["code"], "changed")
        held.write_text("junk")
        self.assertEqual(self.text()["withheld"]["code"], "unreadable")
        self.config(adapter={"format": "whosaid"})
        self.assertEqual(self.text()["withheld"]["code"], "unreadable")

    def test_plain_output_is_the_text(self):
        out = self.ok("text", "d1")  # fleet_as.py merges the two streams; the status line goes to stderr
        self.assertIn(BODY, out)
        self.assertIn("d1 is drafted", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
