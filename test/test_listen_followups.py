"""Issue #230: five follow-ups to the LISTEN desk (v0.50.0).

  a. OUTBOX is a default desk: the kit's desks list names it and `fleet desks up` no longer leaves it down.
  b. `fleet listen` sends nothing to ROUTE: action items, decided-on-call and uncertain lines go to DECIDE in forms
     `fleet decisions intake` accepts (zero skipped), even when listener.json points route.actions at ROUTE.
  c. The call source lives under lib/listen_sources/, its scheduled poll is gated on LISTEN auto, its messages are sent
     as LISTEN, and `fleet probe due --start` is gated on LISTEN auto (not WATCH's).
  d. LISTEN has its own auto.json entry: a pre-LISTEN `auto off watch` is migrated once (WARN on stderr, entry copied),
     after which a WATCH flip no longer moves LISTEN.
  e. LISTEN is never parked: no cost-preset idle_park, roles.toml idle_park.listen is refused, `fleet tick` never marks
     it park, and `fleet park LISTEN` is refused.

Temp FLEET_STATE, private tmux socket, no live fleet. LISTEN_FU_TEST_ROOT runs another tree (a red run on main).
Run: python3 -m unittest test/test_listen_followups.py
"""
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("LISTEN_FU_TEST_ROOT") or os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
LC = os.path.join(ROOT, "bin", "fleet-lifecycle")
FX = os.path.join(HERE, "fixtures")


def clean_env(extra=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    e.pop("TMUX", None)
    e.update(extra or {})
    return e


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "listenfu-*"), "listenfu")  # #913: what a KILLed run left

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="listenfu-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.cfgdir = os.path.join(self.tmp, "config")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)
        os.makedirs(self.cfgdir)
        self.sock = "listenfu-%d-%s" % (os.getpid(), self._testMethodName[-12:])
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        self.addCleanup(kill_own_tmux, self.sock)  # #305: a refused kill fails the test, never leaks silently
        self.env = no_host_tick(clean_env(), self.tmp)  # #383
        self.env.update({"FLEET_STATE": self.state, "FLEET_CONFIG_DIR": self.cfgdir,
                              "FLEET_ROLES_FILE": os.path.join(self.cfgdir, "roles.toml"),
                              "FLEET_TMUX_SOCKET": self.sock, "FLEET_TMUX_SESSION": "lfu", "TZ": "UTC",
                              "FLEET_DECIDE": "DECIDE", "FLEET_ROUTE": "ROUTE", "FLEET_SIDE_WATCH_SPAWN": "0",
                              "FLEET_CDP_URL": "http://127.0.0.1:1", "CDP_ARTIFACT_DIR": os.path.join(self.tmp, "cdp")})

    def run_fleet(self, *args, env=None, binary=FLEET):
        e = dict(self.env)
        e.update(env or {})
        return subprocess.run([binary, *args], capture_output=True, text=True, env=e, timeout=120)

    def in_process(self):
        """Point this process at the temp state and the tree under test (restored after the test)."""
        saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        if LIB not in sys.path:
            sys.path.insert(0, LIB)


# ---------------------------------------------------------------------------------------------------------- a
class TestA_OutboxDefault(Base):
    def test_kit_desks_list_names_outbox(self):
        p = self.run_fleet("roles", "get", "desks")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("OUTBOX", p.stdout.split(), "kit default desks: %r" % p.stdout)

    def test_desks_up_does_not_leave_outbox_down(self):
        p = self.run_fleet("desks", "up", "--dry-run", "--no-proof", "--dir", self.tmp)
        out = p.stdout + p.stderr
        self.assertNotIn("OUTBOX opt-in", out)
        self.assertNotIn("left down", out)

    def test_a_roles_toml_desks_line_still_wins(self):
        with open(os.path.join(self.cfgdir, "roles.toml"), "w") as f:
            f.write('desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN"]\n')
        p = self.run_fleet("roles", "get", "desks")
        self.assertNotIn("OUTBOX", p.stdout.split())


# ---------------------------------------------------------------------------------------------------------- b
class TestB_ListenToDecide(Base):
    def setUp(self):
        super().setUp()
        self.in_process()
        import importlib.util
        spec = importlib.util.spec_from_file_location("fleet_listen_fu", os.path.join(LIB, "fleet_listen.py"))
        self.L = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.L)

    def replay(self):
        L = self.L
        cfg = L.load_config({"me": "Human_Example", "speakerAliases": {"SPEAKER_00": "Bob_Example"}, "batchSec": 0,
                             "route": {"actions": "ROUTE"}})  # an old listener.json pointing actions at ROUTE
        lis = L.Listener(cfg)
        with open(os.path.join(FX, "listen", "call.jsonl")) as f:
            for raw in f:
                u = L.parse_utterance(raw, cfg["speakerAliases"])
                if u:
                    lis.feed(u)
        lis.flush()
        lis.flush_outbox()
        return lis

    def inbox(self, name):
        return read_jsonl(os.path.join(self.state, "inbox", "%s.jsonl" % name))

    def test_nothing_from_listen_reaches_route(self):
        lis = self.replay()
        self.assertGreaterEqual(lis.counts["action"], 1, "control: the fixture has an action item")
        self.assertGreaterEqual(lis.counts["decided"], 1, "control: the fixture has a decided-on-call line")
        self.assertGreaterEqual(lis.counts["uncertain"], 1, "control: the fixture has an uncertain line")
        self.assertEqual([m for m in self.inbox("ROUTE") if m.get("from") == "LISTEN"], [])

    def test_decide_intake_takes_every_line_listen_sent(self):
        self.replay()
        lines = [m["text"] for m in self.inbox("DECIDE")
                 if m.get("from") == "LISTEN" and not m["text"].startswith("[decision ")]
        self.assertTrue(lines, "LISTEN sent DECIDE its action / decided / uncertain lines")
        import fleet_decisions
        out = fleet_decisions.intake("\n".join(lines))
        self.assertEqual(out["skipped"], [], out.get("why"))
        self.assertGreaterEqual(len(out["calls"]), 1, "an action item becomes a TASK-CANDIDATE call")
        self.assertEqual([m for m in self.inbox("ROUTE") if m.get("from") == "LISTEN"], [])

    def test_decided_log_row_relays_to_decide(self):
        self.replay()
        rows = [r for r in read_jsonl(os.path.join(self.state, "decisions-log.jsonl"))
                if r.get("kind") == "decided-on-call"]
        self.assertTrue(rows)
        self.assertEqual({tuple(r["relayedTo"]) for r in rows}, {("DECIDE",)})


    def test_long_decided_line_is_trimmed_in_the_message_and_the_log(self):
        """ROUTE fold-in: a decided-on-call line can run long and carry a personal aside; DECIDE's FYI and the log row
        get the first GIST_MAX characters, never the tail. Control: a short line goes through whole."""
        L = self.L
        cfg = L.load_config({"me": "Human_Example", "batchSec": 0})
        lis = L.Listener(cfg)
        u = L.parse_utterance(json.dumps({"at": "2026-01-01T15:30:00Z", "speaker": "Alice_Example",
                                          "text": "x", "final": True}), {})
        u["entry"] = {"notes": []}  # what feed() attaches; _route notes on it
        tail = "PRIVATE-TAIL-WORDS"
        long_q = "we ship the retry cap on friday " * 6 + tail
        lis._route("DECIDED", long_q, {}, u, False)
        lis._route("DECIDED", "we keep the old cap", {}, u, False)
        lis.flush_outbox()
        body = "\n".join(m["text"] for m in self.inbox("DECIDE") if m.get("from") == "LISTEN")
        rows = [r for r in read_jsonl(os.path.join(self.state, "decisions-log.jsonl"))
                if r.get("kind") == "decided-on-call"]
        self.assertNotIn(tail, body)
        self.assertNotIn(tail, json.dumps(rows))
        self.assertTrue(all(len(r["verbatim"]) <= L.GIST_MAX + 3 for r in rows), rows)
        self.assertIn("we ship the retry cap on friday", body)
        self.assertIn("we keep the old cap", body, "control: a short line is sent whole")
        self.assertIn("we keep the old cap", [r["verbatim"] for r in rows])


    def test_short_personal_line_is_never_quoted_to_decide_or_the_log(self):
        """ROUTE fold-in: a short personal line fits under GIST_MAX, so the cap alone does not keep it out. The same
        exclude `fleet learn sync` uses (lib/fleet_call_lines.py) swaps it for a placeholder in every kind LISTEN
        routes. Control: a work line in the same run is quoted."""
        L = self.L
        lis = L.Listener(L.load_config({"me": "Human_Example", "batchSec": 0}))
        u = L.parse_utterance(json.dumps({"at": "2026-01-01T15:31:00Z", "speaker": "Alice_Example",
                                          "text": "x", "final": True}), {})
        u["entry"] = {"notes": []}
        secret = "my daughter has a fever"  # made up
        lis._route("DECIDED", secret + " so I log off at three", {}, u, False)
        lis._route("DECIDED", "ship the retry cap friday", {}, u, False)
        lis._route("DECIDED", secret + " again", {}, u, True)
        lis._route("ACTION", "I'll call the doctor about " + secret, {"owner": "Alice_Example"}, u, False)
        lis._route("ASK", "can you cover, " + secret + "?", {}, u, False)
        lis.flush_outbox()
        msgs = json.dumps([m for m in self.inbox("DECIDE") if m.get("from") == "LISTEN"])
        rows = json.dumps(read_jsonl(os.path.join(self.state, "decisions-log.jsonl")))
        for where, text in (("DECIDE inbox", msgs), ("decisions log", rows)):
            self.assertNotIn("fever", text, where)
            self.assertNotIn("doctor", text, where)
        self.assertIn(L.PERSONAL_PLACEHOLDER, msgs)
        self.assertIn(L.PERSONAL_PLACEHOLDER, rows)
        self.assertIn("ship the retry cap friday", msgs, "control: a work line is quoted")
        self.assertIn("ship the retry cap friday", rows, "control: a work line is logged")


# ---------------------------------------------------------------------------------------------------------- c
class TestC_CallSourceUnderListen(Base):
    def test_call_module_lives_under_listen_sources(self):
        self.in_process()
        C = importlib.import_module("fleet_watch_contract")
        mod = sys.modules[C.load_source("call").__module__]
        self.assertIn(os.sep + "listen_sources" + os.sep, mod.__file__)
        self.assertFalse(os.path.exists(os.path.join(LIB, "watch_sources", "call.py")))

    def test_probe_due_start_is_gated_on_listen(self):
        self.run_fleet("auto", "off", "listen")
        p = self.run_fleet("probe", "due", "--start")
        self.assertIn("LISTEN auto: off", p.stdout + p.stderr)

    def test_probe_due_start_ignores_watch_auto(self):
        self.run_fleet("auto", "on", "listen")
        self.run_fleet("auto", "off", "watch")
        p = self.run_fleet("probe", "due", "--start")
        self.assertNotIn("skipped", p.stdout + p.stderr)

    def _engine(self):
        self.in_process()
        W = importlib.import_module("fleet_watch")
        t = os.path.join(self.tmp, "call.txt")
        with open(t, "w") as f:
            f.write("[00:01] Alice_Example: can we get the retry change into this week?\n"
                    "[00:02] Bob_Example: I'll need the staging numbers before Friday\n")
        cfg = {"sources": [{"name": "call", "kind": "call", "file": t}],
               "filters": [{"kind": "ask", "when": {"actorMatches": "Alice"}},
                           {"kind": "task-candidate", "when": {"actorMatches": "Bob"}}]}
        return W, W.Engine(self.state, cfg)

    def test_scheduled_call_poll_skips_while_listen_is_off(self):
        self.run_fleet("auto", "off", "listen")
        W, eng = self._engine()
        res = eng.run_once(force=True, scheduled=True)
        self.assertNotIn("call", res["polled"])

    def test_scheduled_pass_with_watch_off_runs_only_the_call_source(self):
        """WATCH off, LISTEN on: the scheduled pass polls the call source but none of WATCH's own steps (the PR sweep,
        the stale and pr-loop wake passes); with WATCH on (control) the sweep runs."""
        self.run_fleet("auto", "off", "watch")
        self.run_fleet("auto", "on", "listen")
        W, eng = self._engine()
        eng.cfg["prSweep"] = {"hosts": [{"kind": "github"}]}  # never polled: _pr_sweep is stubbed
        calls = []
        eng._pr_sweep = lambda *a, **k: calls.append("sweep")
        res = eng.run_once(force=True, scheduled=True)
        self.assertIn("call", res["polled"])
        self.assertEqual((calls, res.get("prSweep")), ([], "skipped"))
        self.run_fleet("auto", "on", "watch")
        res = eng.run_once(force=True, scheduled=True)
        self.assertEqual(calls, ["sweep"], "control: with WATCH on the scheduled pass sweeps")

    def test_call_events_are_sent_as_listen(self):
        W, eng = self._engine()
        res = eng.run_once(force=True)
        self.assertIn("call", res["polled"])
        senders = set()
        for fn in os.listdir(os.path.join(self.state, "inbox")) if os.path.isdir(os.path.join(self.state, "inbox")) else []:
            if fn.endswith(".jsonl"):
                senders |= {m.get("from") for m in read_jsonl(os.path.join(self.state, "inbox", fn))}
        senders |= {d.get("from") for d in read_jsonl(os.path.join(self.state, "decisions.jsonl"))}
        senders.discard(None)
        self.assertTrue(senders, "control: the call events reached someone")
        self.assertEqual(senders, {"LISTEN"})


# ---------------------------------------------------------------------------------------------------------- d
class TestD_ListenOwnAutoEntry(Base):
    def auto_json(self):
        with open(os.path.join(self.state, "auto.json")) as f:
            return json.load(f)

    def status(self):
        p = self.run_fleet("auto", "status", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return {d["desk"]: d for d in json.loads(p.stdout)["desks"]}, p.stderr

    def test_old_watch_off_is_migrated_once_with_a_warn(self):
        with open(os.path.join(self.state, "auto.json"), "w") as f:
            json.dump({"watch": {"on": False, "since": "2026-11-30T10:00:00Z", "until": None, "by": "human",
                                 "why": "quiet"}}, f)
        st, err = self.status()
        self.assertFalse(st["listen"]["on"], "the migration keeps LISTEN off like the old WATCH entry")
        self.assertIn("WARN", err)
        self.assertEqual(self.auto_json()["listen"].get("migratedFrom"), "watch")
        _st, err2 = self.status()
        self.assertNotIn("WARN", err2, "the WARN prints once, at the migration")

    def test_watch_flip_no_longer_moves_listen(self):
        self.run_fleet("auto", "off", "watch")
        st, _ = self.status()
        self.assertTrue(st["listen"]["on"], "a fresh WATCH off after LISTEN exists leaves LISTEN on")
        self.run_fleet("auto", "off", "listen")
        self.run_fleet("auto", "on", "watch")
        st, _ = self.status()
        self.assertTrue(st["watch"]["on"])
        self.assertFalse(st["listen"]["on"])


# ---------------------------------------------------------------------------------------------------------- e
class TestE_ListenNeverParked(Base):
    def test_cost_preset_has_no_idle_park_for_listen(self):
        p = self.run_fleet("roles", "get", "idle_park", "listen", env={"FLEET_COST_MODE": "on"})
        self.assertEqual(p.stdout.strip(), "off")
        q = self.run_fleet("roles", "get", "idle_park", "watch", env={"FLEET_COST_MODE": "on"})
        self.assertEqual(q.stdout.strip(), "15m", "control: WATCH keeps its cost-mode idle_park")

    def test_roles_toml_idle_park_listen_is_refused(self):
        with open(os.path.join(self.cfgdir, "roles.toml"), "w") as f:
            f.write('[idle_park]\nlisten = "15m"\n')
        p = self.run_fleet("roles", "check")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("never parked", p.stdout + p.stderr)

    def test_tick_never_marks_listen_park(self):
        tm = ["tmux", "-L", self.sock]
        subprocess.run(tm + ["-f", "/dev/null", "new-session", "-d", "-s", "lfu", "-n", "home"], check=True)
        home = os.path.join(self.tmp, "claude")
        os.makedirs(os.path.join(home, "projects", "slug"))
        uid = "00000000-0000-4000-8000-000000000081"
        shutil.copy(os.path.join(FX, "lifecycle", "claude-achieved.jsonl"),
                    os.path.join(home, "projects", "slug", uid + ".jsonl"))
        roster = {}
        for name, role in (("LISTEN", "listen"), ("WATCH", "watch")):
            script = os.path.join(self.state, "launch", name + ".sh")  # #388: how the kit knows a lane's pane
            os.makedirs(os.path.dirname(script), exist_ok=True)
            with open(script, "w") as f:
                f.write("exec sleep 300\n")
            pane = subprocess.run(tm + ["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "lfu:", "-n", name,
                                        "bash '%s'" % script], capture_output=True, text=True, check=True).stdout.strip()
            roster[name] = {"name": name, "cli": "claude", "role": role, "mode": "desk", "pane": pane,
                            "session_id": uid, "port": None, "dir": self.tmp, "model": "sonnet", "pid": None,
                            "at": "2026-01-01T00:00:00Z"}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        env = {"FLEET_COST_MODE": "on", "FLEET_CLAUDE_HOME": home, "FLEET_NOW": str(int(time.time()) + 960),
               "FLEET_TICK_NO_MESH_SCAN": "1", "FLEET_TICK_NO_UNREAD": "1"}
        p = self.run_fleet("tick", "--json", env=env, binary=LC)
        self.assertEqual(p.returncode, 0, p.stderr)
        acts = {r["name"]: r["action"] for r in json.loads(p.stdout)}
        self.assertEqual(acts.get("WATCH"), "park", "control: an idle WATCH in cost mode is parked")
        self.assertNotEqual(acts.get("LISTEN"), "park")
        q = self.run_fleet("park", "LISTEN", "--no-compact", env=env, binary=LC)
        self.assertNotEqual(q.returncode, 0)
        self.assertIn("never parked", q.stdout + q.stderr)


if __name__ == "__main__":
    unittest.main()
