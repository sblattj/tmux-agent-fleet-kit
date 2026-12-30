"""Issue #1204: `fleet tick`, its hooks job and keep-warm no longer read every lane ever launched, and still say and do the
same.

Flat    the files opened and folders listed (counted, not timed) are the same with 4 parked and closed lanes of each kind
        and with 16. On v1.0.52 they grow with each lane.
Same    on a fleet that holds every kind of lane, what a run that kept things says is what a run that reads everything
        says: on the first run, on the next one, and after each file a parked lane has was changed.
Odd     files that don't open, a link to itself, damaged bytes, odd ids: the answer is what a run that keeps nothing gives.
Finder  the folder lookup gives glob's answer.

READS_KIT=DIR runs another kit's bin and lib over the same fleets (how old and new code were compared).
Private state dir, home and tmux socket. Run: python3 -m unittest test/test_tick_reads.py
"""
import collections
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import compact_loop_box  # noqa: E402
from compact_loop_box import Box, iso  # noqa: E402

KIT = os.environ.get("READS_KIT") or os.path.dirname(HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))
import fleet_tick_cache  # noqa: E402

compact_loop_box.LC = os.path.join(KIT, "bin", "fleet-lifecycle")
FIX = os.path.join(HERE, "fixtures", "lifecycle")
NOW = 1798500000  # FLEET_NOW: ages are the same in each run
DEAD = 4200000  # pids from here on are above what macOS and Linux give out
GOALS = ("achieved", "active", "stopped", "none")


def sid(n):
    return str(uuid.UUID(int=n + (0xabc << 100)))


class Fleet(Box):
    """One made-up fleet. Lanes named p-* are parked, d-* closed, l-* live."""

    def __init__(self):
        super().__init__()
        self.n = 0
        self.home = os.path.join(self.root, "claude")
        self.env.update(FLEET_NOW=str(NOW), FLEET_COST_MODE="off", FLEET_TICK_NO_MESH_SCAN="1",
                        FLEET_TICK_HOOKS_SEND="/usr/bin/true", FLEET_GOAL_REARM_SPAWN="0", FLEET_WAKE_SPAWN="0")
        for d in ("claude/sessions", "codex/sessions/2026/12/01", "state/goal-wait", "state/idle-compact", "state/acp"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        with open(self.roles, "w") as f:
            f.write('[idle_park]\ninbox = "15m"\n[wake]\ninbox = "cron:15m"\nauth = "expiry"\n[keep_warm]\nworker = "50m"\n')
        self.json("claude/.claude.json", {"oauthAccount": {"accountUuid": "acct-now", "organizationUuid": "org-now"}})
        db = sqlite3.connect(os.path.join(self.root, "codex", "goals_1.sqlite"))
        db.execute("create table thread_goals(thread_id text, status text, updated_at_ms integer)")
        db.commit()
        db.close()

    def json(self, rel, doc):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(doc, f)
        return p

    def row(self, name, cli, s, status="parked", **kv):
        r = self.roster()
        r[name] = dict({"name": name, "cli": cli, "role": "worker", "mode": "goal", "pane": None, "session_id": s,
                        "port": None, "dir": self.work, "model": "m", "pid": None, "status": status,
                        "at": "2026-12-01T00:00:00Z"}, **kv)
        if status == "done":
            r[name].setdefault("retiredAt", "2026-12-02T00:00:00Z")
        self.put_roster(r)

    def talk(self, s, goal, folder="slug", owner="acct-now"):
        d = os.path.join(self.home, "projects", folder)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(FIX, "claude-%s.jsonl" % goal)) as f:
            text = f.read()
        p = os.path.join(d, s + ".jsonl")
        with open(p, "w") as f:
            f.write(text.rstrip("\n") + "\n" + json.dumps({"type": "session-owner", "accountUuid": owner,
                                                             "organizationUuid": "org-now"}) + "\n")
        return p

    def mail(self, name, unread=1, read=1, at=NOW - 600):
        with open(os.path.join(self.state, "inbox", name + ".jsonl"), "w") as f:
            for i in range(read + unread):
                f.write(json.dumps({"id": "%s-%d" % (name, i), "from": "ROUTE", "to": name, "at": iso(at), "text": "x"}) + "\n")
        with open(os.path.join(self.state, "inbox", name + ".cursor"), "w") as f:
            f.write(str(read))

    def wait(self, name, calls=("D1",), **kv):
        g = self.json("work/%s.goal.json" % name, {"goal": "x", "openCalls": [
            {"id": "R1", "on": "ROUTE", "status": "open", "question": "GO", "at": iso(NOW - 9000)}]})
        os.utime(g, (NOW - 9000, NOW - 9000))
        self.json("state/goal-wait/%s.json" % name, dict({"lane": name, "goal": g, "goalMtime": os.path.getmtime(g),
                                                           "calls": list(calls), "at": iso(NOW - 9000)}, **kv))
        return g

    def add(self, cli, goal, status, name=None, **kv):
        self.n += 1
        n, s = self.n, sid(self.n)
        name = name or "%s-%s-%s-%d" % (status[0], cli, goal, n)
        if cli == "claude":
            self.talk(s, goal, "slug%d" % (n % 5))
        elif cli == "codex":
            db = sqlite3.connect(os.path.join(self.root, "codex", "goals_1.sqlite"))
            if goal != "none":
                db.execute("insert into thread_goals values(?,?,?)", (s, {"achieved": "complete", "stopped": "paused"}.get(goal, goal),
                                                                       (NOW - 7200) * 1000))
            db.commit()
            db.close()
            open(os.path.join(self.root, "codex", "sessions", "2026", "12", "01", "rollout-2026-12-01T00-00-00-%s.jsonl" % s), "w").close()
        elif cli == "kiro":
            d = os.path.join(self.root, "kiro", "sessions", "h%d" % (n % 5), s)
            os.makedirs(d)
            shutil.copy(os.path.join(FIX, "kiro-%s.jsonl" % ("none" if goal == "none" else "goal-" + {"stopped": "failed"}.get(goal, goal))),
                        os.path.join(d, "messages.jsonl"))
            with open(os.path.join(FIX, "kiro-session.json")) as f, open(os.path.join(d, "session.json"), "w") as o:
                o.write(f.read().replace("sess_KSID", s))
        elif cli == "agy":
            d = os.path.join(self.root, "agy", "antigravity-cli", "brain", s, ".system_generated", "logs")
            os.makedirs(d)
            shutil.copy(os.path.join(FIX, "agy-%s.jsonl" % ("none" if goal == "none" else "goal-" + {"stopped": "cancelled"}.get(goal, goal))),
                        os.path.join(d, "transcript_full.jsonl"))
        self.mail(name, unread=n % 2)
        self.row(name, cli, s, status, **kv)
        return name

    def many(self, each):
        """EACH parked and closed lanes of each kind."""
        for cli in ("claude", "codex", "kiro", "agy"):
            for i in range(each):
                self.add(cli, GOALS[i % 4], "parked" if i % 4 else "done")
        for i in range(each):
            self.wait(self.add("claude", "active", "parked"))
            self.json("state/idle-compact/%s.json" % self.add("claude", "none", "parked"),
                      {"session_id": sid(self.n), "lastActive": 1, "quiet": 2})
            self.json("claude/sessions/%d.json" % (DEAD + i), {"pid": DEAD + i, "sessionId": sid(self.n), "status": "idle",
                                                                  "statusUpdatedAt": (NOW - 5000) * 1000})

    def settle(self):
        """Until the files here are old enough to be kept (fleet_tick_cache.FRESH)."""
        newest = max(max(os.stat(p).st_ctime, os.stat(p).st_mtime) for p in glob.glob(self.root + "/**", recursive=True)
                     if os.path.exists(p) and "tick-cache" not in p)
        while time.time() <= newest + fleet_tick_cache.FRESH + 0.05:
            time.sleep(0.05)

    def counted(self, log, **env):
        return dict({"PATH": os.path.join(HERE, "stubs", "readcount") + os.pathsep + self.env["PATH"],
                     "READCOUNT_PY": sys.executable, "READCOUNT_LOG": log}, **env)

    def lib(self, name, *args, **env):
        p = subprocess.run([sys.executable if "PATH" not in env else "python3", os.path.join(KIT, "lib", name + ".py")] + list(args),
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout + p.stderr

    def keep_warm(self, **env):
        return self.lib("fleet_keep_warm", "tick", **env)


class Case(unittest.TestCase):
    def fleet(self):
        f = Fleet()
        self.addCleanup(f.close)
        return f

    def ok(self, got):
        self.assertEqual(got[0], 0, got[1])
        self.assertNotIn("Traceback", got[1])
        self.assertNotIn("WARN tick", got[1])
        return got[1]


class Flat(Case):
    def reads(self, f, *cmd):
        """{what: how often} below the fleet's own folder, in a run that follows one like it."""
        log = os.path.join(f.root, "reads.log")
        env = f.counted(log)
        run = (lambda: f.keep_warm(**env)) if cmd == ("keep-warm",) else (lambda: f.run(*cmd, **env))
        self.ok(run())
        f.settle()
        self.ok(run())
        os.remove(log)
        self.ok(run())
        got = collections.Counter()
        with open(log, errors="replace") as fh:
            for ln in fh:
                event, _, path = ln.rstrip("\n").partition("\t")
                if path.startswith(f.root):
                    got["%s %s" % ("open" if event == "open" else "list", "/".join(path[len(f.root):].split("/")[1:3]))] += 1
        self.assertGreater(sum(got.values()), 3, "the count sees the run's reads")
        return got

    def test_more_parked_lanes_cost_no_more_reads(self):
        got = {}
        for each in (4, 16):
            f = self.fleet()
            f.many(each)
            for g in GOALS:
                f.add("claude", g, "live")
            f.add("claude", "none", "parked", "INBOX", role="inbox", idleParked=True)
            for cmd in (("tick", "--hooks-only"), ("tick",), ("tick", "--json"), ("keep-warm",)):
                got.setdefault(cmd, []).append(self.reads(f, *cmd))
        for cmd, (few, lots) in got.items():
            with self.subTest(" ".join(cmd)):
                self.assertEqual(dict(few), dict(lots))


class Same(Case):
    """Every kind of lane the three jobs look at."""

    def every(self):
        f = self.fleet()
        for cli in ("claude", "codex", "kiro", "agy"):
            for g in GOALS:
                f.add(cli, g, "parked")
                f.add(cli, g, "done")
                f.add(cli, g, "live")
        for g in GOALS:  # a real pane: what can be parked, and a row that says parked over a lane that runs
            for status in ("live", "parked"):
                n = f.add("claude", g, status, "pane-%s-%s" % (status, g))
                row = f.roster()[n]
                f.lane(n, "claude", row["session_id"], status=status)
        f.add("claude", "achieved", "done", "closed-not-retired", retiredAt=None)
        f.add("claude", "none", "parked", "INBOX", role="inbox", idleParked=True)
        f.add("claude", "none", "parked", "AUTH", role="auth")
        f.add("claude", "none", "parked", "OLD-DESK", role="orchestrator")
        two = f.add("claude", "active", "parked", "in-two-folders")
        f.talk(f.roster()[two]["session_id"], "achieved", "another")
        for i, (status, goal) in enumerate((("parked", "active"), ("live", "active"), ("done", "active"), ("parked", "stopped"))):
            f.wait(f.add("claude", goal, status, "waits-%d" % i), ("D%d" % (i + 1),))
        os.utime(f.wait(f.add("claude", "active", "parked", "goal-edited")), (NOW - 5000, NOW - 5000))
        f.wait(f.add("claude", "active", "parked", "pr-waits"), prLoop="a/b#1")
        f.wait(f.add("claude", "active", "parked", "pr-merged"), prLoop="a/b#2")
        self.loops(f, "waiting-on-us", "merged")
        for i, (status, owner) in enumerate((("parked", "acct-other"), ("parked", "acct-other"), ("live", "acct-other"))):
            n = f.add("claude", "none", status, "other-account-%d" % i)
            f.talk(f.roster()[n]["session_id"], "none", "slug%d" % (f.n % 5), owner)
            f.mail(n, unread=i)
        for i, pid in enumerate((DEAD + 1, os.getpid())):  # a crashed Claude's file, and one whose process is there
            n = f.add("claude", "none", "parked", "session-file-%d" % i)
            f.json("claude/sessions/%d.json" % pid, {"pid": pid, "sessionId": f.roster()[n]["session_id"], "status": "idle",
                                                     "statusUpdatedAt": (NOW - 700) * 1000})
        n = f.add("claude", "none", "parked", "compacted")
        s = f.roster()[n]["session_id"]
        f.json("claude/sessions/%d.json" % (DEAD + 2), {"pid": DEAD + 2, "sessionId": s, "status": "idle", "statusUpdatedAt": (NOW - 100) * 1000})
        f.json("state/idle-compact/compacted.json", {"session_id": s, "lastActive": NOW - 90000, "quiet": NOW + 5e8})
        f.oc_lane("oc-live", [], status="live")
        f.oc_lane("oc-parked", [], status="parked")
        f.oc.session = lambda s: {"id": s, "directory": f.work, "title": "work", "metadata": None,
                                  "time": {"created": 1, "updated": (NOW - 300) * 1000}}
        f.mail("oc-parked", unread=2)
        for i, pid in enumerate((DEAD + 1, os.getpid())):
            n = f.add("claude", "none", "parked", "acp-%d" % i, transport="acp")
            os.utime(f.json("state/acp/%s.status.json" % n, {"hostPid": pid, "turn": "idle"}), (NOW - 50, NOW - 50))
        f.row("no-transcript", "claude", sid(9001))
        f.row("no-session", "claude", None)
        f.row("no-codex-store", "codex", sid(9002))
        f.row("odd-cli", "other", "x")
        self.calls(f, "D1", "D2", dropped=("D4",))
        f.settle()
        return f

    def loops(self, f, *states):
        f.json("state/pr-loops.json", {"loops": {"a/b#%d" % (i + 1): {"state": s} for i, s in enumerate(states)}})

    def calls(self, f, *closed, dropped=()):
        with open(os.path.join(f.state, "decisions.jsonl"), "w") as fh:
            for i in range(1, 5):
                row = {"id": "D%d" % i, "from": "waits-%d" % (i - 1), "at": iso(NOW - 9000), "question": "q", "status": "open"}
                if row["id"] in closed:
                    row.update(status="overtaken", overtakenBy="DECIDE", overtakenReason="gone", overtakenAt=iso(NOW - 100))
                elif row["id"] in dropped:
                    row.update(status="table-dropped")
                fh.write(json.dumps(row) + "\n")

    def fresh(self, f, *cmd):
        """The same command by a run that kept nothing, leaving what was kept as it is."""
        kept, aside = os.path.join(f.state, "tick-cache"), os.path.join(f.root, "aside")
        if os.path.isdir(kept):
            os.rename(kept, aside)
        try:
            return self.ok(f.run(*cmd, FLEET_TICK_READONLY="1"))
        finally:
            shutil.rmtree(kept, ignore_errors=True)
            if os.path.isdir(aside):
                os.rename(aside, kept)

    def agree(self, f, why):
        rows = {r["name"]: r for r in json.loads(self.fresh(f, "all-facts"))}  # reads every file, as pause does
        for r in rows.values():
            for k in ("shell", "goalWait", "session_id"):
                r.pop(k, None)
        text = self.fresh(f, "tick")
        for turn in ("first", "next"):
            p = f.run("tick", "--json", FLEET_TICK_READONLY="1")
            got = {r["name"]: {k: v for k, v in r.items() if k != "session_id"} for r in json.loads(p[1][p[1].index("["):])}
            for n in sorted(set(rows) | set(got)):
                want, have = rows.get(n) or {}, got.get(n) or {}
                self.assertEqual({k: want.get(k) for k in have if k in want}, {k: have[k] for k in have if k in want},
                                 "%s, %s run: %s" % (why, turn, n))
            self.assertEqual(self.ok(f.run("tick", FLEET_TICK_READONLY="1")), text, "%s, %s run" % (why, turn))
        return rows, text

    def test_a_kept_answer_is_a_fresh_answer(self):
        f = self.every()
        self.ok(f.run("tick", "--hooks-only"))
        self.ok(f.run("tick", "--json"))  # these two keep what they read
        self.assertTrue(os.path.getsize(os.path.join(f.state, "tick-cache", "lanes.json")))
        rows, text = self.agree(f, "nothing changed")
        # the fleet holds what it is meant to hold
        self.assertEqual({r["goalState"] for r in rows.values() if r["status"] == "parked"}, set(GOALS))
        self.assertEqual(rows["pane-parked-active"]["paneAlive"], True)
        for word in ("OVERTAKEN waits-0", "OVERTAKEN waits-1", "TABLE DROPPED waits-3", "OVERTAKEN pr-waits", "WARN account other-account-1:", "retired lane(s) hidden",
                     "forget"):
            self.assertIn(word, text)
        # and now each kind of file changes under a parked lane
        name = {n.rsplit("-", 1)[0]: n for n in f.roster()}
        s = {n: e.get("session_id") for n, e in f.roster().items() if isinstance(e, dict)}
        p = f.talk(s[name["p-claude-active"]], "achieved", "slug%d" % (int(name["p-claude-active"].rsplit("-", 1)[1]) % 5))
        rows, _ = self.agree(f, "a transcript went on")
        self.assertEqual(rows[name["p-claude-active"]]["goalState"], "achieved")
        with open(p) as fh:
            text = fh.read()
        was = os.stat(p)
        f.settle()
        self.ok(f.run("tick", "--json"))
        with open(p, "w") as fh:  # the same size and the same mtime, other text
            fh.write(text.replace('"met":true', '"met":null').replace('"met": true', '"met": null'))
        os.utime(p, ns=(was.st_atime_ns, was.st_mtime_ns))
        self.assertEqual(os.stat(p).st_size, was.st_size)
        rows, _ = self.agree(f, "same size, same mtime")
        self.assertNotEqual(rows[name["p-claude-active"]]["goalState"], "achieved")
        os.remove(p)
        self.agree(f, "a transcript went away")
        f.talk(sid(9001), "achieved", "brand-new-folder")
        rows, _ = self.agree(f, "a transcript came")
        self.assertEqual(rows["no-transcript"]["goalState"], "achieved")
        f.mail(name["p-kiro-active"], unread=3)
        rows, _ = self.agree(f, "mail came")
        self.assertEqual(rows[name["p-kiro-active"]]["unread"], 3)
        self.loops(f, "merged", "waiting-on-them")
        self.calls(f, "D1")
        os.utime(os.path.join(f.work, "waits-0.goal.json"), (NOW - 5000, NOW - 5000))
        _, text = self.agree(f, "waits ended")
        self.assertNotIn("OVERTAKEN waits-", text)
        self.assertNotIn("OVERTAKEN goal-edited", text)
        self.assertNotIn("TABLE DROPPED", text)
        self.assertNotIn("OVERTAKEN pr-waits", text)
        self.assertIn("OVERTAKEN pr-merged", text)  # its loop waits again, and its call was overtaken
        db = sqlite3.connect(os.path.join(f.root, "codex", "goals_1.sqlite"))
        db.execute("update thread_goals set status='complete' where thread_id=?", (s[name["p-codex-active"]],))
        db.commit()
        db.close()
        rows, _ = self.agree(f, "a Codex goal was met")
        self.assertEqual(rows[name["p-codex-active"]]["goalState"], "achieved")
        r = f.roster()
        r[name["p-claude-stopped"]].update(status="live")
        r[name["l-claude-stopped"]].update(status="parked")
        r[name["p-claude-none"]].update(session_id=s[name["p-claude-achieved"]])
        f.put_roster(r)
        self.agree(f, "rows changed")
        f.settle()
        self.ok(f.run("tick", "--json"))
        self.agree(f, "kept again")

    def test_a_damaged_or_missing_store_only_costs_a_read(self):
        f = self.every()
        self.ok(f.run("tick", "--json"))
        for text in ("", "[]", "{", '{"goal p-claude-achieved-1": 7}'):
            for p in glob.glob(os.path.join(f.state, "tick-cache", "*.json")):
                with open(p, "w") as fh:
                    fh.write(text)
            self.agree(f, "store %r" % text)

    def test_a_damaged_row_stops_no_run(self):
        f = self.every()
        self.ok(f.run("tick", "--hooks-only"))  # the wakes that are due go out here
        text = self.fresh(f, "tick")
        f.put_roster(dict(f.roster(), broken="not a row"))
        for _ in range(2):
            self.assertEqual(self.ok(f.run("tick", FLEET_TICK_READONLY="1")), text)

    def test_holds_of_parked_lanes_are_still_rechecked(self):
        f = self.every()
        cmd = [sys.executable, os.path.join(KIT, "lib", "fleet_hold_recheck.py"), "holds"]

        def holds():
            p = subprocess.run(cmd, env=f.env, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            return {(h["lane"], h["id"]): {k: v for k, v in h.items() if k != "age"} for h in json.loads(p.stdout)}
        first = holds()
        self.assertIn(("waits-0", "R1"), first)
        self.assertEqual(holds(), first)
        g = os.path.join(f.work, "waits-0.goal.json")
        with open(g) as fh:
            doc = json.load(fh)
        doc["openCalls"][0]["status"] = "answered"
        f.json("work/waits-0.goal.json", doc)
        got = holds()
        self.assertEqual(got, {k: v for k, v in first.items() if k != ("waits-0", "R1")})


class Odd(Case):
    def goals(self, f, **env):
        out = self.ok(f.run("tick", "--json", **env))
        return {r["name"]: r for r in json.JSONDecoder().raw_decode(out[out.index("["):])[0]}

    def test_a_file_that_did_not_open_is_read_the_next_time(self):
        f = self.fleet()
        n = f.add("claude", "achieved", "parked")
        talk = os.path.join(f.home, "projects", "slug%d" % (f.n % 5), f.roster()[n]["session_id"] + ".jsonl")
        goal = f.wait(f.add("claude", "active", "parked", "holder"))
        f.settle()
        log = os.path.join(f.root, "reads.log")
        self.assertEqual(self.goals(f, **f.counted(log, READCOUNT_DENY=talk))[n]["goalState"], "none", "the file did not open")
        self.assertEqual(self.goals(f)[n]["goalState"], "achieved")
        shutil.rmtree(os.path.join(f.state, "tick-cache"), ignore_errors=True)  # the tick has read the goal file by now
        self.assertNotIn("holder", self.ok(f.lib("fleet_hold_recheck", "holds", **f.counted(log, READCOUNT_DENY=goal))))
        self.assertIn("holder", self.ok(f.lib("fleet_hold_recheck", "holds")))

    def test_a_link_to_itself_and_bad_bytes_hide_no_lane(self):
        f = self.fleet()
        n = f.add("claude", "achieved", "parked")
        for d in (os.path.join(f.home, "projects"), os.path.join(f.root, "kiro", "sessions")):
            os.makedirs(d, exist_ok=True)
            os.symlink("loop", os.path.join(d, "loop"))
        k = f.add("kiro", "achieved", "parked")
        f.oc_lane("oc-parked", [], status="parked")
        f.mail("oc-parked", unread=2)
        with open(os.path.join(f.state, "inbox", "oc-parked.native"), "wb") as fh:
            fh.write(b"read:\xff\n")
        f.settle()
        for _ in range(2):
            got = self.goals(f)
            self.assertEqual((got[n]["goalState"], got[k]["goalState"], got["oc-parked"]["unread"]), ("achieved", "achieved", 2))

    def test_odd_session_ids(self):
        f = self.fleet()
        f.row("short", "codex", "abc-1")
        p = os.path.join(f.root, "codex", "sessions", "2026", "12", "01", "rollout-2026-12-01T00-00-00-abc-1.jsonl")
        open(p, "w").close()
        os.utime(p, (NOW - 500, NOW - 500))
        s = sid(1)
        low = f.talk(s, "achieved")
        f.row("other-case", "claude", s.upper())
        f.settle()
        for _ in range(2):
            got = self.goals(f)
            self.assertEqual(got["short"]["lastActive"], NOW - 500)
            self.assertEqual(got["other-case"]["goalState"],
                             "achieved" if os.path.exists(os.path.join(os.path.dirname(low), s.upper() + ".jsonl")) else "none")

    def test_a_dry_run_writes_nothing(self):
        f = self.fleet()
        f.add("claude", "active", "live")
        f.add("claude", "achieved", "parked")
        f.settle()
        for job in ("fleet_keep_warm", "fleet_idle_compact"):
            self.ok(f.lib(job, "--dry-run"))
            self.assertFalse(os.path.exists(os.path.join(f.state, "tick-cache")), job)


class Finder(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tickreads.")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.projects = os.path.join(self.root, "projects")

    def put(self, folder, s):
        d = os.path.join(self.projects, folder)
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, s + ".jsonl"), "w").close()

    def check(self, ids, why):
        fi = fleet_tick_cache.Finder(self.root, "folders")
        for i in ids:
            hits = glob.glob(os.path.join(self.projects, "*", i + ".jsonl"))
            self.assertEqual(fi.find(self.projects, i, ".jsonl", ids), hits[0] if hits else None, "%s: %s" % (why, i))
        fi.save()

    def test_globs_first_hit_whatever_changes(self):
        for ids in (["s%d" % i for i in range(5)], ["s%d" % i for i in range(40)]):  # few new ids, and many
            shutil.rmtree(self.projects, ignore_errors=True)
            self.check(ids, "no folder at all")
            for i, s in enumerate(ids[:-1]):
                self.put("p%d" % (i % 3), s)
            self.put("p2", ids[0])  # in two folders
            self.put(".hidden", ids[1])
            open(os.path.join(self.projects, "a-file"), "w").close()
            os.symlink(os.path.join(self.projects, "p1"), os.path.join(self.projects, "link"))
            for why in ("first", "next"):
                self.check(ids, why)
            for d in glob.glob(self.projects + "/*"):  # old folders: none is listed again
                if os.path.isdir(d):
                    os.utime(d, (1, 1))
            with unittest.mock.patch.object(fleet_tick_cache, "FRESH", -1e9):
                self.check(ids, "kept")
                self.check(ids, "kept again")
                self.put("p-new", ids[-1])
                self.check(ids, "a new folder")
                os.remove(os.path.join(self.projects, "p0", ids[0] + ".jsonl"))
                self.check(ids, "one went")
                self.check(ids + ["later"], "a new id")
                shutil.rmtree(os.path.join(self.projects, "p1"))
                self.check(ids, "a folder went")

    def test_a_settled_folder_is_not_listed_again(self):
        for i in range(30):
            self.put("p%d" % i, "s%d" % i)
        ids = ["s%d" % i for i in range(30)]
        with unittest.mock.patch.object(fleet_tick_cache, "FRESH", -1e9):
            self.check(ids, "first")
            with unittest.mock.patch.object(fleet_tick_cache.os, "listdir", side_effect=AssertionError("listed")):
                fi = fleet_tick_cache.Finder(self.root, "folders")
                self.assertTrue(all(fi.find(self.projects, i, ".jsonl", ids) for i in ids))


class Kept(unittest.TestCase):
    def test_a_file_changed_just_now_is_not_kept(self):
        root = tempfile.mkdtemp(prefix="tickreads.")
        self.addCleanup(shutil.rmtree, root, True)
        p, reads = os.path.join(root, "a"), []
        open(p, "w").close()

        def look(name="a"):
            k = fleet_tick_cache.Kept(root, "lanes")
            k.get("goal", name, [p], lambda: reads.append(1))
            k.save([name])
        with unittest.mock.patch.object(fleet_tick_cache, "FRESH", 1e9):
            look()
            look()
        self.assertEqual(len(reads), 2, "read each time while the file is this new")
        with unittest.mock.patch.object(fleet_tick_cache, "FRESH", -1e9):
            look()
            look()
            self.assertEqual(len(reads), 3)
            look("b")  # lane a left the roster: what was kept of it goes
            look()
            self.assertEqual(len(reads), 5)
            with unittest.mock.patch.object(fleet_tick_cache, "CODE", [p]):  # another version of the kit
                look()
                self.assertEqual(len(reads), 6)
                look()
                self.assertEqual(len(reads), 6)

    def test_a_killed_runs_leftover_goes(self):
        root = tempfile.mkdtemp(prefix="tickreads.")
        self.addCleanup(shutil.rmtree, root, True)
        p = os.path.join(root, "lanes.json")
        for name, age in (("1.tmp", 2 * fleet_tick_cache.LEFT), ("2.tmp", 0)):
            open(p + "." + name, "w").close()
            os.utime(p + "." + name, (time.time() - age,) * 2)
        fleet_tick_cache._save(p, {})
        self.assertEqual(sorted(os.listdir(root)), ["lanes.json", "lanes.json.2.tmp"])
        stuck = p + ".3.tmp"
        os.mkdir(stuck)  # one that os.remove can't take
        os.utime(stuck, (1, 1))
        fleet_tick_cache._save(p, {"a": 1})
        with open(p) as f:
            self.assertEqual(json.load(f), {"a": 1})


if __name__ == "__main__":
    unittest.main()
