"""fleet export and fleet import between two made-up fleets with their own homes, states and settings (issue #1012).

Every command is the real bin/fleet with an environment that holds nothing of the host's fleet. The keys in here are
made up, and put together when the test runs, so no scanner finds one in this file.
"""
import copy
import hashlib
import importlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
FLEET = str(ROOT / "bin" / "fleet")
GOAL_TOOL = str(ROOT / "bin" / "fleet-goal")
AT = "2026-01-02T03:04:05Z"
GH = "ghp_" + "Zq9" * 12
KEYS = {
    "github": GH,
    "aws": "AKIA" + "Q7" * 8,
    "slack": "xoxb-" + "12345678-abcdefgh",
    "model": "sk-" + "ant-" + "a1B2c3D4" * 4,
    "jwt": "eyJ" + "hbGciOiJI" + "." + "eyJzdWIiOiIx" + "." + "c2lnbmF0dXJl",
    "url": "https://someone:" + "p4ssw0rdp4ss" + "@host.example/x",
    "assigned": "pass" + "word: " + "tr0ub4dor3xyz",
    "bearer": "Authorization: Bearer " + "abc123def456ghi789",
    "pem": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "random": "aB3dE5fG7h" * 4,
    "glued": "G1-" + GH,
}


def goal(home, **more):
    out = {
        "goal": "Fix the login page in %s/dev/app, see also %s" % (home, home), "owner": "ROUTE", "reportTo": "ROUTE",
        "createdAt": AT, "lastReconciled": AT,
        "phases": [{"id": "P1", "title": "Find it"}, {"id": "P2", "title": "Fix it"}],
        "gates": {"G1-tests": "the tests in %s/dev/app pass" % home, "G2-ready": "pushed"},
        "mustNot": ["push to main"], "nextAction": "Read %s/dev/app/login.py; a literal @{home} stays" % home,
        "done": ["read the ticket", {"phase": "P1", "at": AT, "evidence": ["log in %s/x.log" % home, "two runs"]}],
        "openCalls": [{"id": "Q7", "question": "Which way?", "status": "open", "blocks": ["P2", "G2-ready"]}],
        "decisions": [{"id": "N1", "decision": "keep it small", "at": AT}],
        "changelog": [{"at": AT, "change": "created", "why": "new"}], "notes": ["caf\u00e9 \U0001f600"], "complexity": 3,
    }
    out.update(more)
    return out


def tree(*roots):
    """Every path below ROOTS with its kind, mode and bytes."""
    out = {}
    for root in roots:
        root = Path(root)
        for p in [root, *sorted(root.rglob("*"))] if root.exists() else []:
            if "__pycache__" in p.parts:
                continue
            info = p.lstat()
            data = os.readlink(p) if p.is_symlink() else hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
            out[str(p)] = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), data)
    return out


class Fleet:
    def __init__(self, base, name):
        self.home = Path(base) / name
        self.state = self.home / "state"
        self.config = self.home / "config"
        self.home.mkdir(parents=True)
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "XDG_", "TMUX", "CLAUDE_", "CODEX_", "OPENCODE_", "KIRO_"))}
        self.env = dict(keep, HOME=str(self.home), FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.config),
                        FLEET_TMUX_SOCKET="exp-imp-none", FLEET_TMUX_SESSION="exp-imp-none", FLEET_SCHEDULE_SPAWN="0")

    def run(self, *args, **env):
        return subprocess.run([FLEET, *map(str, args)], env=dict(self.env, **env), capture_output=True, text=True,
                              timeout=120, cwd=self.home)

    def python(self, code, *args):
        return subprocess.run([sys.executable, "-B", "-c", "import sys; sys.path.insert(0, %r)\n%s" % (str(ROOT / "lib"), code),
                               *map(str, args)], env=self.env, capture_output=True, text=True, timeout=120, cwd=self.home)

    def write(self, rel, value, base=None):
        path = (base or self.state) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value) + "\n")
        return path

    def read(self, rel, base=None):
        return json.loads(((base or self.state) / rel).read_text())

    def rows(self, rel):
        path = self.state / rel
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def snapshot(self):
        return tree(self.home)

    def lane(self, name, value=None, waits=False, row=None):
        path = self.write("handoff/peers/%s.goal.json" % name, value or goal(self.home))
        rows = self.read("roster.json") if (self.state / "roster.json").exists() else {}
        rows[name] = dict({
            "name": name, "cli": "claude", "role": "worker", "mode": "goal", "dir": str(self.home / "dev" / "app"),
            "model": "opus", "modelSource": "file", "effort": "high", "effortSource": "file", "keepTools": "",
            "blockedTools": "A,B", "needs": "browser", "items": ["example/repo#12"], "bundleReason": None,
            "decisionIds": ["Q3"], "decisionSource": "goal", "status": "parked" if waits else "live", "goalState": "active",
            "goalFile": str(path), "session_id": "11111111-2222-3333-4444-555555555555", "pane": "%99", "pid": "4242", "at": AT,
        }, **(row or {}))
        self.write("roster.json", rows)
        if waits:
            self.write("goal-wait/%s.json" % name, {"lane": name})
        self.write("launch/%s.launch.json" % name, {"name": name, "env": {}, "mcp": {"add": [], "only": None}})

    def fill(self):
        """A fleet with one of everything that travels, and some of what does not."""
        (self.home / "dev" / "app").mkdir(parents=True)
        self.lane("fix-login")
        self.lane("ask-first", waits=True)
        self.lane("idle-lane", row={"status": "parked"})
        rows = self.read("roster.json")
        rows["ROUTE"] = {"name": "ROUTE", "role": "route", "cli": "claude", "status": "live", "pane": "%1"}
        rows["old-lane"] = dict(rows["fix-login"], name="old-lane", status="parked", goalState="achieved")
        self.write("roster.json", rows)
        calls = [
            {"id": "Q7", "from": "ask-first", "question": "Which way in %s/dev/app?" % self.home, "summary": "Pick one",
             "topic": "login", "source": "ask-first", "laneCall": True, "askers": ["ask-first", "fix-login"], "external": True,
             "allow": ["pick", "own"], "recheckAfter": AT, "watch": {"source": "example", "ref": "example/repo#12"},
             "at": AT, "status": "open", "answer": None, "answeredAt": None,
             "options": [{"letter": "a", "text": "Left", "rec": True, "downside": "slower"},
                         {"letter": "b", "text": "Right", "rec": False}],
             "claims": [{"id": "c1", "text": "one step", "source": "question", "options": [], "refs": []}],
             "verified": [{"claim": "c1", "how": "ran it", "result": "held"}],
             "refreshes": [{"at": AT, "by": "x", "note": "history"}]},
            {"id": "Q8", "from": "fix-login", "question": "Later?", "at": AT, "status": "tabled", "answer": None,
             "subject": {"ref": "example/repo#12", "state": "OPEN", "reviewDecision": "APPROVED", "headSha": "ab12", "pinnedAt": AT},
             "answeredAt": None, "options": [], "table": {
                 "kind": "call", "owner": "DECIDE", "token": "a" * 32, "at": AT, "reason": "not now", "note": "", "next": "",
                 "files": [], "trigger": {"kind": "time", "ref": "2030-01-01T00:00:00+00:00"}}},
            {"id": "Q5", "from": "fix-login", "question": "Done?", "at": AT, "status": "answered", "answer": "a", "answeredAt": AT},
        ]
        self.write("decisions.jsonl", "".join(json.dumps(c) + "\n" for c in calls))
        self.write("decisions-log.jsonl", json.dumps({"id": "Q41", "at": AT, "answer": "a"}) + "\n")
        self.reminder("b" * 32)
        self.reminder("c" * 32, state="resumed", resolvedAt=AT)
        self.write("roles.toml", 'desks = ["ROUTE", "DECIDE", "AUTH"]\ncost_tag = "team-a"\n\n[model]\nworker = "sonnet"\n\n'
                   '[compact.codex]\nthreshold = 150000\n\n[register_renew]\nevery = "30m"\nrun = "%s/bin/renew"\n' % self.home,
                   self.config)
        self.write("rules.env", "FLEET_HUMAN='Ann Example'\nFLEET_DECIDE=DECIDE\nFLEET_ROUTE=ROUTE\nFLEET_RULES_SCOPE=lanes\n",
                   self.config)
        self.write("browser-jobs.json", {"enabled": True, "idle": "5m"}, self.config)
        self.write("desks-off.json", {"INBOX": {"since": AT, "by": "ROUTE", "why": "quiet"},
                                      "AUTH": {"since": AT, "by": "night", "why": "night"}})
        return self

    def reminder(self, token, **more):
        item = {"kind": "work", "owner": "fix-login", "token": token, "at": AT, "reason": "wait for the review",
                "trigger": {"kind": "goal-done", "ref": "ask-first"}, "note": "see %s/notes" % self.home, "next": "merge it",
                "files": ["%s/dev/app/a.txt" % self.home], "id": "T" + token, "title": "Merge", "state": "tabled"}
        self.write("table/T%s.json" % token, dict(item, **more))

    def bootstrap(self):
        """What an install and `fleet desks up` leave on a new computer, before any lane."""
        self.write("rules.env", "FLEET_HUMAN='the human'\nFLEET_DECIDE=DECIDE\nFLEET_ROUTE=ROUTE\nFLEET_RULES_SCOPE=global\n", self.config)
        self.write("roster.json", {d: {"name": d, "role": d.lower(), "cli": "claude", "status": "live", "pane": "%1"}
                                   for d in ("ROUTE", "DECIDE")})
        self.write("decisions.jsonl", "")
        self.write("schedule/hold", AT + "\n")
        return self


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="exp-imp.")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.file = self.base / "fleet.json"
        self.old = Fleet(self.base, "old-home")
        self.new = Fleet(self.base, "new-home")

    def ok(self, done):
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def export(self, *args, fleet=None):
        self.file.unlink(missing_ok=True)
        out = self.ok((fleet or self.old).run("export", "--to", self.file, *args))
        return json.loads(self.file.read_text()), out

    def refused(self, *words, fleet=None, args=("--apply",), file=None, **env):
        """The preview and --apply both stop, say why, and leave every byte as it was."""
        fleet = fleet or self.new
        for more in ((), args):
            before = fleet.snapshot()
            done = fleet.run("import", file or self.file, *more, **env)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertNotIn("Traceback", done.stderr)
            for word in words:
                self.assertIn(word, done.stderr)
            after = fleet.snapshot()
            for path in (fleet.state / "import.lock", fleet.state / "roster.lock"):  # taken before the second look
                if str(path) not in before:
                    after.pop(str(path), None)
            self.assertEqual(before, after)


class Export(Case):
    def test_preview_writes_nothing_and_says_what_travels(self):
        self.old.fill()
        before = self.old.snapshot()
        out = self.ok(self.old.run("export"))
        self.assertEqual(before, self.old.snapshot())
        for text in ("nothing written", "lanes      2  (1 live, 1 parked", "1 tabled, 1 open", "Q41", "reminders  1",
                     "1 other parked lane ", "--all-parked", "secret written in ordinary words"):
            self.assertIn(text, out)

    def test_preview_of_a_fleet_that_has_no_state_makes_none(self):
        self.ok(self.old.run("export"))
        self.assertFalse(self.old.state.exists())

    def test_file_is_private_whole_and_never_over_another(self):
        self.old.fill()
        doc, _ = self.export()
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(doc["format"], 1)
        self.assertEqual(doc["kitVersion"], (ROOT / "VERSION").read_text().strip())
        self.assertEqual(doc["highestCall"], 41)
        self.assertEqual(len(doc["contents"]), 1 + len(doc["settings"]) + 2 + 2 + 1)
        self.assertTrue(all(len(c["sha256"]) == 64 for c in doc["contents"]))
        text = self.file.read_text()
        self.assertEqual(self.old.run("export", "--to", self.file).returncode, 1)
        self.assertEqual(self.file.read_text(), text)
        link = self.base / "link.json"
        link.symlink_to(self.base / "elsewhere.json")
        self.assertEqual(self.old.run("export", "--to", link).returncode, 1)
        self.assertFalse((self.base / "elsewhere.json").exists())

    def test_nothing_of_this_computer_is_in_the_file(self):
        self.old.fill()
        self.export()
        text = self.file.read_text()
        for word in (str(self.old.home), "11111111-2222", "%99", "4242", "session_id", "history", "a" * 32, "b" * 32, "old-lane"):
            self.assertNotIn(word, text)

    def test_a_goal_that_the_kit_stopped_for_the_wait_travels(self):
        self.old.fill()
        self.old.lane("codex-waits", waits=True, row={"cli": "codex", "goalState": "stopped", "toolsHalt": {"id": "x", "wait": AT, "sid": "11111111-2222-3333-4444-555555555555"}})
        self.old.lane("codex-other", waits=True, row={"cli": "codex", "goalState": "stopped", "toolsHalt": {"id": "x", "wait": AT, "sid": "another"}})
        self.old.lane("codex-paused", waits=True, row={"cli": "codex", "goalState": "stopped"})  # by a person
        doc, _ = self.export()
        self.assertEqual([x["row"]["name"] for x in doc["lanes"]], ["ask-first", "codex-waits", "fix-login"])
        self.assertNotIn("toolsHalt", json.dumps(doc))

    def test_all_parked_adds_the_unfinished_ones_only(self):
        self.old.fill()
        doc, _ = self.export("--all-parked")
        self.assertEqual([x["row"]["name"] for x in doc["lanes"]], ["ask-first", "fix-login", "idle-lane"])

    def test_pr_lanes_and_draft_calls_stay(self):
        self.old.fill()
        self.old.lane("pr-9", goal(self.old.home, prLoop={"pr": "x"}))
        self.old.lane("pr-8")
        self.old.write("pr-loops.json", {"loops": {"k": {"lane": "pr-8"}}})
        rows = self.old.rows("decisions.jsonl")
        rows[0]["sendApproval"] = {"words": "send"}
        self.old.write("decisions.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
        doc, out = self.export()
        self.assertEqual([x["row"]["name"] for x in doc["lanes"]], ["ask-first", "fix-login"])
        self.assertEqual([c["id"] for c in doc["calls"]], ["Q8"])
        self.assertIn("2 PR lanes", out)
        self.assertIn("1 call about a draft", out)

    def test_a_damaged_store_stops_the_export(self):
        self.old.fill()
        for rel in ("decisions.jsonl", "roster.json", "desks-off.json"):
            with self.subTest(rel):
                path = self.old.state / rel
                was = path.read_text()
                path.write_text(was + '{"id": "Q9", "quest')
                done = self.old.run("export", "--to", self.file)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertFalse(self.file.exists())
                path.write_text(was)

    # ---- G1: what is not on the list, and what is shaped like a key

    def plant(self, kind, change):
        """One fleet with CHANGE made to one source file; gives the file's text and everything printed."""
        shutil.rmtree(self.old.home)
        self.old = Fleet(self.base, "old-home")
        self.old.fill()
        o = self.old
        files = {"row": (o.state, "roster.json"), "goal": (o.state, "handoff/peers/fix-login.goal.json"),
                 "reminder": (o.state, "table/T%s.json" % ("b" * 32)), "off": (o.state, "desks-off.json"),
                 "job": (o.config, "browser-jobs.json")}
        if kind == "call":
            rows = o.rows("decisions.jsonl")
            change(rows[0])
            o.write("decisions.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
        else:
            base, rel = files[kind]
            data = o.read(rel, base)
            change(data["fix-login"] if kind == "row" else data["INBOX"] if kind == "off" else data)
            o.write(rel, data, base)
        self.file.unlink(missing_ok=True)
        done = o.run("export", "--to", self.file)
        self.ok(done)
        return self.file.read_text(), done.stdout + done.stderr

    @staticmethod
    def spots(value, at=()):
        """Every object inside VALUE, as the way to it."""
        if isinstance(value, dict):
            yield at
            for k, v in value.items():
                yield from Export.spots(v, at + (k,))
        elif isinstance(value, list):
            for n, v in enumerate(value):
                yield from Export.spots(v, at + (n,))

    @staticmethod
    def strings(value, at=()):
        if isinstance(value, (dict, list)):
            for k, v in value.items() if isinstance(value, dict) else enumerate(value):
                yield from Export.strings(v, at + (k,))
        elif isinstance(value, str):
            yield at

    def sources(self):
        self.old.fill()
        o = self.old
        return {"row": o.read("roster.json")["fix-login"], "goal": o.read("handoff/peers/fix-login.goal.json"),
                "call": o.rows("decisions.jsonl")[0], "reminder": o.read("table/T%s.json" % ("b" * 32)),
                "off": o.read("desks-off.json")["INBOX"], "job": o.read("browser-jobs.json", o.config)}

    @staticmethod
    def at(data, way):
        for k in way:
            data = data[k]
        return data

    def test_a_field_off_the_list_stays_at_every_depth(self):
        seen = 0
        for kind, data in self.sources().items():
            ways = list(self.spots(data))
            def change(d, ways=ways):
                for way in ways:
                    if way != ("gates",):  # its names are data, see the next tests
                        self.at(d, way).update({"surprise": "plain-" + "marker", GH: "under-" + "key",
                                                "deeper": {"list": [{"inner": "plain-" + "marker"}]}})
            with self.subTest(kind):
                text, out = self.plant(kind, change)
                for word in ("plain-" + "marker", "under-" + "key", GH):
                    self.assertNotIn(word, text)
                    self.assertNotIn(word, out)
                if kind not in ("off", "job"):
                    self.assertIn("surprise", out)
                self.assertNotIn("Held back", out)
            seen += len(ways)
        self.assertGreater(seen, 12)

    def test_a_key_in_any_text_that_travels_holds_the_item_back(self):
        """The same key glued into each string of each source, one export per string: it is never in the file or on the
        screen, whatever the field."""
        tried = 0
        for kind, data in self.sources().items():
            for way in self.strings(data):
                def change(d, way=way):
                    self.at(d, way[:-1])[way[-1]] = self.at(d, way) + " G1-" + GH
                with self.subTest(kind=kind, way=way):
                    text, out = self.plant(kind, change) if way not in self.SKIP.get(kind, ()) else ("", "")
                    self.assertNotIn(GH, text)
                    self.assertNotIn(GH, out)
                    tried += 1
        self.assertGreater(tried, 40)

    # changed, these decide whether the item is picked at all, or where its goal file is
    SKIP = {"row": {("status",), ("role",), ("goalFile",), ("goalState",)}}

    def test_every_shape_is_found_and_only_the_place_is_named(self):
        for name, key in KEYS.items():
            with self.subTest(name):
                text, out = self.plant("goal", lambda d: d["done"][1]["evidence"].append("it said %s there" % key))
                self.assertNotIn(key, text)
                self.assertNotIn(key, out)
                self.assertNotIn("fix-login", json.dumps(json.loads(text)["lanes"]))
                self.assertIn("fix-login   something shaped like a key (goal: done, entry 2, evidence, entry 3)", out)
                self.assertIn('"ask-first"', text)

    def test_a_key_as_a_gate_name_holds_the_lane_back(self):
        for name in ("G1-" + GH, GH, "not a gate id " + GH):
            with self.subTest(name[:3]):
                text, out = self.plant("goal", lambda d: d["gates"].update({name: "x"}))
                self.assertNotIn(GH, text + out)
                self.assertIn("goal: gates, entry 3", out)
                self.assertEqual([x["row"]["name"] for x in json.loads(text)["lanes"]], ["ask-first"])

    def test_a_key_in_a_setting_holds_that_setting_back(self):
        self.old.fill()
        with open(self.old.config / "roles.toml", "a") as f:
            f.write('\n[cli]\nworker = "codex"\n')
        text = (self.old.config / "roles.toml").read_text().replace("/bin/renew", "/bin/renew --token=" + "a1b2c3d4e5f6")
        (self.old.config / "roles.toml").write_text(text)
        self.old.write("rules.env", "FLEET_HUMAN='Ann %s'\nMY_TOKEN=%s\n" % (GH, GH), self.old.config)
        doc, out = self.export()
        for word in ("a1b2c3d4e5f6", GH):
            self.assertNotIn(word, self.file.read_text() + out)
        self.assertEqual(set(doc["settings"]), {"browserJobs", "desksOff"})
        self.assertIn("roles, register_renew, run", out)

    def test_ordinary_text_is_not_taken_for_a_key(self):
        text, out = self.plant("goal", lambda d: d["done"].extend([
            "sha256 " + "0123456789abcdef" * 4, "commit " + "ab12" * 10, "session 11111111-2222-3333-4444-555555555555",
            "~/.wt/kit/feature-a-long-branch-name-2026-01-02/lib/some_module.py", "the token: see the keychain",
            "https://example.com/a/b?x=1#y", "sk-ipped the risk-averse path, 180000 tokens: fine"]))
        self.assertNotIn("Held back", out)
        self.assertIn("fix-login", text)


class RoundTrip(Case):
    def test_what_the_kit_itself_writes_travels_whole(self):
        """The other fleets here are written by hand. This one is made with the kit's own commands, so a field they write
        that no list names shows up."""
        o = self.old
        o.home.joinpath("work").mkdir()
        path = o.state / "handoff/peers/real-lane.goal.json"
        path.parent.mkdir(parents=True)
        def tool(*args):
            done = subprocess.run([GOAL_TOOL, *map(str, args)], env=dict(o.env, FLEET_NAME="real-lane"), capture_output=True,
                                  text=True, timeout=60)
            self.assertIn(done.returncode, (0, 1), done.stderr)
            return done.stdout
        tool("new", path, "--goal", "Tidy %s/work" % o.home, "--report-to", "ROUTE", "--complexity", "3", "--decision", "Q1",
             "--parent", "example/repo#4", "--bundle-reason", "same files")
        o.write("roster.json", {"real-lane": {"name": "real-lane", "cli": "codex", "role": "worker", "mode": "goal",
                "dir": str(o.home / "work"), "status": "live", "goalFile": str(path), "goalState": "active", "at": AT}})
        self.assertIn("GOAL WAIT", tool("wait", path, "--on", "ROUTE", "--reason", "TEST SLOT GO", "--resource", "test-slot"))
        self.assertTrue(tool("check", path).startswith("OK"))
        ask = ("decisions", "ask")
        o.run(*ask, "Which colour for %s/work?" % o.home, "--options", "red,blue", "--summary", "Pick a colour", "--allow", "pick,own")
        o.run(*ask, "Ship it on Monday?", "--options", "yes,no")
        o.run(*ask, "Keep the old page?", "--options", "keep,drop")
        ids = [r["id"] for r in o.rows("decisions.jsonl")]
        self.assertEqual(ids, ["Q1", "Q2", "Q3"])
        self.ok(o.run("table", "call", "Q2", "--until", "2040-01-05T17:00:00Z", "--reason", "Next week", "--note", "Keep both"))
        self.ok(o.run("table", "note", "Q2", "Both still wanted"))  # issue #1072: added notes travel
        self.ok(o.run("decisions", "snooze", "Q3", "600"))
        self.ok(o.run("decisions", "topic", "Q1", "colours"))
        self.ok(o.run("table", "work", "Review it", "--event", "goal-done:real-lane", "--reason", "Wait", "--next", "Read it",
                      "--file", o.home / "work" / "a.txt"))
        out = self.ok(o.run("export"))
        doc, _ = self.export()
        self.assertNotIn("Held back", out)
        self.assertNotIn("Left out", out)
        self.assertNotIn("field", out.lower())
        self.assertEqual((len(doc["lanes"]), len(doc["calls"]), len(doc["reminders"])), (1, 3, 1), out)
        self.ok(self.new.run("import", self.file, "--apply"))
        moved = json.loads(path.read_text().replace(str(o.home), str(self.new.home)))
        self.assertEqual(json.loads((self.new.state / "handoff/peers/real-lane.goal.json").read_text()), moved)
        for a, b in zip(o.rows("decisions.jsonl"), self.new.rows("decisions.jsonl")):
            a = json.loads(json.dumps(a).replace(str(o.home), str(self.new.home)))
            for row in (a, b):
                (row.get("table") or {}).pop("token", None)
            self.assertTrue(a.pop("appendedAt"))
            self.assertNotIn("appendedAt", b)  # when it was really added is known only where that happened
            self.assertEqual({k: v for k, v in a.items() if b.get(k) != v}, {}, a["id"])
        listing = self.ok(self.new.run("table", "ls"))
        self.assertIn("Review it", listing)
        self.assertIn("by human: Both still wanted", listing)
        self.ok(self.new.run("table", "resume", "Q2"))  # the imported call works like one opened here
        self.assertEqual({r["id"]: r["status"] for r in self.new.rows("decisions.jsonl")}["Q2"], "open")

    def test_goals_calls_reminders_and_settings_arrive_the_same(self):
        self.old.fill()
        doc, _ = self.export()
        (self.new.home / "dev").mkdir()
        before = self.new.snapshot()
        out = self.ok(self.new.run("import", self.file))
        self.assertEqual(before, self.new.snapshot())
        for text in ("nothing changed", "2 lanes (parked), 2 calls, 1 reminder, 4 settings", "~/dev/app     2 lanes need this folder",
                     "next call here would be Q42", "%s/bin/renew" % self.new.home):
            self.assertIn(text, out)
        out = self.ok(self.new.run("import", self.file, "--apply"))
        for text in ("OK 2 lanes parked, 2 calls, 1 reminder, 4 settings. Timers are on hold.", "Clone the missing folder", "fleet schedule start"):
            self.assertIn(text, out)
        self.same()
        # and once more from there: the second file holds what the first did
        second = self.base / "second.json"
        self.ok(self.new.run("export", "--to", second))
        again = json.loads(second.read_text())
        for part in ("settings", "lanes", "calls", "reminders", "highestCall"):
            self.assertEqual(doc[part], again[part], part)

    def same(self):
        old, new = self.old, self.new
        for name in ("fix-login", "ask-first"):
            path = new.state / "handoff/peers" / (name + ".goal.json")
            self.assertEqual(json.loads(path.read_text()), goal(new.home))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertTrue(subprocess.run([GOAL_TOOL, "check", path], env=new.env, capture_output=True, text=True).stdout.startswith("OK"))
            line = subprocess.run([GOAL_TOOL, "condition", path], env=new.env, capture_output=True, text=True).stdout
            self.assertIn(str(path), line)
            self.assertNotIn(str(old.home), line)
            row, was = new.read("roster.json")[name], old.read("roster.json")[name]
            for k in ("name", "cli", "model", "modelSource", "effort", "effortSource", "keepTools", "blockedTools", "needs",
                      "items", "decisionIds", "decisionSource"):
                self.assertEqual(row[k], was[k], k)
            self.assertEqual((row["role"], row["mode"], row["status"], row["goalState"], row["startFromGoal"], row["dir"], row["goalFile"]),
                             ("worker", "goal", "parked", "active", True, str(new.home / "dev/app"), str(path)))
            self.assertFalse({"session_id", "pane", "pid", "port", "resume", "transport", "laneId", "bundleReason"} & set(row))
            for end in (".goal.txt", ".md"):
                self.assertFalse((new.state / "handoff/peers" / (name + end)).exists())
        was = [r for r in old.rows("decisions.jsonl") if r["status"] != "answered"]
        now = new.rows("decisions.jsonl")
        self.assertEqual([r["id"] for r in now], ["Q7", "Q8"])
        for a, b in zip(was, now):
            a.pop("refreshes", None)
            moved = json.loads(json.dumps(a).replace(str(old.home), str(new.home)))
            if "table" in a:
                self.assertNotEqual(moved["table"].pop("token"), b["table"].pop("token"))
            self.assertEqual(moved, b)
        work = [json.loads(p.read_text()) for p in (new.state / "table").glob("T*.json")]
        want = json.loads(json.dumps(old.read("table/T%s.json" % ("b" * 32))).replace(str(old.home), str(new.home)))
        self.assertEqual(len(work), 1)
        self.assertEqual(work[0]["id"], "T" + work[0]["token"])
        self.assertEqual({k: v for k, v in work[0].items() if k not in ("id", "token")},
                         {k: v for k, v in want.items() if k not in ("id", "token")})
        code = "import fleet_roles as r, json; print(json.dumps(r.load()))"
        a, b = (json.loads(f.python(code).stdout) for f in (old, new))
        self.assertEqual(b[2], None)
        self.assertEqual(json.loads(json.dumps(a[0]).replace(str(old.home), str(new.home))), b[0])
        self.assertIn("FLEET_HUMAN='Ann Example'", (new.config / "rules.env").read_text())
        self.assertEqual(new.read("browser-jobs.json", new.config), {"enabled": True, "idle": "5m"})
        self.assertEqual(set(new.read("desks-off.json")), {"INBOX"})
        self.assertTrue((new.state / "schedule/hold").exists())
        self.assertFalse((new.state / "import-journal.json").exists())
        self.assertFalse((new.state / "inbox").exists(), "a message was sent")
        self.assertFalse([p for p in new.state.rglob("*.import-tmp")])

    def test_the_kit_takes_the_imported_calls_as_its_own(self):
        self.old.fill()
        self.export()
        self.ok(self.new.run("import", self.file, "--apply"))
        code = ("import fleet_mesh as m\nprint(m.next_decision_id(m.decisions()))\nprint([r['id'] for r in m.decisions()])\n"
                "import fleet_schedule as s; print(s.blocked())\nimport fleet_table as t; print(len(t.pending()))")
        self.assertEqual(self.new.python(code).stdout.splitlines(),
                         ["Q42", "['Q7', 'Q8']", "stopped: fleet schedule start brings it back", "2"])
        out = self.ok(self.new.run("decisions", "ll"))
        self.assertIn("Which way", out)
        for args in (("decisions", "ll"), ("decisions", "recent"), ("decisions", "recent", "--json"), ("decisions", "state"),
                     ("decisions", "doctor")):
            done = self.new.run(*args)
            self.assertNotIn("Q41", done.stdout, args)
            self.assertNotIn("Traceback", done.stderr, args)
            self.assertNotIn("damage", (done.stdout + done.stderr).lower().replace("damaged=0", ""), args)
        self.assertTrue(done.stdout.startswith("CLEAN "), done.stdout)  # the last one is doctor
        code = "import fleet_mesh as m; print(m.t_decision_open({'question': 'Which port?', 'from': 'ask-first'}))"
        self.assertIn("Q42", self.ok(self.new.python(code)))
        code = "import fleet_mesh as m; print(m.t_decision_answer({'id': 'Q7', 'answer': 'a'}))"
        self.ok(self.new.python(code))
        rows = {r["id"]: r for r in map(json.loads, (self.new.state / "decisions.jsonl").read_text().splitlines())}
        self.assertEqual((rows["Q7"]["status"], rows["Q42"]["status"]), ("answered", "open"))
        log = [json.loads(line) for line in (self.new.state / "decisions-log.jsonl").read_text().splitlines()]
        self.assertEqual([r.get("id") for r in log], [None, "Q7"])

    def test_into_a_computer_with_desks_and_settings_of_its_own(self):
        self.old.fill()
        self.export()
        self.new.bootstrap()
        self.new.write("roles.toml", '[model]\nworker = "opus"\n', self.new.config)
        desks = self.new.read("roster.json")
        config = tree(self.new.config)
        out = self.ok(self.new.run("import", self.file, "--apply"))
        rows = self.new.read("roster.json")
        self.assertEqual({k: rows[k] for k in desks}, desks)
        self.assertEqual({p: v for p, v in tree(self.new.config).items() if p in config and v[0] == stat.S_IFREG},
                         {p: v for p, v in config.items() if v[0] == stat.S_IFREG})
        self.assertIn('model.worker: the file has "sonnet", here it is "opus"', out)
        self.assertIn('FLEET_HUMAN: the file has "Ann Example", here it is "the human"', out)

    def test_folders_claude_does_not_trust_yet_are_listed_and_nothing_is_trusted(self):
        self.old.fill()
        self.export()
        app = os.path.realpath(self.new.home / "dev" / "app")
        line = "bash %s --trust %s --trust-only" % (shlex.quote(str(ROOT / "install" / "claude.sh")), shlex.quote(app))
        conf = self.new.home / ".claude.json"
        self.assertIn(line, self.ok(self.new.run("import", self.file)))
        self.assertFalse(conf.exists())
        for trusted in (app, os.path.dirname(app)):
            conf.write_text(json.dumps({"projects": {trusted: {"hasTrustDialogAccepted": True}}}))
            self.assertNotIn("--trust", self.ok(self.new.run("import", self.file)))
        for text in ("{", "[]", json.dumps({"projects": {app: {"hasTrustDialogAccepted": False}}})):
            conf.write_text(text)
            self.assertIn(line, self.ok(self.new.run("import", self.file)), text)
        os.makedirs(app, exist_ok=True)
        out = self.ok(self.new.run("import", self.file, "--apply"))
        self.assertIn("Trust the folder listed above", out)
        self.assertEqual(conf.read_text(), text)
        conf.unlink()
        command = next(row.strip() for row in out.splitlines() if "--trust-only" in row)
        done = subprocess.run(["bash", "-c", command], env=self.new.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIs(json.loads(conf.read_text())["projects"][app]["hasTrustDialogAccepted"], True)

    def test_a_name_with_shell_signs_stays_a_name(self):
        name = "Ann O'Example $(touch made) `touch made` \\ \"x\""
        self.old.fill()
        done = self.old.python("import fleet_rules_env as r, sys, pathlib\np = pathlib.Path(sys.argv[1]); t = r.render(str(p), "
                               "dict(r.parse(str(p))[2], FLEET_HUMAN=sys.argv[2])); p.write_text(t)", self.old.config / "rules.env", name)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.export()
        self.ok(self.new.run("import", self.file, "--apply"))
        path = self.new.config / "rules.env"
        self.assertEqual(self.new.python("import fleet_rules_env as r, sys; print(r.parse(sys.argv[1])[2]['FLEET_HUMAN'])", path).stdout, name + "\n")
        shell = subprocess.run(["bash", "-c", '. "$1"; printf %s "$FLEET_HUMAN"', "x", str(path)], capture_output=True, text=True, cwd=self.new.home)
        self.assertEqual(shell.stdout, name)
        self.assertFalse((self.new.home / "made").exists())

    def test_an_empty_fleet_travels_too(self):
        doc, _ = self.export()
        self.assertEqual((doc["lanes"], doc["calls"], doc["highestCall"]), ([], [], 0))
        self.ok(self.new.run("import", self.file, "--apply"))


class Refusals(Case):
    def setUp(self):
        super().setUp()
        self.old.fill()
        self.doc, _ = self.export()

    def craft(self, change, checksums=True):
        """The file with CHANGE made to it, and checksums that fit again unless the test is about those."""
        doc = copy.deepcopy(self.doc)
        change(doc)
        if checksums:
            sys.path.insert(0, str(ROOT / "lib"))
            doc["contents"] = importlib.import_module("fleet_export").contents(doc)
        self.file.write_text(json.dumps(doc))

    def test_a_fleet_that_is_not_empty(self):
        self.new.lane("mine")
        self.refused("1 lane already")
        shutil.rmtree(self.new.state)
        self.new.write("decisions.jsonl", json.dumps({"id": "Q1", "question": "x", "status": "open", "at": AT}) + "\n")
        self.refused("calls already")
        shutil.rmtree(self.new.state)
        self.new.write("decisions-log.jsonl", json.dumps({"id": "Q1", "at": AT, "answer": "a"}) + "\n")
        self.refused("calls already")
        shutil.rmtree(self.new.state)
        self.new.reminder("d" * 32)
        self.refused("saved work already")
        shutil.rmtree(self.new.state)
        self.new.write("handoff/peers/fix-login.goal.json", goal(self.new.home))
        self.refused("there already")

    def test_the_second_import(self):
        self.ok(self.new.run("import", self.file, "--apply"))
        self.refused("already")

    def test_running_timers(self):
        self.new.write("schedule/run.lock", "")
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl,sys\nf=open(sys.argv[1],'r+')\nfcntl.flock(f,fcntl.LOCK_EX)\n"
                                   "print('held',flush=True)\nsys.stdin.read()", str(self.new.state / "schedule/run.lock")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline(), "held\n")
            self.refused("fleet schedule stop")
        finally:
            holder.communicate()

    def test_a_damaged_file(self):
        whole = self.file.read_text()
        cases = {
            "cut": whole[:len(whole) // 2], "empty": "", "not json": "hello", "a list": "[]",
            "other kind": json.dumps(dict(self.doc, kind="x")), "twice": whole.replace('"format": 1,', '"format": 1, "format": 1,', 1),
            "deep": "[" * 100000, "infinite": whole.replace('"highestCall": 41', '"highestCall": Infinity'),
            "flag as number": json.dumps(dict(self.doc, format=True)), "format 0": json.dumps(dict(self.doc, format=0)),
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.file.write_text(text)
                self.refused("FAIL import")

    def test_a_wrong_checksum_anywhere(self):
        def walk(v, at=()):
            for k, x in (v.items() if isinstance(v, dict) else enumerate(v)):
                if isinstance(x, (dict, list)) and x:
                    yield from walk(x, at + (k,))
                elif not (at == () and k in ("kind", "format")):
                    yield at + (k,)
        tried = 0
        for way in list(walk({k: v for k, v in self.doc.items()})):
            def change(d, way=way):
                for k in way[:-1]:
                    d = d[k]
                v = d[way[-1]]
                d[way[-1]] = not v if isinstance(v, bool) else v + 1 if isinstance(v, int) else v + "x" if isinstance(v, str) else ["x"]
            if way[0] == "lanes" and tried % 5 or way[-1] == "kind" and way[0] == "contents" and tried % 3:
                tried += 1
                continue
            with self.subTest(way):
                self.craft(change, checksums=False)
                done = self.new.run("import", self.file)
                self.assertEqual(done.returncode, 1)
                self.assertIn("damaged", done.stderr)
            tried += 1
        self.assertFalse(self.new.state.exists())
        self.craft(lambda d: d["lanes"].pop(), checksums=False)
        self.refused("damaged")

    def test_a_newer_format(self):
        self.craft(lambda d: d.update(format=2, brandNew={"x": 1}), checksums=False)
        self.refused("format 2", "fleet update")

    def test_an_unsafe_file(self):
        def row(**kw):
            return lambda d: d["lanes"][0]["row"].update(kw)
        safe, form, twice = "not safe to use", "not in the form", "in it twice"
        bare = "a lane without its name, CLI or folder"
        cases = {
            "name climbs": (row(name="../../evil"), bare), "name is a path": (row(name="/tmp/evil"), bare),
            "dots": (row(name=".."), bare), "desk": (row(name="route"), "name of a desk"),
            "reserved": (row(name="Live-Intake"), "name of a desk"), "same twice": (row(name="FIX-login"), twice),
            "folder climbs": (row(dir="@{home}/../../etc"), safe), "folder is relative": (row(dir="dev/app"), safe),
            "folder has a line": (row(dir="/a\nb"), safe), "other cli": (row(cli="sh"), bare),
            "no goal": (lambda d: d["lanes"][0].pop("goal"), "a lane without its goal"),
            "goal fails": (lambda d: d["lanes"][0]["goal"].update(nextAction=""), "does not pass fleet-goal check"),
            "mark": (lambda d: d["lanes"][0]["goal"].update(nextAction="@{state}/x"), "a mark this kit does not write"),
            "call id": (lambda d: d["calls"][0].update(id="Q1/../../x"), form),
            "call from": (lambda d: d["calls"][0].update({"from": "../../x"}), "not a lane name"),
            "call askers": (lambda d: d["calls"][0].update(askers=["fix-login", "../x"]), "not a lane name"),
            "call above": (lambda d: d["calls"][0].update(id="Q99"), "above the highest"),
            "call twice": (lambda d: d["calls"].append(d["calls"][0]), twice),
            "answered": (lambda d: d["calls"][0].update(status="answered"), form),
            "reminder owner": (lambda d: d["reminders"][0].update(owner="../x"), form),
            "trigger": (lambda d: d["reminders"][0]["trigger"].update(ref="$(x)"), form),
            "names": (lambda d: d["settings"]["names"].update(FLEET_HUMAN="a\nFLEET_ROUTE=x"), "setting names"),
            "roles": (lambda d: d["settings"]["roles"].update({"x]\n[model": {"a": 1}}), "setting roles"),
        }
        self.craft(lambda d: None)
        self.ok(self.new.run("import", self.file))  # the same file with nothing changed is fine
        for name, (change, why) in cases.items():
            with self.subTest(name):
                self.craft(change)
                self.refused("FAIL import", why)
        self.assertFalse(self.new.state.exists() and [p for p in self.new.state.rglob("*") if p.suffix == ".json"])

    def test_a_wrong_type_anywhere_is_never_a_crash(self):
        """Each value in turn becomes another kind, with checksums that fit: refused, or skipped and named."""
        def walk(v, at=()):
            for k, x in (v.items() if isinstance(v, dict) else enumerate(v)):
                yield at + (k,)
                if isinstance(x, (dict, list)):
                    yield from walk(x, at + (k,))
        ways = [w for w in walk({k: self.doc[k] for k in ("settings", "lanes", "calls", "reminders", "highestCall", "kitVersion")})
                if w[:2] != ("lanes", 1)]
        self.assertGreater(len(ways), 100)
        bad = [{"a": [None]}, ["x"], 7, None, "\x1b[31m"]
        for n, way in enumerate(ways):
            def change(d, way=way, value=bad[n % len(bad)]):
                for k in way[:-1]:
                    d = d[k]
                d[way[-1]] = value
            try:
                self.craft(change)
            except (TypeError, KeyError, AttributeError):  # no checksum can be made for it
                self.craft(change, checksums=False)
            with self.subTest(way):
                done = self.new.run("import", self.file)
                self.assertIn(done.returncode, (0, 1))
                self.assertNotIn("Traceback", done.stderr)
                self.assertNotIn("\x1b", done.stdout + done.stderr)
        self.assertFalse(self.new.state.exists())

    def test_links(self):
        link = self.base / "link.json"
        link.symlink_to(self.file)
        self.refused("link", file=link)
        self.refused("not a plain file", file=self.base)
        outside = self.base / "outside"
        outside.mkdir()
        for rel in ("handoff", "table", "schedule"):
            with self.subTest(rel):
                self.new.state.mkdir(exist_ok=True)
                (self.new.state / rel).symlink_to(outside)
                self.refused("link")
                (self.new.state / rel).unlink()
        self.assertEqual(list(outside.iterdir()), [])

    def test_only_the_human_or_route_applies(self):
        before = self.new.snapshot()
        for args in (("--apply",), ("--appl",)):
            self.assertNotEqual(self.new.run("import", self.file, *args, FLEET_ROLE="worker").returncode, 0)
        self.assertEqual(before, self.new.snapshot())
        self.ok(self.new.run("import", self.file, FLEET_ROLE="worker"))
        self.ok(self.new.run("import", self.file, "--apply", FLEET_ROLE="route"))

    def test_a_field_a_newer_kit_added_is_skipped_and_named(self):
        self.craft(lambda d: (d["lanes"][0]["row"].update(model="--flag"), d["lanes"][0]["goal"].update(later="new-" + "thing"), d["settings"].update(later={"x": 1}),
                              d["calls"][0].update(later="new-" + "thing", watch={"ref": "a", "url": "file:///new-" + "thing"}),
                              d["settings"]["roles"].update(later_key=3)))
        out = self.ok(self.new.run("import", self.file, "--apply"))
        self.assertNotIn("model", self.new.read("roster.json")["ask-first"])
        for text in ("lane model", "goal later", "call later", "call watch.url", "setting later", "roles.toml later_key"):
            self.assertIn(text, out)
        self.assertNotIn("new-" + "thing", "".join(p.read_text() for p in self.new.state.rglob("*") if p.is_file()))

    # ---- a failure part of the way

    STEPS = "fleet_import.Writer.make", "fleet_import.mesh._append_line", "fleet_import.mesh._with_decisions", \
        "fleet_import.roster._write", "fleet_import.roster._first"
    BREAK = """
import os, fleet_import
where, name = sys.argv[1].rsplit(".", 1)
target = fleet_import
for part in where.split(".")[1:]:
    target = getattr(target, part)
real, left, how, after = getattr(target, name), [int(sys.argv[2])], sys.argv[3], sys.argv[4] == "after"
def broken(*a, **k):
    if name == "_with_decisions" and k.get("write", True) is False:
        return real(*a, **k)
    left[0] -= 1
    if left[0] != 0:
        return real(*a, **k)
    if after:
        real(*a, **k)
    if how == "kill":
        os._exit(9)
    raise OSError(28, "No space left on device")
setattr(target, name, broken)
sys.exit(fleet_import.main([sys.argv[5], "--apply"]))
"""

    def leftovers(self, before):
        """What is there now and was not, but for locks and an empty call list."""
        after = self.new.snapshot()
        fine = ("import.lock", "roster.lock", "decisions.jsonl.lock", "table/lock")
        return {p for p in set(before) ^ set(after) | {p for p in before if p in after and before[p] != after[p]}
                if not p.endswith(fine) and not (p.endswith("decisions.jsonl") and not Path(p).read_text().strip())
                and p != str(self.new.state)}

    def test_a_failure_at_any_step_leaves_nothing_half_done(self):
        self.new.bootstrap()
        (self.new.state / "schedule/hold").unlink()
        self.new.write("decisions-log.jsonl", json.dumps({"kind": "desks-off", "at": AT, "desk": "AUTH"}) + "\n")
        steps = [(self.STEPS[0], n, w) for n in range(1, 8) for w in ("before", "after")]
        steps += [(s, 1, w) for s in self.STEPS[1:4] for w in ("before",)] + [(s, 1, "after") for s in self.STEPS[1:3]]
        for step, n, when in steps:
            for how in ("raise", "kill"):
                with self.subTest(step=step, n=n, when=when, how=how):
                    before = self.new.snapshot()
                    done = self.new.python(self.BREAK, step, n, how, when, self.file)
                    self.assertEqual(done.returncode, 9 if how == "kill" else 1, done.stdout + done.stderr)
                    if how == "kill":
                        out = self.ok(self.new.run("import", self.file))
                        self.assertIn("stopped part way", out)
                        undo = self.new.python("import fleet_import as i\nwith i.roster.locked(sys.argv[1]): i.recover(sys.argv[1])", self.new.state)
                        self.assertEqual(undo.returncode, 0, undo.stderr)
                    self.assertEqual(self.leftovers(before), set())
        self.ok(self.new.run("import", self.file, "--apply"))
        self.assertEqual(set(self.new.read("roster.json")), {"ROUTE", "DECIDE", "ask-first", "fix-login"})

    def test_a_failure_on_a_brand_new_computer_leaves_no_fleet(self):
        done = self.new.python(self.BREAK, self.STEPS[3], 1, "raise", "before", self.file)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(self.leftovers({str(self.new.home): self.new.snapshot()[str(self.new.home)]}), set())

    def test_a_crash_after_the_last_step_keeps_the_whole_import(self):
        done = self.new.python(self.BREAK, self.STEPS[3], 1, "kill", "after", self.file)
        self.assertEqual(done.returncode, 9)
        done = self.new.run("import", self.file, "--apply")
        self.assertIn("2 lanes already", done.stderr)
        self.assertFalse((self.new.state / "import-journal.json").exists())
        self.assertTrue((self.new.state / "handoff/peers/fix-login.goal.json").exists())


if __name__ == "__main__":
    unittest.main()
