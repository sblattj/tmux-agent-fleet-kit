#!/usr/bin/env python3
"""Issue #1076: fleet keep-warm. Real tmux panes on a private server, a stub Claude (stubs/keepwarm/claude) and made-up
transcripts. ready() makes a session that DOES get a ping; each skip test changes one thing about it and names the
reason, so it goes red when its rule is taken out."""
import contextlib
import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from compact_loop_box import Box, iso, jsonl  # noqa: E402

KIT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(KIT, "lib"))
import fleet_account_rollover as rollover  # noqa: E402
import fleet_idle_compact as ic  # noqa: E402
import fleet_keep_warm as kw  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_pause  # noqa: E402
import fleet_roles as roles  # noqa: E402
import fleet_schedule as sch  # noqa: E402

ON = '[keep_warm]\nworker = "50m"\ndecide = "50m"\n'
AGO = 3200  # seconds: past the 50m of ON, and the cache is still there
MODEL, CONTEXT = "claude-opus-5-6", 150000
WHO = {"accountUuid": "acct-a", "organizationUuid": "org-a"}


def call(at, context=CONTEXT, sent=None, mid=None, short=False, **row):
    """One prompt sent at SENT and its answer at AT, in Claude Code's own transcript shape."""
    kind = "ephemeral_5m_input_tokens" if short else "ephemeral_1h_input_tokens"
    return [{"type": "user", "timestamp": iso(sent or at), "message": {"role": "user", "content": "do it"}},
            dict({"type": "assistant", "timestamp": iso(at), "requestedModel": MODEL, "effort": "medium", "version": "9.9.9",
                  "message": {"id": mid or "msg-%s" % at, "role": "assistant", "model": MODEL,
                              "usage": {"input_tokens": 2, "cache_read_input_tokens": context - 1002,
                                        "cache_creation_input_tokens": 1000, "cache_creation": {kind: 1000}},
                              "content": [{"type": "text", "text": "done"}]}}, **row)]


class Case(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        self.addCleanup(self.box.close)
        self.bin = os.path.join(self.box.root, "bin")
        os.makedirs(self.bin)
        self.claude = shutil.copy(os.path.join(HERE, "stubs", "keepwarm", "claude"), self.bin)
        self.box.env.update(FLEET_WAKE_SPAWN="0", FLEET_GOAL_REARM_SPAWN="0", FLEET_RESUME_DIALOG_AFTER="0",
                            FLEET_DESK_GOAL="", FLEET_GOAL_REARM_SETTLE="0", TMPDIR=os.path.join(self.box.root, "tmp"),
                            FLEET_CLAUDE_JSON=os.path.join(self.box.root, "claude.json"))
        os.makedirs(self.box.env["TMPDIR"])
        env = mock.patch.dict(os.environ, self.box.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.setting(ON)
        self.sign_in(WHO)
        self.steer("rows", os.path.join(self.box.root, "claude", "sessions"))

    def setting(self, text):
        with open(self.box.roles, "w") as fh:
            fh.write(text)

    def sign_in(self, who):
        with open(os.environ["FLEET_CLAUDE_JSON"], "w") as fh:
            json.dump({"oauthAccount": who} if who else {}, fh)

    def put(self, rel, doc):
        p = os.path.join(self.box.state, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(doc if isinstance(doc, str) else json.dumps(doc))
        return p

    def steer(self, name, text):
        with open(os.path.join(self.bin, name), "w") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))

    def wait(self, cond, what, bound=20):
        end = time.time() + bound
        while not cond():
            self.assertLess(time.time(), end, "timed out waiting for " + what)
            time.sleep(0.05)

    def ready(self, name="warm-one", ago=AGO, rows=None, flags="", role="worker", home=None, **kw_):
        """A quiet session whose last model call is AGO seconds back, run by the stub Claude in a pane."""
        self.sid = sid = "%08d-0000-4000-8000-000000000000" % (len(self.box.roster()) + 1)
        self.name, at = name, time.time() - ago
        self.talk = os.path.join(self.box.root, "claude", "projects", "p", sid + ".jsonl")
        jsonl(self.talk, [{"type": "session-owner", "sessionId": sid, **WHO}] + (call(at) if rows is None else rows))
        os.utime(self.talk, (at, at))
        self.steer("quiet-since", str(at))
        self.box.lane(name, "claude", sid, role=role, mode="prompt", **kw_)
        with open(os.path.join(self.box.state, "launch", name + ".sh"), "w") as fh:
            fh.write(("export CLAUDE_CONFIG_DIR='%s'; " % home if home else "") + "cd '%s'; exec '%s' --name %s --session-id %s --model opus --effort medium %s\n" % (
                self.box.work, self.claude, name, sid, flags))
        self.pane = self.box.roster()[name]["pane"]
        self.box.tmux("respawn-pane", "-k", "-t", self.pane, "-e", "FLEET_NAME=" + name, "-e", "FLEET_CLAUDE_HOME=" +
                      os.environ["FLEET_CLAUDE_HOME"], "bash '%s'" % os.path.join(self.box.state, "launch", name + ".sh"))
        self.wait(lambda: ">" in self.screen(), "the stub's prompt")
        ids = "/".join(WHO.values())
        self.put("keep-warm/account.json", {"key": kw.key_of(ids.split("/")), "since": 1, "seen": time.time()})
        self.share(10)

    def share(self, used, left=9000, ago=0, week=10, week_left=86400):
        """One reading of the 5-hour share, as note_shares() keeps it."""
        now = time.time()
        self.put("keep-warm/shares.json", {"accounts": [{"weekReset": now + week_left, "week": week, "reset": now + left,
                                                         "used": used, "at": now - ago}]})

    def screen(self):
        return self.box.tmux("capture-pane", "-p", "-t", self.pane)

    def add(self, *rows):
        at = os.stat(self.talk).st_mtime
        with open(self.talk, "a") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        os.utime(self.talk, (at, at))

    def cmd(self, *args, **env):
        p = subprocess.run([os.path.join(KIT, "bin", "fleet"), "keep-warm"] + list(args), env=dict(os.environ, **env),
                           capture_output=True, text=True, timeout=120)
        self.assertNotIn("Traceback", p.stderr)
        return p.returncode, p.stdout + p.stderr

    def why(self, limits=(3000, 3), **facts):
        """Why the session gets no ping, or None. FACTS: what fleet tick is made to say about it."""
        f = dict(ic.facts().get(self.name) or {}, **facts)
        return kw.why_not(self.name, self.box.roster()[self.name], f, limits)[0]

    def copies(self):
        try:
            with open(os.path.join(self.bin, "copies.jsonl")) as fh:
                return [json.loads(ln) for ln in fh]
        except OSError:
            return []

    def fleet_log(self):
        with open(os.path.join(self.box.state, "log", "fleet.log")) as fh:
            return fh.read()

    def rec(self):
        return kw.record(self.name, self.sid)

    def later(self, seconds):
        """SECONDS from now, with the schedule's runs gone on every 2 minutes until then."""
        real, at = time.time, os.path.join(self.box.state, "keep-warm", "account.json")
        with open(at) as fh:
            d = json.load(fh)
        self.put("keep-warm/account.json", dict(d, seen=real() + seconds))
        return mock.patch.object(kw.time, "time", lambda: real() + seconds)


class Off(Case):
    def test_absent_setting_does_nothing(self):
        self.ready()
        shutil.rmtree(os.path.join(self.box.state, "keep-warm"))
        for text in ("", '[keep_warm_turns]\ndefault = 5\n', '[keep_warm]\nworker = "off"\n', '[keep_warm]\nroute = "50m"\n'):
            self.setting(text)
            self.assertEqual(self.cmd("tick"), (0, ""), text)
            self.assertIn("off: roles.toml [keep_warm] names no time for worker", self.cmd("--dry-run")[1])
            self.assertEqual(os.path.exists(os.path.join(self.box.state, "keep-warm")), "route" in text)
        self.assertEqual(self.copies(), [])
        self.setting("")
        self.assertFalse(sch.wanted("keep-warm"))
        self.assertFalse(sch.due("keep-warm", time.time() + 1e6))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sch.main(["status"])
        self.assertIn("tick-hooks", out.getvalue())
        self.assertNotIn("keep-warm", out.getvalue())
        self.assertNotIn("keepWarm", roles.show())

    def test_the_schedule_runs_it_when_set(self):
        self.assertTrue(sch.wanted("keep-warm"))
        self.assertTrue(sch.due("keep-warm", time.time() + 1e6))
        self.assertEqual(roles.show()["keepWarm"]["decide"], {"afterSec": 3000, "turns": 6})

    def test_bad_values_are_named_and_mean_off(self):
        for bad, key in (('[keep_warm]\nworker = "4m"', "keep_warm.worker"), ('[keep_warm]\nworker = "56m"', "keep_warm.worker"),
                         ('[keep_warm]\nworker = 50', "keep_warm.worker"), ('[keep_warm]\ndefault = "50m"', "keep_warm.default"),
                         ('[keep_warm]\nnobody = "50m"', "nobody"), (ON + '[keep_warm_turns]\nworker = 0', "keep_warm_turns.worker"),
                         (ON + '[keep_warm_turns]\nworker = 25', "keep_warm_turns.worker"),
                         (ON + '[keep_warm_turns]\nworker = "3"', "keep_warm_turns.worker"),
                         (ON + '[keep_warm_turns]\ndefault = 0', "keep_warm_turns.default")):
            self.setting(bad + "\n")
            self.assertIn(key, str(roles.load(warn=False)[2]), bad)
            self.assertIsNone(roles.keep_warm("worker"), bad)
            self.assertEqual(bool(roles.keep_warm("decide")), "decide" in bad and "default" not in bad, bad)

    def test_most_in_a_row(self):
        self.assertEqual((roles.keep_warm("worker"), roles.keep_warm("decide"), roles.keep_warm("route")),
                         ((3000, 3), (3000, 6), None))
        self.setting(ON + "[keep_warm_turns]\ndefault = 2\ndecide = 9\n")
        self.assertEqual((roles.keep_warm("worker"), roles.keep_warm("decide")), ((3000, 2), (3000, 9)))


class Pings(Case):
    def test_one_ping(self):
        self.ready(flags="--dangerously-skip-permissions --add-dir /x /y --append-system-prompt 'be brief' "
                         "--settings '{\"permissions\":{\"deny\":[\"WebFetch\"]},\"sandbox\":{\"enabled\":true,\"autoAllowBashIfSandboxed\":true},"
                         "\"hooks\":{\"Stop\":[]},\"theme\":\"dark\"}'")
        with open(self.talk) as fh:
            before = fh.read()
        with open(os.path.join(self.bin, "env-words"), "w") as fh:  # the stub says which of these its environment holds
            fh.write("%s %s %s" % (os.path.basename(self.box.root), self.name, self.sid))
        idle = ic.facts()[self.name]["lastActive"]
        self.assertIsNone(self.why())
        self.assertIn("PING  warm-one [claude] (context 150,000 tokens)", self.cmd("--dry-run")[1])
        self.assertEqual(self.copies(), [], "a dry run started a copy")
        self.assertIn("kept warm, 1 of 3: read 149,900, wrote 90, out 4", self.cmd("tick")[1])
        self.assertIn("keep-warm warm-one: kept warm", self.fleet_log())
        (c,), a = self.copies(), self.copies()[0]["argv"]
        # how it is held: no tool, no hook, no MCP server, no advisor, one turn, no row of its own
        self.assertEqual(c["settings"]["permissions"], {"deny": ["WebFetch"], "ask": ["*", "mcp__*"]})
        kept = {"disableAllHooks": True, "advisorModel": "", "crossSessionInbound": "refuse", "hooks": None, "theme": "dark",
                "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": False}}
        self.assertEqual({k: c["settings"].get(k) for k in kept}, kept)
        for flag, value in (("--permission-mode", "dontAsk"), ("--max-turns", "1"), ("--model", MODEL), ("--effort", "medium"),
                            ("--append-system-prompt", "be brief"), ("-p", kw.PROMPT)):
            self.assertEqual(a[a.index(flag) + 1], value, flag)
        for flag in ("--fork-session", "--no-session-persistence", "--strict-mcp-config"):
            self.assertIn(flag, a)
        self.assertEqual(a[a.index("--add-dir"):][:3], ["--add-dir", "/x", "/y"])
        self.assertNotIn("--dangerously-skip-permissions", a)
        # nothing in it says which lane it copies
        self.assertEqual(c["real"], os.path.realpath(self.talk))
        for word in (self.name, self.sid):
            self.assertNotIn(word, " ".join(a))
        self.assertEqual(c["told"], [os.path.basename(self.box.root)])  # the control word is found, the lane's are not
        self.assertEqual([k for k in c["env"] if k.startswith(("FLEET_", "TMUX"))], [])
        self.assertEqual(c["cwd"], os.path.realpath(self.box.work))
        # the session saw nothing of it, and no clock moved
        with open(self.talk) as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(ic.facts()[self.name]["lastActive"], idle)
        self.assertEqual(self.box.inbox(self.name), [])
        self.assertEqual(list(self.box.roster()), [self.name])
        # nothing left over
        self.assertEqual(os.listdir(os.environ["TMPDIR"]), [])
        self.assertRaises(ProcessLookupError, os.kill, c["pid"], 0)
        self.assertEqual(self.why(), "quiet for 0m of 50m")
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(len(self.copies()), 1)

    def test_the_count_starts_again_only_after_a_turn_of_its_own(self):
        self.ready()
        for n in (1, 2, 3):
            with self.later(3060 * (n - 1)):
                self.assertIn("kept warm, %d of 3" % n, kw.ping(self.name, (3000, 3))[1])
                kw.came_back(self.name, self.box.roster()[self.name])
                self.assertEqual(self.rec()["n"], n)
        with self.later(3060 * 3):
            self.assertEqual(kw.ping(self.name, (3000, 3)), (False, "had its 3 in a row"))
        self.add(*call(time.time() + 1))
        with self.later(3060):
            self.assertIn("kept warm, 1 of 3", kw.ping(self.name, (3000, 3))[1])
        self.assertEqual(len(self.copies()), 4)

    def test_a_return_too_far_back_to_read(self):
        self.ready(rows=call(time.time() - 10))
        kw.write_record(self.name, {"session_id": self.sid, "called": time.time() - 9000, "n": 2, "context": CONTEXT})
        kw.came_back(self.name, self.box.roster()[self.name])
        self.assertEqual(kw.logged(), [])
        self.assertNotIn("n", self.rec())

    def test_what_a_message_after_an_hour_found(self):
        self.ready(ago=7000)
        rec = {"session_id": self.sid, "called": kw.read(self.sid)["called"], "n": 2, "warm": time.time() - 100, "bad": None,
               "context": CONTEXT}
        entry = self.box.roster()[self.name]
        kw.write_record(self.name, rec)
        self.add(*call(time.time() - 10))
        kw.came_back(self.name, entry)
        kw.came_back(self.name, entry)
        (row,) = kw.logged()
        self.assertEqual((row["kind"], row["pings"], row["avoided"]), ("back", 2, CONTEXT - 1002))
        self.assertNotIn("n", self.rec())
        kw.append(dict(kind="ping", at=time.time(), name=self.name, ok=True, read=149900, write=90, out=4, **{"in": 2}))
        got = json.loads(self.cmd("--json")[1])["sessions"][self.name]["day"]
        self.assertEqual((got["pings"], got["read"], got["reloads"], got["avoided"]), (1, 149900, 1, CONTEXT - 1002))
        self.assertIn("148,998", self.cmd()[1])

    def test_a_reload_that_was_not_avoided(self):
        for ago, read_, name in ((7000, 1000, "cold"), (3300, CONTEXT - 1002, "within-the-hour")):
            self.ready(name, ago=ago)
            kw.write_record(name, {"session_id": self.sid, "called": kw.read(self.sid)["called"], "n": 1, "context": CONTEXT})
            rows = call(time.time() - 10)
            rows[1]["message"]["usage"]["cache_read_input_tokens"] = read_
            self.add(*rows)
            kw.came_back(name, self.box.roster()[name])
            self.assertEqual(kw.logged()[-1]["avoided"], 0, name)

    def test_a_bad_ping_is_the_last_one(self):
        for answer, why in (
                ({"usage": {"cache_read_input_tokens": 20000, "cache_creation_input_tokens": 130000}}, "the cache was gone"),
                ({"result": "I read the inbox"}, "it answered something else"), ({"num_turns": 2}, "it answered something else"),
                ({"is_error": True}, "it answered something else"), ({"modelUsage": {"m": {}, "n": {}}}, "a second model"),
                ({"usage": {}, "subtype": "error_during_execution"}, "failed: error_during_execution"),
                ({"do": "crash"}, "it ended without an answer (rc=3)")):
            self.ready("bad-%d" % len(self.box.roster()))
            self.steer("answer.json", answer)
            sent, line = kw.ping(self.name, (3000, 3))
            self.assertTrue(sent)
            self.assertIn(why, line)
            n = len(self.copies())
            with self.later(3060):
                self.assertIn("its last ping was no good", self.why())
                self.assertFalse(kw.ping(self.name, (3000, 3))[0])
            self.assertEqual(len(self.copies()), n)
            self.assertFalse(kw.logged()[-1]["ok"])

    def test_a_copy_that_never_answers(self):
        self.ready()
        self.steer("answer.json", {"do": "hang"})
        with mock.patch.dict(os.environ, FLEET_KEEP_WARM_TIMEOUT="1"):
            self.assertIn("no answer in time", self.cmd("tick")[1])
        (c,) = self.copies()
        self.assertRaises(ProcessLookupError, os.kill, c["pid"], 0)
        self.assertEqual((os.listdir(os.environ["TMPDIR"]), self.rows()), ([], []))

    def gone(self, pid):
        def look():
            p = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            return not p or p.startswith("Z")
        self.wait(look, "process %d to end" % pid)

    def rows(self):
        """What Claude lists of the copies: rows and sockets."""
        return [n for n in os.listdir(os.path.join(self.box.root, "claude", "sessions")) if n == "%d.json" % self.copies()[-1]["pid"]] + [
            n for n in os.listdir(self.bin) if n.endswith(".sock")]

    def listed(self):
        """Whether the last copy wrote its whole row. The stub does that last, after its socket, which the row names."""
        try:
            with open(os.path.join(self.box.root, "claude", "sessions", "%d.json" % self.copies()[-1]["pid"])) as fh:
                return bool(json.load(fh).get("messagingSocketPath"))
        except (OSError, ValueError):
            return False

    def test_what_a_copy_started_ends_with_it(self):
        self.ready()
        self.steer("answer.json", {"do": "child"})
        self.cmd("tick")
        self.gone(self.copies()[0]["child"])

    def test_a_child_that_holds_the_output_does_not_hold_the_run(self):
        self.ready()
        self.steer("answer.json", {"do": "holder"})
        began = time.time()
        with mock.patch.dict(os.environ, FLEET_KEEP_WARM_TIMEOUT="1"):
            self.assertIn("no answer in time", kw.ping(self.name, (3000, 3))[1])
        self.assertLess(time.time() - began, 20)
        os.kill(self.copies()[0]["child"], signal.SIGKILL)

    def test_a_leftover_is_ended_after_keep_warm_was_switched_off(self):
        self.ready()
        self.steer("answer.json", {"do": "hang"})
        p = subprocess.Popen([sys.executable, os.path.join(KIT, "lib", "fleet_keep_warm.py"), "tick"], env=dict(os.environ),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait(lambda: self.copies() and self.rows(), "the copy")
        p.kill()
        p.wait(20)
        self.setting("")
        self.assertTrue(sch.wanted("keep-warm"))
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.gone(self.copies()[0]["pid"])
        self.assertEqual((os.listdir(os.environ["TMPDIR"]), self.rows()), ([], []))
        self.assertFalse(sch.wanted("keep-warm"))

    def test_a_leftover_that_died_by_itself(self):
        d = os.path.join(os.environ["TMPDIR"], "keep-warm.old")
        os.makedirs(d)
        p = subprocess.Popen(["true"])
        p.wait()
        row = os.path.join(self.box.root, "claude", "sessions", "%d.json" % p.pid)
        os.makedirs(os.path.dirname(row), exist_ok=True)
        with open(row, "w") as fh:
            fh.write("{}")
        self.put("keep-warm/copy.json", {"dir": d, "pid": p.pid})
        kw.end_leftover()
        self.assertEqual((os.path.exists(row), os.path.exists(d)), (False, False))

    def test_a_leftover_whose_pid_is_another_process_now(self):
        self.ready()
        other = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        d = os.path.join(os.environ["TMPDIR"], "keep-warm.old")
        os.makedirs(d)
        self.put("keep-warm/copy.json", {"dir": d, "pid": other.pid})
        kw.end_leftover()
        self.assertIsNone(other.poll())
        self.assertFalse(os.path.exists(d))

    def test_a_pause_stops_a_running_copy(self):
        self.ready()
        self.steer("answer.json", {"do": "hang"})
        real = mesh.paused
        with mock.patch.object(mesh, "paused", lambda: "the fleet is paused" if self.copies() else real()):
            self.assertIn("the fleet was paused", kw.ping(self.name, (3000, 3))[1])
        self.gone(self.copies()[0]["pid"])

    def test_a_run_that_is_ended_takes_its_copy_along(self):
        self.ready()
        self.steer("answer.json", {"do": "hang"})
        for sig, left in ((signal.SIGTERM, False), (signal.SIGHUP, False), (signal.SIGKILL, True)):
            p = subprocess.Popen([sys.executable, os.path.join(KIT, "lib", "fleet_keep_warm.py"), "tick"],
                                 env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            n = len(self.copies())
            self.wait(lambda: len(self.copies()) > n and self.listed(), "the copy's row in Claude's list of sessions")
            p.send_signal(sig)
            p.wait(20)
            pid = self.copies()[-1]["pid"]
            if left:  # nothing can catch this one: it is still counted, so there is no second try, and the next run ends it
                os.kill(pid, 0)
                self.assertIn("its last ping was no good", self.cmd("tick")[1])
            else:
                self.assertEqual(kw.logged()[-1]["why"], "did not finish")
                self.assertIn("did not finish", self.fleet_log())
            self.gone(pid)
            self.assertEqual((os.listdir(os.environ["TMPDIR"]), self.rows()), ([], []))
            self.assertEqual(self.why(), "its last ping was no good (did not finish)")
            os.unlink(os.path.join(self.box.state, "keep-warm", self.name + ".json"))

    def test_two_timers(self):
        self.ready("one")
        self.ready("two")
        self.steer("answer.json", {"do": "hang"})
        env = dict(os.environ, FLEET_KEEP_WARM_TIMEOUT="2")
        run = [subprocess.Popen([os.path.join(KIT, "bin", "fleet"), "keep-warm", "tick"], env=env, stdout=subprocess.DEVNULL)
               for _ in range(3)]
        for p in run:
            self.assertEqual(p.wait(60), 0)
        got = self.copies()
        self.assertEqual(len(got), 2)
        self.assertGreaterEqual(got[1]["start"] - got[0]["start"], 2, "two copies at a time")

    def test_a_lane_may_not_run_it(self):
        self.ready()
        self.assertEqual(self.cmd("tick", FLEET_ROLE="worker")[0], 1)
        self.assertEqual(self.copies(), [])
        self.assertIn("kept warm", self.cmd("tick", FLEET_ROLE="route")[1])

    def test_the_last_look_is_right_before_it_goes_out(self):
        self.ready()
        for where, name, value in ((mesh, "paused", "the fleet is asleep"), (ic, "fleet_wide", "a sign-in runs")):
            n = []

            def second(n=n, value=value):  # the look inside why_not comes first where there is one
                n.append(1)
                return value if len(n) > (name == "paused") else None
            with mock.patch.object(where, name, second):
                self.assertEqual(kw.ping(self.name, (3000, 3)), (False, value))
        self.assertEqual(self.copies(), [])

    def test_a_skip_is_logged_once(self):
        self.ready(rows=call(time.time() - AGO, context=40000))
        self.cmd("tick")
        self.cmd("tick")
        with open(os.path.join(self.box.state, "log", "fleet.log")) as fh:
            self.assertEqual(fh.read().count("keep-warm warm-one: skipped: context 40,000 tokens, under 50,000"), 1)

    def test_trouble_with_one_session_is_not_the_others(self):
        self.ready("a-odd")
        self.ready("b-fine")
        self.steer("answer.json", {})
        real = kw.why_not

        def odd(name, *a, **k):
            if name == "a-odd":
                raise TypeError("odd")
            return real(name, *a, **k)
        odd.__name__ = real.__name__
        with mock.patch.object(kw, "why_not", odd), contextlib.redirect_stdout(io.StringIO()) as out:
            kw.tick()
            kw.tick()
            self.assertIn("b-fine: kept warm", out.getvalue())
            self.assertEqual(self.fleet_log().count("a-odd: TypeError: odd"), 1)
            with mock.patch.object(kw, "why_not", real):
                kw.tick()  # it works again
            kw.tick()
        self.assertEqual(self.fleet_log().count("a-odd: TypeError: odd"), 2)


class Skips(Case):
    def is_skipped(self, why, **facts):
        got = self.why(**facts)
        self.assertIn(why, str(got))
        self.assertEqual(self.copies(), [])

    def test_other_cli(self):
        self.ready()
        for cli in ("codex", "opencode", "kiro", "agy"):
            self.box.patch(self.name, cli=cli)
            self.is_skipped("left out: nobody has shown yet that %s's cache" % cli)
        self.box.patch(self.name, cli="claude", transport="acp")
        self.is_skipped("left out: an ACP lane")

    def test_parked_or_stopped(self):
        self.ready()
        for st in ("parked", "stopped"):
            self.box.patch(self.name, status=st)
            self.is_skipped("parked or stopped", turn="idle")

    def test_paused_or_asleep(self):
        self.ready()
        with mock.patch.object(mesh, "paused", lambda: "the fleet is asleep"):
            self.is_skipped("the fleet is asleep")
            self.assertEqual(self.cmd("tick")[0], 0)

    def test_held_or_moving(self):
        self.ready()
        with mock.patch.object(mesh, "hold_reason", lambda n, e: "a CLI move is in progress"):
            self.is_skipped("held: a CLI move")
        with mock.patch.object(mesh, "lane_parking", lambda n: True):
            self.is_skipped("it is being parked")
        for kind in ("command", "move", "desk-restart", "goal-rearm"):
            with mock.patch.object(fleet_pause, "scan_commands", lambda: [
                    {"kind": kind, "name": n, "what": "%s of %s" % (kind, n), "block": True} for n in ("other", self.name)]):
                self.is_skipped("%s of %s" % (kind, self.name))

    def test_tick_would_park_it(self):
        self.ready()
        for action in ("park", "park-stalled", "forget"):
            self.is_skipped("fleet tick would park it", action=action)

    def test_finished_goal(self):
        self.ready()
        for st in ("achieved", "stopped"):
            self.is_skipped("its goal is " + st, goalState=st)

    def test_busy_or_dialog(self):
        self.ready()
        for turn, why in (("open", "in the middle of a turn"), ("dialog", "a question or permission prompt is open"),
                          ("unknown", "can't tell whether a turn runs")):
            self.is_skipped(why, turn=turn)

    def test_pane_or_session_of_another(self):
        self.ready()
        with mock.patch.object(mesh, "not_own_pane", lambda n, e: "the pane is another lane's"):
            self.is_skipped("another lane's")
        with mock.patch.object(mesh, "swapped_session", lambda e: "x"):
            self.is_skipped("runs another session")
        self.is_skipped("no live pane", paneAlive=False)

    def test_typed_text(self):
        self.ready()
        self.box.tmux("send-keys", "-t", self.pane, "-l", "half a thought")
        self.wait(lambda: "half a thought" in self.screen(), "the text")
        self.assertIsNotNone(self.why())
        self.cmd("tick")
        self.assertEqual(self.copies(), [])
        self.assertIn("half a thought", self.screen())

    def test_someone_at_the_pane_or_no_prompt(self):
        self.ready()
        with mock.patch.object(mesh, "human_active", lambda pane, quiet=None: True):
            self.is_skipped("someone is at its pane")
        with mock.patch.object(ic, "look", lambda *a: (False, "a sign-in screen")):
            self.is_skipped("a sign-in screen")

    def test_a_compact_is_queued(self):
        self.ready()
        self.add({"type": "queue-operation", "operation": "enqueue", "content": "/compact", "timestamp": iso(time.time())})
        self.is_skipped("a compact is queued or running")

    def test_unreadable_transcript(self):
        self.ready(rows=[])
        self.is_skipped("its transcript can't be read", turn="idle")

    def test_failed_call(self):
        self.ready()
        self.add({"type": "assistant", "timestamp": iso(time.time() - AGO), "isApiErrorMessage": True, "apiError": "rate_limit",
                  "message": {"model": "<synthetic>", "content": []}})
        self.is_skipped("its last model call failed", turn="idle")

    def test_sits_at_a_usage_limit(self):
        self.ready()
        self.add({"type": "assistant", "timestamp": iso(time.time() - AGO), "isApiErrorMessage": True,
                  "apiError": fleet_limit(), "message": {"model": "<synthetic>", "content": []}})
        self.is_skipped("it sits at a usage limit", turn="idle")

    def test_changed_after_its_last_call(self):
        for row, why in (({"type": "system", "subtype": "compact_boundary"}, "it was compacted"),
                         ({"type": "user", "message": {"content": "<command-name>/model</command-name>"}}, "its model or settings"),
                         ({"type": "system", "content": "<command-name>/effort</command-name>"}, "its model or settings")):
            self.ready("c%d" % len(self.box.roster()))
            self.add(dict(row, timestamp=iso(time.time() - AGO)))
            self.is_skipped(why + " ", turn="idle")

    def test_cache_kind(self):
        self.ready("short", rows=call(time.time() - AGO, short=True))
        self.is_skipped("its cache lives only minutes")
        rows = call(time.time() - AGO)
        del rows[1]["message"]["usage"]["cache_creation"]
        self.ready("unknown", rows=rows)
        self.is_skipped("its cache is of an unknown kind")

    def test_small(self):
        self.ready(rows=call(time.time() - AGO, context=49000))
        self.is_skipped("context 49,000 tokens, under 50,000")

    def test_not_quiet_long_enough(self):
        self.ready(ago=2900)
        self.is_skipped("quiet for 48m of 50m")

    def test_too_late(self):
        self.ready(ago=3500)
        self.is_skipped("too late")

    def test_a_long_answer_ages_the_cache_from_its_start(self):
        """The cache was read when the call was sent, not when its answer ended."""
        self.ready(rows=call(time.time() - 3100, sent=time.time() - 3550))
        self.is_skipped("too late")

    def test_rows_written_while_a_call_ran(self):
        """A queued message is no new call, and a call whose own message is not in what was read is of unknown age."""
        t = time.time()
        rows = call(t - AGO, sent=t - 3700)
        self.ready(rows=[rows[0], {"type": "queue-operation", "timestamp": iso(t - AGO - 5)}, rows[1]])
        self.is_skipped("too late")
        self.ready("cut", rows=rows[1:])
        self.is_skipped("too late")

    def test_a_model_picked_by_shortcut(self):
        """It leaves no row in the transcript, only this line on the screen, which counts until the next answer."""
        note = "\x1b[38;5;248m\u2237\x1b[39m \x1b[3m\x1b[38;5;248mModel set to opus (claude-opus-5-6) for this session only\x1b[0m\n"
        done = "\x1b[38;5;231m\u23fa\x1b[39m done\n"
        for n, (screen, why) in enumerate(((done + note, "its model was changed"), (note + done, None))):
            self.steer("screen", screen)
            self.ready("picked-%d" % n)
            self.assertIn(str(why), str(self.why()))

    def test_reopened_after_its_last_call(self):
        """Another --model or --effort leaves no row in the transcript, and the next call would not match the cache."""
        self.steer("started", str(time.time() - 60))
        self.ready()
        self.is_skipped("no model call yet since its Claude was started")

    def test_an_environment_that_cannot_be_read(self):
        self.ready()
        real = kw.holder.procargs
        with mock.patch.object(kw.holder, "procargs", lambda pid: (real(pid)[0], [])):
            self.is_skipped("the environment of its Claude can't be read")

    def test_an_old_row_whose_pid_is_another_program(self):
        self.ready()
        d = os.path.join(self.box.root, "claude", "sessions")
        for n in ("0", "99999999"):  # before and after the real one, whatever the order
            with open(os.path.join(d, n + ".json"), "w") as fh:
                json.dump({"sessionId": self.sid, "pid": os.getpid(), "cwd": "/"}, fh)
        self.assertEqual(kw.live(self.sid)[0]["cwd"], os.path.realpath(self.box.work))

    def test_account_changed(self):
        self.ready()
        self.sign_in(None)
        self.is_skipped("can't tell which account is signed in")
        self.sign_in({"accountUuid": "acct-b", "organizationUuid": "org-a"})
        self.is_skipped("no call yet since the account was seen signed in")
        self.cmd("tick")
        self.assertEqual(self.copies(), [])
        self.sign_in(WHO)  # and back: the cache may be there, but nobody can say so
        self.cmd("tick")
        self.is_skipped("no call yet since the account was seen signed in")
        self.add(*call(time.time() + 1))
        with self.later(3060):
            self.assertIsNone(kw.account_reason(kw.read(self.sid)["start"]))

    def test_a_gap_in_the_runs_says_nothing_about_the_account(self):
        self.ready()
        at = os.path.join(self.box.state, "keep-warm", "account.json")
        with open(at) as fh:
            d = json.load(fh)
        kw.account_seen()
        self.assertIsNone(self.why())
        self.put("keep-warm/account.json", dict(d, seen=time.time() - kw.GAP - 1))
        self.is_skipped("no call yet since the account was seen signed in")  # the dry run says so before the next run does
        kw.account_seen()
        self.is_skipped("no call yet since the account was seen signed in")

    def test_account_near_its_limit(self):
        self.ready()
        full = {"active": "a", "accounts": {"a": {"used": 90, "fetched": time.time()}}}
        with mock.patch.object(rollover, "load_state", lambda: {"phase": "moving"}):
            self.is_skipped("an account rollover is running")
        with mock.patch.object(rollover, "load_state", lambda: {"phase": "done"}):  # it stays there until the next one
            self.assertIsNone(self.why())
        with mock.patch.object(rollover, "settings", lambda: ("auto", 85)):
            for got, why in (((full, ""), "its account is at 90% of a usage limit"), ((None, "no macsub"), "how full its account is")):
                with mock.patch.object(rollover, "reading", lambda: got):
                    self.is_skipped(why)
            full["accounts"]["a"]["used"] = 10
            with mock.patch.object(rollover, "reading", lambda: (full, "")):
                self.assertIsNone(self.why())
                full["accounts"]["a"]["fetched"] -= 20000
                self.is_skipped("macsub's reading is old")
        for left, want in ((900, "its account is at 99% of a usage limit"), (-900, "None")):
            self.share(99, left)
            self.is_skipped(want)

    def test_a_spare_macsub_cannot_read_does_not_hide_the_share(self):
        """macsub exits 2, with the whole list, when one account could not be read live."""
        self.ready()
        fake = os.path.join(self.box.state, "fake-macsub")
        usage = os.path.join(self.box.state, "fake-usage.json")
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\ncat "%s"\nexit 2\n' % usage)
        os.chmod(fake, 0o755)
        now = time.time()
        live = {"name": "a", "active": True, "usage": {"fetchedAt": now * 1000, "weekly": {"pct": 10, "resetsAt": None}}}
        dead = {"name": "b", "active": False, "error": "token refresh failed: oauth error invalid_grant (HTTP 400)"}

        def read(accounts):
            with open(usage, "w") as fh:
                json.dump({"accounts": accounts}, fh)
            try:
                os.remove(os.path.join(rollover._state_dir(), "usage.json"))
            except OSError:
                pass

        with mock.patch.object(rollover, "settings", lambda: ("on", 85)), \
                mock.patch.dict(os.environ, {"FLEET_MACSUB": fake}):
            read([live, dead])
            self.assertIsNone(self.why())
            read([dict(live, error=dead["error"], cached=True)])
            self.is_skipped("can't tell how full its account is (its sign-in expired)")

    def test_a_full_week(self):
        self.ready()
        for kw_, want in ((dict(week=99), "its account is at 99% of a usage limit"), (dict(week=99, week_left=-5), "None")):
            self.share(10, **kw_)
            self.is_skipped(want)

    def test_account_share_unknown(self):
        self.ready()
        self.share(10, ago=6000)
        self.is_skipped("no status-line reading since its last call")
        self.share(99, ago=6000)
        self.is_skipped("no status-line reading since its last call")
        os.unlink(kw.state("shares.json"))
        self.is_skipped("no status-line reading since its last call")

    def told(self, used, reset=9000, week=86400, week_used=10):
        """A status line pipes this payload into the recorder. Returns the 5-hour shares kept."""
        limits = {"seven_day": {"used_percentage": week_used, "resets_at": self.now + week}}
        if used is not None:
            limits["five_hour"] = {"used_percentage": used, "resets_at": self.now + reset}
        subprocess.run([os.path.join(KIT, "bin", "fleet"), "burn", "weekly", "record", "--account", "claude"],
                       input=json.dumps({"rate_limits": limits}), text=True, check=True, timeout=60)
        try:
            with open(kw.state("shares.json")) as fh:
                return sorted(r["used"] for r in json.load(fh)["accounts"])
        except OSError:
            return None

    def test_the_recorder_notes_the_5_hour_share(self):
        self.ready()
        self.now = int(time.time())
        os.unlink(kw.state("shares.json"))
        self.assertIsNone(self.told(5, reset=90000))  # no 5-hour window ends that late
        self.assertIsNone(self.told("?"))
        self.assertEqual(self.told(None), [0])  # a plan with no 5-hour limit
        self.assertIsNone(self.why())
        self.assertEqual(self.told(99), [99])
        self.is_skipped("its account is at 99% of a usage limit")
        self.assertEqual(self.told(40), [99])  # an idle session repeats what its last call was told
        self.assertEqual(self.told(40, reset=60), [99])  # the same from the window before
        self.assertEqual(self.told(None), [99])
        self.assertEqual(self.told(10, week=300000), [10, 99])  # and one of the login before
        self.is_skipped("its account is at 99% of a usage limit")
        self.assertEqual(self.told(3, reset=17900), [3, 10])  # the next window
        self.assertIsNone(self.why())
        with open(os.path.join(self.box.state, "claude-limits.json")) as fh:
            self.assertEqual(list(json.load(fh)["rate_limits"]), ["seven_day"])  # as without keep-warm

    def test_an_old_payload_is_no_news(self):
        self.ready()
        self.now = int(time.time())
        self.share(50, ago=6000)
        self.told(40)
        self.is_skipped("no status-line reading since its last call")
        self.told(50)
        self.assertIsNone(self.why())

    def test_a_full_window_outlives_its_week(self):
        self.ready()
        self.now = int(time.time())
        self.share(99, week_left=-5)
        self.assertEqual(self.told(10), [10, 99])
        self.is_skipped("its account is at 99% of a usage limit")

    def test_a_damaged_note_is_written_anew(self):
        self.ready()
        self.now = int(time.time())
        for bad in ({"accounts": [{"weekReset": "x"}, 5]}, {"accounts": 5}, "no json"):
            self.put("keep-warm/shares.json", bad)
            self.is_skipped("no status-line reading since its last call")
            self.assertEqual(self.told(10), [10])

    def test_the_recorder_does_not_wait_for_the_lock(self):
        self.ready()
        self.now = int(time.time())
        with open(kw.state("shares.lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(self.told(50), [10])
        with open(os.path.join(self.box.state, "claude-limits.json")) as fh:
            self.assertEqual(json.load(fh)["rate_limits"]["seven_day"]["used_percentage"], 10)
        self.assertEqual(self.told(50), [50])

    def test_the_recorder_notes_nothing_while_it_is_off(self):
        self.now = int(time.time())
        self.setting("")
        self.assertIsNone(self.told(5))
        self.assertFalse(os.path.exists(os.path.join(self.box.state, "keep-warm")))

    def test_overnight_names_the_job_only_when_it_is_on(self):
        import fleet_overnight

        def jobs():
            return [j["job"] for j in fleet_overnight.section_timers(time.time(), time.time() + 3600)["schedule"]["jobs"]]
        self.assertIn("keep-warm", jobs())
        self.setting("")
        self.assertNotIn("keep-warm", jobs())

    def test_a_dry_run_that_fails_writes_nothing(self):
        self.ready()
        with mock.patch.object(kw, "why_not", side_effect=TypeError("odd")), mock.patch("builtins.print") as said:
            kw.dry_run()
        self.assertIn("it could not be checked (TypeError: odd)", str(said.call_args_list))
        self.assertFalse(os.path.exists(kw.state("errors.json")))
        self.assertFalse(os.path.exists(os.path.join(self.box.state, "log", "fleet.log")))

    def test_flags_it_does_not_know(self):
        self.ready(flags="--some-new-flag")
        self.is_skipped("it was started with --some-new-flag, which this version does not know")

    def test_another_version_is_installed(self):
        self.ready()
        self.steer("version", "9.9.10")
        self.is_skipped("it runs Claude 9.9.9, and 9.9.10 is installed now")

    def test_an_update_keeps_the_old_version_next_to_the_new(self):
        d = os.path.join(self.box.root, "versions")
        os.makedirs(d)
        for v in ("9.9.9", "9.9.10"):
            with open(os.path.join(d, v), "w") as fh:
                fh.write("#!/bin/sh\necho %s\n" % v)
            os.chmod(os.path.join(d, v), 0o755)
        link = os.path.join(d, "claude")
        os.symlink("9.9.10", link)
        self.assertEqual(kw.binary([link], "9.9.10", dict(os.environ)), [link])
        self.assertEqual(kw.binary([link], "9.9.9", dict(os.environ)), [os.path.join(os.path.realpath(d), "9.9.9")])
        self.assertRaises(kw.Skip, kw.binary, [link], "9.9.8", dict(os.environ))

    def test_process_gone_or_changed(self):
        self.ready(rows=call(time.time() - AGO, version="9.9.8"))
        self.is_skipped("it changed its Claude version")
        d = os.path.join(self.box.root, "claude", "sessions")
        for p in os.listdir(d):
            os.unlink(os.path.join(d, p))
        self.is_skipped("its Claude process can't be found", turn="idle")

    def test_settings_that_cannot_be_read(self):
        self.ready(flags="--settings /nowhere/settings.json")
        self.is_skipped("the settings it was started with can't be read")

    def test_a_claude_folder_of_its_own(self):
        self.ready(home=os.environ["FLEET_CLAUDE_HOME"])
        self.assertIsNone(self.why())
        self.ready("other", home=os.path.join(self.box.root, "other"))
        self.is_skipped("it has a Claude folder of its own")

    def test_no_model(self):
        rows = call(time.time() - AGO, requestedModel=None)
        del rows[1]["message"]["model"]
        self.ready(rows=rows)
        self.is_skipped("can't tell which model it runs")


class Transcript(Case):
    def test_a_call_in_several_rows_is_one(self):
        t = time.time()
        rows = call(t - 100, sent=t - 130, mid="m1") + call(t - 90, mid="m1")[1:]
        self.ready(rows=rows)
        got = kw.read(self.sid)
        self.assertEqual((len(got["calls"]), int(got["start"]), int(got["called"]), got["context"]),
                         (1, int(t - 130), int(t - 90), CONTEXT))

    def test_side_rows_and_errors_are_no_call(self):
        t = time.time()
        self.ready(rows=call(t - 100) + [dict(r, isSidechain=True) for r in call(t - 50, context=9000)])
        self.assertEqual(kw.read(self.sid)["context"], CONTEXT)

    def test_launch_flags(self):
        self.assertEqual(kw.split(["node", "/b/claude", "--model=opus", "--tools", "Bash", "Read", "--resume", "x", "--", "hi"]),
                         (["node", "/b/claude"], ["--tools", "Bash", "Read"], {"--model": "opus", "--resume": "x"}))
        self.assertEqual(kw.split(["claude", "--append-system-prompt", "- be brief", "--resume", "--model", "opus"]),
                         (["claude"], ["--append-system-prompt", "- be brief"], {"--resume": "", "--model": "opus"}))
        self.assertRaises(kw.Skip, kw.split, ["node", "/b/other"])


class WithCompact(Case):
    def test_kept_warm_is_not_compacted(self):
        self.ready()
        self.setting(ON + '[idle_compact]\nworker = "45m"\n')

        def why(**got):
            return kw.for_compact(self.name, self.box.roster()[self.name],
                                  dict({"called": kw.read(self.sid)["called"], "context": CONTEXT}, **got))
        self.assertEqual(why(), (0, True))
        self.assertIn("it is kept warm", str(ic.why_not(self.name, self.box.roster()[self.name], ic.facts()[self.name],
                                                        (2700, 100000))[0]))
        self.assertEqual(why(context=40000), (0, False))
        self.setting('[idle_compact]\nworker = "45m"\n')
        self.assertEqual(why(), (0, False))
        self.assertNotIn("it is kept warm", str(ic.why_not(self.name, self.box.roster()[self.name],
                                                           ic.facts()[self.name], (2700, 100000))[0]))

    def test_one_that_gets_no_ping_is_compacted_as_before(self):
        self.setting('[keep_warm]\nworker = "55m"\n[idle_compact]\nworker = "45m"\n')
        self.ready(ago=3400, flags="--some-new-flag")
        entry, got = self.box.roster()[self.name], {"called": kw.read(self.sid)["called"], "context": CONTEXT}
        self.assertTrue(kw.for_compact(self.name, entry, got)[1])
        kw.tick()  # says why it gets none
        self.assertFalse(kw.for_compact(self.name, entry, got)[1])
        kw.note_skip(self.name, entry, "quiet for 1m of 55m", got["called"])  # it is over
        self.assertTrue(kw.for_compact(self.name, entry, got)[1])
        with self.later(100):  # and with no run at all, there is still time to compact
            self.assertFalse(kw.for_compact(self.name, entry, got)[1])

    def test_a_finished_one_is_compacted_as_before(self):
        self.setting('[keep_warm]\nworker = "55m"\n[idle_compact]\nworker = "45m"\n')
        self.ready(ago=2800)
        entry, got = self.box.roster()[self.name], {"called": kw.read(self.sid)["called"], "context": CONTEXT}
        seen = ic.facts()
        with mock.patch.object(ic, "facts", lambda *a, **k: {self.name: dict(seen[self.name], goalState="achieved")}):
            kw.tick()  # turned away before its transcript is read, so its record names no call
        self.assertEqual(self.rec(), {"session_id": self.sid, "skip": "its goal is achieved"})
        self.assertEqual(kw.for_compact(self.name, entry, got), (0, False))
        kw.tick()
        self.assertEqual(kw.for_compact(self.name, entry, got), (0, True))

    def test_not_while_a_ping_runs(self):
        self.ready()
        entry, got = self.box.roster()[self.name], {"called": kw.read(self.sid)["called"], "context": CONTEXT}
        for ago, want in ((5, True), (600, False)):
            kw.write_record(self.name, {"session_id": self.sid, "called": got["called"], "n": 1, "bad": kw.UNFINISHED,
                                        "at": time.time() - ago})
            self.assertEqual(kw.for_compact(self.name, entry, got)[1], want)

    def test_after_the_last_ping_it_may_be(self):
        self.ready(ago=9000)
        warm = time.time() - 2800
        got = {"called": kw.read(self.sid)["called"], "context": CONTEXT}
        for rec, want in ((dict(n=2, bad=None), True), (dict(n=3, bad=None), False), (dict(n=1, bad="x"), False)):
            kw.write_record(self.name, dict(rec, session_id=self.sid, called=got["called"], warm=warm))
            self.assertEqual(kw.for_compact(self.name, self.box.roster()[self.name], got), (warm, want))


def fleet_limit():
    import fleet_stopped
    return fleet_stopped.LIMIT


if __name__ == "__main__":
    unittest.main(verbosity=2)
