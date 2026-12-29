"""fleet watch live-nudge (issue #134; LISTEN's since #208): a resumed LISTEN is told to arm the live-call watch, and
a new live transcript file reaches LISTEN's inbox and wakes it, without a Monitor. Runs the module the way the hook and its tmux window do
(subprocesses), against a temp FLEET_STATE and a fake tmux; never the real fleet, LISTEN or recordings dir."""
# own-tmux: tmux here is a fake script on PATH, no real server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NUDGE = os.path.join(ROOT, "lib", "fleet_live_nudge.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
from test_mesh import FAKE_TMUX, FLEET_FAKE, calls, keys  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

TMUX = FAKE_TMUX.replace("  list-panes)", "  new-window|new-session) printf '%%77\\n' ;;\n"
                         "  has-session) if [ -f \"$0.nobg\" ]; then exit 1; fi ;;\n  list-panes)", 1)
assert TMUX != FAKE_TMUX
# issue #190: with a "$0.ptyfail" counter K > 0 the next K pane-creating calls fail the way tmux does when the machine's
# pty pool runs dry (text from "$0.ptyerr" when set), serially, with no load; each failure counts K down
PTY = """case "$3" in
  new-window|new-session|split-window)
    k=$(cat "$0.ptyfail" 2>/dev/null || echo 0)
    if [ "$k" -gt 0 ]; then
      echo $((k - 1)) > "$0.ptyfail"
      if [ -f "$0.ptyerr" ]; then cat "$0.ptyerr" >&2; else echo "create window failed: fork failed: Device not configured" >&2; fi
      exit 1
    fi ;;
esac
case "$3" in"""
TMUX = TMUX.replace('case "$3" in', PTY, 1)
assert "ptyfail" in TMUX


class TestLiveNudge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="livenudge-")
        self.state = os.path.join(self.tmp, "state")
        self.live = os.path.join(self.tmp, "rec", ".live")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.state, self.live, self.bin):
            os.makedirs(d)
        self.tmux = os.path.join(self.bin, "tmux")
        self.fleet = os.path.join(self.bin, "fleet")
        for p, body in ((self.tmux, TMUX), (self.fleet, FLEET_FAKE)):
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        # `tick` (issue #605) runs the same check as `fleet tick`: keep it off the host's home and browser
        self.env = dict(no_host_tick(dict(os.environ), self.tmp), FLEET_STATE=self.state, FLEET_TMUX_SOCKET="testsock", FLEET_TMUX_SESSION="fleet",
                        FLEET_LIVE_GLOB=os.path.join(self.live, "*.jsonl"), FLEET_BIN=self.fleet,
                        FLEET_CLAUDE_JSON=os.path.join(self.tmp, "claude.json"),
                        CODEX_HOME=os.path.join(self.tmp, "codex"), KIRO_HOME=os.path.join(self.tmp, "kiro"),
                        FLEET_AGY_HOME=os.path.join(self.tmp, "agy"), XDG_CONFIG_HOME=os.path.join(self.tmp, "xdg"),
                        FLEET_WAKE_SPAWN="0", FLEET_WAKE_QUIET="0", CLAUDECODE="",
                        # the pty-failure retries (#190) keep their order and bound, with 1/20 of the backoff sleeps
                        FLEET_PANE_RETRY_BACKOFF_SCALE="0.05",
                        PATH=self.bin + os.pathsep + os.environ.get("PATH", ""))
        self.env.pop("FLEET_LIVE_TO", None)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"LISTEN": {"name": "LISTEN", "cli": "claude", "mode": "desk", "pane": "%5", "status": "live",
                                 "session_id": "u-listen", "port": None}}, f)
        self.panes("%1\n%5\n")
        open(self.tmux + ".nobg", "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def panes(self, text):
        with open(self.tmux + ".panes", "w") as f:
            f.write(text)

    def nudge(self, *args, stdin=""):
        p = subprocess.run([sys.executable, NUDGE] + list(args), input=stdin, env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def inbox(self):
        p = os.path.join(self.state, "inbox", "LISTEN.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def new_live(self, name, age=0):
        p = os.path.join(self.live, name)
        with open(p, "w") as f:
            f.write('{"clock":"09:00:01","name":"A","text":"hello"}\n')
        if age:
            t = time.time() - age
            os.utime(p, (t, t))
        return p

    def tmux_calls(self):
        return calls(self.tmux) if os.path.exists(self.tmux + ".argv") else []

    def test_simulated_resume_then_new_live_file_wakes_listen(self):
        # 1. the resume: LISTEN's SessionStart hook prints the arm text and starts the watcher window
        out = json.loads(self.nudge("hook", stdin=json.dumps({"hook_event_name": "SessionStart", "source": "resume"})))
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        self.assertIn("LISTEN session resume: arm the live-call watch now", ctx["additionalContext"])
        self.assertIn("started in tmux session fleet-bg (pane %77)", ctx["additionalContext"])
        nw = [c for c in self.tmux_calls() if "new-session" in c or "new-window" in c]
        self.assertEqual(len(nw), 1)
        self.assertEqual(nw[0][2:9], ["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "fleet-bg"],
                         "its own session, never a window of the fleet session")
        self.assertTrue(nw[0][-1].endswith("fleet_live_nudge.py run"), nw[0][-1])
        # control: nothing in LISTEN's inbox yet, no keys typed
        self.assertEqual(self.inbox(), [])
        self.assertEqual(keys(self.tmux), [])
        # 2. a call starts: a new live transcript appears; one watcher pass (what the window runs)
        path = self.new_live("call-0901.jsonl")
        self.nudge("run", "--once")
        lines = self.inbox()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["from"], "live-nudge")
        self.assertTrue(lines[0]["text"].startswith("LIVE-CALL new live transcript: %s (call started" % path), lines[0]["text"])
        typed = [c for c in keys(self.tmux) if "%5" in c]
        self.assertTrue(typed, "LISTEN was not woken: %r" % keys(self.tmux))
        self.assertEqual(calls(self.fleet) if os.path.exists(self.fleet + ".argv") else [], [], "no reopen")
        # 3. the same file again: announced once
        self.nudge("run", "--once")
        self.assertEqual(len(self.inbox()), 1)

    def test_hook_on_startup_names_the_fresh_transcript_and_does_not_double_start(self):
        path = self.new_live("call-a.jsonl")
        out = json.loads(self.nudge("hook", stdin='{"source":"startup"}'))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("LISTEN session startup", out)
        self.assertIn("Newest live transcript: %s." % path, out)

    def test_old_file_is_not_announced(self):
        self.new_live("yesterday.jsonl", age=4000)
        self.nudge("run", "--once")
        self.assertEqual(self.inbox(), [])

    def test_stopped_listen_keeps_the_file_pending_and_is_never_reopened(self):
        self.panes("%1\n")  # LISTEN's pane is gone: fleet stop during an account swap
        path = self.new_live("call-b.jsonl")
        self.nudge("run", "--once")
        self.assertEqual(self.inbox(), [], "nothing delivered while LISTEN is down")
        self.assertFalse(os.path.exists(self.fleet + ".argv"), "the watcher must not reopen LISTEN")
        self.panes("%1\n%5\n")  # LISTEN is back (desks up --resume)
        self.nudge("run", "--once")
        texts = [x["text"] for x in self.inbox()]
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("LIVE-CALL new live transcript: %s (call started" % path), texts[0])

    def test_a_second_run_while_one_holds_the_lock_exits(self):
        import fcntl
        os.makedirs(os.path.join(self.state, "live-nudge"), exist_ok=True)
        lk = open(os.path.join(self.state, "live-nudge", "run.lock"), "a+")
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            self.assertIn("another watcher already runs", self.nudge("run", "--once"))
            self.assertIn("already running", self.nudge("ensure"))
            self.assertEqual([c for c in self.tmux_calls() if "new-window" in c or "new-session" in c], [])
        finally:
            lk.close()

    def test_ensure_adds_a_window_when_the_bg_session_exists(self):
        os.remove(self.tmux + ".nobg")
        self.assertIn("started in tmux session fleet-bg", self.nudge("ensure"))
        nw = [c for c in self.tmux_calls() if "new-window" in c]
        self.assertEqual(nw[0][2:10], ["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=fleet-bg:", "-n"])

    def ptyfail(self, k, err=None):
        with open(self.tmux + ".ptyfail", "w") as f:
            f.write("%d\n" % k)
        if err:
            with open(self.tmux + ".ptyerr", "w") as f:
                f.write(err + "\n")

    def ptyleft(self):
        with open(self.tmux + ".ptyfail") as f:
            return int(f.read().strip())

    def pane_calls(self):
        return [c for c in self.tmux_calls() if "new-window" in c or "new-session" in c]

    def test_ensure_rides_out_pty_fork_failures_new_session_issue_190(self):
        self.ptyfail(3)
        out = self.nudge("ensure")
        self.assertIn("started in tmux session fleet-bg (pane %77)", out)
        self.assertEqual(self.ptyleft(), 0)
        self.assertEqual(len(self.pane_calls()), 4)

    def test_ensure_rides_out_pty_fork_failures_new_window_issue_190(self):
        os.remove(self.tmux + ".nobg")
        self.ptyfail(3, "create pty failed")
        out = self.nudge("ensure")
        self.assertIn("started in tmux session fleet-bg (pane %77)", out)
        self.assertEqual(self.ptyleft(), 0)
        self.assertEqual([c[2] for c in self.pane_calls()], ["new-window"] * 4)

    def test_hook_rides_out_pty_fork_failures_issue_190(self):
        self.ptyfail(2)
        ctx = json.loads(self.nudge("hook", stdin='{"source":"resume"}'))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("started in tmux session fleet-bg (pane %77)", ctx)
        self.assertEqual(self.ptyleft(), 0)

    def test_control_a_pool_that_stays_dry_gives_up_within_the_bound_issue_190(self):
        # must-fail control: the shim fails more times than the retry bound allows
        self.env["FLEET_PANE_RETRY"] = "1"
        self.ptyfail(100000)
        t0 = time.time()
        out = self.nudge("ensure")
        took = time.time() - t0
        self.assertIn("could not start its tmux window in session fleet-bg", out)
        self.assertIn("fork failed: Device not configured", out)
        self.assertLess(took, 10, out)
        self.assertGreater(len(self.pane_calls()), 1)  # it did retry before giving up
        ctx = json.loads(self.nudge("hook", stdin="{}"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("arm the live-call watch now", ctx)  # the hook still gives WATCH its ARM text
        self.assertIn("could not start its tmux window", ctx)

    def test_an_existing_session_is_not_retried_issue_190(self):
        self.ptyfail(100000, "duplicate session: fleet-bg")
        t0 = time.time()
        out = self.nudge("ensure")
        self.assertIn("duplicate session: fleet-bg", out)
        self.assertEqual(len(self.pane_calls()), 1)
        self.assertLess(time.time() - t0, 5)

    def test_hook_never_fails_loud(self):
        self.env["FLEET_LIVE_TO"] = "bad name!"
        out = json.loads(self.nudge("hook", stdin="not json"))
        self.assertIn("arm the live-call watch now", out["hookSpecificOutput"]["additionalContext"])

    def write_live(self, name, started=None, ended=False, age=0):
        p = os.path.join(self.live, name)
        meta = {"meta": {"started": started if started is not None else time.time(), "ended": ended,
                         "updated": time.time()}}
        with open(p, "w") as f:
            f.write(json.dumps(meta) + "\n" + '{"clock":"09:00:01","name":"A","text":"hello"}\n')
        if age:
            t = time.time() - age
            os.utime(p, (t, t))
        return p

    def test_new_file_reaches_listen_within_60s_in_the_normal_loop_issue_136(self):
        proc = subprocess.Popen([sys.executable, NUDGE, "run", "--poll", "1"], env=self.env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)  # the watcher is up and has scanned an empty dir
            t0 = time.time()
            path = self.write_live("call-new.jsonl")
            while time.time() - t0 < 60 and not self.inbox():
                time.sleep(0.2)
            took = time.time() - t0
        finally:
            proc.terminate()
            proc.wait(10)
        lines = self.inbox()
        self.assertEqual(len(lines), 1, "no nudge within 60s")
        self.assertLess(took, 60)
        self.assertTrue(lines[0]["text"].startswith("LIVE-CALL new live transcript: %s" % path), lines[0]["text"])

    def test_nudge_names_the_call_age_issue_136(self):
        self.write_live("call-old-start.jsonl", started=time.time() - 36 * 60)
        self.nudge("run", "--once")
        text = self.inbox()[0]["text"]
        self.assertIn("call started 36 min ago", text)

    def test_renudge_while_growing_without_ack_issue_136(self):
        self.env.update(FLEET_LIVE_RENUDGE_SECS="2", FLEET_LIVE_GROW_SECS="120")
        path = self.write_live("call-long.jsonl")
        self.nudge("run", "--once")
        self.assertEqual(len(self.inbox()), 1)
        self.nudge("run", "--once")  # inside the window: no re-nudge
        self.assertEqual(len(self.inbox()), 1)
        time.sleep(2.2)
        os.utime(path)  # still growing, no ack: the Monitor may have expired
        self.nudge("run", "--once")
        texts = [x["text"] for x in self.inbox()]
        self.assertEqual(len(texts), 2, texts)
        self.assertTrue(texts[1].startswith("LIVE-CALL re-arm: %s is still growing" % path), texts[1])
        self.assertIn("fleet watch live-nudge ack", texts[1])
        # an ack (or the tee heartbeat) holds the next re-nudge off
        time.sleep(2.2)
        self.nudge("ack")
        os.utime(path)
        self.nudge("run", "--once")
        self.assertEqual(len(self.inbox()), 2, "acked: no re-nudge")
        # the call stopped growing: no re-nudge even with a stale ack
        time.sleep(2.2)
        t = time.time() - 600
        os.utime(path, (t, t))
        self.nudge("run", "--once")
        self.assertEqual(len(self.inbox()), 2, "not growing: no re-nudge")

    def test_no_renudge_once_the_transcript_says_ended_issue_136(self):
        self.env.update(FLEET_LIVE_RENUDGE_SECS="1")
        path = self.write_live("call-end.jsonl")
        self.nudge("run", "--once")
        time.sleep(1.2)
        self.write_live("call-end.jsonl", ended=True)
        self.nudge("run", "--once")
        self.assertEqual(len(self.inbox()), 1)
        self.assertTrue(os.path.exists(path))

    def test_tee_passes_lines_through_and_refreshes_the_heartbeat_issue_136(self):
        hb = os.path.join(self.state, "live-nudge", "heartbeat")
        out = self.nudge("tee", stdin="a\nb\n")
        self.assertEqual(out, "a\nb\n")
        self.assertTrue(os.path.exists(hb))
        self.assertLess(time.time() - os.path.getmtime(hb), 30)

    def test_a_file_announced_before_a_restart_gets_no_instant_renudge_issue_136(self):
        self.env.update(FLEET_LIVE_RENUDGE_SECS="2")
        path = self.write_live("call-restart.jsonl")
        os.makedirs(os.path.join(self.state, "live-nudge"), exist_ok=True)
        with open(os.path.join(self.state, "live-nudge", "seen.json"), "w") as f:
            json.dump({path: "2026-12-01T15:01:00Z"}, f)  # an older watcher announced it; no nudged.json, no heartbeat
        self.nudge("run", "--once")
        self.assertEqual(self.inbox(), [], "no re-nudge on first sight after a restart")
        time.sleep(2.2)
        os.utime(path)
        self.nudge("run", "--once")
        texts = [x["text"] for x in self.inbox()]
        self.assertEqual(len(texts), 1, texts)
        self.assertIn("for 0 min", texts[0])

    def test_listen_role_guard_lets_listen_ack_and_tee_issue_136(self):
        guard = os.path.join(ROOT, "lib", "fleet_role_guard.py")
        for tool in ("Bash", "Monitor"):
            for cmd in ("fleet watch live-nudge ack",
                        "whosaid live follow --agent --cursor-file /tmp/c | fleet watch live-nudge tee"):
                out = subprocess.run([sys.executable, guard, "match", "listen", tool, cmd], stdout=subprocess.PIPE,
                                     universal_newlines=True, timeout=30).stdout.strip()
                self.assertEqual(out, "allow", (tool, cmd))

    # issue #505: the 1.0 update retires LISTEN and INBOX takes live calls from intake's own LIVE-CALL notices
    def retire_listen(self):
        with open(os.path.join(self.state, "roster.json")) as f:
            roster = json.load(f)
        roster["LISTEN"]["status"] = "parked"  # the update leaves the row, so a rollback can reopen the session
        roster["INBOX"] = {"name": "INBOX", "cli": "claude", "mode": "desk", "pane": "%6", "status": "live",
                           "session_id": "u-inbox", "port": None}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({"LISTEN": {"since": "2026-12-09T00:00:00Z", "by": "fleet update", "why": None, "retired": True,
                                  "prior": None}}, f)
        with open(os.path.join(self.state, "live-nudge.json"), "w") as f:
            json.dump({"inbox": True, "inboxProbes": True}, f)
        self.panes("%1\n%5\n%6\n")

    def lines_of(self, lane):
        p = os.path.join(self.state, "inbox", lane + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def test_a_retired_listen_gets_no_nudge_and_nothing_waits_for_it_issue_505(self):
        self.retire_listen()
        self.new_live("call-r.jsonl")
        out = self.nudge("run", "--once")
        self.assertNotIn("pending", out)
        self.assertIn("for nobody (LISTEN is gone", out)
        self.assertEqual(self.lines_of("LISTEN"), [])
        self.assertEqual([x for x in self.lines_of("INBOX") if x.get("from") == "live-nudge"], [],
                         "INBOX follows intake's LIVE-CALL notices, never this watcher's Monitor text")
        self.assertFalse(os.path.exists(os.path.join(self.state, "live-nudge", "seen.json")), "nothing waits")
        self.assertIn("to none (LISTEN is gone", self.nudge("status"))

    def test_an_explicit_target_still_wins_after_listen_is_retired_issue_505(self):
        self.retire_listen()
        self.new_live("call-env.jsonl")
        self.env["FLEET_LIVE_TO"] = "INBOX"
        self.nudge("run", "--once")
        got = [x["text"] for x in self.lines_of("INBOX") if x.get("from") == "live-nudge"]
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("LIVE-CALL new live transcript:"), got[0])
        del self.env["FLEET_LIVE_TO"]
        with open(os.path.join(self.state, "live-nudge.json"), "w") as f:
            json.dump({"inbox": True, "to": "INBOX"}, f)
        self.new_live("call-file.jsonl")
        self.nudge("run", "--once")
        got = [x["text"] for x in self.lines_of("INBOX") if x.get("from") == "live-nudge"]
        self.assertEqual(len(got), 2, got)
        self.assertIn("call-file.jsonl", got[1])
        self.assertEqual(self.lines_of("LISTEN"), [])

    def assert_override_of_a_retired_desk_is_dropped(self, src):
        self.new_live("call-o.jsonl")
        out = self.nudge("run", "--once")
        self.assertNotIn("pending", out)
        self.assertIn("for nobody (%s names LISTEN, a retired desk" % src, out)
        self.assertEqual(self.lines_of("LISTEN"), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "live-nudge", "seen.json")))
        self.assertIn("to none (%s names LISTEN, a retired desk" % src, self.nudge("status"))

    def test_a_to_key_that_names_a_retired_listen_is_dropped_issue_505(self):
        self.retire_listen()
        with open(os.path.join(self.state, "live-nudge.json"), "w") as f:
            json.dump({"inbox": True, "inboxProbes": True, "to": "LISTEN"}, f)
        self.assert_override_of_a_retired_desk_is_dropped('live-nudge.json "to"')

    def test_a_lower_case_override_of_a_retired_listen_is_dropped_issue_505(self):
        self.retire_listen()
        self.env["FLEET_LIVE_TO"] = "listen"
        self.new_live("call-l.jsonl")
        out = self.nudge("run", "--once")
        self.assertIn("for nobody (FLEET_LIVE_TO names listen, a retired desk", out)
        self.assertNotIn("pending", out)

    def test_fleet_live_to_that_names_a_retired_listen_is_dropped_issue_505(self):
        self.retire_listen()
        self.env["FLEET_LIVE_TO"] = "LISTEN"
        self.assert_override_of_a_retired_desk_is_dropped("FLEET_LIVE_TO")

    def test_a_damaged_desks_off_file_sends_nothing_and_the_watcher_lives_issue_505(self):
        self.retire_listen()
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            f.write("{")
        self.new_live("call-d.jsonl")
        out = self.nudge("run", "--once")
        self.assertNotIn("pending", out)
        self.assertEqual(self.lines_of("LISTEN"), [])

    # issue #605: fleet tick's live-call check
    def tick_setup(self, inbox=True, switch=0, ended=False, scanned_ago=3600):
        with open(os.path.join(self.state, "live-nudge.json"), "w") as f:
            json.dump({"inbox": inbox}, f)
        sw = os.path.join(self.bin, "switch")
        with open(sw, "w") as f:
            f.write('#!/bin/sh\n[ "$*" = "inbox source-enabled live" ] || exit 99\nexit %d\n' % switch)
        os.chmod(sw, 0o755)
        self.env["FLEET_BIN"] = sw
        with open(os.path.join(self.state, "roster.json")) as f:
            roster = json.load(f)
        roster["INBOX"] = {"name": "INBOX", "cli": "claude", "mode": "desk", "pane": "%6", "status": "live",
                           "session_id": "u-inbox", "port": None}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.panes("%1\n%5\n%6\n")
        with open(os.path.join(self.live, "call.jsonl"), "w") as f:
            f.write(json.dumps({"meta": {"started": time.time() - 120, "ended": ended}}) + "\n")
            f.write(json.dumps({"n": 0, "t": 3, "who": "them", "text": "words"}) + "\n")
        self.scanned(scanned_ago)

    def scanned(self, ago):
        d = os.path.join(self.state, "live-intake")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "local-scan.json"), "w") as f:
            f.write(json.dumps(time.time() - ago) + "\n")

    def stale_lines(self):
        p = os.path.join(self.state, "inbox", "DECIDE.jsonl")
        if not os.path.exists(p):
            return []
        return [m["text"] for m in map(json.loads, open(p).read().splitlines()) if m["text"].startswith("LIVE-INTAKE")]

    def test_tick_restarts_the_watcher_and_tells_decide_once_per_stale_streak(self):
        self.tick_setup()
        out = self.nudge("tick")
        self.assertIn("live-nudge: started", out)
        self.assertEqual(len(self.stale_lines()), 1, out)
        self.assertIn("60 min", self.stale_lines()[0])
        self.nudge("tick")
        self.assertEqual(len(self.stale_lines()), 1)
        self.scanned(1)
        self.nudge("tick")
        self.assertEqual(len(self.stale_lines()), 1)
        self.scanned(600)
        self.nudge("tick")
        self.assertEqual(len(self.stale_lines()), 2)

    def test_tick_is_quiet_without_an_active_call_or_with_intake_off(self):
        for kw in ({"ended": True}, {"switch": 1}, {"scanned_ago": 5}):
            with self.subTest(**kw):
                self.tick_setup(**kw)
                self.nudge("tick")
                self.assertEqual(self.stale_lines(), [])
        self.tick_setup(inbox=False)
        self.assertNotIn("started", self.nudge("tick"))
        self.assertEqual(self.stale_lines(), [])


if __name__ == "__main__":
    unittest.main()
