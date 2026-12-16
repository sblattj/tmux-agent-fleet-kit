#!/usr/bin/env python3
"""Issue #818: `fleet reground`, the read-only helper of the regrounding-on-every-source-before-recommending skill.

Before a recommendation, the helper pulls every source the box has set up (the skill's local add-on lists them in a
fenced `reground` JSON block) plus the kit's own stores (decisions, decisions log, table, outbox), each with its
freshness or an UNREADABLE line. It rechecks every open call, lists tabled items and unsent drafts, and quotes the
people named per area verbatim with date and source, or prints `no view found`.

The four tests the issue names:
  1. an unreadable source is reported by name, never skipped silently (and freshness shows per source)
  2. a call already answered elsewhere (the decisions log, or a fixture source) is caught and flagged
  3. an area or person with no quote says `no view found` and never gets an invented one
  4. an approved or staged draft is listed and left byte-identical; the run writes nothing, works on read-only dirs,
     and runs no send-capable binary

No tmux, no network: fixtures only, in a mktemp dir with a decoy HOME, FLEET_STATE and FLEET_CONFIG_DIR.
REGROUND_TEST_FLEET: run against an older tree for a red run.
"""
import datetime as dt
import hashlib
import json
import time
import re
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
FLEET = os.environ.get("REGROUND_TEST_FLEET") or str(HERE.parent / "bin" / "fleet")
sys.path.insert(0, str(HERE))
from lane_env import without_lane  # noqa: E402

SKILL = "regrounding-on-every-source-before-recommending"
NOW = dt.datetime.now(dt.timezone.utc)


def iso(delta_hours):
    return (NOW - dt.timedelta(hours=delta_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def tree(*roots):
    out = {}
    for root in roots:
        for p in sorted(Path(root).rglob("*")):
            st = p.lstat()
            out[str(p)] = (stat.S_IMODE(st.st_mode), st.st_mtime_ns,
                           hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
    return out


def jsonl(path, rows):
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows))


class Reground(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="reground-")
        t = cls.t = Path(cls.tmp.name)
        for d in ("home", "state", "config/skills", "src", "stubs"):
            (t / d).mkdir(parents=True)
        cls.stub_log = t / "stub.log"
        # send-capable binaries: if the helper ever runs one, the stub logs it
        for name in ("whosaid", "osascript", "gh", "curl", "tmux"):
            s = t / "stubs" / name
            s.write_text("#!/bin/sh\necho \"%s $*\" >> '%s'\nexit 1\n" % (name, cls.stub_log))
            s.chmod(0o755)
        cls.env = without_lane(os.environ, "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "FLEET_BIN", "FLEET_MESH")
        cls.env.update(HOME=str(t / "home"), FLEET_STATE=str(t / "state"), FLEET_CONFIG_DIR=str(t / "config"),
                       FLEET_SIDE_WATCH_SPAWN="0", FLEET_TMUX_SOCKET="reground-test-%d" % os.getpid(),
                       XDG_CONFIG_HOME=str(t / "home" / ".config"), XDG_STATE_HOME=str(t / "home" / ".local" / "state"))
        cls.env["PATH"] = str(t / "stubs") + os.pathsep + cls.env.get("PATH", "")

        # sources the box "has set up": one fresh file, one stale file, one missing file, one bad file, one failing
        # command, one good command
        jsonl(t / "src" / "notes.jsonl", [
            {"at": iso(2), "who": "reviewer-a", "text": "deploys should wait for the canary to go green", "ref": "note-1",
             "area": "deploys"},
            {"at": iso(30), "who": "reviewer-a", "text": "older deploy note, superseded", "ref": "note-0"},
            {"at": iso(1), "who": "reviewer-c", "text": "for Q8 go with b, we settled it in the room", "answers": "Q8",
             "ref": "note-2"},
            {"at": iso(1), "who": "reviewer-c", "text": "leave the cache size at 64", "answers": "Q11", "ref": "note-3"},
        ])
        jsonl(t / "src" / "old.jsonl", [{"at": iso(200), "who": "reviewer-b", "text": "lunch plans", "ref": "old-1"}])
        (t / "src" / "bad.jsonl").write_text("{not json\n")
        good = t / "src" / "good-cmd.sh"
        good.write_text("#!/bin/sh\necho '{\"at\": \"%s\", \"who\": \"reviewer-d\", \"text\": \"no opinion yet\"}'\n"
                        % iso(3))
        good.chmod(0o755)
        conf = {
            "sources": [
                {"name": "notes-file", "file": str(t / "src" / "notes.jsonl"), "maxAgeHours": 24},
                {"name": "old-file", "file": str(t / "src" / "old.jsonl"), "maxAgeHours": 24},
                {"name": "missing-file", "file": str(t / "src" / "nope.jsonl")},
                {"name": "bad-file", "file": str(t / "src" / "bad.jsonl")},
                {"name": "failing-cmd", "cmd": ["/bin/sh", "-c", "echo boom >&2; exit 4"], "timeout": 10},
                {"name": "good-cmd", "cmd": [str(good)], "timeout": 10},
            ],
            "areas": [
                {"area": "deploys", "people": ["reviewer-a", "reviewer-b"], "match": ["deploy", "canary"]},
                {"area": "pricing", "people": ["reviewer-d"], "match": ["price", "pricing"]},
            ],
        }
        (t / "config" / "skills" / (SKILL + ".local.md")).write_text(
            "# local add-on\n\nWho matters here and what to read.\n\n```reground\n%s\n```\n" % json.dumps(conf, indent=1))

        # decisions: Q3 answered, Q7 open but answered in the log, Q8 open but answered in a source, Q9 plain open,
        # Q10 open with the same question Q3 already answered, Q11 tabled
        st = t / "state"
        jsonl(st / "decisions.jsonl", [
            {"id": "Q3", "at": iso(50), "from": "lane-x", "question": "Ship the widget flag on by default?",
             "status": "answered", "answer": "a: yes", "answeredAt": iso(49), "options": []},
            {"id": "Q7", "at": iso(5), "from": "lane-x", "question": "Rename the queue file?", "status": "open",
             "answer": None, "answeredAt": None, "options": []},
            {"id": "Q8", "at": iso(4), "from": "lane-y", "question": "Pick a or b for the retry count?",
             "status": "open", "answer": None, "answeredAt": None, "options": []},
            {"id": "Q9", "at": iso(3), "from": "lane-y", "question": "Keep the old log format?", "status": "open",
             "answer": None, "answeredAt": None, "options": []},
            {"id": "Q10", "at": iso(2), "from": "lane-z", "question": "ship the widget flag on by default",
             "status": "open", "answer": None, "answeredAt": None, "options": []},
            {"id": "Q11", "at": iso(6), "from": "lane-z", "question": "Revisit the cache size later?",
             "status": "tabled", "answer": None, "answeredAt": None, "options": [],
             "table": {"kind": "call", "owner": "lane-z", "token": "t11", "at": iso(6),
                       "trigger": {"until": iso(-24)}, "reason": "after the next release", "note": None,
                       "next": None, "files": []}},
        ])
        jsonl(st / "decisions-log.jsonl", [
            {"id": "Q3", "at": iso(49), "asker": "lane-x", "verbatim": "a: yes", "by": "DECIDE"},
            {"id": "Q7", "at": iso(1), "asker": "lane-x", "verbatim": "b: keep the name", "by": "DECIDE"},
        ])
        (st / "table").mkdir()
        (st / "table" / ("T" + "a" * 32 + ".json")).write_text(json.dumps({
            "id": "T" + "a" * 32, "kind": "work", "owner": "lane-w", "token": "a" * 32, "at": iso(10),
            "trigger": {"until": iso(-2)}, "reason": "waiting for the review", "note": None,
            "next": "rebase and push", "files": [], "title": "finish the parser", "state": "tabled"}))

        # outbox: one plain draft, one staged and approved draft (the fields a send flow leaves), made through the
        # kit's own add so the ledger is real
        cls.drafts = {"plain": "reground-plain-draft", "approved": "reground-approved-draft",
                      "verified": "reground-verified-approved"}
        for key, did in cls.drafts.items():
            body = t / (key + ".md")
            body.write_text("%s body line\n" % key)
            cls.run_fleet("outbox", "add", did, "--chat", "chat-" + key, "--topic", "t-" + key,
                          "--text-file", str(body), "--from", "lane-q", check=True)
        led = st / "outbox" / "ledger.json"
        d = json.loads(led.read_text())
        d[cls.drafts["approved"]].update(state="staged", stagedAt=iso(1), stagedSha=d[cls.drafts["approved"]]["sha"],
                                         sendPreview={"version": "v-1", "number": 4}, sendSnapshot="snap",
                                         approval="ap-1", sendRevision=2)
        led.write_text(json.dumps(d))
        # approved but not staged: the approval lives only in approvals.jsonl, the way the desk's approve step records it
        cls.run_fleet("outbox", "verify", cls.drafts["verified"], check=True)
        with open(st / "outbox" / "approvals.jsonl", "a") as f:
            f.write(json.dumps({"id": cls.drafts["verified"], "approval": "ap-2", "used": False, "by": "human",
                                "at": iso(0.5)}) + "\n")

    @classmethod
    def tearDownClass(cls):
        for p in [cls.t, *cls.t.rglob("*")]:
            if p.is_dir() and not p.is_symlink():
                p.chmod(0o700)
        cls.tmp.cleanup()

    @classmethod
    def run_fleet(cls, *argv, check=False, env=None):
        p = subprocess.run([FLEET, *argv], env=env or cls.env, capture_output=True, text=True, timeout=120)
        if check and p.returncode:
            raise AssertionError("%s exited %d: %s%s" % (" ".join(argv), p.returncode, p.stdout, p.stderr))
        return p

    def reground(self, *extra):
        p = self.run_fleet("reground", *extra)
        self.assertEqual(p.returncode, 0, "fleet reground exited %d: %s%s" % (p.returncode, p.stdout, p.stderr))
        return p.stdout

    def report(self):
        return json.loads(self.reground("--json"))

    # 1 -------------------------------------------------------------------------------------------------------------
    def test_unreadable_source_named_and_freshness_shown(self):
        r = self.report()
        src = {s["name"]: s for s in r["sources"]}
        for name in ("notes-file", "old-file", "missing-file", "bad-file", "failing-cmd", "good-cmd",
                     "decisions", "decisions-log", "table", "outbox"):
            self.assertIn(name, src, "every source is listed, %s missing" % name)
        for name in ("missing-file", "bad-file", "failing-cmd"):
            self.assertFalse(src[name]["ok"], name)
            self.assertTrue(src[name]["error"], name)
        self.assertIn("exit 4", src["failing-cmd"]["error"])
        for name in ("notes-file", "old-file", "good-cmd"):
            self.assertTrue(src[name]["ok"], name)
            self.assertTrue(src[name]["newest"], name)
        self.assertEqual(src["notes-file"]["items"], 4)
        self.assertFalse(src["notes-file"]["stale"])
        self.assertTrue(src["old-file"]["stale"], "a source past maxAgeHours is marked stale")
        self.assertEqual(sorted(r["unreadable"]), ["bad-file", "failing-cmd", "missing-file"])
        text = self.reground()
        for name in ("missing-file", "bad-file", "failing-cmd"):
            self.assertIn("UNREADABLE %s:" % name, text)
        self.assertIn("STALE", [ln for ln in text.splitlines() if "old-file" in ln][0])

    def test_unreadable_config_is_named(self):
        add = self.t / "config" / "skills" / (SKILL + ".local.md")
        keep = add.read_text()
        try:
            add.write_text("```reground\n{broken\n```\n")
            r = self.report()
            self.assertIn("config", r["unreadable"])
            add.write_text("no block here\n")
            r = self.report()
            self.assertEqual(r["config"]["sources"], 0)
            self.assertIn("decisions", [s["name"] for s in r["sources"]])
        finally:
            add.write_text(keep)

    # 2 -------------------------------------------------------------------------------------------------------------
    def test_call_answered_elsewhere_is_flagged(self):
        r = self.report()
        calls = {c["id"]: c for c in r["openCalls"]}
        self.assertEqual(sorted(calls), ["Q10", "Q7", "Q8", "Q9"], "only open calls are rechecked")
        q7 = calls["Q7"]["elsewhere"]
        self.assertTrue(any(e["where"] == "decisions-log" and e["quote"] == "b: keep the name" for e in q7), q7)
        q8 = calls["Q8"]["elsewhere"]
        self.assertTrue(any(e["where"] == "notes-file" and "go with b" in e["quote"] and e["at"] for e in q8), q8)
        q10 = calls["Q10"]["elsewhere"]
        self.assertTrue(any(e["where"] == "Q3" and e["quote"] == "a: yes" for e in q10), q10)
        self.assertEqual(calls["Q9"]["elsewhere"], [])
        text = self.reground()
        for q in ("Q7", "Q8", "Q10"):
            line = [ln for ln in text.splitlines() if ln.strip().startswith(q + " ")][0]
            self.assertIn("ANSWERED-ELSEWHERE", line)
        self.assertNotIn("ANSWERED-ELSEWHERE", [ln for ln in text.splitlines() if ln.strip().startswith("Q9 ")][0])
        tabled = {x["id"]: x for x in r["tabled"]}
        self.assertEqual(set(tabled), {"Q11", "T" + "a" * 32})
        self.assertEqual(tabled["Q11"]["flag"], "ANSWERED-ELSEWHERE", "a tabled call is rechecked too")
        self.assertTrue(any(e["where"] == "notes-file" and "64" in e["quote"] for e in tabled["Q11"]["elsewhere"]))
        self.assertIsNone(tabled["T" + "a" * 32]["flag"])
        self.assertIn("ANSWERED-ELSEWHERE", [ln for ln in text.splitlines() if ln.strip().startswith("Q11 ")][0])

    # 3 -------------------------------------------------------------------------------------------------------------
    def test_no_view_found_never_invented(self):
        r = self.report()
        views = {(v["area"], v["who"]): v for v in r["views"]}
        a = views[("deploys", "reviewer-a")]
        self.assertEqual(a["quote"], "deploys should wait for the canary to go green", "the newest match, verbatim")
        self.assertEqual(a["source"], "notes-file")
        self.assertTrue(a["at"])
        # reviewer-b only said something off-topic, and reviewer-d nothing about pricing
        for key in (("deploys", "reviewer-b"), ("pricing", "reviewer-d")):
            self.assertIsNone(views[key]["quote"], key)
            self.assertEqual(views[key]["status"], "no view found", key)
        text = self.reground()
        self.assertIn("no view found", [ln for ln in text.splitlines() if "reviewer-d" in ln][0])
        self.assertNotIn("lunch plans", text)
        self.assertNotIn("no opinion yet", text)

    # 4 -------------------------------------------------------------------------------------------------------------
    def test_approved_draft_untouched_and_nothing_written(self):
        roots = (self.t / "state", self.t / "config", self.t / "home")
        before = tree(*roots)
        r = self.report()
        drafts = {d["id"]: d for d in r["drafts"]}
        self.assertEqual(drafts[self.drafts["plain"]]["state"], "drafted")
        va = drafts[self.drafts["verified"]]
        self.assertEqual(va["state"], "verified")
        self.assertTrue(va["handsOff"], "an approval in approvals.jsonl alone makes a draft hands-off")
        self.assertEqual(va["why"], "approved")
        ap = drafts[self.drafts["approved"]]
        self.assertEqual(ap["state"], "staged")
        self.assertTrue(ap["handsOff"], ap)
        self.assertFalse(drafts[self.drafts["plain"]]["handsOff"])
        self.reground()
        self.assertEqual(tree(*roots), before, "fleet reground wrote under state, config or home")
        self.assertFalse(self.stub_log.exists() and self.stub_log.read_text(), "ran a send-capable binary")

    # 5: extendable by config alone ----------------------------------------------------------------------------------
    def with_conf(self, change):
        add = self.t / "config" / "skills" / (SKILL + ".local.md")
        keep = add.read_text()
        conf = json.loads(keep.split("```reground\n", 1)[1].split("\n```", 1)[0])
        change(conf)
        add.write_text("```reground\n%s\n```\n" % json.dumps(conf))
        return lambda: add.write_text(keep)

    def test_made_up_source_added_by_config_alone(self):
        made = self.t / "src" / "made-up.sh"
        made.write_text("#!/bin/sh\n[ -f '%s' ] && exit 7\necho '{\"at\": \"%s\", \"who\": \"reviewer-e\", "
                        "\"text\": \"pricing stays flat this quarter\", \"ref\": \"m-1\"}'\n"
                        % (self.t / "src" / "made-up.fail", iso(1)))
        made.chmod(0o755)

        def change(c):
            c["sources"].append({"name": "made-up-feed", "cmd": [str(made)], "maxAgeHours": 6, "timeout": 10,
                                 "covers": "a feed nobody else has"})
            c["areas"][1]["people"].append("reviewer-e")
        restore = self.with_conf(change)
        try:
            r = self.report()
            src = {s["name"]: s for s in r["sources"]}
            self.assertTrue(src["made-up-feed"]["ok"])
            self.assertEqual(src["made-up-feed"]["covers"], "a feed nobody else has")
            self.assertFalse(src["made-up-feed"]["stale"])
            views = {(v["area"], v["who"]): v for v in r["views"]}
            self.assertEqual(views[("pricing", "reviewer-e")]["quote"], "pricing stays flat this quarter")
            self.assertEqual(views[("pricing", "reviewer-e")]["source"], "made-up-feed")
            listing = self.reground("sources", "--check")
            self.assertIn("made-up-feed", listing)
            self.assertIn("ok", [ln for ln in listing.splitlines() if "made-up-feed" in ln][0])
            (self.t / "src" / "made-up.fail").write_text("x")
            r = self.report()
            src = {s["name"]: s for s in r["sources"]}
            self.assertFalse(src["made-up-feed"]["ok"])
            self.assertIn("exit 7", src["made-up-feed"]["error"])
            self.assertIn("made-up-feed", r["unreadable"])
            self.assertEqual({(v["area"], v["who"]): v for v in r["views"]}[("pricing", "reviewer-e")]["status"],
                             "no view found")
            self.assertIn("UNREADABLE made-up-feed:", self.reground("sources", "--check"))
            line = [ln for ln in self.reground().splitlines() if "reviewer-e" in ln][0]
            self.assertIn("no view found", line)
            self.assertIn("not read: ", line)
            self.assertIn("made-up-feed", line, "a no view found names the sources that could not be read")
        finally:
            (self.t / "src" / "made-up.fail").unlink(missing_ok=True)
            restore()

    def test_builtins_switch_on_and_off(self):
        repo = self.t / "src" / "repo"
        repo.mkdir(exist_ok=True)
        genv = dict(self.env, GIT_AUTHOR_NAME="reviewer-f", GIT_AUTHOR_EMAIL="f@example.invalid",
                    GIT_COMMITTER_NAME="reviewer-f", GIT_COMMITTER_EMAIL="f@example.invalid",
                    GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PATH=os.environ["PATH"])
        for argv in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "deploy: gate on the canary"]):
            subprocess.run(["git", "-C", str(repo), *argv], env=genv, check=True, capture_output=True)

        def change(c):
            c["builtins"] = {"outbox": False, "git": {"repos": [str(repo)]}}
        restore = self.with_conf(change)
        try:
            r = self.report()
            names = [s["name"] for s in r["sources"]]
            self.assertNotIn("outbox", names, "a built-in switched off is not read")
            self.assertEqual(r["drafts"], [])
            self.assertIn("git", names)
            views = {(v["area"], v["who"]): v for v in r["views"]}
            # git items are authored by reviewer-f, who is not configured: no view invented for anyone
            self.assertEqual(views[("deploys", "reviewer-b")]["status"], "no view found")
            src = {s["name"]: s for s in r["sources"]}
            self.assertTrue(src["git"]["ok"], src["git"])
            self.assertEqual(src["git"]["items"], 1)
            listing = self.reground("sources")
            for slot in ("code-host", "tracker", "transcripts", "chat", "email"):
                self.assertIn(slot, listing, "the built-in slot %s is listed" % slot)
                self.assertIn("off", [ln for ln in listing.splitlines() if ln.split()[:1] == [slot]][0])
        finally:
            restore()

    def test_unread_store_is_never_shown_as_empty(self):
        st = self.t / "state"
        keep = {p: p.read_bytes() for p in (st / "decisions.jsonl", st / "outbox" / "ledger.json")}
        try:
            (st / "decisions.jsonl").write_text("garbage{\n")
            (st / "outbox" / "ledger.json").write_text("[not a ledger")
            r = self.report()
            self.assertIn("decisions", r["unreadable"])
            self.assertIn("outbox", r["unreadable"])
            self.assertTrue(r["notRead"]["openCalls"])
            self.assertTrue(r["notRead"]["drafts"])
            text = self.reground()
            self.assertIn("OPEN CALLS: NOT READ", text)
            self.assertIn("DRAFTS: NOT READ", text)
            self.assertNotIn("OPEN CALLS (0)", text)
            self.assertNotIn("DRAFTS (0", text)
            m = re.search(r"SOURCES \((\d+): (\d+) read, (\d+) unreadable\)", text)
            self.assertTrue(m)
            self.assertEqual(int(m.group(1)), int(m.group(2)) + int(m.group(3)))
        finally:
            for p, b in keep.items():
                p.write_bytes(b)
        self.assertIsNone(self.report()["notRead"]["openCalls"])

    def test_works_fails_hangs_and_empty_sources(self):
        src = self.t / "src"
        pids = src / "hang.pids"
        hang = src / "hang.sh"
        hang.write_text("#!/bin/sh\nsleep 60 &\necho $$ $! > '%s'\nwait\n" % pids)
        hang.chmod(0o755)

        def change(c):
            c["sources"] += [
                {"name": "t-works", "cmd": ["sh", "-c", "echo '{\"text\": \"works fine\", \"at\": \"%s\"}'" % iso(1)]},
                {"name": "t-fails", "cmd": ["sh", "-c", "echo boom >&2; exit 5"]},
                {"name": "t-hangs", "cmd": [str(hang)], "timeout": 1},
                {"name": "t-empty", "cmd": ["true"]},
            ]
        restore = self.with_conf(change)
        try:
            t0 = time.monotonic()
            r = self.report()
            took = time.monotonic() - t0
            src_ = {x["name"]: x for x in r["sources"]}
            self.assertTrue(src_["t-works"]["ok"])
            self.assertIn("exit 5", src_["t-fails"]["error"])
            self.assertIn("timed out", src_["t-hangs"]["error"])
            self.assertIn("empty result", src_["t-empty"]["error"], "an empty read is unreadable, never nothing new")
            for n in ("t-fails", "t-hangs", "t-empty"):
                self.assertIn(n, r["unreadable"])
            self.assertLess(took, 20, "a hanging source must not hold the report")
            for pid in pids.read_text().split():  # the shell and its background child: the whole group is gone
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        os.kill(int(pid), 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.1)
                else:
                    self.fail("process %s from the hung source still runs" % pid)
        finally:
            restore()

    def test_people_spellings_lookup_and_failed_lookup(self):
        src = self.t / "src"
        look = src / "lookup.sh"
        look.write_text("#!/bin/sh\n[ -f '%s' ] && { echo down >&2; exit 9; }\n"
                        "echo \"{\\\"at\\\": \\\"%s\\\", \\\"text\\\": \\\"searched for $1: keep prices\\\"}\"\n"
                        % (src / "lookup.fail", iso(30)))
        look.chmod(0o755)

        def change(c):
            c["areas"].append({"area": "billing", "match": ["prices"], "people": [
                {"name": "reviewer-f", "spellings": ["rev f"]},
                {"name": "reviewer-g", "lookup": [str(look), "{query}"]}]})
            c["areas"].append({"area": "orphan-area", "match": ["x"], "people": []})
            c["sources"].append({"name": "spelled", "cmd": ["sh", "-c", "echo '{\"who\": \"Rev F\", \"text\": "
                                 "\"prices go up in spring\", \"at\": \"%s\"}'" % iso(2)]})
        restore = self.with_conf(change)
        try:
            v = {(x["area"], x["who"]): x for x in self.report()["views"]}
            self.assertEqual(v[("billing", "reviewer-f")]["quote"], "prices go up in spring", "a spelling matches")
            g = v[("billing", "reviewer-g")]
            self.assertEqual(g["status"], "quoted")
            self.assertIn("searched for billing prices", g["quote"], "{query} is the area and its match words")
            self.assertEqual(v[("orphan-area", None)]["status"], "no area owner")
            (src / "lookup.fail").write_text("x")
            g = {(x["area"], x["who"]): x for x in self.report()["views"]}[("billing", "reviewer-g")]
            self.assertEqual(g["status"], "lookup failed", "a failed lookup is never read as no view found")
            self.assertIn("exit 9", g["error"])
            line = [ln for ln in self.reground().splitlines() if "billing / reviewer-g" in ln][0]
            self.assertIn("lookup failed", line)
            self.assertNotIn("no view found", line)
        finally:
            restore()

    def test_call_citing_a_closed_call_is_flagged(self):
        r = self.report()
        q9 = {c["id"]: c for c in r["openCalls"]}["Q9"]
        self.assertIsNone(q9["flag"])
        st = self.t / "state"
        keep = (st / "decisions.jsonl").read_bytes()
        try:
            with open(st / "decisions.jsonl", "a") as f:
                f.write(json.dumps({"id": "Q12", "at": iso(1), "from": "lane-w", "status": "open",
                                    "question": "Once Q3 lands, rename the flag?"}) + "\n")
            q12 = {c["id"]: c for c in self.report()["openCalls"]}["Q12"]
            self.assertEqual(q12["flag"], "CITES-CLOSED")
            self.assertTrue(any(e["where"] == "Q3" and "answered" in e["how"] for e in q12["elsewhere"]))
        finally:
            (st / "decisions.jsonl").write_bytes(keep)

    def test_check_quote_rematches_against_the_source(self):
        p = self.run_fleet("reground", "check-quote", "notes-file", "leave the cache   size at 64")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("FOUND notes-file", p.stdout)
        self.assertIn("note-3", p.stdout)
        p = self.run_fleet("reground", "check-quote", "notes-file", "leave the cache size at 128")
        self.assertEqual(p.returncode, 1)
        self.assertIn("NOT FOUND", p.stdout)
        p = self.run_fleet("reground", "check-quote", "failing-cmd", "anything")
        self.assertEqual(p.returncode, 3)
        self.assertIn("UNREADABLE failing-cmd", p.stdout)
        self.assertEqual(self.run_fleet("reground", "check-quote", "no-such", "x").returncode, 2)

    def test_code_review_is_its_own_slot(self):
        listing = self.reground("sources")
        cr = [ln for ln in listing.splitlines() if ln.startswith("code-review ")]
        self.assertEqual(len(cr), 1)
        self.assertIn("review comments", cr[0])

    GH_READER = r"""#!/bin/sh
echo "$*" >> '%(log)s'
[ "$1 $2" = "pr list" ] || { echo "stub gh: only pr list is allowed here" >&2; exit 1; }
[ -f '%(noauth)s' ] && { echo "To get started with GitHub CLI, please run:  gh auth login" >&2; exit 4; }
case "$*" in
  *"-R owner-x/repo-a"*) cat <<'EOF'
[{"number": 41, "title": "Move deploys behind the canary", "author": {"login": "reviewer-z"},
  "updatedAt": "%(at1)s", "url": "https://example.invalid/owner-x/repo-a/pull/41", "isDraft": false,
  "reviewDecision": "CHANGES_REQUESTED",
  "latestReviews": [{"author": {"login": "reviewer-b"}, "state": "CHANGES_REQUESTED", "submittedAt": "%(at2)s",
                     "body": "hold the deploy until the canary has a day of data"}],
  "statusCheckRollup": [{"conclusion": "FAILURE"}, {"conclusion": "SUCCESS"}]}]
EOF
  ;;
  *) echo "[]" ;;
esac
"""

    def test_code_host_reads_prs_reviews_and_checks_through_gh(self):
        stubs, st = self.t / "stubs", self.t / "state"
        gh, log, noauth = stubs / "gh", self.t / "gh-reader.log", self.t / "gh.noauth"
        keep_gh = gh.read_text()
        gh.write_text(self.GH_READER % {"log": log, "noauth": noauth, "at1": iso(5), "at2": iso(3)})
        (st / "watch.json").write_text(json.dumps({"prSweep": {"repos": ["owner-x/repo-b"]}}))

        def change(c):
            c.setdefault("builtins", {})["code-host"] = {"repos": ["owner-x/repo-a"]}
        restore = self.with_conf(change)
        try:
            r = self.report()
            src = {x["name"]: x for x in r["sources"]}["code-host"]
            self.assertTrue(src["ok"], src)
            self.assertEqual(src["items"], 2, "one PR line and one review line")
            self.assertTrue(src["newest"] and not src["stale"], "freshness is shown")
            calls = log.read_text().splitlines()
            self.assertEqual(len(calls), 2, calls)
            self.assertTrue(all(c.startswith("pr list -R ") for c in calls), "only gh pr list runs")
            self.assertEqual(sorted(c.split()[3] for c in calls), ["owner-x/repo-a", "owner-x/repo-b"],
                             "the config's repos and watch.json prSweep.repos")
            v = {(x["area"], x["who"]): x for x in r["views"]}[("deploys", "reviewer-b")]
            self.assertEqual(v["source"], "code-host")
            self.assertIn("hold the deploy until the canary", v["quote"])
            self.assertEqual(v["quote"], "hold the deploy until the canary has a day of data", "verbatim review text")
            self.assertEqual(v["ref"], "owner-x/repo-a#41 changes_requested")
            text = self.reground()
            self.assertIn("PULL REQUESTS (1 open)", text)
            pr = [ln for ln in text.splitlines() if "owner-x/repo-a#41:" in ln][0]
            self.assertIn("review changes_requested", pr)
            self.assertIn("checks 1 failing", pr)
            p = self.run_fleet("reground", "check-quote", "code-host", "hold the deploy until the canary")
            self.assertEqual(p.returncode, 0, p.stdout)
            noauth.write_text("x")
            r = self.report()
            src = {x["name"]: x for x in r["sources"]}["code-host"]
            self.assertFalse(src["ok"])
            self.assertIn("fleet auth ask", src["error"], "a missing token points to AUTH, never a sign-in")
            self.assertIn("code-host", r["unreadable"])
            self.assertIn("PULL REQUESTS: NOT READ", self.reground())
            self.assertNotIn("auth login", log.read_text().replace("pr list", ""))
        finally:
            restore()
            gh.write_text(keep_gh)
            (st / "watch.json").unlink()
            if noauth.exists():
                noauth.unlink()

    def test_code_host_off_without_gh_or_repos(self):
        out = json.loads(self.reground("sources", "--json"))
        ch = {x["name"]: x for x in out["sources"]}["code-host"]
        self.assertFalse(ch["on"])
        self.assertIn("no repo named", ch["off"])
        if os.path.exists("/usr/bin/gh") or os.path.exists("/bin/gh"):
            self.skipTest("this machine has gh in /usr/bin, so PATH can't hide it")
        nogh = self.t / "nogh"
        nogh.mkdir(exist_ok=True)
        if not (nogh / "python3").exists():
            (nogh / "python3").symlink_to(sys.executable)
        env = dict(self.env, PATH=str(nogh) + os.pathsep + "/usr/bin:/bin")

        def change(c):
            c.setdefault("builtins", {})["code-host"] = {"repos": ["owner-x/repo-a"]}
        restore = self.with_conf(change)
        try:
            p = self.run_fleet("reground", "sources", "--json", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            ch = {x["name"]: x for x in json.loads(p.stdout)["sources"]}["code-host"]
            self.assertFalse(ch["on"])
            self.assertEqual(ch["off"], "gh is not on PATH")
        finally:
            restore()

    def test_desk_roles_point_at_the_skill(self):
        for f in ("decide.md", "decide.codex.toml", "route.md", "route.codex.toml"):
            text = (HERE.parent / "roles" / f).read_text()
            self.assertIn("`fleet reground`", text, f)
            self.assertIn("skill `%s` (`fleet:%s` in Claude Code)" % (SKILL, SKILL), text, f)

    def test_shipped_example_parses(self):
        add = self.t / "config" / "skills" / (SKILL + ".local.md")
        keep = add.read_text()
        add.write_text((HERE.parent / "skills" / SKILL / "example.local.md").read_text())
        try:
            out = json.loads(self.reground("sources", "--json"))
        finally:
            add.write_text(keep)
        self.assertIsNone(out["config"]["error"])
        on = {s["name"] for s in out["sources"] if s["on"]}
        self.assertTrue({"git", "chat", "outbox", "team-notes", "ticket-feed"} <= on, on)
        self.assertEqual(out["config"]["areas"], 2)
        self.assertEqual(out["config"]["problems"], [])

    def test_works_on_read_only_dirs(self):
        roots = (self.t / "state", self.t / "config")
        before = tree(*roots)
        dirs = {p: stat.S_IMODE(p.stat().st_mode) for root in roots for p in [root, *root.rglob("*")] if p.is_dir()}
        for p in dirs:
            p.chmod(0o500)
        try:
            r = self.report()
        finally:
            for p, mode in dirs.items():
                p.chmod(mode)
        self.assertIn(self.drafts["approved"], {d["id"] for d in r["drafts"]})
        self.assertEqual(sorted(c["id"] for c in r["openCalls"]), ["Q10", "Q7", "Q8", "Q9"])
        self.assertEqual(tree(*roots), before)

    # #838 ----------------------------------------------------------------------------------------------------------
    def topic_conf(self):
        src = self.t / "src"
        jsonl(src / "topic.jsonl", [
            {"at": iso(1), "who": "reviewer-h", "text": "the rollout dashboard looked fine on tuesday", "ref": "t-1"},
            {"at": iso(20), "who": "reviewer-h", "text": "keep the canary step before every rollout to prod",
             "ref": "t-2"},
            {"at": iso(2), "who": "reviewer-i", "text": "rollout notes moved to the wiki", "ref": "t-3"},
        ])
        look = src / "topic-lookup.sh"
        look.write_text("#!/bin/sh\necho \"{\\\"at\\\": \\\"%s\\\", \\\"text\\\": \\\"searched for $1\\\"}\"\n" % iso(30))
        look.chmod(0o755)

        def change(c):
            c["sources"].append({"name": "topic-notes", "file": str(src / "topic.jsonl")})
            c["areas"].append({"area": "rollouts", "match": ["rollout"], "people": [
                "reviewer-h", "reviewer-i", {"name": "reviewer-j", "lookup": [str(look), "{query}"]}]})
        return self.with_conf(change)

    def test_838_plain_report_says_newest_not_views(self):
        restore = self.topic_conf()
        try:
            text = self.reground()
        finally:
            restore()
        heads = [ln for ln in text.splitlines() if ln and not ln.startswith(" ")]
        self.assertTrue(any(ln.startswith("NEWEST") for ln in heads), heads)
        self.assertFalse(any(ln.startswith("VIEWS") for ln in heads), "the newest area item is not a view")
        self.assertIn("not a view", [ln for ln in heads if ln.startswith("NEWEST")][0])

    def test_838_topic_quotes_only_an_item_on_the_question(self):
        restore = self.topic_conf()
        try:
            p = self.run_fleet("reground", "--topic", "canary step", "--json")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            r = json.loads(p.stdout)
            text = self.reground("--topic", "canary step")
        finally:
            restore()
        self.assertEqual(r["topic"], "canary step")
        self.assertEqual(r["viewsKind"], "topic")
        self.assertEqual(self.report()["viewsKind"], "newest", "--json without --topic says its rows are not views")
        v = {(x["area"], x["who"]): x for x in r["views"]}
        h = v[("rollouts", "reviewer-h")]
        self.assertEqual(h["quote"], "keep the canary step before every rollout to prod",
                         "the older item on the question, not the newest area item")
        self.assertEqual(sorted(h["matched"]), ["canary", "step"])
        self.assertEqual(v[("rollouts", "reviewer-i")]["status"], "no view found",
                         "an owner whose items are off the question gets no view, never their newest item")
        self.assertIsNone(v[("rollouts", "reviewer-i")]["quote"])
        self.assertIn("searched for canary step", v[("rollouts", "reviewer-j")]["quote"] or "",
                      "a lookup's {query} is the topic")
        self.assertIn('VIEWS ON "canary step"', text)
        self.assertNotIn("rollout notes moved", text)
        self.assertNotIn("dashboard looked fine", text)

    def test_838_skill_step_5_searches_by_topic(self):
        skill = (Path(FLEET).resolve().parent.parent / "skills" / SKILL / "SKILL.md").read_text()
        self.assertIn("--topic", skill)
        self.assertIn("**NEWEST**", skill)
        self.assertNotIn("**VIEWS**", skill)

    # #839 ----------------------------------------------------------------------------------------------------------
    def test_839_check_quote_takes_a_clipped_quote(self):
        long_text = "keep the retry budget at three " + " ".join("word%d" % i for i in range(80))
        jsonl(self.t / "src" / "long.jsonl", [{"at": iso(1), "who": "reviewer-k", "text": long_text, "ref": "l-1"}])

        def change(c):
            c["sources"].append({"name": "long-file", "file": str(self.t / "src" / "long.jsonl")})
            c["areas"].append({"area": "retries", "match": ["retry"], "people": ["reviewer-k"]})
        restore = self.with_conf(change)
        try:
            q = {(x["area"], x["who"]): x for x in self.report()["views"]}[("retries", "reviewer-k")]["quote"]
            self.assertTrue(q.endswith("...") and len(long_text) > 300, "the report clipped it")
            p = self.run_fleet("reground", "check-quote", "long-file", q)
            self.assertEqual(p.returncode, 0, "a quote copied from the report must re-match: " + p.stdout)
            self.assertIn("FOUND long-file", p.stdout)
            p = self.run_fleet("reground", "check-quote", "long-file", long_text[:120] + "\u2026")
            self.assertEqual(p.returncode, 0, "a U+2026 ellipsis is clipped too: " + p.stdout)
            p = self.run_fleet("reground", "check-quote", "long-file", "keep the retry budget at nine...")
            self.assertEqual(p.returncode, 1, "the kept part must still be in the source")
            p = self.run_fleet("reground", "check-quote", "long-file", "...")
            self.assertEqual(p.returncode, 1, "a bare ellipsis never matches")
        finally:
            restore()

    # #840 ----------------------------------------------------------------------------------------------------------
    def test_840_unknown_keys_warn_with_the_known_ones(self):
        def change(c):
            c["people"] = ["reviewer-a"]
            c["sources"][0]["timeoutSeconds"] = 60
            c["areas"][0]["owners"] = ["x"]
            c["areas"][1]["people"] = [{"name": "reviewer-d", "timeouts": 5}]
            c["builtins"] = {"chats": {"cmd": ["x"]}, "git": {"repo": ["/x"]}}
        restore = self.with_conf(change)
        try:
            r = self.report()
            text = self.reground()
            listing = self.reground("sources")
        finally:
            restore()
        probs = r["config"]["problems"]
        for key, known in (("people", "areas"), ("timeoutSeconds", "timeout"), ("owners", "people"),
                           ("timeouts", "spellings"), ("chats", "chat"), ("repo", "repos")):
            hit = [x for x in probs if "'%s'" % key in x]
            self.assertTrue(hit, "no warning for %s: %s" % (key, probs))
            self.assertIn(known, hit[0], "the warning names the known keys")
            self.assertIn("'%s'" % key, text)
            self.assertIn("'%s'" % key, listing, "fleet reground sources shows the warnings too")

    def test_840_block_with_only_unknown_keys_is_not_called_missing(self):
        add = self.t / "config" / "skills" / (SKILL + ".local.md")
        keep = add.read_text()
        try:
            add.write_text("```reground\n{\"people\": [\"reviewer-a\"]}\n```\n")
            text = self.reground()
        finally:
            add.write_text(keep)
        self.assertNotIn("no reground block", text)
        self.assertIn("'people'", text)


if __name__ == "__main__":
    unittest.main()
