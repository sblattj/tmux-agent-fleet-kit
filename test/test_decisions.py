"""Tests for the DECISIONS UI (lib/fleet_decisions.py, `fleet decisions ...`), issue #1.

Every test runs on a temp FLEET_STATE with stub tmux/codex/fleet binaries and a scrubbed env, so nothing reaches a
live fleet. Run: python3 -m unittest test/test_decisions.py
"""
import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
FLEET = os.path.join(ROOT, "bin", "fleet")
# `fleet decisions serve` is an alias of the `fleet ui serve` hub (Q700, test/test_ui.py); the server tests here run
# the standalone DECISIONS page the hub mounts at /decide/.
STANDALONE = ["python3", os.path.join(ROOT, "lib", "fleet_decisions.py"), "serve"]
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
DECISIONS = os.path.join(ROOT, "lib", "fleet_decisions.py")
DESK = os.path.join(ROOT, "skills", "running-the-decisions-desk", "desk.sh")
GOAL = os.path.join(ROOT, "bin", "fleet-goal")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mesh = _load("fleet_mesh", MESH)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_panes import LIST_PANES  # noqa: E402

# A fake binary: records argv (one arg per line, then --END--); exits 1 while "<self>.fail" exists.
FAKE = ("#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done >> \"$0.argv\"\n"
        "printf -- '--END--\\n' >> \"$0.argv\"\n[ -e \"$0.fail\" ] && { echo stub-fail >&2; exit 1; }\nexit 0\n")
# the fake tmux also lists each live row's pane as that lane's own (issue #388)
FAKE_TMUX = FAKE.replace("exit 0\n", 'case "$3" in\n  list-panes)' + LIST_PANES + "\nesac\nexit 0\n")
# a fake fleet whose reopen marks the row live, as the real one does
FAKE_REOPEN = FAKE.replace("exit 0\n", """if [ "$1" = reopen ]; then
  jq --arg n "$2" '.[$n].status = "live"' "$FLEET_STATE/roster.json" > "$0.tmp" && cat "$0.tmp" > "$FLEET_STATE/roster.json"
fi
exit 0
""")

Q1 = "Retry the flaky migration test once, or quarantine it?"
Q2 = "Ship the docs fix alone or bundle it with the next release?"


def scrubbed_env(extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("FLEET_") and not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"}
    env.update(extra)
    return env


_FIXTURE_CACHE = {}  # Base.fixture's built state per roster and env, for this process (#678)
_ISO = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_EPOCH = re.compile(rb"(?<![\d.])1[6-9]\d{8}(?:\.\d+)?(?!\d)")


def _snapshot_fixture(state, tmp, t0):
    """-> {relpath: bytes} of the state Base.fixture built and the second it ended, or None when the state holds
    something a copy would get wrong (this test's own dir, or an epoch time that would not move forward)."""
    files, dirs = {}, {}
    for root, subdirs, names in os.walk(state):
        for d in subdirs:
            p = os.path.join(root, d)
            dirs[os.path.relpath(p, state)] = os.stat(p).st_mode & 0o7777
        for n in names:
            p = os.path.join(root, n)
            if os.path.islink(p):
                return None
            with open(p, "rb") as f:
                data = f.read()
            if tmp.encode() in data or _EPOCH.search(data):
                return None
            files[os.path.relpath(p, state)] = (data, os.stat(p).st_mode & 0o7777)
    return {"files": files, "dirs": dirs, "end": int(time.time())}


def _restore_fixture(snap, state):
    """Write the snapshot into `state` with every ISO timestamp moved forward by the seconds since the snapshot."""
    import datetime
    delta = datetime.timedelta(seconds=int(time.time()) - snap["end"])

    def shift(m):
        t = datetime.datetime.strptime(m.group(0).decode(), "%Y-%m-%dT%H:%M:%SZ") + delta
        return t.strftime("%Y-%m-%dT%H:%M:%SZ").encode()

    for rel in sorted(snap["dirs"]):
        os.makedirs(os.path.join(state, rel), exist_ok=True)
    for rel, (data, mode) in snap["files"].items():
        p = os.path.join(state, rel)
        with open(p, "wb") as f:
            f.write(_ISO.sub(shift, data))
        os.chmod(p, mode)
    for rel in sorted(snap["dirs"], reverse=True):
        os.chmod(os.path.join(state, rel), snap["dirs"][rel])


def without_note(text):
    """An answer line without the note a pick here gets for having no terminal; test_answers_signed_human.py checks it."""
    return text.replace("] (given without a terminal) ", "] ", 1).replace("; given without a terminal) ", ") ", 1)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dectest-")
        self.state = os.path.join(self.tmp, "state")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.state)
        os.makedirs(self.bin)
        for b in ("tmux", "codex", "fleet", "notify"):
            p = os.path.join(self.bin, b)
            with open(p, "w") as f:
                f.write(FAKE_TMUX if b == "tmux" else FAKE)
            os.chmod(p, 0o755)
        self.goal = os.path.join(self.state, "desk.goal.json")
        self.env = {"FLEET_STATE": self.state, "FLEET_DESK_GOAL": self.goal, "FLEET_TMUX_SOCKET": "dectest-none",
                    "FLEET_CODEX_BIN": os.path.join(self.bin, "codex"), "FLEET_BIN": os.path.join(self.bin, "fleet"),
                    "FLEET_GOAL_BIN": GOAL, "FLEET_DECIDE": "DECISIONS", "FLEET_ROUTE": "ORCHESTRATOR",
                    # The stub panes never render a prompt. The wake tests own detached retries.
                    "FLEET_WAKE_SPAWN": "0", "FLEET_GOAL_REARM_SPAWN": "0",
                    "PATH": self.bin + os.pathsep + os.environ.get("PATH", "")}
        self._saved = {k: os.environ.get(k) for k in list(self.env) + ["FLEET_NAME", "FLEET_ROLE"]}
        os.environ.update(self.env)
        os.environ.pop("FLEET_NAME", None)
        os.environ.pop("FLEET_ROLE", None)
        self.roster = {
            "lane-a": {"name": "lane-a", "cli": "claude", "mode": "goal", "pane": "%3", "session_id": "u-a"},
            "lane-b": {"name": "lane-b", "cli": "codex", "mode": "goal", "pane": "%4", "session_id": "thr-b"},
            "lane-c": {"name": "lane-c", "cli": "claude", "mode": "goal", "pane": "%5", "session_id": "u-c"},
            "ORCHESTRATOR": {"name": "ORCHESTRATOR", "cli": "claude", "mode": "prompt", "pane": "%8"},
            "DECISIONS": {"name": "DECISIONS", "cli": "claude", "mode": "desk", "pane": "%9"},
        }
        self.write_roster()
        self.fixture()

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    # ---- helpers
    def write_roster(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def fixture(self):
        """Synthetic calls: Q1 lists its recommended option second; Q2 is asked by lane-a and (desk relayto) lane-c.

        The first test in a process builds it for real (fleet-goal new and two desk.sh runs, about 0.9 s), so a broken
        desk.sh or fleet-goal still fails there. Later tests with the same roster and env get a copy of that state with
        each timestamp moved forward by the time since, so every age reads as it would after a fresh build (#678)."""
        key = self._fixture_key()
        snap = _FIXTURE_CACHE.get(key) if key else None
        if snap is not None:
            _restore_fixture(snap, self.state)
            self.reset_stub_calls()
            return
        t0 = time.time()
        self._build_fixture()
        if key:
            snap = _snapshot_fixture(self.state, self.tmp, t0)
            if snap is not None:
                _FIXTURE_CACHE[key] = snap

    def _fixture_key(self):
        """-> what the built state depends on (the roster and the FLEET_ env, with this test's dir taken out), or None
        when the copy is off (DECTEST_FIXTURE_CACHE=0)."""
        if os.environ.get("DECTEST_FIXTURE_CACHE") == "0":
            return None
        env = sorted((k, v.replace(self.tmp, "<tmp>")) for k, v in os.environ.items()
                     if k.startswith("FLEET_") or k in ("PATH", "TZ"))
        return json.dumps([self.roster, env], sort_keys=True)

    def _build_fixture(self):
        mesh.call_tool("decision_open", {"from": "lane-b", "question": Q1, "options": [
            "quarantine (downside: test stops guarding the migration)",
            "retry once (rec) (downside: hides a real race 1 time in 20)"]})
        mesh.call_tool("decision_open", {"from": "lane-a", "question": Q2, "options": [
            "(a, rec) alone (downside: two small releases)", "bundle (downside: docs wait a week)"]})
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])
        self.run_ok([DESK, "add", "Q2", "lane-a", Q2, "lane-a"])
        # Q2 exercises the legacy desk-only relay list. Managed membership lives in the store.
        mesh.update_decision("Q2", lambda row: row.pop("laneCall", None))
        self.run_ok([DESK, "relayto", "Q2", "add", "lane-c"])
        self.reset_stub_calls()

    def reset_stub_calls(self):
        for b in ("tmux", "codex", "fleet", "notify"):
            try:
                os.remove(os.path.join(self.bin, b + ".argv"))
            except FileNotFoundError:
                pass

    def sh(self, argv, env=None, stdin=None, timeout=60):
        e = scrubbed_env(self.env)
        e.update(env or {})
        return subprocess.run(argv, env=e, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout)

    def run_ok(self, argv, **kw):
        p = self.sh(argv, **kw)
        self.assertEqual(p.returncode, 0, "%s failed: %s %s" % (argv, p.stdout, p.stderr))
        return p

    def fleet(self, *args, **kw):
        return self.sh([FLEET, "decisions"] + list(args), **kw)

    def inbox(self, name):
        p = os.path.join(self.state, "inbox", name + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def answers_in(self, name):
        return [without_note(m["text"]) for m in self.inbox(name) if m["text"].startswith("[answer ")]

    def log_lines(self):
        p = os.path.join(self.state, "decisions-log.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def rows(self):
        with open(os.path.join(self.state, "decisions.jsonl")) as f:
            return {r["id"]: r for r in (json.loads(x) for x in f if x.strip())}

    def goalfile(self):
        with open(self.goal) as f:
            return json.load(f)

    def state_json(self):
        p = self.fleet("state", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)


# ------------------------------------------------------------------ cards

class TestFixtureCopy(Base):
    """#678: Base.fixture copies the state the first test built. The copy must match a fresh build."""

    def tree(self, state):
        out = {}
        for root, dirs, names in os.walk(state):
            for n in dirs + names:
                p = os.path.join(root, n)
                body = b"" if os.path.isdir(p) else open(p, "rb").read()
                out[os.path.relpath(p, state)] = (os.stat(p).st_mode, _ISO.sub(b"<t>", body))
        return out

    def fresh(self, name):
        state = os.path.join(self.tmp, name)
        os.makedirs(state)
        env = dict(FLEET_STATE=state, FLEET_DESK_GOAL=os.path.join(state, "desk.goal.json"))
        os.environ.update(env)
        self.env.update(env)
        self.state, self.goal = state, env["FLEET_DESK_GOAL"]
        self.write_roster()
        return state

    def test_a_copied_fixture_equals_a_fresh_build(self):
        setup_state = self.state
        built = self.fresh("fresh")
        t0 = time.time()
        self._build_fixture()
        snap = _snapshot_fixture(built, self.tmp, t0)
        self.assertIsNotNone(snap, "the fixture state can be copied")
        copied = os.path.join(self.tmp, "copied")
        _restore_fixture(snap, copied)
        self.assertEqual(self.tree(copied), self.tree(built))
        # setUp's state: a copy when another test ran first in this process, else a build. Either way the same.
        self.assertEqual(self.tree(setup_state), self.tree(built))

    def test_a_copy_moves_every_timestamp_by_the_time_since_the_build(self):
        built = self.fresh("fresh")
        t0 = time.time()
        self._build_fixture()
        snap = _snapshot_fixture(built, self.tmp, t0)
        snap["end"] -= 7200  # as if built two hours ago
        copied = os.path.join(self.tmp, "copied")
        _restore_fixture(snap, copied)
        with open(os.path.join(built, "decisions.jsonl")) as f:
            was = [json.loads(x)["at"] for x in f if x.strip()]
        with open(os.path.join(copied, "decisions.jsonl")) as f:
            now = [json.loads(x)["at"] for x in f if x.strip()]
        import datetime
        parse = lambda s: datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        self.assertEqual([(parse(b) - parse(a)).total_seconds() for a, b in zip(was, now)], [7200.0] * len(was))

    def test_state_with_this_tests_dir_or_an_epoch_time_is_not_copied(self):
        built = self.fresh("fresh")
        with open(os.path.join(built, "x.json"), "w") as f:
            f.write(json.dumps({"path": self.tmp}))
        self.assertIsNone(_snapshot_fixture(built, self.tmp, time.time()))
        with open(os.path.join(built, "x.json"), "w") as f:
            f.write(json.dumps({"relayAfter": time.time()}))
        self.assertIsNone(_snapshot_fixture(built, self.tmp, time.time()))
        with open(os.path.join(built, "x.json"), "w") as f:
            f.write(json.dumps({"n": 3}))
        self.assertIsNotNone(_snapshot_fixture(built, self.tmp, time.time()))


class TestCards(Base):
    def test_open_calls_are_cards_letters_in_asker_order_rec_flagged_newest_on_top(self):  # issue #59
        st = self.state_json()
        ids = [c["id"] for c in st["open"]]
        self.assertEqual(ids, ["Q2", "Q1"], "newest call on top")
        q1 = st["open"][1]
        self.assertEqual((q1["options"][0]["letter"], q1["options"][0]["text"]), ("a", "quarantine"))
        self.assertFalse(q1["options"][0]["rec"])
        self.assertEqual(q1["options"][0]["downside"], "test stops guarding the migration")
        self.assertEqual((q1["options"][1]["letter"], q1["options"][1]["text"]), ("b", "retry once"))
        self.assertTrue(q1["options"][1]["rec"], "rec is a flag, never moved to (a)")
        self.assertEqual(q1["options"][1]["downside"], "hides a real race 1 time in 20")
        q2 = st["open"][0]
        self.assertEqual(q2["options"][0]["text"], "alone")
        self.assertTrue(q2["options"][0]["rec"])
        self.assertEqual(q2["alsoAskedBy"], ["lane-c"])
        self.assertEqual(q2["askers"], ["lane-a", "lane-c"])

    def test_same_question_with_other_options_keeps_independent_call_ids(self):
        mesh.call_tool("decision_open", {"from": "lane-c", "question": Q1.upper(), "options": ["retry once"]})
        st = self.state_json()
        self.assertEqual({c["id"] for c in st["open"]}, {"Q1", "Q2", "Q3"})
        q1 = next(c for c in st["open"] if c["id"] == "Q1")
        self.assertEqual(q1["alsoAskedBy"], [])
        self.assertEqual(q1["dupIds"], [])
        self.run_ok([FLEET, "decisions", "pick", "Q3", "a"])
        self.assertEqual(self.rows()["Q1"]["status"], "open")
        self.assertEqual(self.answers_in("lane-c"), ["[answer Q3] a: retry once"])
        self.assertEqual(self.answers_in("lane-b"), [])


# ------------------------------------------------------------------ pick

class TestPick(Base):
    def test_pick_relays_to_the_askers_only_by_default(self):  # issue #65: ROUTE reads the log, no copy
        p = self.fleet("pick", "Q2", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])
        self.assertEqual([m for m in self.inbox("ORCHESTRATOR") if "Q2" in m["text"]], [])
        last = self.log_lines()[-1]
        self.assertEqual((last["id"], last["relayedTo"], last["copiedTo"]), ("Q2", ["lane-a", "lane-c"], []))

    def test_pick_relays_to_every_asker_and_orchestrator_with_via_ui(self):
        with open(os.path.join(self.state, "decisions-ui.json"), "w") as f:
            json.dump({"copyOrchestrator": True, "notify": False}, f)  # the ROUTE copy is opt-in (issue #65)
        p = self.fleet("pick", "Q2", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])
        self.assertEqual(self.answers_in("lane-c"), ["[answer Q2] a: alone"])
        self.assertEqual(len([m for m in self.inbox("ORCHESTRATOR") if "Q2" in m["text"]]), 1)
        last = self.log_lines()[-1]
        self.assertEqual(last["id"], "Q2")
        self.assertEqual(last["via"], "ui")
        self.assertEqual(last["verbatim"], "a: alone")
        self.assertEqual(last["relayedTo"], ["lane-a", "lane-c"])
        self.assertEqual(last["copiedTo"], ["ORCHESTRATOR"])
        self.assertEqual(len([x for x in self.log_lines() if x["id"] == "Q2"]), 1, "one log line per pick")
        self.assertIn("delivered", last["delivery"]["lane-a"])
        self.assertEqual(self.rows()["Q2"]["status"], "answered")
        self.assertEqual(self.goalfile()["openCalls"][0]["status"], "answered")

    def test_pick_on_a_legacy_openForHuman_desk_file(self):
        # issue #3: a desk goal file that still uses openForHuman is read and written under that key
        g = self.goalfile()
        g["openForHuman"] = g.pop("openCalls")
        with open(self.goal, "w") as f:
            json.dump(g, f)
        p = self.fleet("pick", "Q2", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        # lane-c is a relay target only in the goal file (desk.sh relayto), so this proves the legacy read
        self.assertEqual(self.answers_in("lane-c"), ["[answer Q2] a: alone"])
        g = self.goalfile()
        self.assertNotIn("openCalls", g)
        self.assertEqual(g["openForHuman"][0]["status"], "answered")

    def test_own_answer_is_verbatim(self):
        text = "b, but only for the staging profile\nand tag it"
        cards = json.loads(self.fleet("state", "--json").stdout)["open"]
        version = next(card["pickVersion"] for card in cards if card["id"] == "Q1")
        p = self.fleet("pick", "Q1", "--version", version, "--text", text)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.log_lines()[-1]["verbatim"], text)
        self.assertEqual(self.log_lines()[-1]["kind"], "own")
        self.assertEqual(self.rows()["Q1"]["answer"], text)

    def test_second_pick_cannot_relay_twice_even_concurrently(self):
        procs = [subprocess.Popen([FLEET, "decisions", "pick", "Q1", opt], env=scrubbed_env(self.env),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
                 for opt in ("a", "b")]
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            outs.append((p.returncode, out + err))
        codes = sorted(c for c, _ in outs)
        self.assertEqual(codes, [0, 3], outs)
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        self.assertEqual(len([x for x in self.log_lines() if x["id"] == "Q1"]), 1)
        again = self.fleet("pick", "Q1", "a")
        self.assertEqual(again.returncode, 3)
        self.assertIn("already", again.stdout + again.stderr)
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_worker_role_cannot_pick_for_the_human(self):
        p = self.fleet("pick", "Q1", "a", env={"FLEET_ROLE": "worker", "FLEET_NAME": "lane-b"})
        self.assertEqual(p.returncode, 4, p.stderr)  # the role guard's own exit code, not a crash
        self.assertIn("role worker", p.stderr)
        self.assertEqual(self.answers_in("lane-b"), [])
        self.assertEqual(self.rows()["Q1"]["status"], "open")

    def test_goal_file_only_call_parses_inline_options_relays_once_and_closes(self):
        q = "Rename the flag or keep the old name? (a, rec) rename now (downside: one config edit) (b) keep it"
        self.run_ok([DESK, "add", "Q7", "lane-c", q, "lane-c"])
        card = [c for c in self.state_json()["open"] if c["id"] == "Q7"][0]
        self.assertEqual([o["text"] for o in card["options"]][:2], ["rename now", "keep it"])
        self.assertIn("one config edit", json.dumps(card["options"][0]))
        self.assertTrue(card["options"][0].get("rec"), card["options"][0])
        p = self.fleet("pick", "Q7", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.answers_in("lane-c"), ["[answer Q7] a: rename now"])
        item = [g for g in self.goalfile()["openCalls"] if g["id"] == "Q7"][0]
        self.assertEqual(item["status"], "answered")
        self.assertEqual(len([x for x in self.log_lines() if x["id"] == "Q7"]), 1)
        again = self.fleet("pick", "Q7", "b")
        self.assertEqual(again.returncode, 3, again.stdout + again.stderr)
        self.assertEqual(len(self.answers_in("lane-c")), 1)

    def test_goal_only_call_with_failing_desk_sh_cannot_relay_twice(self):
        self.run_ok([DESK, "add", "Q7", "lane-c", "Keep the cache? (a, rec) yes (b) no", "lane-c"])
        shim = os.path.join(self.tmp, "jqshim")  # desk.sh answer's jq edit fails, so the goal item stays open
        os.makedirs(shim)
        with open(os.path.join(shim, "jq"), "w") as f:
            f.write('#!/bin/sh\ncase "$*" in *answered*) exit 5;; esac\nexec %s "$@"\n' % shutil.which("jq"))
        os.chmod(os.path.join(shim, "jq"), 0o755)
        p = self.fleet("pick", "Q7", "a", env={"PATH": shim + os.pathsep + self.env["PATH"]})
        self.assertIn("desk.sh answer Q7 failed", p.stdout + p.stderr)
        item = [g for g in self.goalfile()["openCalls"] if g["id"] == "Q7"][0]
        self.assertEqual(item["status"], "open", "the shim really made desk.sh answer fail")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.answers_in("lane-c")), 1)
        self.assertEqual(len([x for x in self.log_lines() if x["id"] == "Q7"]), 1, "fallback log line")
        self.assertNotIn("Q7", [c["id"] for c in self.state_json()["open"]])
        again = self.fleet("pick", "Q7", "a")
        self.assertEqual(again.returncode, 3, again.stdout + again.stderr)
        self.assertEqual(len(self.answers_in("lane-c")), 1)

    def test_same_id_different_question_in_two_stores_is_not_merged_or_picked(self):
        q = "A different call that reuses the id Q1? (a) yes (b) no"
        p = subprocess.run([DESK, "add", "Q1", "lane-c", q, "lane-c"], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # #58: desk.sh add refuses a row id for another call
        self.assertIn("different decisions.jsonl call", p.stderr)
        g = self.goalfile()  # a desk file from before #58 can still hold one: it stays a conflict, never picked
        g.setdefault("openCalls", []).append({"id": "Q1", "at": "2026-01-01T00:00:00Z", "from": "lane-c",
                                              "status": "open", "question": q, "relayTo": ["lane-c"]})
        with open(self.env["FLEET_DESK_GOAL"], "w") as f:
            json.dump(g, f, indent=2)
        card = [c for c in self.state_json()["open"] if c["id"] == "Q1"][0]
        self.assertTrue(card.get("conflict"), card)
        p = self.fleet("pick", "Q1", "a")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("ambiguous", p.stderr)
        self.assertEqual(self.answers_in("lane-b") + self.answers_in("lane-c"), [])
        self.assertEqual(self.rows()["Q1"]["status"], "open")

    def test_allow_is_enforced_server_side_not_only_hidden(self):
        mesh.call_tool("decision_open", {"from": "lane-a", "question": "Pick a region for the demo box?",
                                         "options": ["(a, rec) west", "east"], "allow": ["pick"]})
        qid = [r for r in self.rows().values() if r["question"].startswith("Pick a region")][0]["id"]
        own = self.fleet("pick", qid, "--text", "somewhere else")
        self.assertEqual(own.returncode, 1, own.stdout + own.stderr)
        self.assertIn("does not allow own", own.stderr)
        sn = self.fleet("snooze", qid)
        self.assertEqual(sn.returncode, 1, sn.stdout + sn.stderr)
        self.assertEqual(self.rows()[qid]["status"], "open")
        self.assertEqual(self.fleet("pick", qid, "a").returncode, 0)

    def test_listener_rows_with_null_id_in_the_log_are_tolerated(self):
        row = {"id": None, "at": "2026-11-20T10:00:00Z", "asker": "LISTENER", "verbatim": "ship the docs fix alone",
               "relayedTo": ["ORCHESTRATOR"], "kind": "decided-on-call", "confirmed": False, "from": "LISTENER",
               "clock": "00:12:31"}
        with open(os.path.join(self.state, "decisions-log.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")
        snap = self.state_json()
        self.assertEqual(sorted(c["id"] for c in snap["open"]), ["Q1", "Q2"])
        self.assertNotIn(None, [c["id"] for c in snap["called"]])
        f = self.fleet("find", "ship the docs")
        self.assertEqual((f.returncode, f.stdout.strip()), (1, "no past decision matches"), f.stderr)
        self.assertNotIn("Traceback", f.stderr)
        self.assertEqual(self.fleet("refresh", "--json").returncode, 0)
        self.assertEqual(self.fleet("pick", "Q2", "a").returncode, 0)
        self.assertEqual([c["id"] for c in self.state_json()["called"]], ["Q2"])

    def test_called_list_shows_real_delivery_result_and_retry(self):
        open(os.path.join(self.bin, "codex.fail"), "w").close()  # lane-b's wake fails
        p = self.fleet("pick", "Q1", "a")
        self.assertEqual(p.returncode, 0, p.stderr)
        called = {c["id"]: c for c in self.state_json()["called"]}
        self.assertEqual(called["Q1"]["badge"], "failed")
        self.assertIn("FAILED", called["Q1"]["delivery"]["lane-b"])
        self.assertTrue(called["Q1"]["retry"])
        os.remove(os.path.join(self.bin, "codex.fail"))
        r = self.fleet("retry", "Q1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        called = {c["id"]: c for c in self.state_json()["called"]}
        self.assertEqual(called["Q1"]["badge"], "relayed")
        self.assertEqual(len(self.answers_in("lane-b")), 1, "retry re-wakes, it does not duplicate the message")

    def test_queued_and_reopened_badges(self):
        del self.roster["lane-a"]
        self.roster["lane-c"]["status"] = "parked"
        self.write_roster()
        with open(os.path.join(self.bin, "fleet"), "w") as f:
            f.write(FAKE_REOPEN)
        self.fleet("pick", "Q2", "b")
        c = {c["id"]: c for c in self.state_json()["called"]}["Q2"]
        self.assertIn("queued", c["delivery"]["lane-a"])
        self.assertIn("reopened", c["delivery"]["lane-c"])
        self.assertEqual(c["badge"], "queued")

    def test_acted_on_report_moves_the_badge(self):
        self.fleet("pick", "Q1", "a")
        mesh.call_tool("decision_report", {"id": "Q1", "ok": True, "note": "retried, green", "from": "lane-b"})
        c = {c["id"]: c for c in self.state_json()["called"]}["Q1"]
        self.assertEqual(c["acted"], "acted on")
        mesh.call_tool("decision_report", {"id": "Q1", "ok": False, "note": "flaked again", "from": "lane-b"})
        c = {c["id"]: c for c in self.state_json()["called"]}["Q1"]
        self.assertEqual(c["acted"], "act failed")

    def test_snooze_hides_a_call(self):
        self.fleet("snooze", "Q1", "30")
        st = self.state_json()
        self.assertEqual([c["id"] for c in st["open"]], ["Q2"])
        self.assertEqual(st["snoozed"], 1)


# ------------------------------------------------------------------ same state as the desk pane

class TestSameStateAsDesk(Base):
    def test_delayed_waker_leaves_removed_state_absent(self):
        # Run the same entry point a deferred pick spawns, after its state has gone away.
        state = os.path.join(self.tmp, "removed-state")
        wake = os.path.join(state, "wake")
        os.makedirs(wake)
        cmd = [sys.executable, MESH, "wake-later", "lane-a"]
        env = {"FLEET_STATE": state}
        self.assertIn("nothing to wake", self.run_ok(cmd, env=env).stdout)
        self.assertTrue(os.path.isfile(os.path.join(wake, "lane-a.lock")))
        shutil.rmtree(state)

        late = self.run_ok(cmd, env=env)
        self.assertFalse(os.path.exists(state), late.stdout + late.stderr)
        self.assertIn("state removed", late.stdout)

    def snapshot(self):
        rows = {k: {f: v for f, v in r.items() if f not in ("at", "appendedAt", "answeredAt", "answerKind", "via", "answerFrontend",
                                                           "answerDelivery")}
                for k, r in self.rows().items()}
        g = self.goalfile()
        ofh = [{f: v for f, v in i.items() if f not in ("at", "answeredAt")} for i in g["openCalls"]]
        decs = [{f: v for f, v in d.items() if f != "at"} for d in g["decisions"]]
        latest = {}
        for ln in self.log_lines():
            latest[ln["id"]] = {f: ln.get(f) for f in ("id", "asker", "verbatim", "relayedTo")}
        inboxes = {n: [without_note(m["text"]) for m in self.inbox(n)] for n in ("lane-a", "lane-b", "lane-c")}
        return {"rows": rows, "openCalls": ofh, "decisions": decs, "log": latest, "inboxes": inboxes}

    def test_ui_pick_and_desk_pane_answer_end_in_the_same_state(self):
        verbatim = "a: alone"
        # path 1: the UI
        self.assertEqual(self.fleet("pick", "Q2", "a").returncode, 0)
        ui = self.snapshot()
        # path 2: an independent copy of a legacy desk-pane relay, recorded by desk.sh
        self.state = tempfile.mkdtemp(prefix="desk-state-", dir=self.tmp)
        self.goal = os.path.join(self.state, "desk.goal.json")
        self.env.update(FLEET_STATE=self.state, FLEET_DESK_GOAL=self.goal)
        os.environ.update(self.env)
        self.write_roster()
        self.fixture()
        for lane in ("lane-a", "lane-c"):
            mesh.deliver("DECISIONS", lane, "[answer Q2] %s" % verbatim)
        self.run_ok([DESK, "answer", "Q2", verbatim, "lane-a", "lane-c"])
        desk = self.snapshot()
        self.assertEqual(ui, desk)


# ------------------------------------------------------------------ ask / find

class TestAskFind(Base):
    def ask_bg(self, *args):
        env = scrubbed_env(self.env)
        env.update({"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        return subprocess.Popen([FLEET, "decisions", "ask"] + list(args), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)

    def wait_open(self, n):
        for _ in range(100):
            if "Q%d" % n in self.rows():
                return
            time.sleep(0.1)
        self.fail("Q%d never opened" % n)

    def test_ask_wait_exit_0_on_pick(self):
        p = self.ask_bg("Use the new cache?", "--options", "yes (rec),no", "--wait", "--timeout", "20s")
        self.wait_open(3)
        self.assertEqual(self.fleet("pick", "Q3", "a").returncode, 0)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertIn("a: yes", out)

    def test_ask_wait_exit_1_on_own_answer_or_refusal(self):
        p = self.ask_bg("Use the new cache?", "--options", "yes,no", "--wait", "--timeout", "20s")
        self.wait_open(3)
        self.fleet("pick", "Q3", "--text", "yes, but behind a flag")
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 1)
        p = self.ask_bg("Drop the old table?", "--options", "yes,no", "--wait", "--timeout", "20s")
        self.wait_open(4)
        self.fleet("pick", "Q4", "--refuse")
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 1)

    def test_ask_wait_exit_2_on_timeout(self):
        p = self.ask_bg("Anyone there?", "--wait", "--timeout", "1s")
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 2, out + err)
        self.assertIn("no answer yet for Q3", out)  # a real timeout, not a usage error (also exit 2)
        self.assertEqual(self.rows()["Q3"]["status"], "open")

    def test_find_and_exact_repeat_answered_from_the_log(self):
        self.fleet("pick", "Q1", "--text", "retry once, then quarantine if it flakes again")
        f = self.fleet("find", "retry the flaky migration test once")
        self.assertEqual(f.returncode, 0)
        self.assertIn("Q1", f.stdout)
        n_before = len(self.rows())
        p = self.ask_bg(Q1, "--options", "retry,quarantine", "--wait", "--timeout", "5s")
        out, err = p.communicate(timeout=30)
        self.assertEqual(len(self.rows()), n_before, "an exact repeat does not open a new call")
        self.assertIn('"retry once, then quarantine if it flakes again"', out)
        self.assertIn("Q1", out)
        self.assertEqual(p.returncode, 1, "the past answer was own text, so exit 1 like a fresh own answer")

    def store_bytes(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "rb") as f:
            return f.read()

    def test_ask_help_prints_usage_and_opens_nothing(self):  # issue #610: -h was the question of a real call
        for flag in ("-h", "--help"):
            before = self.store_bytes()
            p = self.ask_bg(flag)
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, out + err)
            self.assertIn("fleet decisions ask \"<q>\"", out)  # issue #783: the shared per-subcommand usage
            self.assertNotIn("opened", out)
            self.assertEqual(self.store_bytes(), before, "%s opened a call" % flag)

    def test_ask_refuses_an_empty_or_flag_only_question(self):  # issue #610
        for q in ("", "   ", "-x", "--wait", " -h "):
            before = self.store_bytes()
            p = self.ask_bg(q)
            out, err = p.communicate(timeout=30)
            self.assertNotEqual(p.returncode, 0, "%r: %s%s" % (q, out, err))
            self.assertIn("question", err.lower(), "%r: %s%s" % (q, out, err))
            self.assertNotIn("opened", out)
            self.assertEqual(self.store_bytes(), before, "%r opened a call" % q)

    def test_ask_still_opens_a_real_question_even_one_starting_with_a_dash(self):  # issue #610 controls
        for n, q in ((3, "Use the new cache?"), (4, "-1 is the count?")):
            p = self.ask_bg(q)
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, out + err)
            self.assertIn("opened Q%d" % n, out)
            self.assertEqual(self.rows()["Q%d" % n]["question"], q)

    def test_decision_open_refuses_a_flag_only_question(self):  # issue #610: the MCP path shares the guard
        before = self.store_bytes()
        for q in ("-h", "--help", " -x "):
            with self.assertRaises(ValueError):
                mesh.t_decision_open({"from": "lane-a", "question": q})
        self.assertEqual(self.store_bytes(), before)
        self.assertIn("opened Q3", mesh.t_decision_open({"from": "lane-a", "question": "-1 is the count?"}))

    def test_desk_add_refuses_a_flag_only_question(self):  # issue #610: desk.sh add writes through decision append
        before = self.store_bytes()
        for q in ("-h", "--help"):
            p = subprocess.run([DESK, "add", "-", "lane-a", q, "lane-a"], env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, universal_newlines=True)
            self.assertNotEqual(p.returncode, 0, "%r: %s%s" % (q, p.stdout, p.stderr))
            self.assertIn("flag", p.stderr)
        self.assertEqual(self.store_bytes(), before)
        p = subprocess.run([DESK, "add", "-", "lane-a", "-1 is the count?", "lane-a"], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.rows()[p.stdout.strip()]["question"], "-1 is the count?")


# ------------------------------------------------------------------ refresh all + A/B approval

class TestRefresh(Base):
    def setUp(self):
        super().setUp()
        chat = os.path.join(self.tmp, "chat.jsonl")
        with open(chat, "w") as f:
            f.write(json.dumps({"at": "2026-11-19T16:40:00Z", "from": "human",
                                "text": "Q2: bundle it, no rush"}) + "\n")
            f.write(json.dumps({"at": "2026-11-19T16:41:00Z", "from": "human", "text": "lunch?"}) + "\n")
        notes = os.path.join(self.tmp, "notes.txt")
        with open(notes, "w") as f:
            f.write("nothing about migrations here\n")
        cand = os.path.join(self.tmp, "cands.sh")
        with open(cand, "w") as f:
            f.write("#!/bin/sh\necho '%s'\n" % json.dumps(
                {"id": "Q1", "kind": "answer", "quote": "quarantine it for good", "path": notes, "at": "x"}))
        os.chmod(cand, 0o755)
        with open(os.path.join(self.state, "decisions-ui.json"), "w") as f:
            json.dump({"copyOrchestrator": True, "notify": False, "refreshSources": [
                {"kind": "jsonl", "path": chat, "label": "chat"},
                {"kind": "candidates", "run": cand, "label": "finder"}]}, f)

    def test_refresh_never_relays_without_choice_and_second_approval(self):
        r = self.fleet("refresh", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual([row["id"] for row in res["rows"]], ["Q2"])
        self.assertEqual(res["rows"][0]["b"]["quote"], "Q2: bundle it, no rush")
        self.assertEqual(res["rows"][0]["b"]["source"], "chat")
        self.assertEqual(res["ungrounded"], 1, "the finder's quote is not in notes.txt")
        self.assertTrue(any("refresh" in m["text"].lower() for m in self.inbox("ORCHESTRATOR")))
        self.assertEqual(self.answers_in("lane-a"), [], "refresh relays nothing by itself")
        # a bare confirm is refused
        c = self.fleet("refresh", "confirm", "Q2")
        self.assertNotEqual(c.returncode, 0)
        self.assertEqual(self.answers_in("lane-a"), [])
        # keep A, then confirm: still refused
        self.fleet("refresh", "choose", "Q2", "A")
        self.assertNotEqual(self.fleet("refresh", "confirm", "Q2").returncode, 0)
        self.assertEqual(self.rows()["Q2"]["status"], "open")
        # use B, then confirm: relayed
        self.assertEqual(self.fleet("refresh", "choose", "Q2", "B").returncode, 0)
        self.assertEqual(self.answers_in("lane-a"), [], "choosing B alone relays nothing")
        c = self.fleet("refresh", "confirm", "Q2")
        self.assertEqual(c.returncode, 0, c.stdout + c.stderr)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] Q2: bundle it, no rush"])
        last = self.log_lines()[-1]
        self.assertEqual((last["via"], last["kind"]), ("ui", "found"))
        self.assertEqual(last["source"], "chat")


# ------------------------------------------------------------------ web server

class Server:
    def __init__(self, t, extra_args=()):
        self.errpath = os.path.join(t.tmp, "serve.err")
        self.err = open(self.errpath, "w")  # a file, not a pipe: the server logs every request to stderr
        self.p = subprocess.Popen(STANDALONE + ["--port", "0"] + list(extra_args),
                                  env=scrubbed_env(t.env), stdout=subprocess.PIPE, stderr=self.err,
                                  universal_newlines=True)
        line = self.p.stdout.readline()
        m = re.search(r"http://127\.0\.0\.1:(\d+)/\?t=([A-Za-z0-9_-]+)", line)
        if not m:
            self.stop()
            with open(self.errpath) as f:
                raise AssertionError("no URL line: %r %s" % (line, f.read()))
        self.port, self.token = int(m.group(1)), m.group(2)

    def req(self, method, path, body=None, token=True, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"Content-Type": "application/json"}
        if token:
            h["X-Fleet-Token"] = self.token
        h.update(headers or {})
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read().decode("utf-8")
        c.close()
        return r.status, data

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait(timeout=10)
        self.p.stdout.close()
        self.err.close()


class TestServer(Base):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions-ui.json"), "w") as f:
            json.dump({"notifyCommand": [os.path.join(self.bin, "notify"), "{title}", "{body}", "{url}"]}, f)
        self.s = Server(self)

    def tearDown(self):
        self.s.stop()
        super().tearDown()

    def test_port_in_use_is_a_one_line_error_not_a_traceback(self):
        p = self.sh(STANDALONE + ["--port", str(self.s.port)], timeout=30)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("can't listen", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_loopback_bind_and_token_required(self):
        out = subprocess.run(["lsof", "-nP", "-a", "-p", str(self.s.p.pid), "-iTCP", "-sTCP:LISTEN"],
                             stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertIn("127.0.0.1:%d" % self.s.port, out)
        self.assertEqual(self.s.req("GET", "/api/state", token=False)[0], 403)
        self.assertEqual(self.s.req("GET", "/?t=wrong", token=False)[0], 403)
        self.assertEqual(self.s.req("GET", "/?t=%s" % self.s.token, token=False)[0], 200)
        self.assertEqual(self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a"}, token=False)[0], 403)
        st, _ = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a"},
                           headers={"Host": "evil.example:%d" % self.s.port})
        self.assertEqual(st, 403, "foreign Host header refused (DNS rebinding)")
        st, _ = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403, "foreign Origin refused")
        self.assertEqual(self.answers_in("lane-b"), [], "no refused request relayed anything")
        # the query token is not accepted for POST (a link click must not be able to pick)
        st, _ = self.s.req("POST", "/api/pick?t=%s" % self.s.token, {"id": "Q1", "option": "a"}, token=False)
        self.assertEqual(st, 403)

    def test_pick_over_http_then_duplicate_is_409(self):
        st, body = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a"})
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["status"], "relayed")
        st, _ = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "b"})
        self.assertEqual(st, 409)
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        last = self.log_lines()[-1]
        self.assertEqual(last["via"], "ui")

    def test_http_old_revision_returns_current_card_without_relay(self):
        mesh.update_decision("Q1", lambda row: row.update(rev=2, options=["keep current settings"]))
        st, body = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a", "rev": 1})
        self.assertEqual(st, 409, body)
        current = json.loads(body)["current"]
        self.assertEqual((current["rev"], current["options"][0]["text"]), (2, "keep current settings"))
        self.assertEqual(self.answers_in("lane-b"), [])

    def test_http_refresh_rejects_same_revision_with_old_version(self):
        _, body = self.s.req("GET", "/api/state")
        displayed = next(card for card in json.loads(body)["open"] if card["id"] == "Q1")
        mesh.update_decision("Q1", lambda row: row.update(refreshedAt=mesh.now()))
        st, body = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a",
                                                   "rev": displayed["rev"], "pickVersion": displayed["pickVersion"]})
        self.assertEqual(st, 409, body)
        current = json.loads(body)["current"]
        self.assertEqual(current["rev"], displayed["rev"])
        self.assertNotEqual(current["pickVersion"], displayed["pickVersion"])
        self.assertEqual(self.answers_in("lane-b"), [])
        st, body = self.s.req("POST", "/api/pick", {"id": "Q1", "option": "a",
                                                   "rev": current["rev"], "pickVersion": current["pickVersion"]})
        self.assertEqual(st, 200, body)
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_page_shape(self):
        st, html = self.s.req("GET", "/?t=%s" % self.s.token, token=False)
        self.assertEqual(st, 200)
        self.assertIn("@keyframes", html, "new cards animate in")
        self.assertIn("Notification", html)
        self.assertIn("textContent", html)
        self.assertNotIn("innerHTML =", html.replace("innerHTML = ''", ""), "lane text never goes through innerHTML")

    def test_new_call_pushes_an_event_and_notifies_with_a_deep_link(self):
        c = http.client.HTTPConnection("127.0.0.1", self.s.port, timeout=20)
        c.request("GET", "/events?t=%s" % self.s.token)
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Type").split(";")[0], "text/event-stream")
        first = r.fp.readline().decode()
        self.assertTrue(first.startswith("event:") or first.startswith("data:"), first)
        mesh.call_tool("decision_open", {"from": "lane-c", "question": "Cut the release tonight?",
                                         "options": ["yes (rec)", "no"]})
        seen = ""
        deadline = time.time() + 15
        while time.time() < deadline and '"Q3"' not in seen:
            seen += r.fp.readline().decode()
        c.close()
        self.assertIn('"Q3"', seen)
        argv_file = os.path.join(self.bin, "notify.argv")
        args = ""
        deadline = time.time() + 5  # the stub opens notify.argv before it writes; --END-- is its last line (#665)
        while time.time() < deadline and "--END--" not in args:
            if os.path.exists(argv_file):
                with open(argv_file) as f:
                    args = f.read()
            if "--END--" not in args:
                time.sleep(0.05)
        self.assertIn("lane-c", args)
        self.assertIn("Cut the release tonight?", args)
        self.assertIn("http://127.0.0.1:%d/?t=%s#Q3" % (self.s.port, self.s.token), args)


# ------------------------------------------------------------------ terminal fallback

class TestTui(Base):
    def test_plain_tui_pick_own_refresh_and_called(self):
        p = self.fleet("tui", "--plain", stdin="j\nb\no hold it until Monday\nv\nr\nq\n")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        # newest first: Q2, Q1; j moves to Q1, b picks retry once (letters fixed in the asker's order, #59)
        self.assertEqual(self.answers_in("lane-b"), ["[answer Q1] b: retry once"])
        # the cursor is back on the remaining call, Q2: own answer
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] hold it until Monday"])
        self.assertIn("Called (2)", p.stdout)
        self.assertRegex(p.stdout, r"Q1 .*b: retry once.*-> lane-b")
        self.assertIn("refresh:", p.stdout)
        self.assertTrue(any("refresh" in m["text"].lower() for m in self.inbox("ORCHESTRATOR")))

    def test_help_lists_keys(self):
        p = self.fleet("tui", "--plain", stdin="?\nq\n")
        for k in ("j/k", "a/b/c", "o", "r", "v", "?"):
            self.assertIn(k, p.stdout)


# ------------------------------------------------------------------ four desks: WATCH source, task gate, learn this
# docs/design/four-desks.md 2.3, 2.4, 3.7 and the phase 4 and 7 rows of section 7.

PROBE_C = os.path.join(ROOT, "lib", "fleet_probe_contract.py")
HAVE_LEARN = os.path.exists(os.path.join(ROOT, "lib", "fleet_learn.py"))
LEARN_SKIP = "needs lib/fleet_learn.py (branch fd/fleet-learn); lands with it"
EID1 = "github:acme-gh:acme/widget#12:2026-11-20T10:00:00Z:opened"
EID2 = "jira:acme-jira:PROJ-1:2026-11-20T11:00:00Z:created"
TC1 = 'TASK-CANDIDATE %s acme/widget#12 "flaky upload test, can someone fix it" https://github.example.com/acme/widget/issues/12' % EID1
TC2 = 'TASK-CANDIDATE %s PROJ-1 "add a retry cap" https://jira.example.com/browse/PROJ-1' % EID2
EID3 = "github:acme-gh:acme/widget#13:2026-11-20T12:00:00Z:opened"
TC3 = 'TASK-CANDIDATE %s acme/widget#13 "where is the upload size set" https://github.example.com/acme/widget/issues/13' % EID3


def load_decisions():
    """fleet_decisions in this process (for the probe hook test); lib/ goes on sys.path as the CLI does."""
    return _load("fleet_decisions", DECISIONS)


class DeskBase(Base):
    def task_lines(self, name="ORCHESTRATOR"):
        return [m["text"].split("\n")[0] for m in self.inbox(name) if m["text"].startswith("TASK ")]

    def task_msgs(self, name="ORCHESTRATOR"):
        return [m["text"] for m in self.inbox(name) if m["text"].startswith("TASK ")]

    def route_mentions(self, needle, name="ORCHESTRATOR"):
        return [m["text"] for m in self.inbox(name) if needle in m["text"]]

    def intake(self, text, env=None):
        p = self.fleet("intake", text, env=env)
        return p

    def meta(self):
        p = os.path.join(self.state, "decide", "calls.json")
        if not os.path.exists(p):
            return {}
        with open(p) as f:
            return json.load(f)

    def card(self, cid):
        for c in self.state_json()["open"]:
            if c["id"] == cid:
                return c
        return None

    def append_row(self, row):
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")


class TestWatchSource(DeskBase):
    def test_card_shows_watch_source_and_link_from_the_call_row(self):
        self.append_row({"id": "Q3", "at": mesh.now(), "from": "WATCH", "question": "acme-gh acme/widget#12: review?",
                         "options": ["yes", "no"], "status": "open", "answer": None, "answeredAt": None,
                         "watch": {"sourceKind": "github", "source": "acme-gh", "ref": "acme/widget#12",
                                   "url": "https://github.example.com/acme/widget/pull/12", "eid": EID1,
                                   "auth": "env:GH_TOKEN"}})
        c = self.card("Q3")
        self.assertEqual(c["watch"], {"sourceKind": "github", "source": "acme-gh", "ref": "acme/widget#12",
                                      "url": "https://github.example.com/acme/widget/pull/12", "eid": EID1},
                         "only the five WATCH keys survive (no auth)")
        self.assertIsNone(self.card("Q1")["watch"], "control: a lane's call has no WATCH badge")
        p = self.fleet("tui", "--plain", stdin="q\n")
        self.assertIn("[github] acme/widget#12  https://github.example.com/acme/widget/pull/12", p.stdout)

    def test_non_http_url_is_dropped_never_a_link(self):
        for i, url in enumerate(("javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "http://ok.example/a")):
            self.append_row({"id": "Q%d" % (3 + i), "at": mesh.now(), "from": "WATCH", "question": "q %d %s" % (i, url),
                             "options": [], "status": "open", "answer": None,
                             "watch": {"sourceKind": "jira", "ref": "PROJ-%d" % i, "url": url}})
        got = {c["id"]: c["watch"] for c in self.state_json()["open"] if c["watch"]}
        self.assertNotIn("url", got["Q3"])
        self.assertNotIn("url", got["Q4"])
        self.assertNotIn("url", got["Q5"])
        self.assertEqual(got["Q6"]["url"], "http://ok.example/a", "control: an http url stays")

    def test_sidecar_registration_gives_a_badge_when_the_row_has_none(self):
        d = load_decisions()
        d.register_call("Q1", "ask", watch={"sourceKind": "call", "ref": "standup 09:00"})
        self.assertEqual(self.card("Q1")["watch"], {"sourceKind": "call", "ref": "standup 09:00"})
        self.assertIsNone(self.card("Q2")["watch"], "control: unregistered call")
        with self.assertRaises(ValueError):
            d.register_call("Q1", "task-candidate")  # a task call without its task is refused
        with self.assertRaises(ValueError):
            d.register_call("bogus", "ask")

    @unittest.skipUnless("watch" in open(MESH).read().split("def t_decision_open", 1)[1].split("\ndef ", 1)[0],
                         "needs the decision_open watch patch (LANDER-NOTES-fd-decide-ui.md)")
    def test_decision_open_passes_watch_through(self):
        self.roster["WATCH"] = {"name": "WATCH", "cli": "claude", "mode": "desk", "pane": "%10"}
        self.write_roster()
        mesh.call_tool("decision_open", {"from": "WATCH", "question": "acme/widget#12 review?", "watch": {
            "sourceKind": "github", "ref": "acme/widget#12", "url": "javascript:x", "auth": "env:T"}})
        self.assertEqual(self.rows()["Q3"]["watch"], {"sourceKind": "github", "ref": "acme/widget#12"})


class TestTaskGate(DeskBase):
    def test_task_candidate_reaches_route_only_after_a_yes_pick(self):
        p = self.intake(TC1 + "\n" + TC2)
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout)
        self.assertEqual(res["calls"], ["Q3", "Q4"])
        # open: ROUTE has heard nothing about either candidate
        self.assertEqual(self.task_lines(), [])
        self.assertEqual(self.route_mentions("acme/widget#12") + self.route_mentions("PROJ-1"), [])
        c3 = self.card("Q3")
        self.assertEqual(c3["task"], "task-candidate")
        self.assertEqual(c3["watch"]["sourceKind"], "github")
        self.assertEqual(c3["watch"]["url"], "https://github.example.com/acme/widget/issues/12")
        self.assertEqual([o["text"] for o in c3["options"]], ["yes: start a writing lane", "hold: only a note is kept, nothing runs", "no: drop",
                                                              "probe: read-only look at acme/widget"])
        self.assertEqual([o["text"] for o in self.card("Q4")["options"]],
                         ["yes: start a writing lane", "hold: only a note is kept, nothing runs", "no: drop"], "control: no repo, no probe option")
        # control: "no" is a pick too, and still sends ROUTE nothing
        self.run_ok([FLEET, "decisions", "pick", "Q4", "c"])
        self.assertEqual(self.task_lines(), [])
        self.assertEqual(self.route_mentions("PROJ-1"), [], "no answer copy of a task call reaches ROUTE")
        # a yes forwards exactly one TASK, with the human's call id
        self.run_ok([FLEET, "decisions", "pick", "Q3", "a"])
        self.assertEqual(self.task_lines(), [
            'TASK %s acme/widget#12 "flaky upload test, can someone fix it" '
            'https://github.example.com/acme/widget/issues/12 by human:Q3' % EID1])
        self.assertEqual(self.inbox("ORCHESTRATOR")[-1]["from"], "DECISIONS")
        # issue #139: the TASK suggests one lane per independent item, on a line of its own after the TASK line
        msg = self.task_msgs()[0].split("\n")
        self.assertEqual(len(msg), 2, msg)
        self.assertIn("one lane per independent item", msg[1])
        self.assertIn("share files or must land in order", msg[1])
        p = self.fleet("pick", "Q3", "a")
        self.assertEqual(p.returncode, 3, "second pick is already answered")
        self.assertEqual(len(self.task_lines()), 1, "and forwards nothing more")
        called = {r["id"]: r for r in self.state_json()["called"]}
        self.assertEqual(called["Q3"]["forwarded"], "ORCHESTRATOR")
        self.assertIsNone(called["Q4"]["forwarded"])

    def probe_rows(self):
        p = os.path.join(self.state, "decide", "probes.jsonl")
        return [json.loads(x) for x in open(p)] if os.path.exists(p) else []

    def test_probe_pick_registers_a_probe_row_route_can_launch(self):
        # issue #118: a yes on a read-only candidate had no probes.jsonl row, so `fleet launch --role probe` refused it
        self.intake(TC1 + "\n" + TC2 + "\n" + TC3)
        self.assertEqual(self.probe_rows(), [], "opening the call starts nothing")
        self.run_ok([FLEET, "decisions", "pick", "Q3", "d"])
        rows = self.probe_rows()
        self.assertEqual(len(rows), 1, rows)
        r = rows[0]
        self.assertEqual((r["target"], r["status"], r["eid"]), ("acme/widget", "queued", EID1))
        self.assertIn("flaky upload test", r["what"])
        self.assertEqual(self.meta()["Q3"]["probeId"], r["id"])
        self.assertEqual(self.meta()["Q3"]["choice"], "probe")
        reqs = self.route_mentions("PROBE-REQUEST")
        self.assertEqual(len(reqs), 1, reqs)
        self.assertTrue(reqs[0].startswith("PROBE-REQUEST %s acme/widget " % r["id"]))
        self.assertEqual(self.task_lines(), [], "a probe pick sends no TASK")
        chk = subprocess.run(["python3", os.path.join(ROOT, "lib", "fleet_probe.py"), "launch-check", r["id"]],
                             capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        chk = subprocess.run(["python3", os.path.join(ROOT, "lib", "fleet_probe.py"), "launch-check", "probe-99"],
                             capture_output=True, text=True, env=os.environ.copy())
        self.assertNotEqual(chk.returncode, 0, "control: an unregistered name is still refused")
        # a second candidate on the same repo: the running probe covers it, no second row or request
        self.run_ok([FLEET, "decisions", "pick", "Q5", "d"])
        self.assertEqual(len(self.probe_rows()), 1)
        self.assertEqual(len(self.route_mentions("PROBE-REQUEST")), 1)
        self.assertEqual(self.meta()["Q5"]["probeId"], r["id"])

    def test_yes_on_a_repo_candidate_still_forwards_a_task_and_no_probe(self):
        self.intake(TC1)
        self.run_ok([FLEET, "decisions", "pick", "Q3", "a"])
        self.assertEqual(len(self.task_lines()), 1)
        self.assertEqual(self.probe_rows(), [])

    def test_repo_of(self):
        d = load_decisions()
        self.assertEqual(d.repo_of("acme/widget#12", None), "acme/widget")
        self.assertEqual(d.repo_of("x", "https://github.com/acme/widget/pull/3"), "acme/widget")
        self.assertEqual(d.repo_of("x", "https://github.com/acme/widget.git"), "acme/widget")
        for ref, url in (("PROJ-1", "https://jira.example.com/browse/PROJ-1"), ("topic-slug", None),
                         ("a/../b", None), ("x", "https://example.com/acme/widget")):
            self.assertIsNone(d.repo_of(ref, url), (ref, url))

    def test_refuse_or_own_words_never_forward(self):
        self.intake(TC1)
        p = self.fleet("pick", "Q3", "--text", "yes")
        self.assertEqual(p.returncode, 1, "a task call takes picks, not own answers")
        self.run_ok([FLEET, "decisions", "pick", "Q3", "--refuse", "yes later maybe"])
        self.assertEqual(self.task_lines(), [])
        self.assertEqual(self.meta()["Q3"]["choice"], "refuse")

    def test_a_lane_answering_a_task_call_forwards_nothing(self):
        self.intake(TC1)
        os.environ["FLEET_NAME"] = "lane-a"
        try:
            result = mesh.call_tool("decision_answer", {"id": "Q3", "answer": "a: yes: start a writing lane"})
            self.assertTrue(result["isError"], result)
        finally:
            os.environ.pop("FLEET_NAME")
        p = self.fleet("forward")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), [])
        self.intake(TC2)  # intake sweeps answered task calls too
        self.assertEqual(self.task_lines(), [], "a yes not given by the desk never reaches ROUTE")
        self.assertNotIn("settledAt", self.meta()["Q3"])

    @unittest.skipUnless('"by"' in open(MESH).read().split("def t_decision_answer", 1)[1].split("\ndef ", 1)[0],
                         "needs the decision_answer `by` patch (LANDER-NOTES-fd-decide-ui.md)")
    def test_desk_pane_answer_forwards_once_through_forward(self):
        self.intake(TC1 + "\n" + TC2)
        os.environ.update(FLEET_NAME="DECISIONS", FLEET_ROLE="decide")
        try:
            for did, answer in (("Q3", "a: yes: start a writing lane"), ("Q4", "yes, but only after the release")):
                result = mesh.call_tool("decision_answer", {"id": did, "answer": answer})
                self.assertFalse(result["isError"], result)
        finally:
            os.environ.pop("FLEET_NAME")
            os.environ.pop("FLEET_ROLE")
        self.assertEqual(self.task_lines(), [], "decision_answer alone does not forward")
        self.run_ok([FLEET, "decisions", "forward"])
        self.run_ok([FLEET, "decisions", "forward"])
        lines = self.task_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith("by human:Q3"))
        self.assertEqual(self.meta()["Q4"]["choice"], "own", "control: own words that contain yes are not a yes")

    def test_same_candidate_twice_opens_one_call(self):
        self.intake(TC1)
        res = json.loads(self.intake(TC1).stdout)
        self.assertEqual(res["calls"], [])
        self.assertEqual(len([r for r in self.rows().values() if EID1 in json.dumps(r) or "acme/widget#12" in r["question"]]), 1)

    def test_watch_role_cannot_run_intake(self):
        p = self.intake(TC1, env={"FLEET_ROLE": "watch"})
        self.assertEqual(p.returncode, 4)
        self.assertEqual(self.task_lines(), [])
        p = self.intake(TC1, env={"FLEET_ROLE": "decide", "FLEET_NAME": "DECISIONS"})
        self.assertEqual(p.returncode, 0, "control: DECIDE can")

    def test_prose_candidate_gets_why_and_form_and_a_well_formed_one_is_accepted_issue_193(self):
        wc = _load("fleet_watch_contract", os.path.join(ROOT, "lib", "fleet_watch_contract.py"))
        form = 'TASK-CANDIDATE <eid> <ref> "<quote>" <url>'
        prose = "TASK-CANDIDATE someone on the call asked us to fix the retry cap in the upload job"
        # the builder WATCH uses: a quote with double quotes and a line break, no url, still makes one parsable line
        good = wc.task_candidate_line("whosaid:standup:2251-retry-cap", "acme/widget",
                                      'fix the "retry" cap\nin the upload job', "")
        self.assertEqual(good, "TASK-CANDIDATE whosaid:standup:2251-retry-cap acme/widget "
                               "\"fix the 'retry' cap in the upload job\" -")
        before = len(self.rows())
        p = self.intake(prose + "\n" + good)
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout)
        self.assertEqual(res["skipped"], [prose], "the prose line is still listed as skipped")
        self.assertEqual(len(res["why"]), 1, res)
        self.assertEqual(res["why"][0]["expected"], form)
        self.assertIn("not in double quotes", res["why"][0]["why"])
        self.assertIn("intake skipped: " + prose, p.stderr)
        self.assertIn("expected: " + form, p.stderr)
        self.assertEqual(len(res["calls"]), 1, "the well-formed candidate opens a call")
        self.assertEqual(len(self.rows()), before + 1)
        self.assertIn("fix the 'retry' cap in the upload job", self.rows()[res["calls"][0]]["question"])
        # each wrong shape says what is wrong
        shapes = {'TASK-CANDIDATE e1 acme/widget "fix it"': "no <url> after the quote",
                  'TASK-CANDIDATE e2 acme/widget please "fix it" -': "more than <eid> <ref> before the quote",
                  'TASK-CANDIDATE e3 "fix it" -': "<eid> and <ref> must both come before the quote",
                  'TASK-CANDIDATE e4 acme/widget "fix it" see https://x.example': "more than one word after the quote",
                  'task candidate e5 acme/widget fix it': "not in double quotes"}
        res = json.loads(self.intake("\n".join(shapes)).stdout)
        self.assertEqual(res["calls"], [])
        self.assertEqual([(h["line"], h["expected"]) for h in res["why"]], [(k, form) for k in shapes])
        for h, want in zip(res["why"], shapes.values()):
            self.assertIn(want, h["why"], h)
        # control: a line that is not a candidate at all lists every form intake knows
        res = json.loads(self.intake("hello desk").stdout)
        self.assertEqual(res["why"][0]["why"], "not a line intake knows")
        self.assertIn(form, res["why"][0]["expected"])
        # a duplicate says it is already a call, with no form (the form was right)
        res = json.loads(self.intake(good).stdout)
        self.assertEqual(res["calls"], [])
        self.assertIn("already a call", res["why"][0]["why"])
        self.assertNotIn("expected", res["why"][0])

    def test_probe_call_yes_forwards_and_every_choice_reaches_the_probe_hook(self):
        import sys
        import types
        calls = []
        fake = types.ModuleType("fleet_probe")
        fake.on_pick = lambda cid, choice, meta: calls.append((cid, choice, meta.get("target")))
        saved = sys.modules.get("fleet_probe")
        sys.modules["fleet_probe"] = fake
        try:
            d = load_decisions()
            for target in ("acme/widget", "acme/gadget", "acme/gizmo"):
                mesh.call_tool("decision_open", {"from": "DECISIONS", "question": "found work in %s, start a lane?" % target,
                                                 "options": ["yes", "no", "nuke"], "allow": ["pick"]})
            for cid, target in (("Q3", "acme/widget"), ("Q4", "acme/gadget"), ("Q5", "acme/gizmo")):
                d.register_call(cid, "probe", target=target, probeId="P" + cid[1:],
                                task={"eid": "probe:P" + cid[1:], "ref": target, "quote": "3 open good-first-issues"})
            self.assertEqual(self.task_lines(), [])
            d.pick("Q4", option="b")
            d.pick("Q5", option="c")
            self.assertEqual(self.task_lines(), [], "no and nuke forward nothing")
            d.pick("Q3", option="a")
            self.assertEqual(self.task_lines(), ['TASK probe:P3 acme/widget "3 open good-first-issues" - by human:Q3'])
            self.assertEqual(sorted(calls), [("Q3", "yes", "acme/widget"), ("Q4", "no", "acme/gadget"),
                                             ("Q5", "nuke", "acme/gizmo")])
        finally:
            if saved is None:
                sys.modules.pop("fleet_probe", None)
            else:
                sys.modules["fleet_probe"] = saved


class TestFyi(DeskBase):
    def test_fyi_goes_to_route_alone_with_a_decide_probe_row(self):
        probe_c = _load("fleet_probe_contract", PROBE_C)
        self.assertEqual(self.route_mentions("FYI"), [], "control: nothing before intake")
        before = self.state_json()["calledCount"]
        res = json.loads(self.intake("FYI 2 events: %s %s" % (EID1, EID2)).stdout)
        self.assertEqual(len(res["fyi"]), 1)
        self.assertEqual(self.route_mentions("FYI"), ["FYI 2 events: %s %s decidedBy: decide:probe" % (EID1, EID2)])
        rows = [r for r in self.log_lines() if r.get("action") == "fyi-forward"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(probe_c.validate_log_row(rows[0]), [])
        self.assertEqual((rows[0]["decidedBy"], rows[0]["human"]), ("decide:probe", False))
        self.assertEqual(rows[0]["eids"], [EID1, EID2])
        self.assertEqual(self.task_lines(), [], "an fyi is never a TASK")
        self.assertEqual(self.rows().keys(), {"Q1", "Q2"}, "an fyi opens no call")
        self.assertEqual(self.state_json()["calledCount"], before, "an alone row is not a Called answer")
        # the same eids again: nothing new
        self.intake("FYI 1 events: %s" % EID1)
        self.assertEqual(len(self.route_mentions("FYI")), 1)

    def test_free_text_fyi_goes_to_route_once_issue_135(self):
        probe_c = _load("fleet_probe_contract", PROBE_C)
        fail = "FYI WATCH: source gh failed 3 times in a row (timeout); quiet until it recovers"
        free = "FYI the nightly build is green again"
        self.assertEqual(self.route_mentions("FYI"), [], "control: nothing before intake")
        res = json.loads(self.intake(fail + "\n" + free + "\nnot an fyi line").stdout)
        self.assertEqual([f.get("text") for f in res["fyi"]], [fail, free])
        self.assertEqual(res["skipped"], ["not an fyi line"])
        self.assertEqual(self.route_mentions("FYI"), [fail + " decidedBy: decide:probe", free + " decidedBy: decide:probe"])
        rows = [r for r in self.log_lines() if r.get("action") == "fyi-forward"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([probe_c.validate_log_row(r) for r in rows], [[], []])
        self.assertEqual(self.task_lines(), [], "an fyi is never a TASK")
        self.assertEqual(self.rows().keys(), {"Q1", "Q2"}, "an fyi opens no call")
        # the same text again: not forwarded twice; the events form still works beside it
        res = json.loads(self.intake(fail + "\nFYI 1 events: %s" % EID1).stdout)
        self.assertEqual(len(res["fyi"]), 1)
        self.assertEqual(res["skipped"][0][:30], "FYI (already forwarded): FYI W")
        self.assertEqual(len(self.route_mentions("FYI")), 3)

    def test_probe_action_rows_do_not_overwrite_an_answer_in_called(self):
        self.run_ok([FLEET, "decisions", "pick", "Q1", "b"])
        probe_c = _load("fleet_probe_contract", PROBE_C)
        mesh._append_line(os.path.join(self.state, "decisions-log.jsonl"),
                          json.dumps(probe_c.log_row("nuke", mesh.now(), "acme/widget", call_id="Q1")))
        called = {r["id"]: r for r in self.state_json()["called"]}
        self.assertEqual(called["Q1"]["verbatim"], "b: retry once")


class LearnBase(DeskBase):
    def ledger(self):
        p = os.path.join(self.state, "learn", "ledger.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]


@unittest.skipUnless(HAVE_LEARN, LEARN_SKIP)
class TestHoldOption(LearnBase):
    """A task call's middle option says what it does: one note is kept, nothing runs (no lane, no probe, no TASK)."""
    HOLD = "hold: only a note is kept, nothing runs"

    def probe_rows(self):
        p = os.path.join(self.state, "decide", "probes.jsonl")
        return [json.loads(x) for x in open(p)] if os.path.exists(p) else []

    def test_hold_keeps_one_note_and_starts_nothing(self):
        self.intake(TC1)
        cid = [c for c, m in self.meta().items() if (m.get("task") or {}).get("eid") == EID1][0]
        self.assertEqual([o["text"] for o in self.card(cid)["options"]][1], self.HOLD)
        self.assertNotIn("learn only", json.dumps(self.card(cid)), "the bare label is gone from the card")
        self.assertNotIn("LEARN", self.roster, "no LEARN desk in the roster: the note needs none")
        self.assertEqual(self.ledger(), [], "control: nothing kept before the pick")
        self.run_ok([FLEET, "decisions", "pick", cid, "b"])
        self.assertEqual(len(self.ledger()), 1, self.ledger())
        m = self.meta()[cid]
        self.assertEqual(m["choice"], "hold")
        self.assertEqual(m["lid"], self.ledger()[0]["lid"])
        self.assertEqual(self.task_lines(), [], "no TASK")
        self.assertEqual(self.route_mentions("acme/widget#12"), [], "ROUTE hears nothing")
        self.assertEqual(self.probe_rows(), [], "no probe")

    def test_a_call_opened_with_the_old_learn_only_text_still_keeps_its_note(self):
        self.intake(TC2)
        cid = [c for c, m in self.meta().items() if (m.get("task") or {}).get("eid") == EID2][0]
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            text = f.read()
        self.assertIn(self.HOLD, text)
        with open(path, "w") as f:
            f.write(text.replace(self.HOLD, "learn only"))
        self.run_ok([FLEET, "decisions", "pick", cid, "b"])
        self.assertEqual(len(self.ledger()), 1, self.ledger())
        self.assertEqual(self.meta()[cid]["choice"], "learn")
        self.assertEqual(self.task_lines(), [])


class TestHoldTypedBack(unittest.TestCase):
    """A typed answer names the note option on a call of either version: "learn only" on a new call is its hold,
    "hold: ..." on an old call is its learn only. Other typed text stays the human's own words."""

    def setUp(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        self.D = _load("fleet_decisions", DECISIONS)

    def opts(self, texts):
        return [{"letter": "abc"[i], "text": t} for i, t in enumerate(texts)]

    def test_typed_names_work_both_ways(self):
        D = self.D
        new = self.opts(D.TASK_OPTIONS)
        old = self.opts(["yes: start a writing lane", "learn only", "no: drop"])
        for kind in ("pick", "desk"):  # desk: a typed answer in the desk pane (decision_answer), settled by forward
            for typed in ("hold", "learn", "learn only", "Learn only", D.HOLD_OPTION, "b"):
                self.assertEqual(D.choice_of(typed, new, kind), "hold", (kind, typed))
                self.assertEqual(D.choice_of(typed, old, kind), "learn", (kind, typed))
        self.assertEqual(D.choice_of("hold it until Monday", new, "pick"), "own")  # control: own words stay own
        self.assertEqual(D.choice_of("learn", self.opts(["yes", "no", "nuke"]), "pick"), "own")  # no note option


@unittest.skipUnless(HAVE_LEARN, LEARN_SKIP)
class TestLearnThis(LearnBase):
    def test_tui_learn_key_adds_one_row_with_the_humans_verbatim_words(self):
        self.assertEqual(self.ledger(), [], "control: empty before")
        p = self.fleet("tui", "--plain", stdin="l Q2\no hold it until Monday\nl Q2\nl Q2\nq\n")
        self.assertIn("error: Q2 is still open", p.stdout, "an open call can't be learned")
        rows = self.ledger()
        self.assertEqual(len(rows), 1, rows)
        r = rows[0]
        self.assertEqual(r["quote"], "hold it until Monday")
        self.assertEqual(r["quote"], [x for x in self.log_lines() if x.get("id") == "Q2"][-1]["verbatim"])
        self.assertEqual((r["kind"], r["origin"], r["by"]), ("decision", "fleet", "decide"))
        self.assertEqual(r["source"]["type"], "decide-learn-this")
        self.assertEqual(r["source"]["ref"], "Q2")
        self.assertIn("already in LEARN as %s" % r["lid"], p.stdout, "the second press adds nothing")
        self.assertIn("learned %s" % r["lid"], self.fleet("tui", "--plain", stdin="v\nq\n").stdout)

    def test_learn_this_keeps_the_watch_link(self):
        self.intake(TC1)
        self.run_ok([FLEET, "decisions", "pick", "Q3", "a"])
        self.run_ok([FLEET, "decisions", "learn", "Q3"])
        r = self.ledger()[-1]
        self.assertEqual(r["quote"], "a: yes: start a writing lane")
        self.assertEqual(r["links"], [{"type": "github", "ref": "acme/widget#12", "eid": EID1,
                                       "url": "https://github.example.com/acme/widget/issues/12"}])

    def test_learn_only_sends_the_item_to_learn_and_nothing_to_route(self):
        self.intake(TC1)
        self.run_ok([FLEET, "decisions", "pick", "Q3", "b"])
        self.assertEqual(self.task_lines(), [])
        rows = self.ledger()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["origin"], rows[0]["source"]["type"]), ("outside", "watch"))
        self.assertEqual(rows[0]["quote"], "flaky upload test, can someone fix it")


@unittest.skipIf(HAVE_LEARN, "fleet_learn is present")
class TestLearnMissing(LearnBase):
    def test_learn_this_without_fleet_learn_is_a_one_line_error(self):
        self.run_ok([FLEET, "decisions", "pick", "Q1", "b"])
        p = self.fleet("learn", "Q1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("LEARN is not installed", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_learn_only_without_fleet_learn_answers_the_call_and_sends_route_nothing(self):
        self.intake(TC1)
        p = self.fleet("pick", "Q3", "b")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("Traceback", p.stdout + p.stderr)
        self.assertIn("LEARN is not installed", p.stdout + p.stderr, "the miss is a visible note")
        self.assertEqual(self.rows()["Q3"]["status"], "answered")
        self.assertEqual(self.task_lines(), [])
        self.assertEqual(self.meta()["Q3"]["choice"], "learn")


class DeskServerBase(LearnBase):
    def setUp(self):
        super().setUp()
        self.s = Server(self)

    def tearDown(self):
        self.s.stop()
        super().tearDown()


class TestDeskPage(DeskServerBase):
    def test_new_routes_need_the_token(self):
        self.run_ok([FLEET, "decisions", "pick", "Q1", "b"])
        self.assertEqual(self.s.req("POST", "/api/learn", {"id": "Q1"}, token=False)[0], 403)
        self.assertEqual(self.s.req("POST", "/api/learn?t=%s" % self.s.token, {"id": "Q1"}, token=False)[0], 403)
        self.assertEqual(self.s.req("POST", "/api/learn", {"id": "Q1"}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.ledger(), [], "no refused request wrote to LEARN")

    def test_page_renders_source_badges_and_safe_links(self):
        st, html = self.s.req("GET", "/?t=%s" % self.s.token, token=False)
        self.assertEqual(st, 200)
        for needle in ("srcBadge", "b-src", "safeUrl", "noopener noreferrer", "/api/learn", "Learn this"):
            self.assertIn(needle, html)
        self.assertRegex(html, r"https\?:")
        self.assertNotIn("innerHTML =", html.replace("innerHTML = ''", ""))
        self.intake(TC1)
        st, body = self.s.req("GET", "/api/state")
        c = [x for x in json.loads(body)["open"] if x["id"] == "Q3"][0]
        self.assertEqual((c["watch"]["sourceKind"], c["watch"]["ref"]), ("github", "acme/widget#12"))

    def test_yes_in_the_page_forwards_once_like_the_cli(self):
        self.intake(TC1)
        self.assertEqual(self.task_lines(), [])
        st, body = self.s.req("POST", "/api/pick", {"id": "Q3", "option": "a"})
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["forwarded"], "ORCHESTRATOR")
        self.assertEqual(self.s.req("POST", "/api/pick", {"id": "Q3", "option": "a"})[0], 409)
        self.assertEqual(len(self.task_lines()), 1)

    @unittest.skipUnless(HAVE_LEARN, LEARN_SKIP)
    def test_learn_in_the_page_and_in_the_tui_end_in_the_same_state(self):
        self.run_ok([FLEET, "decisions", "pick", "Q1", "--text", "quarantine it until Friday"])
        self.run_ok([FLEET, "decisions", "pick", "Q2", "--text", "ship the docs fix alone"])
        st, body = self.s.req("POST", "/api/learn", {"id": "Q1"})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.s.req("POST", "/api/learn", {"id": "Q1"})[0], 409, "second press")
        self.fleet("tui", "--plain", stdin="l Q2\nq\n")
        a, b = self.ledger()
        strip = lambda r: {k: v for k, v in r.items() if k not in ("lid", "at", "title", "topic")}
        self.assertEqual(dict(strip(a), source=None, quote=None), dict(strip(b), source=None, quote=None))
        self.assertEqual((a["quote"], b["quote"]), ("quarantine it until Friday", "ship the docs fix alone"))
        st, body = self.s.req("GET", "/api/state")
        learned = {r["id"]: r["learned"] for r in json.loads(body)["called"]}
        self.assertEqual(learned, {"Q1": a["lid"], "Q2": b["lid"]})


if __name__ == "__main__":
    unittest.main()


class TestOneLanePerItemRule(unittest.TestCase):
    """issue #139: the rules layer, ROUTE's role text and the DECIDE skill default to one lane per independent item."""

    def test_rule_text_is_in_rules_route_and_skill(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("rules/AGENTS.fleet.md", "roles/route.md", "roles/route.codex.toml",
                    "skills/running-the-decisions-desk/SKILL.md"):
            with open(os.path.join(root, rel)) as f:
                text = f.read()
            self.assertIn("one lane per independent", text.lower(), rel)
            self.assertIn("share files or must land in order", text, rel)
