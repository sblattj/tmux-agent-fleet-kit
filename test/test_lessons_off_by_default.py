#!/usr/bin/env python3
"""Issue #977: lessons are off until the human turns them on, on a fresh install and after a real `fleet update`.

Each upgrade starts from the released kit itself (v1.0.36, or the last 0.x through the last release that moves one),
does that kit's own unasked sync, then runs its `fleet update` to this tree from a local bare origin. Off means: the
status texts say so, the schedule's learn job and `fleet learn sync` read no source, and no lesson, card or message
is written. The controls: a box with lessons on keeps them on, its saved lessons byte for byte the same.

Everything lives in one temp dir with its own HOME, tmux socket and FLEET_STATE. Needs the repo's tags.
Run: python3 -m unittest test.test_lessons_off_by_default -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from no_host_tick import no_host_tick  # noqa: E402

LAST_0X, LAST_MOVE, BEFORE, NEW = "v0.74.1", "v1.0.6", "v1.0.36", "v1.999.0"
OFF = "LEARN auto: off (lessons are off)"


def run(*args, env=None, cwd=None, ok=True, **kw):
    p = subprocess.run(list(args), env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=240, **kw)
    if ok and p.returncode:
        raise AssertionError("%s: exit %d\n%s%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))
    return p


def base_env(tmp):
    return {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid"}


class LessonsOff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.top = os.path.realpath(tempfile.mkdtemp(prefix="fleet-lessons-off-"))
        cls.addClassCleanup(shutil.rmtree, cls.top, True)
        env, cls.origin = base_env(cls.top), os.path.join(cls.top, "origin.git")
        run("git", "init", "-q", "--bare", "-b", "main", cls.origin, env=env)
        tags = ["refs/tags/%s:refs/tags/%s" % (t, t) for t in (LAST_0X, LAST_MOVE, BEFORE)]
        run("git", "-C", cls.origin, "fetch", "-q", ROOT, *tags, "HEAD:refs/heads/main", env=env)
        src = os.path.join(cls.top, "src")
        run("git", "clone", "-q", "--no-tags", cls.origin, src, env=env)
        for rel in run("git", "ls-files", "-co", "--exclude-standard", "-z", env=env, cwd=ROOT).stdout.split("\0"):
            a, b = os.path.join(ROOT, rel), os.path.join(src, rel)
            if rel and os.path.lexists(a):  # this tree, uncommitted edits included
                os.makedirs(os.path.dirname(b), exist_ok=True)
                if os.path.lexists(b):
                    os.unlink(b)
                shutil.copy2(a, b, follow_symlinks=False)
        with open(os.path.join(src, "VERSION"), "w") as f:
            f.write(NEW[1:] + "\n")
        run("git", "add", "-A", env=env, cwd=src)
        run("git", "commit", "-q", "-m", "new", env=env, cwd=src)
        run("git", "tag", "-a", NEW, "-m", NEW, env=env, cwd=src)
        run("git", "push", "-q", "origin", "main", NEW, env=env, cwd=src)

    def install(self, tag):
        """A kit installed at TAG with its own home and state; one answered call to mine."""
        self.tmp = tempfile.mkdtemp(prefix="box-", dir=self.top)
        self.kit, self.state = os.path.join(self.tmp, "kit"), os.path.join(self.tmp, "state")
        prefix = os.path.join(self.tmp, "prefix", "bin")
        for d in (self.state, prefix):
            os.makedirs(d)
        sock = tempfile.mkdtemp(prefix="flo.", dir="/tmp")  # short: a socket path has a low length limit
        self.addCleanup(shutil.rmtree, sock, True)
        self.env = no_host_tick(base_env(self.tmp), self.tmp)
        self.env.update(FLEET_STATE=self.state, FLEET_PREFIX=os.path.dirname(prefix), FLEET_ROLE="",
                        FLEET_TMUX_SOCKET="fleet-lessons-off-none", TMUX_TMPDIR=sock)
        run("git", "clone", "-q", "--no-tags", self.origin, self.kit, env=self.env)
        run("git", "fetch", "-q", "origin", "tag", tag, env=self.env, cwd=self.kit)
        run("git", "reset", "-q", "--hard", tag, env=self.env, cwd=self.kit)
        os.symlink(os.path.join(self.kit, "bin", "fleet"), os.path.join(prefix, "fleet"))
        self.mined = os.path.join(self.tmp, "mined")
        self.answer("Q1", "a: cap widget retries at 3")

    def source(self):
        self.put("sources.json", {"sources": [{"name": "fixture", "kind": "command", "argv": [
            "/bin/sh", "-c", "echo x >> '%s'" % self.mined]}]})

    def put(self, name, doc):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump(doc, f)

    def answer(self, qid, words):
        with open(os.path.join(self.state, "decisions-log.jsonl"), "a") as f:
            f.write(json.dumps({"id": qid, "at": "2026-03-01T09:00:00Z", "asker": "lane-a", "verbatim": words,
                                "relayedTo": ["lane-a"]}) + "\n")

    def fleet(self, *args):
        return run(os.path.join(self.kit, "bin", "fleet"), *args, env=self.env).stdout

    def sync(self):
        return json.loads(self.fleet("learn", "sync", "--json"))

    def update(self, to=NEW):
        self.fleet("update", "--to", to)
        self.assertEqual(self.fleet("version").strip(), to)

    def learn_job(self):
        """The schedule's own learn job, as the timer runs it."""
        run(sys.executable, os.path.join(self.kit, "lib", "fleet_schedule.py"), "job", "learn",
            env=dict(self.env, FLEET_BIN=os.path.join(self.kit, "bin", "fleet")))
        with open(os.path.join(self.state, "schedule", "learn.json")) as f:
            self.assertEqual(json.load(f)["result"], "ok")

    def files(self, *tops):
        out = {}
        for top in tops:
            for base, _, names in os.walk(os.path.join(self.state, top)):
                for n in names:
                    with open(os.path.join(base, n), "rb") as f:
                        out[os.path.relpath(os.path.join(base, n), self.state)] = f.read()
        return out

    def polls(self):
        if not os.path.exists(self.mined):
            return 0
        with open(self.mined) as f:
            return len(f.readlines())

    def assert_off(self):
        self.answer("Q2", "b: ship the widget on Friday")  # something a sync would turn into a lesson
        before, polls = self.files("learn", "inbox", "decide"), self.polls()
        self.assertEqual(self.fleet("decisions", "lessons", "status").strip(), "Lessons are off.")
        self.assertIn(OFF, self.fleet("auto", "status"))
        self.assertIn(OFF, self.fleet("cost-mode", "status"))
        self.learn_job()
        self.assertEqual(self.sync().get("skipped"), "auto off")
        self.assertEqual(self.files("learn", "inbox", "decide"), before, "no lesson, card or message")
        self.assertEqual(self.polls(), polls, "no source read")
        self.assertFalse(os.path.exists(os.path.join(self.state, "decisions-lessons.json")), "nothing flipped the switch")

    def assert_on(self):
        """The same steps on a box with lessons on do mine: what assert_off checks can fail."""
        polls = self.polls()
        self.answer("Q2", "b: ship the widget on Friday")
        self.learn_job()
        self.assertGreater(self.polls(), polls)
        self.assertIn("ship the widget on Friday", self.ledger())

    def ledger(self):
        with open(os.path.join(self.state, "learn", "ledger.jsonl")) as f:
            return f.read()

    def test_fresh_install(self):
        self.install(NEW)
        self.source()
        self.assert_off()
        self.assertFalse(os.path.exists(os.path.join(self.state, "learn")))
        self.fleet("decisions", "lessons", "on")
        self.assert_on()

    def test_update_from_1_0(self):
        self.install(BEFORE)
        self.source()
        self.learn_job()  # the released kit mines unasked: the bug
        self.assertEqual(self.polls(), 1)
        self.assertIn("cap widget retries", self.ledger())
        saved = self.ledger()
        self.update()
        self.assert_off()
        self.assertEqual(self.ledger(), saved)

    def test_update_from_0x(self):
        self.install(LAST_0X)
        self.put("roster.json", {d: {"name": d, "role": d.lower(), "status": "parked", "cli": "claude"}
                                 for d in ("WATCH", "LEARN", "LISTEN")})
        self.assertEqual(len(self.sync()["added"]), 1)
        saved = self.ledger()
        self.update(LAST_MOVE)
        self.update()
        self.source()  # only now: the move to 1.x asks about a WATCH source it has to save
        self.assert_off()
        self.assertEqual(self.ledger(), saved)

    def test_lessons_turned_on_stay_on_after_an_update(self):
        self.install(BEFORE)
        self.source()
        self.fleet("decisions", "lessons", "on")
        self.learn_job()
        saved, switch = self.ledger(), self.files("")["decisions-lessons.json"]
        self.update()
        self.assertEqual(self.ledger(), saved)
        self.assertEqual(self.files("")["decisions-lessons.json"], switch)
        self.assertIn("Lessons are on", self.fleet("decisions", "lessons", "status"))
        self.assertIn("LEARN auto: on", self.fleet("auto", "status"))
        self.fleet("cost-mode", "on")
        self.assertIn("LEARN auto: off", self.fleet("auto", "status"))
        self.fleet("cost-mode", "off")
        self.assertIn("LEARN auto: on", self.fleet("auto", "status"))
        self.assert_on()

    def test_auto_on_learn_stays_on_without_the_lessons_switch(self):
        self.install(NEW)
        self.source()
        self.fleet("auto", "on", "learn")
        self.fleet("cost-mode", "on")
        self.assertIn("LEARN auto: off", self.fleet("auto", "status"))
        self.fleet("cost-mode", "off")
        self.assertIn("LEARN auto: on", self.fleet("auto", "status"))
        self.assertEqual(self.fleet("decisions", "lessons", "status").strip(), "Lessons are off.")
        self.assert_on()


if __name__ == "__main__":
    unittest.main()
