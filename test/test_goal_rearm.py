"""issue #259: a GOAL WAIT marker re-arms a Claude lane's /goal on the next message that can unblock it.

deliver() starts the re-arm only for a message from ROUTE or DECIDE or one naming a waiting call id, never for a
record-only note or peer chatter. goal_rearm() types the regenerated /goal in chunks only into an idle lane with an
empty input box, confirms Goal set in the transcript, and tells ROUTE once when it cannot.
Every test runs on its own mktemp FLEET_STATE, Claude home and fake tmux."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_panes import LIST_PANES, SPLIT_JOINED  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
GOAL = os.path.join(ROOT, "bin", "fleet-goal")

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)

# A fake tmux for one idle Claude prompt. `send-keys -l` APPENDS to the input (chunked typing), Enter submits: it
# clears the input and, unless $0.noset exists, writes the Goal set row Claude Code would write to the transcript.
# Like a real pane, the input wraps at 80 columns with a 2-space indent and the cursor sits on its last row, so a
# long /goal spans more rows than a one-line pointer (live finding: an 11-row /goal read as None).
# $0.screen overrides the screen (a draft in the box); $0.drop makes typed text never land; $0.lag delays drawing the
# typed text's tail for a few captures (the live TUI lags send-keys).
# Like real tmux (3.6b, issue #310) an argument ending in `;` is a command separator: `send-keys -l 'a;'` types `a`,
# and `a\;` types `a;`. $0.scroll draws a tall box the way Claude Code 2.1.335 does: the last 5 rows under a
# `─── ↑ N more ───` rule instead of the prompt row; $0.label adds a session name at the rule's right end, as a named
# session (`claude -n <lane>`, every kit lane) draws it in 2.1.337 (issue #372). $0.lose loses the second key of the next typed chunk once.
# Like real tmux, a literal starting with `-` and no `--` before it is a flag: exit 1 (issue #314). $0.failat N fails
# the Nth typed chunk. $0.onerow makes C-k kill only one 78-char row, as Claude Code's box does with a wrapped /goal
# (live, 2.1.335: C-a C-k leaves the rest; one C-c clears the whole box). $0.queued makes Enter write what Claude Code
# writes for a /goal queued behind a running turn (issue #322): a goal_status sentinel and a queued_command attachment
# whose prompt starts with `Goal set:`, and no <local-command-stdout> row.
# Issue #364: $0.hide makes a box holding typed text unreadable (no prompt row on screen, the cursor on an output row).
# Issue #349: $0.plain N makes Enter submit the typed text minus its first N chars as a plain user prompt (the head lost
# while a compaction ended, the tail sent as a turn); $0.enqueue makes Enter write only the queue-operation enqueue of a
# /goal queued behind a running turn (set later, or never); $0.onenter is a sh script Enter runs (a park landing).
# Issue #550: $0.atchunk N runs the sh script $0.atchunk.sh before the Nth typed chunk lands (a park's C-c mid-typing);
# Enter on typed text that does not start with `/goal ` writes it as a plain user prompt, as Claude Code would.
# $0.color draws the typed `/goal` word in colour and the rest plain, as Claude Code does (captured 2026-12-09).
# Issue #876: $0.torn N makes the Nth capture with text in the box a torn frame: its last row drawn twice, the way a
# capture taken while Claude Code redraws a growing box under load reads; $0.torn.n K makes K torn captures in a row.
FAKE_TMUX = r"""#!/bin/sh@SPLIT_JOINED@for a in "$@"; do printf '%s\n' "$a"; done >> "$0.argv"
printf -- '--END--\n' >> "$0.argv"
drawn() {  # the input text the TUI shows now: the typed text, minus its tail while a lag is pending
  if [ -s "$0.typed" ] && [ -s "$0.lag" ]; then head -c "$(( $(wc -c < "$0.typed") - 10 ))" "$0.typed"
  else cat "$0.typed" 2>/dev/null; fi
}
full() {
  e=$(printf '\033')
  if [ -f "$0.color" ]; then printf '\342\235\257 %s' "$(drawn)" | fold -w 80 | sed "2,\$s/^/  /;1s#/goal#${e}[38;5;153m/goal${e}[39m#"
  else printf '\342\235\257 %s' "$(drawn)" | fold -w 80 | sed '2,$s/^/  /'; fi
  printf '\n'
}
box() {
  if [ -f "$0.scroll" ] && [ "$(full | wc -l)" -gt 5 ]; then
    printf '\342\224\200\342\224\200\342\224\200 \342\206\221 %d more \342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200' "$(( $(full | wc -l) - 5 ))"
    if [ -s "$0.label" ]; then printf '\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200 %s \342\224\200' "$(cat "$0.label")"; fi
    printf '\n'
    full | tail -n 5
  else full; fi
}
case "$3" in
  capture-pane)
    if [ -f "$0.screen" ]; then cat "$0.screen"
    elif [ -f "$0.hide" ] && [ -s "$0.typed" ]; then printf '\noutput row one\noutput row two\n'
    elif [ -f "$0.torn" ] && [ -s "$0.typed" ] && [ "$(cat "$0.torn")" -le 1 ]; then  # issue #876: one torn frame
      n=$(cat "$0.torn.n" 2>/dev/null || echo 1); [ "$n" -le 1 ] && rm -f "$0.torn" "$0.torn.n" || echo $(( n - 1 )) > "$0.torn.n"
      box | sed '$p'
    else [ -f "$0.torn" ] && [ -s "$0.typed" ] && echo $(( $(cat "$0.torn") - 1 )) > "$0.torn"
      box; if [ -s "$0.typed" ] && [ -s "$0.lag" ]; then tail -c +2 "$0.lag" > "$0.lag.t"; mv "$0.lag.t" "$0.lag"; fi
    fi ;;
  display-message)
    if [ "$4" = "-p" ]; then
      if [ -f "$0.screen" ]; then printf '2\t0\t0\n'
      elif [ -f "$0.hide" ] && [ -s "$0.typed" ]; then printf '0\t2\t0\n'; else printf '2\t%d\t0\n' "$(( $(box | wc -l) - 1 ))"; fi
    fi ;;
  list-clients) ;;
  send-keys)
    if [ "$6" = "-l" ]; then
      if [ "$7" = "--" ]; then lit=$8
      else lit=$7; case "$lit" in -?*) echo "command send-keys: unknown flag ${lit%"${lit#??}"}" >&2; exit 1 ;; esac
      fi
      if [ -f "$0.failat" ]; then  # the Nth typed chunk fails, the way a tmux error would
        n=$(( $(cat "$0.failat") - 1 )); echo "$n" > "$0.failat"
        if [ "$n" -le 0 ]; then rm -f "$0.failat"; echo "fake failure" >&2; exit 1; fi
      fi
      if [ -f "$0.atchunk" ]; then  # issue #550: before the Nth typed chunk lands, run $0.atchunk.sh (a park's C-c)
        n=$(( $(cat "$0.atchunk") - 1 )); echo "$n" > "$0.atchunk"
        if [ "$n" -le 0 ]; then rm -f "$0.atchunk"; sh "$0.atchunk.sh"; fi
      fi
      case "$lit" in *'\;') lit="${lit%??};" ;; *';') lit="${lit%;}" ;; esac
      if [ -f "$0.lose" ]; then rm -f "$0.lose"; lit="${lit%"${lit#?}"}${lit#??}"; fi
      [ -f "$0.drop" ] || printf '%s' "$lit" >> "$0.typed";
    elif [ "$6" = "Enter" ]; then
      [ -f "$0.onenter" ] && sh "$0.onenter"
      if [ -f "$0.plain" ]; then  # issue #349: the head is gone, the tail runs as a plain prompt
        python3 -c 'import json,sys; print(json.dumps({"type":"user","message":{"role":"user","content":open(sys.argv[1]).read()[int(sys.argv[2]):]}}))' "$0.typed" "$(cat "$0.plain")" >> "$GOAL_TRANSCRIPT"
      elif [ -f "$0.enqueue" ]; then  # issue #349: queued behind a running turn, not set yet
        printf '{"type":"queue-operation","operation":"enqueue","content":"Goal set: x"}\n' >> "$GOAL_TRANSCRIPT"
      elif [ -f "$0.queued" ]; then  # issue #322: a /goal typed behind a running turn is queued, then set
        printf '{"type":"attachment","attachment":{"type":"goal_status","met":false,"sentinel":true}}\n' >> "$GOAL_TRANSCRIPT"
        printf '{"type":"attachment","attachment":{"type":"queued_command","prompt":"Goal set: x","commandMode":"prompt"}}\n' >> "$GOAL_TRANSCRIPT"
      elif [ -s "$0.typed" ] && [ "$(head -c 6 "$0.typed")" != "/goal " ]; then  # issue #550: no /goal, a plain prompt
        python3 -c 'import json,sys; print(json.dumps({"type":"user","message":{"role":"user","content":open(sys.argv[1]).read()}}))' "$0.typed" >> "$GOAL_TRANSCRIPT"
      elif [ ! -f "$0.noset" ]; then
        printf '{"type":"user","message":{"role":"user","content":"<local-command-stdout>Goal set: x</local-command-stdout>"}}\n' >> "$GOAL_TRANSCRIPT"
      fi
      rm -f "$0.typed"
    elif [ "$6" = "C-k" ] && [ -f "$0.onerow" ] && [ -s "$0.typed" ]; then  # kills one wrapped row only
      head -c "$(( $(wc -c < "$0.typed") > 78 ? $(wc -c < "$0.typed") - 78 : 0 ))" "$0.typed" > "$0.t"; mv "$0.t" "$0.typed"
      [ -s "$0.typed" ] || rm -f "$0.typed"
    elif [ "$6" = "C-k" ] || [ "$6" = "D" ] || [ "$6" = "C-c" ]; then rm -f "$0.typed" "$0.lag"
    fi ;;
  list-panes)@LIST_PANES@
esac
""".replace("@LIST_PANES@", LIST_PANES).replace("@SPLIT_JOINED@", SPLIT_JOINED)

def calls(path):
    try:
        with open(path + ".argv") as f:
            chunks = f.read().split("--END--\n")
    except OSError:
        return []
    return [c.split("\n")[:-1] for c in chunks if c]


def keys(path, pane="%3"):
    """send-keys calls into the lane's pane (the ROUTE alert's own wake goes to another pane)."""
    return [c for c in calls(path) if "send-keys" in c and pane in c]


class RearmBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rearmtest-")
        self.state = os.path.join(self.tmp, "state")
        self.home = os.path.join(self.tmp, "claude")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.state, self.bin, os.path.join(self.home, "sessions"), os.path.join(self.home, "projects", "p")):
            os.makedirs(d)
        self.tmux = os.path.join(self.bin, "tmux")
        with open(self.tmux, "w") as f:
            f.write(FAKE_TMUX)
        os.chmod(self.tmux, 0o755)
        self.sid = "11111111-2222-4333-8444-555555555555"
        self.transcript = os.path.join(self.home, "projects", "p", self.sid + ".jsonl")
        self.env = {"FLEET_STATE": self.state, "FLEET_CLAUDE_HOME": self.home, "FLEET_TMUX_SOCKET": "testsock",
                    "GOAL_TRANSCRIPT": self.transcript, "FLEET_NAME": "tester", "FLEET_DECIDE": "DECIDE",
                    "FLEET_ROUTE": "ROUTE", "FLEET_WAKE_SPAWN": "0", "FLEET_WAKE_QUIET": "0",
                    "FLEET_GOAL_REARM_SPAWN": "0", "FLEET_GOAL_REARM_GAP": "0", "FLEET_GOAL_REARM_POLL": "0.05",
                    "FLEET_GOAL_REARM_WAIT": "1", "FLEET_GOAL_REARM_CONFIRM": "2", "FLEET_GOAL_REARM_LAND": "1", "CLAUDECODE": "",
                    "FLEET_GOAL_REARM_JUDGE_SETTLE": "60",
                    "FLEET_GOAL_REARM_HEAD_CONFIRM": "0.3", "FLEET_GOAL_CONDITION_TIMEOUT": "",
                    # the fake tmux has no set-buffer/paste-buffer arm, so a pasted wake (lane or ROUTE alert) never
                    # draws and type_wake always ends "in flight": waiting the default 2 s for that echo proves nothing
                    "FLEET_WAKE_ECHO_WAIT": "0.2",
                    "PATH": self.bin + os.pathsep + os.environ.get("PATH", "")}
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.roster = {
            "lane": {"name": "lane", "cli": "claude", "mode": "goal", "pane": "%3", "session_id": self.sid,
                     "status": "live"},
            "cx": {"name": "cx", "cli": "codex", "mode": "goal", "pane": "%4", "session_id": "thr-1"},
            "ROUTE": {"name": "ROUTE", "cli": "claude", "mode": "prompt", "pane": "%8", "session_id": None},
            "DECIDE": {"name": "DECIDE", "cli": "claude", "mode": "desk", "role": "decide", "pane": "%9",
                       "session_id": None},
        }
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        # a goal file with only open calls left, and the GOAL WAIT that left the marker
        self.goal = os.path.join(self.tmp, "lane.goal.json")
        subprocess.run([GOAL, "new", self.goal, "--goal", "rearm test", "--report-to", "ROUTE"], check=True,
                       stdout=subprocess.DEVNULL)
        with open(self.goal) as f:
            d = json.load(f)
        d["phases"] = [{"id": "P1", "title": "build"}, {"id": "P2", "title": "land"}]
        d["gates"] = {"G1-land": "landed"}
        d["done"] = [{"phase": "P1", "evidence": "x"}]
        d["openCalls"] = [{"id": "Q7", "question": "which?", "status": "open", "blocks": ["P2", "G1-land"]}]
        with open(self.goal, "w") as f:
            json.dump(d, f)
        self.session_status("idle")

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def session_status(self, st):
        with open(os.path.join(self.home, "sessions", "1.json"), "w") as f:
            json.dump({"sessionId": self.sid, "status": st, "statusUpdatedAt": 1}, f)

    def transcript_rows(self, *rows):
        with open(self.transcript, "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def goal_ended(self, turns=7):
        cond = "/goal x Or stop after %d turns." % turns
        self.transcript_rows(
            {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Goal set: x"}},
            {"type": "attachment", "attachment": {"type": "goal_status", "met": False, "condition": cond}},
            {"type": "attachment", "attachment": {"type": "goal_status", "met": True, "condition": cond}})

    def wait(self, name="lane"):
        p = subprocess.run([GOAL, "wait", self.goal], env=dict(os.environ, FLEET_NAME=name),
                           stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertTrue(p.stdout.startswith("GOAL WAIT: Q7"), p.stdout)
        return mesh.goal_wait_path(name)

    def mesh_log(self):
        try:
            with open(os.path.join(self.state, "log", "fleet.log")) as f:
                return f.read()
        except OSError:
            return ""


class DeliverTrigger(RearmBase):
    def test_answer_from_decide_starts_rearm(self):
        self.wait()
        self.assertEqual(mesh.maybe_rearm("DECIDE", "lane", "answer", self.roster["lane"]), "would re-arm (from DECIDE)")

    def test_deliver_from_route_starts_rearm(self):
        self.wait()
        mesh.deliver("ROUTE", "lane", "go on")
        self.assertIn("goal-rearm lane: would start (from ROUTE)", self.mesh_log())

    def test_peer_naming_a_waiting_call_starts_rearm(self):
        self.wait()
        self.assertEqual(mesh.maybe_rearm("other", "lane", "Q7 answered: B", self.roster["lane"]),
                         "would re-arm (names Q7)")

    def test_relayed_decision_answer_starts_rearm(self):
        self.wait()
        self.assertEqual(mesh.maybe_rearm("ui", "lane", "[answer D41] B, ship it", self.roster["lane"]),
                         "would re-arm (answer D41)")

    def test_peer_chatter_does_not_rearm(self):
        self.wait()
        mesh.deliver("other", "lane", "FYI, I pushed a branch (Q70 is mine)")
        self.assertIsNone(mesh.maybe_rearm("other", "lane", "status: Q70 done", self.roster["lane"]))
        self.assertIn("cannot unblock the wait", self.mesh_log())
        self.assertNotIn("would start", self.mesh_log())

    def test_record_only_note_does_not_rearm(self):
        self.wait()
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "lane", "Q7 answered", self.roster["lane"], record_only=True))
        mesh.deliver("DECIDE", "lane", "Q7 answered", record_only=True)
        self.assertNotIn("would start", self.mesh_log())

    def test_pr_loop_wake_for_the_waited_loop_starts_rearm(self):  # issue #272
        os.makedirs(os.path.dirname(mesh.goal_wait_path("lane")), exist_ok=True)
        with open(mesh.goal_wait_path("lane"), "w") as f:
            json.dump({"lane": "lane", "goal": self.goal, "calls": [], "prLoop": "acme/widget#5"}, f)
        wake = "PR-LOOP WAKE acme/widget#5 (comment by bob, 2026-01-01): refresh the snapshot and run one loop pass"
        self.assertEqual(mesh.maybe_rearm("WATCH", "lane", wake, self.roster["lane"]),
                         "would re-arm (wake acme/widget#5)")
        self.assertIsNone(mesh.maybe_rearm("WATCH", "lane", wake.replace("#5", "#6"), self.roster["lane"]))

    def test_auth_ask_id_is_a_wait_reason_and_its_resolve_rearms(self):  # issue #352
        with open(self.goal) as f:
            d = json.load(f)
        d["openCalls"].append({"id": "A3", "question": "sign in to the bank portal", "status": "open",
                               "blocks": ["P2"]})
        with open(self.goal, "w") as f:
            json.dump(d, f)
        p = subprocess.run([GOAL, "wait", self.goal], env=dict(os.environ, FLEET_NAME="lane"),
                           stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertTrue(p.stdout.startswith("GOAL WAIT: Q7 A3 "), p.stdout)
        self.assertIn("A3 waits on AUTH", p.stdout.splitlines()[0])
        with open(mesh.goal_wait_path("lane")) as f:
            self.assertEqual(json.load(f)["calls"], ["Q7", "A3"])
        self.assertEqual(mesh.maybe_rearm("AUTH", "lane", "AUTH A3 resolved: bank portal (signed in)",
                                          self.roster["lane"]), "would re-arm (names A3)")
        self.assertIsNone(mesh.maybe_rearm("AUTH", "lane", "AUTH A30 resolved: other portal", self.roster["lane"]))

    def fa(self, *args, name="AUTH", role="auth"):
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet-auth")] + list(args),
                           env=dict(os.environ, FLEET_NAME=name, FLEET_ROLE=role),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        return p.stdout

    def wait_on_auth_ask(self):
        """The lane asks AUTH (A1, the first id in the auth log) and waits on it alone: Q7 answered, A1 open."""
        self.fa("ask", "--what", "bank portal session expired", name="lane", role="worker")
        with open(self.goal) as f:
            d = json.load(f)
        d["openCalls"] = [{"id": "Q7", "question": "which?", "status": "answered", "blocks": []},
                          {"id": "A1", "question": "bank portal", "status": "open", "blocks": ["P2", "G1-land"]}]
        with open(self.goal, "w") as f:
            json.dump(d, f)
        p = subprocess.run([GOAL, "wait", self.goal], env=dict(os.environ, FLEET_NAME="lane"),
                           stdout=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertTrue(p.stdout.startswith("GOAL WAIT: A1 "), p.stdout)
        with open(mesh.goal_wait_path("lane")) as f:
            self.assertEqual(json.load(f)["calls"], ["A1"])

    def test_end_of_a_sign_in_that_served_the_ask_rearms(self):
        # the ask is A1, the sign-in that serves it is A2; end A2 must name A1 or the lane waits forever
        for result in ("ok", "failed"):
            with self.subTest(result=result):
                self.tearDown()
                self.setUp()
                self.wait_on_auth_ask()
                self.fa("begin", "--what", "bank portal", "--ask", "A1")
                self.fa("end", "A2", "--result", result)
                self.assertIn("goal-rearm lane: would start (names A1)", self.mesh_log())
                with open(os.path.join(self.state, "inbox", "lane.jsonl")) as f:
                    told = [json.loads(ln).get("text") or "" for ln in f if ln.strip()]
                # no identities.json here: an ok end says ok-unverified with the reason after it (#714)
                want = "AUTH A2 %s (ask A1): bank portal" % ("ok-unverified" if result == "ok" else result)
                self.assertTrue(any(t.startswith(want) for t in told), told)

    def test_resolve_of_the_ask_rearms(self):  # control: an ask fixed with no sign-in already names its own id
        self.wait_on_auth_ask()
        self.fa("resolve", "A1", "--note", "helper repaired")
        self.assertIn("goal-rearm lane: would start (names A1)", self.mesh_log())

    def hold_wait(self, keep_q7=False):  # issue #368: a ROUTE hold (fleet-goal wait --on ROUTE) is the only wait reason
        with open(self.goal) as f:
            d = json.load(f)
        if not keep_q7:
            d["openCalls"] = []
        with open(self.goal, "w") as f:
            json.dump(d, f)
        p = subprocess.run([GOAL, "wait", self.goal, "--on", "ROUTE", "--reason", "PUBLISH GO"],
                           env=dict(os.environ, FLEET_NAME="lane"), stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        return p.stdout

    def test_route_hold_rearms_only_on_route(self):  # issue #368
        out = self.hold_wait()
        self.assertTrue(out.startswith("GOAL WAIT: R1 "), out)
        with open(mesh.goal_wait_path("lane")) as f:
            m = json.load(f)
        self.assertEqual((m["calls"], m["holds"]), (["R1"], {"R1": "ROUTE"}))
        self.assertEqual(mesh.maybe_rearm("ROUTE", "lane", "PUBLISH GO", self.roster["lane"]),
                         "would re-arm (from ROUTE)")
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "lane", "Q9 answered", self.roster["lane"]))
        self.assertIsNone(mesh.maybe_rearm("ui", "lane", "[answer R1] go", self.roster["lane"]))
        self.assertIsNone(mesh.maybe_rearm("other", "lane", "is R1 still held?", self.roster["lane"]))

    def test_route_hold_beside_a_decide_call_still_rearms_on_decide(self):  # issue #368
        out = self.hold_wait(keep_q7=True)
        self.assertTrue(out.startswith("GOAL WAIT: Q7 R1 "), out)
        self.assertEqual(mesh.maybe_rearm("DECIDE", "lane", "Q7 answered", self.roster["lane"]),
                         "would re-arm (from DECIDE)")
        self.assertEqual(mesh.maybe_rearm("ROUTE", "lane", "PUBLISH GO", self.roster["lane"]),
                         "would re-arm (from ROUTE)")

    def test_no_marker_no_rearm(self):
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "lane", "Q7", self.roster["lane"]))

    def test_codex_lane_rearms_from_decide(self):
        self.wait("cx")
        self.assertEqual(mesh.maybe_rearm("DECIDE", "cx", "Q7", self.roster["cx"]),
                         "would re-arm (from DECIDE)")

    def test_codex_acp_lane_does_not_rearm_through_tmux(self):
        self.wait("cx")
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "cx", "Q7", dict(self.roster["cx"], transport="acp")))


class GoalRearm(RearmBase):
    def test_types_the_goal_in_chunks_and_confirms_goal_set(self):
        marker = self.wait()
        self.goal_ended(turns=7)
        out = mesh.goal_rearm("lane")
        self.assertEqual(out, "re-armed: Goal set in lane")
        typed = [c[-1] for c in keys(self.tmux) if "-l" in c]
        want = subprocess.run([GOAL, "condition", self.goal, "--report-to", "ROUTE", "--turns", "7"],
                              stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
        typed = [t[:-2] + ";" if t.endswith("\\;") else t for t in typed]  # tmux_literal's escape (#310)
        self.assertEqual("".join(typed), " ".join(want.split()))
        self.assertTrue(all(len(t) <= mesh.REARM_CHUNK for t in typed))
        self.assertGreater(len(typed), 10)
        self.assertIn("stop after 7 turns", "".join(typed))
        self.assertEqual(keys(self.tmux)[-1][-1], "Enter")
        self.assertFalse(os.path.exists(marker))

    def test_after_a_usage_limit_the_goal_itself_is_the_one_wake_and_says_check_first(self):  # issue #378
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_limit_resume as lim
        self.wait()
        self.goal_ended(turns=7)
        self.transcript_rows({"type": "assistant", "uuid": "L1", "timestamp": "2026-12-06T10:00:00.000Z",
                              "isApiErrorMessage": True, "apiError": "usage_limit_reached",
                              "quotaLimits": {"rateLimitType": "seven_day", "resetsAt": 1},
                              "message": {"model": "<synthetic>", "content": []}})
        os.makedirs(os.path.join(self.state, "inbox"), exist_ok=True)
        with open(mesh._inbox_path("lane"), "a") as f:  # the answer came while the lane sat at the limit
            f.write(json.dumps({"at": "2026-12-06T10:01:00Z", "from": "DECIDE", "to": "lane", "text": "Q7: a"}) + "\n")
        ok, why = lim.wake("lane", self.roster["lane"], self.sid, "%3", lim.stop_row(self.sid))
        self.assertEqual((ok, why), (True, "re-armed: Goal set in lane"))
        typed = "".join(c[-1][:-2] + ";" if c[-1].endswith("\\;") else c[-1] for c in keys(self.tmux) if "-l" in c)
        self.assertTrue(typed.startswith("/goal "), typed[:40])
        self.assertTrue(typed.endswith(mesh.CHECK_FIRST), typed[-200:])
        self.assertEqual([c[-1] for c in keys(self.tmux)].count("Enter"), 1, "one wake, not a goal and a line")

    def test_a_goal_with_no_room_for_check_first_gets_the_plain_line_instead(self):  # issue #378
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_limit_resume as lim
        self.wait()
        self.goal_ended(turns=7)
        self.transcript_rows({"type": "assistant", "uuid": "L1", "timestamp": "2026-12-06T10:00:00.000Z",
                              "isApiErrorMessage": True, "apiError": "usage_limit_reached",
                              "quotaLimits": {"rateLimitType": "seven_day", "resetsAt": 1},
                              "message": {"model": "<synthetic>", "content": []}})
        os.makedirs(os.path.join(self.state, "inbox"), exist_ok=True)
        with open(mesh._inbox_path("lane"), "a") as f:
            f.write(json.dumps({"at": "2026-12-06T10:01:00Z", "from": "DECIDE", "to": "lane", "text": "Q7: a"}) + "\n")
        sent = []
        saved = lim.mesh.rearm_condition, lim.mesh.type_wake
        lim.mesh.rearm_condition = lambda *a: "/goal " + "x" * 3950
        lim.mesh.type_wake = lambda pane, text, *a: sent.append(text) or (True, "typed")
        try:
            ok, _ = lim.wake("lane", self.roster["lane"], self.sid, "%3", lim.stop_row(self.sid))
        finally:
            lim.mesh.rearm_condition, lim.mesh.type_wake = saved
        self.assertTrue(ok)
        self.assertEqual(sent, [lim.message("lane")])
        self.assertIn(lim.mesh.CHECK_FIRST, sent[0])
        self.assertIn("no room for the check-first text", self.mesh_log())
        self.assertEqual(keys(self.tmux), [], "no part of the /goal was typed")

    def test_box_with_text_is_never_typed_into(self):
        marker = self.wait()
        self.goal_ended()
        with open(self.tmux + ".screen", "w") as f:
            f.write("❯ half a thought\n")
        out = mesh.goal_rearm("lane")
        self.assertEqual(out, "skipped: the input box holds text; marker kept")
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))
        self.assertIn("input box holds text", self.mesh_log())

    def test_active_goal_drops_the_marker(self):
        marker = self.wait()
        self.transcript_rows({"type": "attachment", "attachment": {"type": "goal_status", "met": False}})
        self.assertEqual(mesh.goal_rearm("lane"), "skipped: goal already active; marker dropped")
        self.assertEqual(keys(self.tmux), [])
        self.assertFalse(os.path.exists(marker))

    def test_no_goal_set_alerts_route_once(self):
        marker = self.wait()
        self.goal_ended()
        open(self.tmux + ".noset", "w").close()
        self.assertEqual(mesh.goal_rearm("lane"), "failed: no Goal set")
        enters = [c for c in keys(self.tmux) if c[-1] == "Enter"]
        self.assertEqual(len(enters), 1)  # no retry loop
        alerts = [m for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM FAILED lane" in m.get("text", "")]
        self.assertEqual(len(alerts), 1)
        self.assertTrue(os.path.exists(marker))

    def test_text_that_did_not_land_is_not_submitted(self):
        self.wait()
        self.goal_ended()
        open(self.tmux + ".drop", "w").close()
        self.assertEqual(mesh.goal_rearm("lane"), "failed: typed text did not land")
        self.assertFalse([c for c in keys(self.tmux) if c[-1] == "Enter"])
        alerts = [m for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM FAILED lane" in m.get("text", "")]
        self.assertEqual(len(alerts), 1)
        self.assertIn("read 0 of", alerts[0]["text"])  # issue #364: an empty prompt really is empty
        self.assertIn("the box reads empty", alerts[0]["text"])
        self.assertNotIn("in the box", alerts[0]["text"].split("the box reads empty")[1])

    def test_an_unreadable_box_after_typing_says_text_may_be_left(self):
        """issue #364: the typed /goal sat in the box, but the read found no box at the cursor, so it said `read 0`
        and nothing about the text left behind. A box that can't be read back is not an empty one."""
        self.wait()
        self.goal_ended()
        open(self.tmux + ".hide", "w").close()
        self.assertEqual(mesh.goal_rearm("lane"), "failed: typed text did not land")
        self.assertFalse([c for c in keys(self.tmux) if c[-1] == "Enter"])
        self.assertFalse([c for c in keys(self.tmux) if c[-1] == "C-c"])  # no blind C-c on a box it can't read
        alerts = [m["text"] for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM FAILED lane" in m.get("text", "")]
        self.assertEqual(len(alerts), 1)
        self.assertIn("could not be read back", alerts[0])
        self.assertIn("text may still be in the box", alerts[0])
        self.assertIn("no empty prompt at the cursor", alerts[0])

    def test_a_tail_drawn_late_still_lands(self):
        """Live finding: the TUI draws the last chunk a moment after send-keys, so one read right away said the /goal
        did not land. The check polls until the box ends with the last chunk."""
        marker = self.wait()
        self.goal_ended()
        # issue #399: the tail shows on the 4th read, and on a busy machine three reads alone can pass setUp's 1 s.
        # The poll ends as soon as the text has landed, so the long bound costs nothing and a tail never drawn still fails.
        os.environ["FLEET_GOAL_REARM_LAND"] = "30"
        with open(self.tmux + ".lag", "w") as f:
            f.write("xxx")
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertFalse(os.path.exists(marker))

    def test_a_late_tail_past_the_deadline_is_cleared_whole(self):
        """Live finding: the clear compared the box to the first, partial read; once the tail drew, the box no
        longer matched it and the /goal text was left in the box. It is cleared against the whole typed text."""
        self.wait()
        self.goal_ended()
        os.environ["FLEET_GOAL_REARM_LAND"] = "0"
        cond = mesh.rearm_condition(mesh.read_goal_wait("lane"), mesh.transcript_goal(self.sid)[1])
        with open(self.tmux + ".lag", "w") as f:  # issue #550: the box is read after every chunk too, so the lag
            f.write("x" * (len(cond) // mesh.REARM_CHUNK + 2))  # lasts the typing; the first landing read is partial
        self.assertEqual(mesh.goal_rearm("lane"), "failed: typed text did not land")
        self.assertFalse([c for c in keys(self.tmux) if c[-1] == "Enter"])
        self.assertFalse(os.path.exists(self.tmux + ".typed"))  # C-a C-k ran: the box is empty
        alerts = [m["text"] for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM FAILED lane" in m.get("text", "")]
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("still in the box", alerts[0])

    def long_condition(self):
        """A made-up /goal of 1946 chars (the size seen live, issue #310) with a `;` closing three typed chunks."""
        words = ("Tend the garden beds in the order of the plan, water each row after the soil dries, and write "
                 "what grew in the log. ")
        text = list(("/goal " + words * 40)[:1946])
        for k in (5, 12, 29):
            text[k * mesh.REARM_CHUNK + mesh.REARM_CHUNK - 1] = ";"
        cond = "".join(text)
        self.assertEqual(len(cond), 1946)
        return cond

    def rearm_with(self, cond):
        saved = mesh.rearm_condition
        mesh.rearm_condition = lambda marker, old: cond
        try:
            return mesh.goal_rearm("lane")
        finally:
            mesh.rearm_condition = saved

    def not_vim(self):
        """The fake box has no `-- INSERT --` footer; pin a non-vim Claude so a vim user's settings can't turn the
        clear into `0 D`."""
        saved = mesh._claude_vim
        mesh._claude_vim = lambda: False
        self.addCleanup(setattr, mesh, "_claude_vim", saved)

    def alerts(self):
        return [m["text"] for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM FAILED lane" in m.get("text", "")]

    def torn_at(self, capture, frames=1):
        with open(self.tmux + ".torn", "w") as f:
            f.write(str(capture))
        with open(self.tmux + ".torn.n", "w") as f:
            f.write(str(frames))

    def test_one_torn_frame_mid_type_does_not_fail_the_rearm(self):
        """issue #876: at load 37-140 five re-arms failed with `the box lost the head of the /goal (it reads 2525 chars
        that are not its start)` while the screen the dump kept read a box that was a whole start of the /goal (2433
        chars). One capture taken while the TUI redrew the growing box read a row twice. One such frame is not a lost
        head: the re-arm reads again and carries on."""
        marker = self.wait()
        self.goal_ended()
        self.torn_at(8)
        self.assertEqual(self.rearm_with(self.long_condition()), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])
        self.assertEqual(len([c for c in keys(self.tmux) if c[-1] == "Enter"]), 1)
        self.assertFalse(os.path.exists(marker))

    def test_one_torn_frame_at_landing_does_not_fail_the_rearm(self):
        """issue #876: the same torn frame on the landing read after the last chunk."""
        self.wait()
        self.goal_ended()
        cond = self.long_condition()
        self.torn_at(-(-len(cond) // mesh.REARM_CHUNK) + 1)
        self.assertEqual(self.rearm_with(cond), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])

    def test_a_torn_frame_that_never_settles_still_fails_unsubmitted(self):
        """issue #876 control: a box that reads not-a-start on every read through the confirm window is a lost head
        (#550), never submitted."""
        self.wait()
        self.goal_ended()
        os.environ["FLEET_GOAL_REARM_HEAD_CONFIRM"] = "0.3"
        self.torn_at(8, frames=100000)
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        self.assertEqual([c for c in keys(self.tmux) if c[-1] == "Enter"], [])
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertIn("lost the head", a[0])

    def test_a_condition_that_times_out_once_is_retried(self):
        """issue #876: at load 100+ `fleet-goal condition` ran past its fixed 30 s timeout and the re-arm failed with
        no retry. One timeout is retried, and the timeout grows with the load per core."""
        timeouts = []
        real = mesh.subprocess.run

        def run(argv, **kw):
            if argv[1:2] == ["condition"]:
                timeouts.append(kw.get("timeout"))
                if len(timeouts) == 1:
                    raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
            return real(argv, **kw)
        mesh.subprocess.run = run
        saved = mesh.os.getloadavg
        mesh.os.getloadavg = lambda: (140.0, 120.0, 80.0)
        try:
            cond = mesh.rearm_condition({"goal": self.goal, "reportTo": "ROUTE"}, None)
        finally:
            mesh.subprocess.run = real
            mesh.os.getloadavg = saved
        self.assertTrue(cond.startswith("/goal "), cond)
        self.assertEqual(len(timeouts), 2)
        self.assertGreater(timeouts[0], 30)

    def test_the_condition_timeout_stays_30s_on_an_idle_box(self):
        saved = mesh.os.getloadavg
        mesh.os.getloadavg = lambda: (0.5, 0.5, 0.5)
        try:
            self.assertEqual(mesh.condition_timeout(), 30)
        finally:
            mesh.os.getloadavg = saved

    def test_a_semicolon_closing_a_chunk_lands_and_rearms(self):
        """issue #310: tmux ate the `;` that closed a typed chunk, the read was 1940 of 1946 chars, the re-arm said
        FAILED and left the /goal in the box. The `;` is escaped, so the whole text lands and is submitted."""
        marker = self.wait()
        self.goal_ended()
        cond = self.long_condition()
        self.assertEqual(self.rearm_with(cond), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])
        self.assertFalse(os.path.exists(self.tmux + ".typed"))  # Enter submitted it: no leftover input
        self.assertFalse(os.path.exists(marker))
        sent = [c[-1] for c in keys(self.tmux) if "-l" in c]
        self.assertEqual(sum(1 for t in sent if t.endswith("\\;")), 3)
        self.assertEqual("".join(t[:-2] + ";" if t.endswith("\\;") else t for t in sent), cond)

    def test_a_scrolled_box_still_reads_and_rearms(self):
        """issue #310: Claude Code 2.1.335 scrolls a tall box under a `↑ N more` rule; the read found no prompt row
        and returned nothing (read 0 of 1946). The rule is the box top."""
        marker = self.wait()
        self.goal_ended()
        open(self.tmux + ".scroll", "w").close()
        self.assertEqual(self.rearm_with(self.long_condition()), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])
        self.assertFalse(os.path.exists(marker))

    def test_a_scrolled_box_under_a_named_rule_reads_and_rearms(self):
        """issue #372: a lane runs as a named session (`claude -n <lane>`), and Claude Code 2.1.337 draws the name at
        the right end of the `↑ N more` rule. The rule did not match, the read hit a 'rule' and returned nothing: read
        0 of N, the /goal left unsent in the box."""
        marker = self.wait()
        self.goal_ended()
        open(self.tmux + ".scroll", "w").close()
        with open(self.tmux + ".label", "w") as f:
            f.write("prl-demo-repo-351")
        self.assertEqual(self.rearm_with(self.long_condition()), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])
        self.assertFalse(os.path.exists(marker))

    def test_a_failed_landing_dumps_the_screen_it_read(self):
        """issue #372: a landing that fails leaves the screen it read (cursor row marked) in the goal-wait dir, and
        the alert names the file, so the next unexplained read is captured instead of guessed at."""
        self.wait()
        self.goal_ended()
        open(self.tmux + ".hide", "w").close()
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        dump = os.path.join(mesh.state_dir(), "goal-wait", "lane.landing-screen.txt")
        self.assertTrue(os.path.exists(dump))
        with open(dump) as f:
            body = f.read()
        self.assertIn("cursor", body)
        self.assertIn(">", body)
        self.assertLessEqual(len(body), mesh.LANDING_DUMP_MAX)
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn(dump, alerts[0])

    def test_a_lost_key_is_cleared_not_left_in_the_box(self):
        """issue #310: when a key is really lost, the box is not a piece of what we typed, so the clear was skipped
        and the half /goal stayed. Our own typing with keys missing is cleared, and the alert says so."""
        self.wait()
        self.goal_ended()
        open(self.tmux + ".lose", "w").close()
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        self.assertFalse([c for c in keys(self.tmux) if c[-1] == "Enter"])
        self.assertFalse(os.path.exists(self.tmux + ".typed"))  # C-a C-k ran: the box is empty
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn("the box was cleared", alerts[0])
        self.assertNotIn("still in the box", alerts[0])

    def test_a_chunk_starting_with_a_dash_lands_and_rearms(self):
        """issue #314: a typed chunk starting with `-g` was read as a send-keys flag (exit 1, unknown flag -g) and the
        re-arm failed. `--` before every typed chunk lands the whole /goal."""
        marker = self.wait()
        self.goal_ended()
        cond = list(self.long_condition())
        cond[7 * mesh.REARM_CHUNK:7 * mesh.REARM_CHUNK + 2] = "-g"
        cond = "".join(cond)
        self.assertEqual(self.rearm_with(cond), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])
        self.assertFalse(os.path.exists(marker))
        sent = [c for c in keys(self.tmux) if "-l" in c]
        self.assertTrue(all(c[c.index("-l") + 1] == "--" for c in sent))

    def test_a_failed_chunk_clears_a_wrapped_box_with_one_ctrl_c(self):
        """issue #314: the 35th chunk failed, C-a C-k cleared one row of the wrapped half /goal, and the rest was left
        in the box ("text is still in the box"). One C-c, only after C-a C-k left our own text, clears it whole."""
        self.not_vim()
        self.wait()
        self.goal_ended()
        open(self.tmux + ".onerow", "w").close()
        with open(self.tmux + ".failat", "w") as f:
            f.write("35")
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        self.assertFalse([c for c in keys(self.tmux) if c[-1] == "Enter"])
        self.assertFalse(os.path.exists(self.tmux + ".typed"))  # the box is empty
        self.assertEqual(len([c for c in keys(self.tmux) if c[-1] == "C-c"]), 1)  # never a second C-c: that quits
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn("the box was cleared", alerts[0])
        self.assertNotIn("still in the box", alerts[0])

    def test_no_ctrl_c_once_a_turn_is_running(self):
        """C-c interrupts a running turn: when the session is no longer idle at clear time, the wrapped box gets only
        C-a C-k, and the alert says the text is still in the box."""
        self.not_vim()
        self.wait()
        self.goal_ended()
        open(self.tmux + ".onerow", "w").close()
        with open(self.tmux + ".failat", "w") as f:
            f.write("35")
        saved = mesh._clear_ours

        def busy_then_clear(*a, **kw):
            self.session_status("busy")
            return saved(*a, **kw)
        mesh._clear_ours = busy_then_clear
        self.addCleanup(setattr, mesh, "_clear_ours", saved)
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        self.assertEqual([c for c in keys(self.tmux) if c[-1] == "C-c"], [])
        self.assertTrue(os.path.exists(self.tmux + ".typed"))
        self.assertIn("still in the box", self.alerts()[0])

    def test_a_short_box_clears_without_ctrl_c(self):
        """C-a C-k empties a one-row box, so no C-c is sent."""
        self.not_vim()
        self.wait()
        self.goal_ended()
        open(self.tmux + ".onerow", "w").close()
        with open(self.tmux + ".failat", "w") as f:
            f.write("2")
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        self.assertFalse(os.path.exists(self.tmux + ".typed"))
        self.assertEqual([c for c in keys(self.tmux) if c[-1] == "C-c"], [])

    def test_a_goal_that_ends_right_after_goal_set_still_counts(self):
        """Live finding (#310): Claude printed Goal set, then cleared the goal on an error before the next poll; the
        re-arm waited for an active goal and alerted 'no Goal set row'. The new Goal set row is the proof."""
        self.wait()
        self.goal_ended()
        with open(self.tmux, "a") as f:
            f.write('if [ "$6" = "Enter" ]; then printf \'{"type":"attachment","attachment":{"type":"goal_status",'
                    '"met":false,"failed":true}}\\n\' >> "$GOAL_TRANSCRIPT"; fi\n')
        self.assertEqual(self.rearm_with(self.long_condition()), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])

    def test_input_text_reads_a_scrolled_box_below_its_rule(self):
        rule = "\u2500\u2500\u2500 \u2191 3 more " + "\u2500" * 40
        screen = "\n".join(["header", "", rule, "  the middle rows", "  and the last row", "\u2500" * 50, "  footer"])
        self.assertEqual(mesh.input_text(screen, 4, span=mesh.REARM_SPAN), "the middle rows  and the last row")
        self.assertEqual(mesh._squash(mesh.input_text(screen, 4)), "themiddlerowsandthelastrow")

    def test_input_text_reads_a_real_named_scrolled_box(self):
        """issue #372: a screen captured from real Claude Code 2.1.337 (`claude -n prl-demo-repo-351`, 80x24, a 2.9k
        /goal typed the moment a turn ended; the path line made up). The top rule carries the session name; the read
        is the box's visible tail, which ends with the typed text."""
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "fixtures", "claude", "named-lane-scrolled-box-2.1.337.ansi")) as f:
            screen = f.read()
        got = mesh.input_text(screen, 21, span=mesh.REARM_SPAN)
        self.assertIsNotNone(got)
        self.assertTrue(got.startswith("session's own text"), got)
        self.assertTrue(mesh._squash(got).endswith(mesh._squash("Or stop after 150 turns.")), got)
        self.assertEqual(mesh._squash(mesh.input_text(screen, 21)), mesh._squash(got))
        # a rule with a label but no `↑ N more` is still a rule: the read above the prompt stops there
        plain = "\u2500" * 60 + " prl-demo-repo-351 \u2500"
        self.assertIsNone(mesh.input_text("\n".join(["out", plain, "  text"]), 2, span=mesh.REARM_SPAN))

    def test_landing_dump_keeps_the_cursor_row_under_its_bound(self):
        """issue #372: a wide pane's screen can run past LANDING_DUMP_MAX; the dump keeps its bottom (the box and the
        cursor row) and stays under the bound."""
        os.makedirs(os.path.join(mesh.state_dir(), "goal-wait"), exist_ok=True)
        rows = ["output row %d " % i + "x" * 200 for i in range(200)] + ["\u276f the typed tail"]
        path = mesh._landing_dump("lane", "%0", "\n".join(rows), 200, 14, 2500)
        with open(path, "rb") as f:
            body = f.read()
        self.assertLessEqual(len(body), mesh.LANDING_DUMP_MAX)
        self.assertIn(">200|\u276f the typed tail".encode("utf-8"), body)
        self.assertTrue(body.startswith(b"goal-rearm lane at "))
        self.assertIn(b"read 14 of 2500 chars", body)
        self.assertNotIn(b"output row 0 ", body)

    def test_typed_lossy_needs_our_keys_in_order(self):
        want = "abcdefghij"
        self.assertTrue(mesh._typed_lossy("abcdeghij", want))
        self.assertFalse(mesh._typed_lossy("abcdejihg", want))  # out of order: not ours
        self.assertFalse(mesh._typed_lossy("abc", want))        # under half of what we typed
        self.assertFalse(mesh._typed_lossy("abcdeXghij", want))  # a key we never typed

    def test_busy_session_waits_then_alerts(self):
        marker = self.wait()
        self.goal_ended()
        self.session_status("busy")
        self.assertEqual(mesh.goal_rearm("lane"), "failed: not idle before the deadline")
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))


    def test_a_background_shell_at_an_empty_prompt_rearms(self):
        """issue #390: Claude's status is `shell` while a background command runs at an idle prompt; a /goal typed
        there is accepted and the command keeps running."""
        marker = self.wait()
        self.goal_ended()
        self.session_status("shell")
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_background_shell_with_typed_text_is_left_alone(self):
        marker = self.wait()
        self.goal_ended()
        self.session_status("shell")
        with open(self.tmux + ".screen", "w") as f:
            f.write("\u276f half a thought\n")
        self.assertEqual(mesh.goal_rearm("lane"), "skipped: the input box holds text; marker kept")
        self.assertEqual([c for c in keys(self.tmux) if "-l" in c], [])
        self.assertTrue(os.path.exists(marker))

    def test_a_background_shell_does_not_hide_the_account_dialog(self):
        marker = self.wait()
        self.goal_ended()
        self.session_status("shell")
        with open(self.tmux + ".screen", "w") as f:
            f.write(ACCOUNT_SCREEN)
        self.assertEqual(mesh.goal_rearm("lane"), "failed: account dialog")
        self.assertEqual([c for c in keys(self.tmux) if "-l" in c], [])
        self.assertTrue(os.path.exists(marker))

    def test_a_session_waiting_on_a_dialog_still_blocks(self):
        marker = self.wait()
        self.goal_ended()
        self.session_status("waiting")
        self.assertEqual(mesh.goal_rearm("lane"), "failed: not idle before the deadline")
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))

    def test_a_failed_chunk_is_cleared_with_a_background_shell_too(self):
        """issue #390: one C-c on typed text clears the box and leaves the background command running."""
        self.not_vim()
        self.wait()
        self.goal_ended()
        self.session_status("shell")
        open(self.tmux + ".onerow", "w").close()
        with open(self.tmux + ".failat", "w") as f:
            f.write("35")
        self.assertEqual(self.rearm_with(self.long_condition()), "failed: typed text did not land")
        self.assertFalse(os.path.exists(self.tmux + ".typed"))
        self.assertEqual(len([c for c in keys(self.tmux) if c[-1] == "C-c"]), 1)

    def test_manual_rearm_from_roster_goal_file(self):
        """`fleet goal-rearm NAME`: a live lane on an older condition gets the new one, no GOAL WAIT needed."""
        self.roster["lane"]["goalFile"] = self.goal
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.goal_ended(turns=9)
        code, out = mesh.goal_rearm_now("lane")
        self.assertEqual((code, out), (0, "OK goal-rearm lane: re-armed: Goal set in lane"))
        typed = "".join(c[-1] for c in keys(self.tmux) if "-l" in c)
        self.assertIn("fleet-goal wait %s" % self.goal, typed)
        self.assertIn("stop after 9 turns", typed)

    def test_manual_rearm_turns_override(self):
        self.roster["lane"]["goalFile"] = self.goal
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.goal_ended(turns=9)
        self.assertEqual(mesh.goal_rearm_now("lane", "3"), (0, "OK goal-rearm lane: re-armed: Goal set in lane"))
        self.assertIn("stop after 3 turns", "".join(c[-1] for c in keys(self.tmux) if "-l" in c))

    def test_manual_rearm_needs_a_goal_file(self):
        self.assertEqual(mesh.goal_rearm_now("lane")[0], 2)

    def test_a_goal_queued_behind_a_busy_turn_counts_as_set(self):
        """Issue #322: the wake starts a turn, the typed /goal queues behind it and is set a moment later. Claude Code
        records that as a queued_command `Goal set:` attachment, not a <local-command-stdout> row; it is a re-arm."""
        marker = self.wait()
        self.goal_ended()
        open(self.tmux + ".queued", "w").close()
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertFalse(os.path.exists(marker))
        alerts = [m for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM FAILED" in m.get("text", "")]
        self.assertEqual(alerts, [])
        self.assertEqual(mesh.transcript_goal(self.sid)[0], "active")

    def test_a_compaction_sentinel_alone_is_not_a_goal_set(self):
        """Claude Code writes a goal_status sentinel after every compaction too: alone it never counts as Goal set."""
        self.goal_ended()
        n = mesh.transcript_goal(self.sid)[2]
        self.transcript_rows({"type": "attachment", "attachment": {"type": "goal_status", "met": False, "sentinel": True}})
        self.assertEqual(mesh.transcript_goal(self.sid)[2], n)

    def test_a_queued_prompt_that_only_mentions_goal_set_is_not_one(self):
        self.goal_ended()
        n = mesh.transcript_goal(self.sid)[2]
        self.transcript_rows({"type": "attachment", "attachment": {"type": "queued_command",
                                                                  "prompt": "why no Goal set: row?"}})
        self.assertEqual(mesh.transcript_goal(self.sid)[2], n)


class ParkRace(RearmBase):
    """Issue #349: the park step types /compact, then stops the lane. A re-arm that typed its /goal into that window
    lost the head (the tail ran as a plain prompt), then reported `no Goal set row within 30s`. A lane being parked is
    not idle, and one parked after the re-arm started is a SKIP, not a FAILED. A compaction queued or just ended is
    busy. After Enter the new transcript rows say which case it was."""

    def alerts(self):
        return [m for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM" in m.get("text", "")]

    def park_signal(self, pid=None):
        d = os.path.join(self.state, "parking")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "lane"), "w") as f:
            f.write("%d\n" % (pid or os.getpid()))
        return os.path.join(d, "lane")

    def set_parked(self):
        self.roster["lane"]["status"] = "parked"
        self.roster["lane"]["parkedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def later(self, secs, fn):
        t = threading.Timer(secs, fn)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(t.cancel)

    def test_a_lane_being_parked_is_skipped_not_typed_into(self):
        marker = self.wait()
        self.goal_ended()
        self.park_signal()
        os.environ["FLEET_GOAL_REARM_WAIT"] = "10"
        self.later(1.2, self.set_parked)
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane was parked"), out)
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_park_still_running_at_the_deadline_is_a_skip(self):
        marker = self.wait()
        self.goal_ended()
        self.park_signal()
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked"), out)
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_park_that_dies_leaves_the_lane_to_be_re_armed(self):
        self.wait()
        self.goal_ended()
        sig = self.park_signal()
        os.environ["FLEET_GOAL_REARM_WAIT"] = "10"
        self.later(0.5, lambda: os.remove(sig))
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")

    def test_a_stale_park_signal_with_a_dead_pid_is_ignored(self):
        self.wait()
        self.goal_ended()
        p = subprocess.Popen(["true"])
        p.wait()
        self.park_signal(p.pid)
        self.assertFalse(mesh.lane_parking("lane"))
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")

    def test_parked_while_waiting_for_goal_set_is_a_skip(self):
        marker = self.wait()
        self.goal_ended()
        open(self.tmux + ".noset", "w").close()
        with open(self.tmux + ".onenter", "w") as f:
            f.write("python3 -c 'import json,sys,time; p=sys.argv[1]; r=json.load(open(p)); "
                    "r[\"lane\"].update(status=\"parked\", parkedAt=time.strftime(\"%%Y-%%m-%%dT%%H:%%M:%%SZ\", "
                    "time.gmtime())); json.dump(r, open(p, \"w\"))' %s\n" % os.path.join(self.state, "roster.json"))
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane was parked before its /goal was set"), out)
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_queued_compact_is_busy(self):
        self.wait()
        self.goal_ended()
        self.transcript_rows({"type": "queue-operation", "operation": "enqueue", "content": "/compact"})
        self.assertEqual(mesh.goal_rearm("lane"), "failed: not idle before the deadline")
        self.assertEqual(keys(self.tmux), [])
        self.assertIn("a /compact is queued or running", self.alerts()[0]["text"])

    def test_a_compaction_that_just_ended_settles_first(self):
        self.wait()
        self.goal_ended()
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        self.transcript_rows({"type": "queue-operation", "operation": "enqueue", "content": "/compact"},
                             {"type": "system", "subtype": "compact_boundary", "timestamp": ts})
        os.environ["FLEET_GOAL_REARM_SETTLE"] = "30"
        self.assertEqual(mesh.goal_rearm("lane"), "failed: not idle before the deadline")
        self.assertEqual(keys(self.tmux), [])
        self.assertIn("a compaction ended", self.alerts()[0]["text"])
        os.environ["FLEET_GOAL_REARM_SETTLE"] = "0"
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")

    def test_a_goal_whose_head_was_lost_says_plain_prompt(self):
        marker = self.wait()
        self.goal_ended()
        with open(self.tmux + ".plain", "w") as f:
            f.write("150")
        # issue #648: the clock covers the chunked typing too (about 7 s on the macOS runner), so the bound sits
        # well clear of it and well under the confirm window the plain prompt row must cut short
        os.environ["FLEET_GOAL_REARM_CONFIRM"] = "60"
        t0 = time.time()
        self.assertEqual(mesh.goal_rearm("lane"), "failed: the /goal ran as a plain prompt")
        self.assertLess(time.time() - t0, 40)  # no 60 s wait: the plain prompt row settles it
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertIn("reached the session as a plain prompt, not a /goal", a[0]["text"])
        self.assertIn("its first 150 chars were lost", a[0]["text"])
        self.assertTrue(os.path.exists(marker))

    def test_a_head_cut_on_a_space_counts_the_space_as_lost(self):
        self.wait()
        self.goal_ended()
        cond = mesh.rearm_condition(mesh.read_goal_wait("lane"), mesh.transcript_goal(self.sid)[1])
        cut = cond.index(" ", 120)  # the tail starts with a space
        with open(self.tmux + ".plain", "w") as f:
            f.write(str(cut))
        self.assertEqual(mesh.goal_rearm("lane"), "failed: the /goal ran as a plain prompt")
        self.assertIn("its first %d chars were lost" % cut, self.alerts()[0]["text"])

    def test_a_goal_queued_past_the_confirm_window_still_counts(self):
        marker = self.wait()
        self.goal_ended()
        open(self.tmux + ".enqueue", "w").close()
        os.environ["FLEET_GOAL_REARM_QUEUED"] = "15"

        def set_later():
            end = time.time() + 20
            while time.time() < end and not (os.path.exists(self.transcript)
                                             and "enqueue" in open(self.transcript).read()):
                time.sleep(0.05)
            time.sleep(3)  # past FLEET_GOAL_REARM_CONFIRM=2
            self.transcript_rows({"type": "attachment", "attachment": {"type": "queued_command",
                                                                      "prompt": "Goal set: x"}})
        self.later(0, set_later)
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_goal_queued_and_never_set_says_queued(self):
        self.wait()
        self.goal_ended()
        open(self.tmux + ".enqueue", "w").close()
        os.environ["FLEET_GOAL_REARM_QUEUED"] = "3"
        self.assertEqual(mesh.goal_rearm("lane"), "failed: the /goal stayed queued")
        self.assertIn("queued behind a running turn and was not set within 3s", self.alerts()[0]["text"])

    def test_keys_that_never_reached_the_transcript_say_so(self):
        self.wait()
        self.goal_ended()
        open(self.tmux + ".noset", "w").close()
        self.assertEqual(mesh.goal_rearm("lane"), "failed: no Goal set")
        self.assertIn("neither a Goal set row nor the typed text reached the transcript within 2s",
                      self.alerts()[0]["text"])

    def test_manual_rearm_on_a_queued_goal_is_a_skip_inside_its_bound(self):
        self.roster["lane"]["goalFile"] = self.goal
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.goal_ended()
        open(self.tmux + ".enqueue", "w").close()
        code, out = mesh.goal_rearm_now("lane")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("SKIP goal-rearm lane: skipped: the /goal is queued behind a running turn"),
                        out)

class ParkMidType(RearmBase):
    """Issue #550: a `--no-compact` park writes its signal and sends C-c (which clears a Claude box) while the re-arm
    is still typing a long /goal. The re-arm used to check the signal only before typing, take a box holding only the
    tail as landed, submit it as a plain prompt and report FAILED. Now a park that starts mid-type stops the typing (a
    SKIP, marker kept, nothing submitted), a box whose head is gone is never submitted, a park in progress after Enter
    wins over the plain-prompt case, and a wait not judged yet is waited for, not dropped."""

    alerts, later = ParkRace.alerts, ParkRace.later

    def park_and_clear_at(self, chunk, park=True, clear=True):
        sig = os.path.join(self.state, "parking", "lane")
        with open(self.tmux + ".atchunk", "w") as f:
            f.write(str(chunk))
        with open(self.tmux + ".atchunk.sh", "w") as f:
            if park:
                f.write("mkdir -p %s && echo %d > %s\n" % (os.path.dirname(sig), os.getpid(), sig))
            if clear:
                f.write('rm -f "%s.typed"\n' % self.tmux)  # C-c on a box holding text clears it

    def park_after_typing(self, clear):
        """The park writes its signal (and, with clear, its C-c empties the box) right after the last chunk."""
        orig, sig = mesh._type_goal, os.path.join(self.state, "parking", "lane")

        def typed_then_park(pane, text, to):
            r = orig(pane, text, to)
            os.makedirs(os.path.dirname(sig), exist_ok=True)
            with open(sig, "w") as f:
                f.write(str(os.getpid()))
            if clear and os.path.exists(self.tmux + ".typed"):
                os.remove(self.tmux + ".typed")
            return r
        mesh._type_goal = typed_then_park
        self.addCleanup(setattr, mesh, "_type_goal", orig)

    def test_a_coloured_goal_word_still_re_arms(self):
        self.wait()
        self.goal_ended()
        open(self.tmux + ".color", "w").close()  # the solid read starts after `/goal`: still the head of the /goal
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertEqual(self.alerts(), [])

    def test_a_park_signal_mid_type_stops_typing_before_any_c_c(self):
        marker = self.wait()
        self.goal_ended()
        self.park_and_clear_at(8, clear=False)  # the box is still whole: only the signal can stop the typing
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked (its park started while"), out)
        self.assertEqual(self.enters(), [])
        self.assertLess(len([c for c in keys(self.tmux) if "-l" in c]), 10)
        self.assertFalse(os.path.exists(self.tmux + ".typed"))
        self.assertTrue(os.path.exists(marker))

    def test_a_park_signal_after_the_last_chunk_is_never_submitted(self):
        marker = self.wait()
        self.goal_ended()
        self.park_after_typing(clear=False)  # the whole /goal landed, then the park started before Enter
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked (its park started before Enter)"), out)
        self.assertEqual(self.enters(), [])
        self.assertFalse(os.path.exists(self.tmux + ".typed"))
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_park_that_cuts_the_box_after_the_last_chunk_is_a_skip(self):
        marker = self.wait()
        self.goal_ended()
        self.park_after_typing(clear=True)  # its C-c empties the box before the landing read
        os.environ["FLEET_GOAL_REARM_LAND"] = "0.3"
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked (its park started as the /goal landed)"), out)
        self.assertEqual(self.enters(), [])
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def enters(self):
        return [c for c in keys(self.tmux) if c[-1] == "Enter"]

    def test_a_park_starting_mid_type_stops_typing_and_skips(self):
        marker = self.wait()
        self.goal_ended()
        self.park_and_clear_at(8)
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked"), out)
        self.assertEqual(self.enters(), [])  # nothing submitted
        typed = [c for c in keys(self.tmux) if "-l" in c]
        self.assertLess(len(typed), 10)  # typing stopped at the park, not run to the end
        self.assertFalse(os.path.exists(self.tmux + ".typed"))  # its own text cleared
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_box_whose_head_was_cleared_is_never_submitted(self):
        marker = self.wait()
        self.goal_ended()
        self.park_and_clear_at(8, park=False)  # cleared by something that is not a park: a real failure
        out = mesh.goal_rearm("lane")
        self.assertEqual(out, "failed: typed text did not land")
        self.assertEqual(self.enters(), [])
        self.assertFalse(os.path.exists(self.tmux + ".typed"))
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertIn("did not land whole", a[0]["text"])
        self.assertTrue(os.path.exists(marker))

    def test_a_head_cleared_in_a_scrolled_box_is_never_submitted(self):
        self.wait()
        self.goal_ended()
        open(self.tmux + ".scroll", "w").close()
        self.park_and_clear_at(30, park=False)  # the head had already scrolled under the rule
        self.assertEqual(mesh.goal_rearm("lane"), "failed: typed text did not land")
        self.assertEqual(self.enters(), [])

    def test_a_plain_prompt_while_the_lane_is_being_parked_is_a_skip(self):
        marker = self.wait()
        self.goal_ended()
        with open(self.tmux + ".plain", "w") as f:
            f.write("150")
        sig = os.path.join(self.state, "parking", "lane")
        with open(self.tmux + ".onenter", "w") as f:
            f.write("mkdir -p %s && echo %d > %s\n" % (os.path.dirname(sig), os.getpid(), sig))
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked"), out)
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def judged_before(self, secs):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - secs))
        self.transcript_rows(
            {"type": "user", "timestamp": ts,
             "message": {"role": "user", "content": "<local-command-stdout>Goal set: x"}},
            {"type": "attachment", "timestamp": ts,
             "attachment": {"type": "goal_status", "met": False, "condition": "/goal x Or stop after 7 turns."}})

    def verdict(self, met):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 1))
        self.transcript_rows({"type": "attachment", "timestamp": ts, "attachment": {
            "type": "goal_status", "met": met, "condition": "/goal x Or stop after 7 turns."}})

    def test_a_wait_not_judged_yet_keeps_its_marker(self):
        self.judged_before(30)  # the goal was set and judged once, then the lane ran fleet-goal wait
        marker = self.wait()
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane's wait is not judged yet"), out)
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.alerts(), [])

    def test_a_wait_judged_while_the_re_arm_waits_then_re_arms(self):
        self.judged_before(30)
        self.wait()
        os.environ["FLEET_GOAL_REARM_WAIT"] = "10"
        self.later(0.5, lambda: self.verdict(True))
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")

    def test_a_verdict_written_between_the_two_reads_still_re_arms(self):
        """#963: the re-arm read the goal state, then whether the wait was judged. A verdict the judge wrote between
        the two reads made it see "judged" with the old "active" state and drop the marker as a goal already
        active, so the lane was never re-armed. Here the verdict lands right after the first goal-state read."""
        self.judged_before(30)
        self.wait()
        os.environ["FLEET_GOAL_REARM_WAIT"] = "10"
        real, wrote = mesh.transcript_goal, []

        def read_then_judge(sid):
            out = real(sid)
            if not wrote and out[0] == "active":
                wrote.append(1)
                self.verdict(True)
            return out
        mesh.transcript_goal = read_then_judge
        self.addCleanup(setattr, mesh, "transcript_goal", real)
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertEqual(wrote, [1], "the verdict was never injected")

    def test_a_sentinel_row_after_the_marker_does_not_judge_the_wait(self):
        self.judged_before(30)
        marker = self.wait()
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 1))
        self.transcript_rows({"type": "attachment", "timestamp": ts,  # a compaction's, not a verdict
                              "attachment": {"type": "goal_status", "met": False, "sentinel": True}})
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane's wait is not judged yet"), out)
        self.assertTrue(os.path.exists(marker))

    def test_a_lane_parked_while_its_wait_is_unjudged_lets_go_at_once(self):
        self.judged_before(30)
        marker = self.wait()
        sig = os.path.join(self.state, "parking", "lane")
        os.makedirs(os.path.dirname(sig), exist_ok=True)
        with open(sig, "w") as f:
            f.write(str(os.getpid()))
        os.environ["FLEET_GOAL_REARM_WAIT"] = "10"
        t0 = time.time()
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("skipped: lane is being parked before its wait was judged"), out)
        self.assertLess(time.time() - t0, 5)  # never holds the lane's re-arm lock for the whole wait
        self.assertTrue(os.path.exists(marker))

    def test_an_idle_lane_whose_wait_got_no_verdict_falls_back_to_active(self):
        self.judged_before(30)
        marker = self.wait()
        self.session_status("idle")  # the wait turn ended with no verdict (cut short): it will never be judged
        os.environ["FLEET_GOAL_REARM_WAIT"] = "10"
        os.environ["FLEET_GOAL_REARM_JUDGE_SETTLE"] = "0.3"
        self.assertEqual(mesh.goal_rearm("lane"), "skipped: goal already active; marker dropped")
        self.assertFalse(os.path.exists(marker))

    def test_a_by_hand_marker_is_never_held_as_unjudged(self):
        self.judged_before(30)
        marker = self.wait()
        with open(marker) as f:
            m = json.load(f)
        m["manual"] = True  # left by `fleet goal-rearm`, not by a waiting turn: nothing will judge it
        with open(marker, "w") as f:
            json.dump(m, f)
        self.assertEqual(mesh.goal_rearm("lane"), "skipped: goal already active; marker dropped")

    def test_control_a_wait_the_judge_refused_still_drops_the_marker(self):
        self.judged_before(30)
        marker = self.wait()
        self.verdict(False)  # the judge did not accept the wait: the goal goes on
        self.assertEqual(mesh.goal_rearm("lane"), "skipped: goal already active; marker dropped")
        self.assertFalse(os.path.exists(marker))


# issue #353: Claude's resume dialog for a session started under another account, in the live layout (tmux
# capture-pane of three lanes on Claude Code 2.1.337, addresses made up): unnumbered options, a footer, and no input
# box drawn under it. Its selected option row reads like a prompt with text.
ACCOUNT_SCREEN = (" " + "\u2594" * 60 + "\n This session belongs to another account\n\n Started as    another account\n"
                  " Logged in as  new@example.com\n\n \u276f Exit Claude Code\n   Change login\n"
                  "   Copy to new@example.com and continue\n\n Enter to confirm \u00b7 Esc to exit\n")
ACCOUNT_CONFIRM_SCREEN = (" Continuing this conversation in a new account shares its history, including the files that"
                          " Claude read, with that account.\n\n   Continue\n \u276f Go Back\n\n"
                          " Enter to confirm \u00b7 Esc to cancel\n")


class AccountDialog(RearmBase):
    """Issue #353: a lane resumed onto Claude's 'This session belongs to another account' dialog fails the re-arm at
    once with a named case for AUTH, never presses a choice, and keeps its marker; it never waits out the idle bound."""

    def at_dialog(self, status):
        marker = self.wait()
        self.goal_ended()
        self.session_status(status)
        with open(self.tmux + ".screen", "w") as f:
            f.write(ACCOUNT_SCREEN)
        os.environ["FLEET_GOAL_REARM_WAIT"] = "30"
        t0 = time.time()
        out = mesh.goal_rearm("lane")
        return marker, out, time.time() - t0

    def check_named(self, marker, out, took):
        self.assertEqual(out, "failed: account dialog")
        self.assertLess(took, 10, "waited %.1fs: the dialog must fail fast, not wait out the idle bound" % took)
        self.assertEqual(keys(self.tmux), [])  # no choice pressed, nothing typed
        self.assertTrue(os.path.exists(marker))  # re-arms once the account is sorted out
        alerts = [m["text"] for m in mesh.read_inbox("ROUTE", all_msgs=True)
                  if "GOAL-REARM FAILED lane" in m.get("text", "")]
        self.assertEqual(len(alerts), 1, alerts)
        self.assertTrue(alerts[0].startswith("GOAL-REARM FAILED lane: account dialog"), alerts[0])
        self.assertIn("fleet auth ask", alerts[0])
        self.assertNotIn("old@example.com", alerts[0])  # never relays the account names on the screen
        self.assertNotIn("once its input box is empty", alerts[0])

    def test_busy_session_at_the_dialog_fails_named_fast(self):
        self.check_named(*self.at_dialog("busy"))

    def test_idle_session_at_the_dialog_fails_named_fast(self):
        self.check_named(*self.at_dialog("idle"))

    def test_the_dialog_is_read_from_whole_rows(self):
        self.assertTrue(mesh.account_dialog(ACCOUNT_SCREEN))
        self.assertTrue(mesh.account_dialog(ACCOUNT_CONFIRM_SCREEN))  # the Copy confirm, cursor on Go Back
        numbered = ACCOUNT_SCREEN.replace("\u276f Exit", "\u276f 1. Exit")
        self.assertTrue(mesh.account_dialog(numbered))
        # an API-key session's variant: same title, a `Using` row, only the exit option
        self.assertTrue(mesh.account_dialog(" This session belongs to another account\n Using   an API key\n"
                                            " \u276f 1. Exit Claude Code\n"))
        quoted = ("\u25cf the lane stopped on 'This session belongs to another account / Exit Claude Code / Change "
                  "login', so I handed it to AUTH\n\u276f \n")
        self.assertFalse(mesh.account_dialog(quoted))
        self.assertFalse(mesh.account_dialog(" This session belongs to another account\n"))  # title alone
        # a quoted copy (a code block in a lane's history) above the lane's own input box is not the dialog
        rule = "\u2500" * 40
        self.assertFalse(mesh.account_dialog("\u25cf AUTH saw this:\n" + ACCOUNT_SCREEN + "\n" + rule + "\n\u276f \n"
                                             + rule + "\n  ? for shortcuts\n"))
        self.assertFalse(mesh.account_dialog(ACCOUNT_SCREEN + rule + "\n\u276f type here\n" + rule + "\n"))

    def test_a_pane_quoting_the_dialog_still_waits_and_types(self):
        marker = self.wait()
        self.goal_ended()
        with open(self.tmux + ".screen", "w") as f:
            f.write("\u25cf it said: This session belongs to another account, then Exit Claude Code\n\u276f \n")
        self.assertNotEqual(mesh.goal_rearm("lane"), "failed: account dialog")
        self.assertTrue(os.path.exists(marker))

    def test_a_quoted_copy_above_an_empty_prompt_rearms(self):
        marker = self.wait()
        self.goal_ended()
        rule = "\u2500" * 40
        os.environ["FLEET_GOAL_REARM_WAIT"] = "1"
        with open(self.tmux + ".screen", "w") as f:
            f.write("\u25cf AUTH saw this:\n" + ACCOUNT_SCREEN + rule + "\n\u276f \n" + rule + "\n")
        self.assertNotEqual(mesh.goal_rearm("lane"), "failed: account dialog")
        self.assertTrue(os.path.exists(marker))

    def test_pane_busy_names_the_dialog(self):
        self.assertEqual(mesh.input_state(ACCOUNT_SCREEN, 4, 5)[1].split(" (")[0],
                         "Claude's 'This session belongs to another account' dialog")


class SwappedSession(RearmBase):
    """Issue #353: after AUTH answers the account dialog with 'Copy to <account> and continue', the lane's Claude
    process runs a new session id; the roster's id has no status at all, so the re-arm must name that at once instead
    of waiting out its idle bound."""

    NEW = "99999999-8888-4777-8666-555555555555"

    def swapped(self, now_sid, pid_alive=True):
        marker = self.wait()
        self.goal_ended()
        os.remove(os.path.join(self.home, "sessions", "1.json"))
        pid = os.getpid() if pid_alive else 2 ** 22 + 7
        with open(os.path.join(self.home, "sessions", "%d.json" % pid), "w") as f:
            json.dump({"pid": pid, "sessionId": now_sid, "status": "idle", "statusUpdatedAt": 1}, f)
        self.roster["lane"]["pid"] = pid
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        with open(self.tmux + ".screen", "w") as f:
            f.write("\u276f \n")
        os.environ["FLEET_GOAL_REARM_WAIT"] = "20"
        t0 = time.time()
        return marker, mesh.goal_rearm("lane"), time.time() - t0

    def test_a_new_session_id_fails_named_fast(self):
        marker, out, took = self.swapped(self.NEW)
        self.assertEqual(out, "failed: session changed")
        self.assertLess(took, 10, "waited %.1fs for a session id Claude no longer runs" % took)
        self.assertEqual(keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker))
        alerts = [m["text"] for m in mesh.read_inbox("ROUTE", all_msgs=True)
                  if "GOAL-REARM FAILED lane" in m.get("text", "")]
        self.assertEqual(len(alerts), 1, alerts)
        self.assertTrue(alerts[0].startswith("GOAL-REARM FAILED lane: session changed"), alerts[0])
        self.assertIn(self.NEW, alerts[0])
        self.assertIn(self.sid, alerts[0])

    def test_controls_same_id_or_dead_pid_are_not_a_swap(self):
        e = {"cli": "claude", "pid": os.getpid(), "session_id": self.sid}
        with open(os.path.join(self.home, "sessions", "%d.json" % os.getpid()), "w") as f:
            json.dump({"pid": os.getpid(), "sessionId": self.sid}, f)
        self.assertIsNone(mesh.swapped_session(e))
        with open(os.path.join(self.home, "sessions", "%d.json" % os.getpid()), "w") as f:
            json.dump({"pid": os.getpid(), "sessionId": self.NEW}, f)
        self.assertEqual(mesh.swapped_session(e), self.NEW)
        self.assertIsNone(mesh.swapped_session(dict(e, cli="codex")))
        self.assertIsNone(mesh.swapped_session(dict(e, pid=2 ** 22 + 7)))  # no such process


class ManualVerb(RearmBase):
    """Issue #322: `fleet goal-rearm NAME` by hand prints a start line at once, ends with one OK/SKIP/FAIL line well
    inside a caller's command timeout, and exits non-zero when it did not re-arm. Run through bin/fleet."""
    FLEET = os.path.join(ROOT, "bin", "fleet")

    def setUp(self):
        super().setUp()
        self.roster["lane"]["goalFile"] = self.goal
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.goal_ended()

    def run_verb(self, **env):
        e = dict(os.environ, **env)
        e.pop("FLEET_ROLE", None)
        return subprocess.run([self.FLEET, "goal-rearm", "lane"], env=e, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def test_busy_lane_prints_a_fail_line_and_exits_1(self):
        self.session_status("busy")
        p = self.run_verb(FLEET_GOAL_REARM_NOW_WAIT="1")
        lines = p.stdout.strip().splitlines()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertTrue(lines[0].startswith("goal-rearm lane: waiting up to 1s"), p.stdout)
        self.assertTrue(lines[-1].startswith("FAIL goal-rearm lane: "), p.stdout)
        self.assertIn("not idle", lines[-1])
        self.assertEqual(keys(self.tmux), [])
        # the caller already reads the FAIL line: no second alert in ROUTE's inbox
        self.assertEqual([m for m in mesh.read_inbox("ROUTE", all_msgs=True) if "GOAL-REARM" in m.get("text", "")], [])

    def test_idle_lane_prints_ok_and_exits_0(self):
        p = self.run_verb()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.strip().splitlines()[-1], "OK goal-rearm lane: re-armed: Goal set in lane")

    def test_box_with_text_prints_skip_and_exits_1(self):
        with open(self.tmux + ".screen", "w") as f:
            f.write("\u276f half a thought\n")
        p = self.run_verb()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertTrue(p.stdout.strip().splitlines()[-1].startswith("SKIP goal-rearm lane: "), p.stdout)

    def test_account_dialog_prints_a_named_fail_fast(self):  # issue #353
        self.session_status("busy")
        with open(self.tmux + ".screen", "w") as f:
            f.write(ACCOUNT_SCREEN)
        t0 = time.time()
        p = self.run_verb(FLEET_GOAL_REARM_NOW_WAIT="30")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertLess(time.time() - t0, 15)
        self.assertEqual(p.stdout.strip().splitlines()[-1], "FAIL goal-rearm lane: failed: account dialog")
        self.assertEqual(keys(self.tmux), [])

    def test_default_wait_ends_inside_a_two_minute_command_timeout(self):
        self.assertLess(mesh.REARM_NOW_WAIT, 120)

    def test_start_line_reaches_a_pipe_before_the_wait_ends(self):
        """The live failure: `timeout 120 fleet goal-rearm X | tail` was killed mid-wait and showed nothing."""
        import select
        self.session_status("busy")
        e = dict(os.environ, FLEET_GOAL_REARM_NOW_WAIT="60")
        e.pop("FLEET_ROLE", None)
        p = subprocess.Popen([self.FLEET, "goal-rearm", "lane"], env=e, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True)
        try:
            r, _, _ = select.select([p.stdout], [], [], 15)
            self.assertTrue(r, "no output on the pipe within 15s")
            self.assertTrue(p.stdout.readline().startswith("goal-rearm lane: waiting up to 60s"))
            self.assertIsNone(p.poll())
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

# issue #364: a TUI with no cap on its input box (each typed key echoed in raw mode, the terminal wraps and scrolls),
# so a typed text taller than the pane pushes its prompt row off the top of the screen.
UNCAPPED_TUI = r"""import os, sys, termios, tty
fd = sys.stdin.fileno()
tty.setraw(fd)
os.write(1, b"earlier output\r\n\r\n\xe2\x9d\xaf ")
while True:
    b = os.read(fd, 4096)
    if not b:
        break
    os.write(1, b)
"""


class WrongSession(RearmBase):
    """Issue #386: a desk ran `fleet-goal wait` on a worker's goal only to look at it; the marker it left under the desk's
    name later typed that worker's /goal into the desk. Only the lane that owns a goal may wait on it or be re-armed."""
    SID2 = "22222222-2222-4333-8444-555555555555"

    def setUp(self):
        super().setUp()
        self.other_goal = os.path.join(self.tmp, "other.goal.json")
        shutil.copy(self.goal, self.other_goal)
        self.roster["lane"].update(goalFile=self.goal, role="worker", session_id=self.SID2)
        self.roster["other"] = {"name": "other", "cli": "claude", "mode": "goal", "role": "worker", "pane": "%5",
                                "session_id": self.SID2, "status": "live", "goalFile": self.other_goal}
        self.save()

    def save(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def at_prompt(self, name):
        """Give `name` the one idle session the fixture has, so nothing but the owner check can stop a re-arm."""
        for e in self.roster.values():
            if e.get("session_id") == self.sid:
                e["session_id"] = self.SID2
        self.roster[name].update(session_id=self.sid, status="live")
        self.save()
        self.goal_ended()

    def old_marker(self, name, goal=None):
        path = mesh.goal_wait_path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"lane": name, "goal": goal or self.goal, "calls": ["Q7"], "at": "2026-01-01T00:00:00Z",
                       "reportTo": "ROUTE", "goalMtime": os.path.getmtime(self.goal)}, f)
        return path

    def run_goal(self, name, *args):
        return subprocess.run([GOAL] + list(args), env=dict(os.environ, FLEET_NAME=name), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True)

    def refused(self, name, *flags):
        with open(self.goal, "rb") as f:
            before = f.read()
        p = self.run_goal(name, "wait", self.goal, *flags)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertTrue(p.stdout.startswith("NOT WAITING: "), p.stdout)
        self.assertNotIn("GOAL WAIT", p.stdout)
        self.assertIn("fleet-goal would-wait %s" % self.goal, p.stdout)
        self.assertFalse(os.path.exists(mesh.goal_wait_path(name)))
        with open(self.goal, "rb") as f:
            self.assertEqual(f.read(), before, "a refused wait edited the goal file")
        return p.stdout

    def test_a_desk_wait_on_a_workers_goal_leaves_no_marker(self):
        self.assertIn("ROUTE is a standing desk", self.refused("ROUTE"))

    def test_a_desk_hold_wait_does_not_edit_the_workers_goal(self):
        self.refused("ROUTE", "--on", "ROUTE", "--reason", "PUBLISH GO")

    def test_a_desk_under_another_name_is_known_by_its_role(self):
        self.roster["front"] = {"name": "front", "cli": "claude", "role": "route", "pane": "%6", "session_id": None}
        self.save()
        self.assertIn("front is a standing desk", self.refused("front"))

    def test_another_lanes_wait_leaves_no_marker(self):
        self.assertIn("lane", self.refused("other"))

    def test_a_lane_with_no_goal_file_cannot_wait_on_a_claimed_goal(self):
        del self.roster["other"]["goalFile"]
        self.save()
        self.refused("other")

    def test_would_wait_says_no_for_an_overtaken_call_like_wait_does(self):
        self.assertEqual(self.run_goal("ROUTE", "would-wait", self.goal).returncode, 0)
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps({"id": "Q7", "status": "overtaken", "overtakenReason": "the PR was closed"}) + "\n")
        p = self.run_goal("ROUTE", "would-wait", self.goal)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("WOULD NOT WAIT: Q7 was closed as overtaken, not answered: the PR was closed", p.stdout)
        self.assertEqual(self.run_goal("lane", "wait", self.goal).returncode, 1)

    def test_without_the_lib_only_wait_refuses(self):
        bindir = os.path.join(self.tmp, "alone", "bin")
        os.makedirs(bindir)
        alone = shutil.copy(GOAL, bindir)
        def run(verb):
            return subprocess.run([alone, verb, self.goal], env=dict(os.environ, FLEET_NAME="lane"),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(run("check").returncode, 0, run("check").stdout)
        p = run("wait")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("NOT WAITING: cannot check whose goal this is", p.stdout)

    def test_a_message_to_a_desk_with_an_old_marker_drops_it(self):
        self.at_prompt("ROUTE")
        marker = self.old_marker("ROUTE")
        mesh.deliver("DECIDE", "ROUTE", "Q7 answered: a")
        self.assertFalse(os.path.exists(marker))
        self.assertIn("marker dropped", self.mesh_log())
        self.assertNotIn("would start", self.mesh_log())

    def test_an_old_marker_never_sets_a_goal_in_a_desk(self):
        self.at_prompt("ROUTE")
        self.old_marker("ROUTE")
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "ROUTE", "Q9 answered", self.roster["ROUTE"]))
        marker = self.old_marker("ROUTE")
        out = mesh.goal_rearm("ROUTE")
        self.assertTrue(out.startswith("skipped: "), out)
        self.assertIn("standing desk", out)
        self.assertEqual(keys(self.tmux, "%8"), [])
        self.assertFalse(os.path.exists(marker))
        self.assertIn("goal-rearm ROUTE: ", self.mesh_log())

    def test_an_old_marker_never_sets_another_lanes_goal(self):
        self.at_prompt("other")
        self.old_marker("other")
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "other", "Q7 answered", self.roster["other"]))
        marker = self.old_marker("other")
        out = mesh.goal_rearm("other")
        self.assertTrue(out.startswith("skipped: "), out)
        self.assertEqual(keys(self.tmux, "%5"), [])
        self.assertFalse(os.path.exists(marker))

    def test_a_manual_rearm_of_a_desk_is_refused(self):
        self.at_prompt("ROUTE")
        self.roster["ROUTE"]["goalFile"] = self.goal
        self.save()
        code, out = mesh.goal_rearm_now("ROUTE")
        self.assertEqual(code, 2, out)
        self.assertIn("standing desk", out)
        self.assertEqual(keys(self.tmux, "%8"), [])
        self.assertFalse(os.path.exists(mesh.goal_wait_path("ROUTE")))

    def test_would_wait_is_read_only_for_any_session(self):
        with open(self.goal, "rb") as f:
            before = f.read()
        for name in ("ROUTE", "other", "lane", ""):
            p = self.run_goal(name, "would-wait", self.goal)
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertTrue(p.stdout.startswith("WOULD WAIT: Q7 "), p.stdout)
            self.assertNotIn("GOAL WAIT", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "goal-wait")))
        with open(self.goal, "rb") as f:
            self.assertEqual(f.read(), before)
        d = json.loads(before.decode())
        d["openCalls"] = []
        with open(self.goal, "w") as f:
            json.dump(d, f)
        p = self.run_goal("ROUTE", "would-wait", self.goal)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertTrue(p.stdout.startswith("WOULD NOT WAIT: no open call"), p.stdout)

    # controls: these pass before the fix too
    def test_control_a_lanes_own_wait_and_rearm(self):
        self.at_prompt("lane")
        marker = self.wait("lane")
        self.assertEqual(mesh.maybe_rearm("DECIDE", "lane", "Q7 answered", self.roster["lane"]),
                         "would re-arm (from DECIDE)")
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")
        self.assertFalse(os.path.exists(marker))

    def test_control_the_same_file_through_a_symlink_is_the_same_goal(self):
        link = os.path.join(self.tmp, "link.goal.json")
        os.symlink(self.goal, link)
        self.roster["lane"]["goalFile"] = link
        self.save()
        self.wait("lane")

    def test_control_a_successor_under_a_new_name_owns_its_goal(self):
        self.roster["lane"]["status"] = "parked"
        self.roster["lane-2"] = {"name": "lane-2", "cli": "claude", "mode": "goal", "role": "worker", "pane": "%6",
                                 "session_id": None, "goalFile": self.goal}
        self.at_prompt("lane-2")
        self.wait("lane-2")
        self.assertEqual(mesh.goal_rearm("lane-2"), "re-armed: Goal set in lane-2")

    def test_control_a_fresh_reopen_keeps_its_goal_with_a_new_session(self):
        self.roster["lane"].update(mode="prompt")  # reopen --fresh is a prompt launch; roster_merge keeps goalFile
        self.at_prompt("lane")
        self.wait("lane")
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")

    def test_control_a_pr_loop_lane_owns_the_goal_its_registry_row_names(self):
        with open(self.goal) as f:
            d = json.load(f)
        d["prLoop"] = {"key": "acme/widget#5"}
        with open(self.goal, "w") as f:
            json.dump(d, f)
        with open(os.path.join(self.state, "pr-loops.json"), "w") as f:
            json.dump({"loops": {"acme/widget#5": {"lane": "lane", "state": "waiting-on-us"}}}, f)
        self.roster["lane"]["goalFile"] = self.other_goal  # its last launch was another goal; the registry says this one
        self.roster["other"].pop("goalFile")
        self.at_prompt("lane")
        self.wait("lane")
        self.assertEqual(mesh.goal_rearm("lane"), "re-armed: Goal set in lane")


class RealShortPane(unittest.TestCase):
    """issue #364 on a real tmux server (its own TMUX_TMPDIR and socket): a long /goal typed into a pane shorter than
    the text reads back whole enough to land; the same text in a pane tall enough to hold it is the control."""

    def setUp(self):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from own_tmux import kill_own_tmux, guard_own_tmux, reap_dead_owners
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "rearm364-*"), "rearm364")  # #913
        reap_dead_owners("/tmp/r364-*")  # #913
        self.tmp = tempfile.mkdtemp(prefix="rearm364-")
        self.sock = "rearm364-%d" % os.getpid()
        self.tui = os.path.join(self.tmp, "tui.py")
        with open(self.tui, "w") as f:
            f.write(UNCAPPED_TUI)
        # the socket path must fit a unix socket name: run_all's nested TMPDIR is too long for it
        self.tmuxdir = tempfile.mkdtemp(prefix="r364-", dir="/tmp")
        guard_own_tmux(self.sock, self.tmuxdir, [self.tmp, self.tmuxdir])  # #913
        env = {"TMUX_TMPDIR": self.tmuxdir, "FLEET_TMUX_SOCKET": self.sock, "FLEET_GOAL_REARM_GAP": "0",
               "FLEET_STATE": os.path.join(self.tmp, "state"), "TMUX": None}
        self._saved = {k: os.environ.get(k) for k in env}
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(shutil.rmtree, self.tmuxdir, True)
        self.addCleanup(self._restore)
        self.addCleanup(kill_own_tmux, self.sock)

    def _restore(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def pane(self, rows, name):
        out = subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-P", "-F",
                              "#{pane_id}", "-s", name, "-x", "60", "-y", str(rows),
                              "%s %s" % (sys.executable, self.tui)], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        pane = out.stdout.strip()
        end = time.time() + 10
        while time.time() < end:
            s = mesh._read_screen(pane)
            if s and s[0] and "\u276f" in s[0]:
                return pane
            time.sleep(0.05)
        self.fail("the TUI never drew its prompt")

    def typed_read(self, rows, name):
        pane = self.pane(rows, name)
        cond = ("/goal " + "Tend the garden beds in the order of the plan and log what grew. " * 12)[:700]
        ok, _ = mesh._type_chunks(pane, cond)
        self.assertTrue(ok)
        want = mesh._squash(cond)
        end = time.time() + 10
        box = None
        while time.time() < end:
            box, _, _ = mesh._box(pane, want, mesh.REARM_SPAN)
            if box and mesh._squash(box).endswith(want[-mesh.REARM_CHUNK:]):
                break
            time.sleep(0.05)
        return box, want

    def test_control_a_pane_that_holds_the_whole_text_reads_it(self):
        box, want = self.typed_read(30, "tall")
        self.assertEqual(mesh._squash(box), want)

    def test_a_pane_shorter_than_the_text_reads_its_tail(self):
        box, want = self.typed_read(8, "short")
        print("issue #364 short pane: read %d of %d chars" % (len(mesh._squash(box or "")), len(want)))
        self.assertTrue(box and mesh._ours(box, want), "read %r" % box)
        self.assertTrue(mesh._squash(box).endswith(want[-mesh.REARM_CHUNK:]))
        self.assertNotEqual(mesh._squash(box), want)  # the head scrolled off: a tail read, not the whole text


if __name__ == "__main__":
    unittest.main()
