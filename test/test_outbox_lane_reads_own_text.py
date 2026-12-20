#!/usr/bin/env python3
"""Issue #999: every `fleet outbox` verb that prints a draft's text follows the rule `ll --json` has (#777).

A lane gets another lane's draft only as the short row of `ll --json`, whatever flags it passes, and its own drafts in
full. A forged name, a lane known only by its env and a caller that can't be identified own nothing. The person, OUTBOX
and DECIDE keep what they had. Made-up state, no tmux; callers run under test/fleet_as.py.
OUTBOX_TEST_FLEET: run against an older tree for a red run.
"""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
FLEET = os.environ.get("OUTBOX_TEST_FLEET") or str(HERE.parent / "bin" / "fleet")
AS = str(HERE / "fleet_as.py")
sys.path.insert(0, str(HERE))
from lane_env import LANE_ENV  # noqa: E402

OWNER, OTHER, DECIDE, OUTBOX = "lane:worker:LRO1", "lane:worker:LRO2", "lane:decide:DECIDE", "lane:outbox:OUTBOX"
FULL = ("human", OUTBOX, DECIDE)
# (mode, env) of every caller that owns no draft here
STRANGERS = ((OTHER, {}), (OTHER, {"FLEET_NAME": "LRO1"}), (OTHER, {"FLEET_ROLE": "outbox"}), ("roster:worker:LRO2", {}),
             ("env:worker", {"FLEET_NAME": "LRO1"}), ("human", {"FLEET_ROLE": "worker"}))
BODY = "SECRETWORD first line\n\nSECRETWORD last line"


def tree(path):
    return {str(p): (p.lstat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
            for p in sorted(Path(path).rglob("*")) if p.name != "roster.json"}


class OwnTextOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="outbox-own-text-")
        cls.t = t = Path(cls.tmp.name)
        cls.env = {k: v for k, v in os.environ.items() if k not in LANE_ENV and k not in (
            "TMUX", "TMUX_PANE", "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "FLEET_BIN")}
        cls.env.update(FLEET_STATE=str(t / "state"), FLEET_CONFIG_DIR=str(t / "config"), FLEET_SIDE_WATCH_SPAWN="0",
                       FLEET_TMUX_SOCKET="outbox-own-text-%d" % os.getpid())
        (t / "state").mkdir()
        (t / "config").mkdir()
        cls.clip = t / "clipboard"
        (t / "config" / "outbox.json").write_text(json.dumps({"copy": {"command": ["cp", "{body_file}", str(cls.clip)]}}))
        cls.add("d1", BODY, "LRO1")
        cls.ok("verify", "d1")
        cls.version = json.loads(cls.ok("preview", "d1", mode=DECIDE))["version"]
        (t / "claims.json").write_text(json.dumps([{"id": "c1", "text": "SECRETWORD claim"}]))
        cls.ok("refresh", "claims", "d1", "--file", str(t / "claims.json"))
        cls.add("m1", "SECRETWORD one", "LRO1")
        cls.add("m2", "SECRETWORD two", "LRO2", "--join", "m1")
        cls.add("own1", "SECRETWORD mine one", "LRO1")
        cls.add("own2", "SECRETWORD mine two", "LRO1", "--join", "own1")
        cls.add("bad", "see this (https://example.com/SECRETWORD)", "LRO1")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def run_(cls, *argv, mode="human", env=None):
        return subprocess.run([sys.executable, AS, mode, "--", FLEET, "outbox", *argv], env=dict(cls.env, **(env or {})),
                              capture_output=True, text=True, timeout=60)

    @classmethod
    def ok(cls, *argv, **kw):
        p = cls.run_(*argv, **kw)
        if p.returncode:
            raise AssertionError("%s exited %d: %s%s" % (argv, p.returncode, p.stdout, p.stderr))
        return p.stdout

    @classmethod
    def add(cls, mid, text, owner, *more):
        body = cls.t / "body.md"
        body.write_text(text)
        where = more[-1] if more else mid
        cls.ok("add", mid, "--app", "teams", "--chat", "chat-" + where, "--thread", "thread-" + where, "--text-file",
               str(body), "--from", owner, *more)

    def refused(self, *argv, **kw):
        p = self.run_(*argv, **kw)
        self.assertNotIn("SECRETWORD", p.stdout + p.stderr)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("FAIL", p.stdout)

    def body(self):
        return ("show", "d1", "--body", "--version", self.version)

    def test_show_gives_a_stranger_the_row_ll_gives(self):
        for mode, env in STRANGERS:
            with self.subTest(mode=mode, env=env):
                before = tree(self.t / "state")
                row = json.loads(self.ok("show", "d1", "--json", mode=mode, env=env))
                listed = next(m for m in json.loads(self.ok("ll", "--json", mode=mode, env=env)) if m["id"] == "d1")
                self.assertEqual(dict(row, age=None), dict(listed, age=None))
                self.assertEqual((row["mine"], row["line"], row["text"]), (False, "", None))
                plain = self.ok("show", "d1", mode=mode, env=env)
                self.assertNotIn("SECRETWORD", plain)
                self.assertNotIn(self.version, plain)
                self.refused(*self.body(), mode=mode, env=env)
                self.refused("show", "d1", "--version", self.version, mode=mode, env=env)
                self.assertEqual(tree(self.t / "state"), before)

    def test_show_keeps_everything_for_owner_desks_and_person(self):
        for mode in (OWNER, *FULL):
            with self.subTest(mode=mode):
                row = json.loads(self.ok("show", "d1", "--json", mode=mode))
                self.assertEqual((row["line"], row["sendPreview"]["version"]), ("SECRETWORD first line", self.version))
                self.assertIn("nextStage", row)
                self.assertIn("SECRETWORD first line", self.ok("show", "d1", mode=mode))
                self.assertEqual(self.ok(*self.body(), mode=mode), BODY)

    def test_ll_table_shows_a_lane_only_its_own_lines(self):
        for mode, env in STRANGERS:
            with self.subTest(mode=mode, env=env):
                before = tree(self.t / "state")
                out = self.ok("ll", "--all", mode=mode, env=env)
                self.assertEqual(tree(self.t / "state"), before)
                self.assertIn("d1", out)
                self.assertNotIn("SECRETWORD first", out)
                self.assertNotIn("SECRETWORD one", out)
        self.assertIn("SECRETWORD two", self.ok("ll", "--all", mode=OTHER))
        for mode in (OWNER, *FULL):
            self.assertIn("SECRETWORD first", self.ok("ll", mode=mode))

    def test_merge_shows_a_lane_only_texts_that_are_all_its_own(self):
        for mode, env in (*STRANGERS, (OWNER, {})):  # m1 holds a text of each lane
            with self.subTest(mode=mode, env=env):
                self.refused("merge", "m1", mode=mode, env=env)
                self.refused("merge", "m1", "--json", mode=mode, env=env)
        self.refused("merge", "own1", mode=OTHER)
        self.assertIn("SECRETWORD mine two", self.ok("merge", "own1", mode=OWNER))
        for mode in FULL:
            self.assertIn("SECRETWORD two", self.ok("merge", "m1", mode=mode))
            self.assertTrue(json.loads(self.ok("merge", "m1", "--json", mode=mode))["token"])

    def test_copy_gives_a_stranger_nothing_and_changes_nothing(self):
        for mode, env in STRANGERS:
            with self.subTest(mode=mode, env=env):
                self.clip.unlink(missing_ok=True)
                row = self.ok("show", "d1", "--json")
                self.refused("copy", "d1", mode=mode, env=env)
                self.assertFalse(self.clip.exists())
                self.assertEqual(self.ok("show", "d1", "--json"), row)
        self.add("c1", "SECRETWORD to copy", "LRO1")
        self.ok("verify", "c1")
        for mode in (OWNER, *FULL):
            self.clip.unlink(missing_ok=True)
            self.ok("copy", "c1", mode=mode)
            self.assertEqual(self.clip.read_text(), "SECRETWORD to copy")

    def test_claims_and_a_refused_verify_quote_nothing_to_a_stranger(self):
        for mode, env in STRANGERS:
            with self.subTest(mode=mode, env=env):
                self.refused("refresh", "claims", "d1", "--show", mode=mode, env=env)
                self.refused("verify", "bad", mode=mode, env=env)
        for mode in (OWNER, *FULL):
            self.assertIn("SECRETWORD claim", self.ok("refresh", "claims", "d1", "--show", mode=mode))
            self.assertIn("example.com/SECRETWORD", self.run_("verify", "bad", mode=mode).stdout)

    def test_caller_that_cannot_be_identified_owns_nothing(self):
        code = ("import sys; sys.path.insert(0, %r); import fleet_outbox as o\n"
                "def gone(): raise OSError('ps')\no.resolve_caller_lane = gone\nsys.exit(o.main(sys.argv[1:]))"
                % str(Path(FLEET).resolve().parent.parent / "lib"))
        for argv in (("show", "d1", "--json"), ("show", "d1"), self.body(), ("ll",), ("merge", "m1"), ("copy", "d1")):
            with self.subTest(argv=argv[0]):
                p = subprocess.run([sys.executable, AS, "human", "--", sys.executable, "-c", code, *argv], env=self.env,
                                   capture_output=True, text=True, timeout=60)
                self.assertNotIn("SECRETWORD", p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stdout + p.stderr)

    def test_the_command_on_a_masked_card_works_for_decide_and_the_person(self):
        self.add("k1", "key ghp_" + "a1B2" * 9 + " here", "LRO1")
        self.ok("verify", "k1")
        card = json.loads(self.ok("preview", "k1", mode=DECIDE))
        self.assertEqual(card["maskedCount"], 1)
        argv = ["show", "k1", "--body", "--version", card["version"]]
        self.assertIn(shlex.join(["fleet", "outbox", *argv]), json.dumps(card))
        for mode in (DECIDE, "human", OUTBOX, OWNER):
            self.assertIn("ghp_", self.ok(*argv, mode=mode))
        self.assertNotIn("ghp_", self.run_(*argv, mode=OTHER).stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
