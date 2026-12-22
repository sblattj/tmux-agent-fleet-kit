"""Issue #655: `fleet decisions lc --tui`, the interactive grouped lc pane.

Frame tests run the module on a fixture in the lc --json shape (groups[] with full calls, options, pickVersion).
Pty tests run the real entry point (`bin/fleet decisions lc --tui`) on a pty that is its controlling tty, with
FLEET_LC_TUI_FLEET pointing at a stub that serves the fixture for `decisions lc --json` and runs the real fleet for
everything else, so an answer goes through the real pick path on a temp FLEET_STATE (no live fleet, no tmux server:
TMUX and TMUX_PANE are unset). Run: python3 -m unittest test/test_lc_tui.py
"""
import fcntl
import importlib.util
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import unicodedata
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base_lc_tui", os.path.join(ROOT, "test", "test_decisions.py"))
TTL = _load("test_call_ttl_lc_tui", os.path.join(ROOT, "test", "test_call_ttl.py"))
import fleet_lc_tui as tui  # noqa: E402

FLEET = TD.FLEET
SGR_RE = re.compile("\x1b\\[[0-9;]*m")


def cols(s):
    return sum(0 if unicodedata.category(c) in ("Mn", "Me") else 2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in s)


def call(cid, question, opts, rec="a", group="pr:acme/widget#12", title="acme/widget#12", **kw):
    c = {"id": cid, "age": kw.pop("age", "1h"), "stale": kw.pop("stale", False), "question": question, "rec": rec,
         "options": [{"letter": letter, "text": text, "downside": down} for letter, text, down in opts],
         "pickVersion": kw.pop("pickVersion", "v-" + cid), "asker": kw.pop("asker", "widget-pr12"), "group": group,
         "groupTitle": title, "askers": [kw.get("asker_", "widget-pr12")], "cheap": kw.pop("cheap", False),
         "dueAt": kw.pop("dueAt", None), "posts": kw.pop("posts", False), "unchecked": kw.pop("unchecked", 0)}
    c.update(kw)
    return c


LONG_Q = ("Keep the old config key as an alias for one release, so older installs keep working while their owners "
          "move to the new key, and drop it in the release after that?")


def fixture():
    g1 = [call("Q987", LONG_Q, [("a", "keep the alias one release", "two names for a while"),
                                ("b", "drop it now", "older installs break on upgrade")], stale=True, age="31h"),
          call("Q1490", "Rebase widget#12 on main now that the lint fix landed?",
               [("a", "rebase now", "a force push mid-review"), ("b", "wait for the release cut", None)], cheap=True),
          call("Q1491", "Reply to the reviewer thread on retry backoff: accept their 250ms floor?",
               [("a", "reply: accept", "slower retries"), ("b", "hold", "the thread stays open")], posts=True),
          call("Q1496", "Raise the widget test timeout from 30s to 60s for the slow runner?",
               [("a", "raise it", "a hang takes longer to show"), ("b", "keep 30s", None)], cheap=True)]
    g2 = [call("Q1500", "Rename the quick start page to getting started across the site?",
               [("a", "rename", None), ("j", "just the title", "two names in the nav")], group="lane:docs-sweep",
               title="lane docs-sweep", asker="docs-sweep", cheap=True)]
    groups = [{"id": "pr:acme/widget#12", "title": "acme/widget#12", "askers": ["widget-pr12"], "calls": g1,
               "batch": "g1r", "batchExpands": "1490a 1496a"},
              {"id": "lane:docs-sweep", "title": "lane docs-sweep", "askers": ["docs-sweep"], "calls": g2,
               "batch": None, "batchExpands": None}]
    return {"calls": g1 + g2, "groups": groups, "closedOnDesk": []}


def model(data=None):
    return tui.model_of(json.dumps(data or fixture()))


def frame(m, width, rows, st=None):
    st = st or tui.new_state()
    return [str(ln) for ln in tui.screen(m, width, rows, st)], st


class Recorder:
    """A stand-in for run_fleet that records each pick command and answers rc, out, err."""

    def __init__(self, rc=0, out="", err=""):
        self.calls, self.rc, self.out, self.err = [], rc, out, err

    def __call__(self, args):
        self.calls.append(args)
        return self.rc, self.out, self.err


class TestFrame(unittest.TestCase):
    def test_groups_headers_calls_and_batch_line(self):
        lines, _ = frame(model(), 80, 60)
        text = "\n".join(lines)
        self.assertTrue(lines[0].startswith("DECISIONS  5 open  2 groups  1 STALE"), lines[0])
        self.assertIn("g1  acme/widget#12  4 calls  1 STALE  by widget-pr12", text)
        self.assertIn("g2  lane docs-sweep  1 call  by docs-sweep", text)
        self.assertIn("batch 2 cheap: g1r = 1490a 1496a", text)
        row = next(ln for ln in lines if ln.lstrip().startswith("Q1491"))
        self.assertTrue(row.rstrip().endswith("posts [a]"), row)
        row = next(ln for ln in lines if ln.lstrip().startswith("Q987"))
        self.assertIn("31h STALE", row)

    def test_no_line_is_wider_than_the_pane(self):
        for width in (30, 40, 60, 80, 120):
            for rows in (8, 16, 40):
                st = tui.new_state()
                for _ in range(3):
                    lines, st = frame(model(), width, rows, st)
                    self.assertLessEqual(len(lines), rows)
                    self.assertLessEqual(max(cols(ln) for ln in lines), width, (width, rows, lines))
                    tui.apply("j", st, model(), Recorder())

    def test_selected_call_detail_has_the_full_question_and_every_option_with_its_downside(self):
        m, st = model(), tui.new_state()
        st["sel"] = "c:Q987"
        lines, _ = frame(m, 60, 60, st)
        text = " ".join(ln.strip() for ln in lines)
        self.assertIn(re.sub(r"\s+", " ", LONG_Q), text)
        for want in ("a: keep the alias one release (rec)", "downside: two names for a while", "b: drop it now",
                     "downside: older installs break on upgrade", "Version: v-Q987", "by widget-pr12"):
            self.assertIn(want, text)

    def test_selected_group_detail_has_its_batch_line_and_why_each_call_needs_reading(self):
        m, st = model(), tui.new_state()
        st["sel"] = "g:pr:acme/widget#12"
        text = " ".join(ln.strip() for ln in frame(m, 80, 60, st)[0])
        self.assertIn("batch 2 cheap: g1r = 1490a 1496a", text)
        self.assertIn("(STALE)", text)
        self.assertIn("(rec posts outside)", text)
        st["sel"] = "g:lane:docs-sweep"
        text = " ".join(ln.strip() for ln in frame(m, 80, 60, st)[0])
        self.assertIn("no batch line", text)

    def test_long_detail_scrolls_with_J_and_K(self):
        m, st = model(), tui.new_state()
        st["sel"] = "c:Q987"
        first, st = frame(m, 40, 16, st)
        rule = next(ln for ln in first if "detail 1-" in ln)
        self.assertIn("J/K", rule)
        tui.apply("J", st, m, Recorder())
        second, st = frame(m, 40, 16, st)
        self.assertGreater(st["dtop"], 0)
        self.assertNotEqual(first, second)
        tui.apply("K", st, m, Recorder())
        self.assertEqual(frame(m, 40, 16, st)[0], first)

    def test_cursor_is_keyed_by_id_across_a_data_change(self):
        m, st = model(), tui.new_state()
        st["sel"] = "c:Q1496"
        data = fixture()
        data["groups"][0]["calls"].pop(1)  # Q1490 closed: the rows above the cursor shift
        frame(tui.model_of(json.dumps(data)), 80, 40, st)
        self.assertEqual(st["sel"], "c:Q1496")

    def test_no_groups_key_falls_back_to_one_group_per_call(self):
        data = fixture()
        del data["groups"]
        m = tui.model_of(json.dumps(data))
        self.assertEqual(len(m["groups"]), 5)


class TestKeys(unittest.TestCase):
    def test_letter_answers_the_selected_call_through_pick_with_the_drawn_version(self):
        m, st, run = model(), tui.new_state(), Recorder()
        st["sel"] = "c:Q1490"
        frame(m, 80, 40, st)
        tui.apply("b", st, m, run)
        self.assertEqual(run.calls, [["decisions", "pick", "Q1490", "--version", "v-Q1490", "b"]])
        self.assertIn("Q1490 answered b", st["msg"])

    def test_the_version_drawn_wins_over_a_later_read(self):
        m, st, run = model(), tui.new_state(), Recorder()
        st["sel"] = "c:Q1490"
        frame(m, 80, 40, st)
        data = fixture()
        data["groups"][0]["calls"][1]["pickVersion"] = "v-later"
        tui.apply("a", st, tui.model_of(json.dumps(data)), run)
        self.assertEqual(run.calls[0][4], "v-Q1490")

    def test_space_takes_the_rec(self):
        m, st, run = model(), tui.new_state(), Recorder()
        st["sel"] = "c:Q1496"
        frame(m, 80, 40, st)
        tui.apply(" ", st, m, run)
        self.assertEqual(run.calls[0][-1], "a")

    def test_move_letters_move_and_colon_reaches_an_option_lettered_like_one(self):
        m, st, run = model(), tui.new_state(), Recorder()
        st["sel"] = "c:Q1500"
        frame(m, 80, 40, st)
        tui.apply("j", st, m, run)
        self.assertEqual(run.calls, [])
        st["sel"] = "c:Q1500"
        tui.apply(":", st, m, run)
        tui.apply("j", st, m, run)
        self.assertEqual(run.calls, [["decisions", "pick", "Q1500", "--version", "v-Q1500", "j"]])

    def test_a_posting_call_asks_y_n_first(self):
        m, st, run = model(), tui.new_state(), Recorder()
        st["sel"] = "c:Q1491"
        frame(m, 80, 40, st)
        tui.apply("a", st, m, run)
        self.assertEqual(run.calls, [])
        self.assertIn("posts outside the fleet", st["confirmText"])
        tui.apply("n", st, m, run)
        self.assertEqual(run.calls, [])
        tui.apply("a", st, m, run)
        tui.apply("y", st, m, run)
        self.assertEqual(run.calls, [["decisions", "pick", "Q1491", "--version", "v-Q1491", "a"]])

    def test_unknown_letter_group_row_and_no_version_never_pick(self):
        m, st, run = model(), tui.new_state(), Recorder()
        st["sel"] = "c:Q1490"
        frame(m, 80, 40, st)
        tui.apply("z", st, m, run)
        self.assertIn("no option z", st["msg"])
        st["sel"] = "g:pr:acme/widget#12"
        tui.apply("a", st, m, run)
        self.assertIn("select a call", st["msg"])
        data = fixture()
        data["groups"][0]["calls"][1]["pickVersion"] = None
        m2, st2 = tui.model_of(json.dumps(data)), tui.new_state()
        st2["sel"] = "c:Q1490"
        frame(m2, 80, 40, st2)
        tui.apply("a", st2, m2, run)
        self.assertIn("no version", st2["msg"])
        self.assertEqual(run.calls, [])

    def test_a_refusal_shows_the_pick_paths_own_text(self):
        m, st = model(), tui.new_state()
        st["sel"] = "c:Q1490"
        frame(m, 80, 40, st)
        run = Recorder(rc=1, err="FAIL Q1490 changed since it was shown: re-read it\n  card...\n")
        tui.apply("a", st, m, run)
        self.assertEqual(st["msg"], "Q1490 not answered: FAIL Q1490 changed since it was shown: re-read it")

    def test_a_long_refusal_is_shown_whole_and_warn_notes_after_an_answer(self):
        m, st = model(), tui.new_state()
        st["sel"] = "c:Q1490"
        frame(m, 40, 30, st)
        why = ("FAIL Q1490 not forwarded: subject moved: head abc1234 -> def5678; state open -> merged, "
               "refresh the call")
        tui.apply("a", st, m, Recorder(rc=1, err=why + "\n"))
        lines, _ = frame(m, 40, 30, st)
        self.assertIn(re.sub(r"\s+", " ", why), " ".join(ln.strip() for ln in lines))
        self.assertLessEqual(max(cols(ln) for ln in lines), 40)
        st["sel"] = "c:Q1496"
        tui.apply("a", st, m, Recorder(err="WARN Q1496: subject re-read: unchanged\n"))
        self.assertIn("WARN Q1496: subject re-read: unchanged", st["msg"])

    def test_q_and_ctrl_c_only_ask(self):
        m, st = model(), tui.new_state()
        for key in ("q", "ctrl-c"):
            self.assertIsNone(tui.apply(key, st, m, Recorder()))
            self.assertEqual(st["prompt"], "quit")
            self.assertIsNone(tui.apply("n", st, m, Recorder()))
        tui.apply("q", st, m, Recorder())
        self.assertEqual(tui.apply("y", st, m, Recorder()), "exit")

    def test_parse_keys(self):
        toks, rest = tui.parse_keys(b"jk\x1b[A\x1b[6~\x1bOB:\x03 \x1b[I\x1b[")
        self.assertEqual(toks, ["j", "k", "up", "pgdn", "down", ":", "ctrl-c", " ", "focus-in"])
        self.assertEqual(rest, b"\x1b[")


# ---------------------------------------------------------------- on a real pty

STUB = """#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
if a[:2] == ["decisions", "lc"] and "--json" in a:
    with open(os.environ["LC_TUI_FIXTURE"]) as f:
        sys.stdout.write(f.read())
    sys.exit(0)
with open(os.environ["LC_TUI_FIXTURE"] + ".argv", "a") as f:
    f.write(" ".join(a) + "\\n")
os.execv(os.environ["LC_TUI_REAL_FLEET"], [os.environ["LC_TUI_REAL_FLEET"]] + a)
"""


def winsize(fd, cols_, rows=40):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols_, 0, 0))


class Pty:
    """The pane on a pty that is its controlling tty, so a TIOCSWINSZ on the master sends it SIGWINCH as tmux does.
    Reads the master all the time (a full pty blocks the child)."""

    def __init__(self, test, cols_, rows=40, argv=None):
        self.master, slave = pty.openpty()
        self.tty = os.ttyname(slave)
        winsize(slave, cols_, rows)

        def ctty():
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        self.p = subprocess.Popen(argv or [FLEET, "decisions", "lc", "--tui", "--interval", "0.3"],
                                  env=test.pane_env(), stdin=slave, stdout=slave, stderr=slave,
                                  start_new_session=True, preexec_fn=ctty, close_fds=True)
        os.close(slave)
        self.buf = b""
        test.addCleanup(self.close)

    def frames(self):
        text = SGR_RE.sub("", self.buf.decode("utf-8", "replace"))
        out = [[ln.lstrip("\r\n") for ln in body.split("\x1b[J")[0].split("\x1b[K")][:-1]
               for body in text.split("\x1b[H")[1:] if "\x1b[J" in body]
        return [f for f in out if f]

    def until(self, ok, bound):
        deadline = time.time() + bound
        while time.time() < deadline:
            if ok(self.frames()):
                return True
            r, _, _ = select.select([self.master], [], [], 0.2)
            if r:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:  # Linux: EIO once the last slave fd closes
                    chunk = b""
                if not chunk:
                    self.reap(deadline)
                    break
                self.buf += chunk
        return ok(self.frames())

    def reap(self, deadline):
        """The pty has closed, so nothing more will be drawn. Wait for the child with what is left of the bound: on
        Linux the master reads EIO while the child is still exiting, before poll() can see it, so an exit check
        made at that moment would fail long before its bound (#682)."""
        try:
            self.p.wait(timeout=max(0.0, deadline - time.time()))
        except subprocess.TimeoutExpired:
            pass

    def close(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            deadline = time.time() + 30
            while self.p.poll() is None and time.time() < deadline:
                if select.select([self.master], [], [], 0.2)[0]:
                    try:
                        os.read(self.master, 65536)
                    except OSError:
                        break
            if self.p.poll() is None:
                self.p.kill()
            self.p.wait(timeout=30)
        try:
            os.close(self.master)
        except OSError:
            pass


def rule_name(f):
    """The id or gN on the rule line between the list and the detail."""
    hit = [ln for ln in f if ln.startswith(("──", "--"))]
    return hit[0].strip("─- ").split()[0] if hit else None


class PtyMixin:
    """The real store behind a stub lc --json built from the real ll --json (so each pickVersion is the real one)."""

    def pty_setup(self):
        self.fx = os.path.join(self.tmp, "lc.json")
        self.stub = os.path.join(self.tmp, "fleet-stub")
        with open(self.stub, "w") as f:
            f.write(STUB)
        os.chmod(self.stub, 0o755)
        self.read_calls()

    def tearDown(self):
        self.doCleanups()  # stop the panes before their folder goes: a counted call is written after its frame (#1052)
        super().tearDown()

    def read_calls(self, **per_call):
        ll = json.loads(self.run_ok([FLEET, "decisions", "ll", "--json"]).stdout)
        self.calls = {c["id"]: c for c in ll["calls"]}
        self.write_fixture(**per_call)

    def lc_call(self, c, **kw):
        out = {"id": c["id"], "age": c["age"], "stale": c["stale"], "question": c["question"], "rec": c["rec"],
               "options": [{"letter": o["letter"], "text": o["text"], "downside": o.get("tradeoff")}
                           for o in c["options"]],
               "pickVersion": c["pickVersion"], "asker": c["asker"], "group": "lane:" + c["asker"],
               "groupTitle": "lane " + c["asker"], "askers": [c["asker"]], "cheap": True, "dueAt": c["dueAt"],
               "posts": False, "unchecked": 0}
        out.update(kw)
        return out

    def write_fixture(self, **per_call):
        calls = [self.lc_call(c, **per_call.get(cid, {})) for cid, c in self.calls.items()]
        groups = [{"id": c["group"], "title": c["groupTitle"], "askers": c["askers"], "calls": [c], "batch": None,
                   "batchExpands": None} for c in calls]
        tmp = self.fx + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"calls": calls, "groups": groups, "closedOnDesk": []}, f)
        os.replace(tmp, self.fx)

    def pane_env(self):
        env = TD.scrubbed_env(self.env)
        for k in ("TMUX", "TMUX_PANE", "CODEX_HOME", "COLUMNS", "LINES", "NO_COLOR"):
            env.pop(k, None)
        env.update(TERM="xterm", FLEET_LC_TUI_FLEET=self.stub, LC_TUI_FIXTURE=self.fx, LC_TUI_REAL_FLEET=FLEET)
        return env

    def wait_for(self, t, ok, bound=20):
        self.assertTrue(t.until(lambda fs: bool(fs) and ok(fs[-1]), bound),
                        t.frames()[-1] if t.frames() else t.buf[-2000:])
        return t.frames()[-1]

    def press(self, t, keys):
        os.write(t.master, keys)

    def goto(self, t, name):
        """Press j until the rule names `name` (bounded)."""
        for _ in range(12):
            f = self.wait_for(t, lambda f: rule_name(f) is not None)
            if rule_name(f) == name:
                return f
            seen = rule_name(f)
            self.press(t, b"j")
            self.wait_for(t, lambda f: rule_name(f) != seen)
        self.fail("never reached %s" % name)


class PtyBase(PtyMixin, TD.Base):
    """TD.Base's store: Q1 asked by lane-b with its rec on b, Q2 by lane-a."""

    def setUp(self):
        super().setUp()
        self.pty_setup()


class RealRead(PtyMixin, TD.Base):
    """No stub: the pane reads lc_calls() and lc_groups() in process, the same object `lc --json` prints."""

    def setUp(self):
        super().setUp()
        self.pty_setup()
        self.env_real = self.pane_env()
        self.env_real.pop("FLEET_LC_TUI_FLEET", None)

    def test_reads_the_lc_json_object_in_process(self):
        lc = json.loads(self.run_ok([FLEET, "decisions", "lc", "--json"]).stdout)
        p = subprocess.run([sys.executable, "-c", "import fleet_lc_tui as t; print(t.read_calls())"],
                           env=dict(self.env_real, PYTHONPATH=os.path.join(ROOT, "lib")), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        tui_data = json.loads(p.stdout)
        shape = lambda d: [(g["id"], g["title"], [(c["id"], c["pickVersion"]) for c in g["calls"]])  # noqa: E731
                           for g in d["groups"]]
        self.assertTrue(lc["groups"], lc)
        self.assertEqual(shape(tui_data), shape(lc))

    def test_one_frame_without_a_stub_draws_the_real_groups(self):
        lc = json.loads(self.run_ok([FLEET, "decisions", "lc", "--json"]).stdout)
        p = subprocess.run([FLEET, "decisions", "lc", "--tui", "--width", "90"], env=self.env_real,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        for n, g in enumerate(lc["groups"], 1):
            self.assertIn("g%d  %s" % (n, g["title"]), p.stdout)
            for c in g["calls"]:
                self.assertIn(tui.short_id(c["id"]), p.stdout)
            if g["batch"]:
                self.assertIn("%s = %s" % (g["batch"], g["batchExpands"]), p.stdout)
        self.assertTrue(p.stdout.startswith("DECISIONS  %d open" % len(lc["calls"])), p.stdout)
        self.assertTrue(any(g["batch"] for g in lc["groups"]), lc)


class PtyMoved(PtyMixin, TTL.TtlBase):
    """test_call_ttl's PR call behind a stub gh, so the real pick re-reads the PR before it forwards."""

    def setUp(self):
        super().setUp()
        self.pty_setup()

    def test_a_moved_subject_is_refused_with_the_pick_paths_text(self):
        cid = self.open_pr_call()
        self.read_calls(**{cid: {"posts": True}})
        self.pr(TTL.HEAD2)  # the PR's head moved after the call was drawn
        t = Pty(self, 100, rows=30)
        self.goto(t, cid)
        self.press(t, b"a")
        self.wait_for(t, lambda f: "posts outside the fleet" in f[-1])
        self.press(t, b"y")
        f = self.wait_for(t, lambda f: "not answered" in " ".join(f) or "answered a" in " ".join(f), 60)
        text = " ".join(ln.strip() for ln in f)
        self.assertIn("%s not answered: FAIL" % cid, text)
        self.assertIn("subject moved: head abc1234 -> def5678", text)
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertEqual(self.answers_in("pr-acme-widget-12"), [])


class TestPty(PtyBase):
    def test_keys_move_legend_and_quit_only_on_y(self):
        t = Pty(self, 60, rows=24)
        first = self.wait_for(t, lambda f: rule_name(f), 60)
        self.assertTrue(first[0].startswith("DECISIONS  2 open"), first[0])
        self.assertIn("j/k move", first[1])
        start = rule_name(first)
        self.press(t, b"j")
        self.wait_for(t, lambda f: rule_name(f) != start)
        self.press(t, b"G")
        last = rule_name(self.wait_for(t, lambda f: rule_name(f) == "Q2"))
        self.press(t, b"g")
        self.wait_for(t, lambda f: rule_name(f) == start)
        self.press(t, b"?")
        self.wait_for(t, lambda f: f[2].startswith("LEGEND"))
        self.press(t, b"\x1b")
        self.wait_for(t, lambda f: rule_name(f) == start)
        for stray in (b"q", b"\x03"):
            self.press(t, stray)
            self.wait_for(t, lambda f: f[-1].startswith("quit? y/n"))
            self.press(t, b"n")
            self.wait_for(t, lambda f: not f[-1].startswith("quit?"))
            self.assertIsNone(t.p.poll())
        self.assertEqual(last, "Q2")
        self.press(t, b"qy")
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 20))
        self.assertEqual(t.p.wait(timeout=10), 0)

    def test_follows_a_resize_and_never_draws_wider_than_the_pane(self):
        t = Pty(self, 100, rows=24)
        self.wait_for(t, lambda f: rule_name(f), 60)
        winsize(t.master, 44, 20)
        f = self.wait_for(t, lambda f: len(f) <= 20 and max(cols(ln) for ln in f) <= 44 and rule_name(f))
        self.assertLessEqual(max(cols(ln) for ln in f), 44)
        self.press(t, b"j")  # keys still work after a resize
        self.wait_for(t, lambda f: rule_name(f) and max(cols(ln) for ln in f) <= 44)
        self.assertIsNone(t.p.poll())

    def test_redraws_when_the_calls_change_with_no_key(self):
        t = Pty(self, 80, rows=24)
        self.wait_for(t, lambda f: rule_name(f), 60)
        self.write_fixture(Q2={"question": "Ship the docs fix alone, a changed question?"})
        self.wait_for(t, lambda f: any("a changed question" in ln for ln in f), 20)

    def test_letter_answers_through_the_real_pick_path(self):
        t = Pty(self, 80, rows=30)
        self.goto(t, "Q1")
        self.press(t, b"b")
        f = self.wait_for(t, lambda f: "Q1 answered b" in f[-1] or "not answered" in f[-1], 60)
        self.assertIn("Q1 answered b", f[-1])
        with open(self.fx + ".argv") as fh:
            self.assertIn("decisions pick Q1 --frontend lc-tui --version %s b" % self.calls["Q1"]["pickVersion"],
                          fh.read())  # issue #741: the pane names itself for the log
        row = self.rows()["Q1"]
        self.assertEqual(row["status"], "answered")
        self.assertTrue(any(a.startswith("[answer Q1] b") for a in self.answers_in("lane-b")),
                        self.answers_in("lane-b"))

    def test_a_changed_version_is_refused_with_the_pick_paths_text(self):
        self.write_fixture(Q2={"pickVersion": "not-the-real-version"})
        t = Pty(self, 100, rows=30)
        self.goto(t, "Q2")
        self.press(t, b"a")
        f = self.wait_for(t, lambda f: "not answered" in f[-1] or "answered a" in f[-1], 60)
        self.assertIn("Q2 not answered: FAIL", f[-1])
        row = self.rows()["Q2"]
        self.assertEqual(row["status"], "open")
        self.assertEqual(self.answers_in("lane-a"), [])

    def tty_run(self, how):
        """The pane under sh, which prints stty -g before and after on the same tty; how ends it."""
        before, after = (os.path.join(self.tmp, n) for n in ("before", "after"))
        argv = ["/bin/sh", "-c", 'trap "" TERM HUP; stty -g > "$1"; "$2" decisions lc --tui --interval 0.3; rc=$?; '
                'stty -g > "$3"; exit $rc', "sh", before, FLEET, after]
        t = Pty(self, 60, rows=20, argv=argv)
        self.wait_for(t, lambda f: rule_name(f), 60)
        fd = os.open(t.tty, os.O_RDWR | os.O_NOCTTY)
        try:
            mode = termios.tcgetattr(fd)
        finally:
            os.close(fd)
        self.assertFalse(mode[3] & termios.ICANON or mode[3] & termios.ECHO or mode[3] & termios.ISIG, mode[3])
        how(t)
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 30), t.buf[-500:])
        with open(before) as b, open(after) as a:
            return b.read().strip(), a.read().strip(), t.p.wait(timeout=10)

    def test_tty_mode_is_restored_on_quit_and_on_sigterm_and_sighup(self):
        def quit_(t):
            self.press(t, b"qy")

        def pane_pid(t):
            out = subprocess.run(["pgrep", "-P", str(t.p.pid)], stdout=subprocess.PIPE,
                                 universal_newlines=True).stdout.split()
            self.assertTrue(out, "no pane process under sh")
            return int(out[0])

        def term(t):
            os.kill(pane_pid(t), signal.SIGTERM)

        def hup(t):
            os.kill(pane_pid(t), signal.SIGHUP)
        for how in (quit_, term, hup):
            before, after, rc = self.tty_run(how)
            self.assertEqual(before, after, how.__name__)
            self.assertEqual(rc, 0, how.__name__)


class PtyExit(unittest.TestCase):
    """#682: a child that closes its tty and exits a moment later. On Linux the master reads EIO at the close, and an
    exit check made right then used to fail at once."""

    def pane_env(self):
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}

    def test_an_exit_check_outlives_the_tty_closing_first(self):
        t = Pty(self, 40, rows=10, argv=["/bin/sh", "-c", "exec 0<&- 1>&- 2>&-; sleep 1; exit 0"])
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 20))
        self.assertEqual(t.p.wait(timeout=10), 0)


if __name__ == "__main__":
    unittest.main()
