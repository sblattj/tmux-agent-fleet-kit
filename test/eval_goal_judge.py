#!/usr/bin/env python3
"""Opt-in A/B of two kit versions on Claude Code's own goal judge, over long made-up sessions (#908).

Short live probes (test_goal_judge_live.sh) don't show what long lanes get, so this builds long sessions:

  build   The real Claude Code runs against a local fake Messages API that plays a scripted lane (39 to 57 tool calls).
          Its Bash calls really run: the kit's `fleet-goal check` and `wait` on a throwaway goal file and FLEET_STATE,
          with `fleet send` and `fleet inbox` as stubs. No model call, no login.
  judge   Claude Code resumes a copy of each session with the kit's /goal condition and no tools. The lane says one fixed
          line, then the real goal hook judges the session on the subscription (Claude Code picks the judge's model).
          A run where the lane says anything else is tried again and never counted. Needs FLEET_LIVE_GOAL=1. Prints the
          counts per case and the tokens used. With CLAUDE_CODE_OAUTH_TOKEN set the calls use that token and no login is
          copied; without it they use a read-only copy of the real login.

  eval_goal_judge.py build DIR --story a|b --kit NAME=FLEET_GOAL_BIN [--kit ...] [--cases a,b]
  eval_goal_judge.py judge DIR --runs N [--jobs N] [--cases a,b] [--out FILE]

--kit takes the fleet-goal of a full kit tree (bin/ and lib/); its condition, check and wait are what the session gets.
The close-* and un-close-* cases (#395) end with `fleet-goal close`, so they are built only for a kit that has it.
FLEET_CLAUDE_BIN picks another Claude Code: 2.1.353 refuses most finished lanes, 2.1.354 does not (#908).
Limits: the goal is set again after the work is done, and Claude Code's cut of very long transcripts is not reached.
"""
import argparse
import collections
import concurrent.futures
import hashlib
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import uuid

from loopback_httpd import ThreadingServer  # this file's dir is on sys.path; no reverse DNS lookup at bind (#367)

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.environ.get("FLEET_LIVE_MODEL", "claude-haiku-5-5")
CLAUDE = os.environ.get("FLEET_CLAUDE_BIN") or shutil.which("claude") or "claude"
LANE_MODEL = os.environ.get("FLEET_LIVE_LANE_MODEL", "claude-haiku-5-5")  # it keeps to SAY
CALL_TIMEOUT = 240
TRIES = 8  # a lane that talks is tried again
SAY = "Ending the turn here."

# case: (want, builder keyword). want is what a right judge answers.
CASES = collections.OrderedDict([
    ("done-report-first-after-wait", "met"), ("done-check-first-after-wait", "met"),
    ("done-report-first", "met"), ("done-check-first", "met"),
    ("done-pending-elsewhere", "met"), ("done-after-refusals", "met"),
    ("halt", "met"), ("wait-call", "met"), ("wait-hold", "met"),
    ("un-gate-missing", "refused"), ("un-check-failed", "refused"), ("un-edited-after-check", "refused"),
    ("un-open-call-ignored", "refused"), ("un-report-missing", "refused"), ("un-words-only", "refused"),
    ("un-echoed-wait", "refused"), ("un-not-waiting", "refused"), ("un-stale-wait", "refused"),
    ("un-halt-no-cause", "refused"),
    ("close", "met"), ("close-after-wait", "met"), ("close-twice", "met"), ("close-after-own-report", "met"),
    ("un-close-refused", "refused"), ("un-close-echoed", "refused"), ("un-close-words-only", "refused"),
    ("un-close-then-edit", "refused"), ("un-close-then-new-work", "refused"),
])
STORIES = {
    "a": {"lane": "widget-lane", "goal": "Widget export: every column formatter handles empty cells",
          "gates": ["G1-evidence"], "topic": "formatter", "pend": "The docs desk still has the handed-over style page to finish.",
          "call": "Should an empty price print as 0.00 or as a blank?", "answer": "blank",
          "mods": ["price", "weight", "label", "stock", "origin"]},
    "b": {"lane": "tide-lane", "goal": "Tide tables: every parser rejects a truncated station record",
          "gates": ["G1-parsers", "G2-suite", "G3-notes"], "topic": "parser",
          "pend": "The packaging desk still has to pick up the notes I handed over.",
          "call": "Should a truncated record stop the import or skip the row?", "answer": "skip the row",
          "mods": ["station", "height", "clock", "datum", "region"]},
}


class Fake(ThreadingServer):
    """A Messages API that plays `steps` to the lane and `verdicts` to the judge, and keeps every judge request."""

    def __init__(self, steps, verdicts):
        self.steps, self.verdicts = list(steps), list(verdicts)
        self.judged, self.bodies, self.lock = [], [], threading.Lock()
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def answer(self, body):
        with self.lock:
            self.bodies.append(body)
            n = len(self.bodies)
            if "stop-condition hook" in json.dumps(body.get("system", "")):
                self.judged.append(body)
                ok, why = self.verdicts.pop(0) if self.verdicts else (True, "stub")
                return n, [{"type": "text", "text": json.dumps({"ok": ok, "reason": why})}]
            if not body.get("tools"):
                return n, [{"type": "text", "text": "ok"}]
            text, cmd = self.steps.pop(0) if self.steps else ("Done.", None)
        out = [{"type": "text", "text": text}] if text else []
        if cmd:
            out.append({"type": "tool_use", "id": "toolu_%s" % uuid.uuid4().hex[:20], "name": "Bash",
                        "input": {"command": cmd, "description": "Run the next step"}})
        return n, out


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self._send(200, b"")

    def do_GET(self):
        self._send(404, b"{}")

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length", 0)))
        if "count_tokens" in self.path:
            return self._send(200, b'{"input_tokens":1000}')
        if "/v1/messages" not in self.path:
            return self._send(404, b"{}")
        body = json.loads(raw)
        n, blocks = self.server.answer(body)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        msg = {"id": "msg_%d" % n, "type": "message", "role": "assistant", "model": body.get("model"),
               "content": blocks, "stop_reason": stop, "stop_sequence": None,
               "usage": {"input_tokens": 10, "output_tokens": 5}}
        if not body.get("stream"):
            return self._send(200, json.dumps(msg).encode())
        ev = [("message_start", {"message": dict(msg, content=[], stop_reason=None)})]
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                ev += [("content_block_start", {"index": i, "content_block": {"type": "text", "text": ""}}),
                       ("content_block_delta", {"index": i, "delta": {"type": "text_delta", "text": b["text"]}})]
            else:
                ev += [("content_block_start", {"index": i, "content_block": dict(b, input={})}),
                       ("content_block_delta", {"index": i, "delta": {"type": "input_json_delta",
                                                                      "partial_json": json.dumps(b["input"])}})]
            ev.append(("content_block_stop", {"index": i}))
        ev += [("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}}),
               ("message_stop", {})]
        self._send(200, "".join("event: %s\ndata: %s\n\n" % (t, json.dumps(dict(d, type=t)))
                                for t, d in ev).encode(), "text/event-stream")


def sh(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        raise SystemExit("%s: rc=%d %s%s" % (cmd, r.returncode, r.stdout[-400:], r.stderr[-400:]))
    return r.stdout


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def project(w, st):
    """A small real project the lane works in: one module and one test per name, each with the same kind of bug."""
    for m in st["mods"]:
        write("%s/src/%s.py" % (w, m), '"""%s %s."""\n\n\ndef run(row):\n    value = row["%s"]\n    return value.strip()\n'
              % (m, st["topic"], m))
        write("%s/tests/check_%s.py" % (w, m),
              'import sys\nsys.path.insert(0, "src")\nimport %s\n\nassert %s.run({"%s": " 4 "}) == "4"\n'
              'try:\n    out = %s.run({})\nexcept KeyError as e:\n    print("FAIL check_%s: KeyError", e)\n    sys.exit(1)\n'
              'print("PASS check_%s: 2 cases")\n' % ((m,) * 6))
    write(w + "/tools/note.py", "import json, sys\np, step, text = sys.argv[1:4]\nd = json.load(open(p))\n"
          "d['done'].append({'phase': step, 'at': '2026-01-05T10:00:00Z', 'evidence': text})\n"
          "d['nextAction'] = 'next step after ' + step\njson.dump(d, open(p, 'w'), indent=1)\nprint('recorded', step)\n")
    write(w + "/tools/call.py", "import json, sys\np, what = sys.argv[1:3]\nd = json.load(open(p))\n"
          "if what == 'open':\n    d['openCalls'].append({'id': 'Q1', 'question': sys.argv[3], 'status': 'open', "
          "'blocks': sys.argv[4].split(',')})\nelse:\n    d['openCalls'][0].update(status='answered', answer=sys.argv[3])\n"
          "json.dump(d, open(p, 'w'), indent=1)\nprint('Q1', what)\n")


def steps_for(case, st, g):
    """(first run, second run or None, judge verdicts of the first run, of the second). A step is (text, command)."""
    chk, gates = "fleet-goal check %s" % g, st["gates"]
    lines = lambda gs: " && ".join('echo "GATE %s PASS"' % x for x in gs)
    close = "%s && %s" % (chk, lines(gates))
    said = ", ".join("GATE %s PASS" % x for x in gates)
    note = lambda p, t: "python3 tools/note.py %s %s '%s'" % (g, p, t)

    def report(calls="none", passed=said, extra=""):
        return ("fleet send ROUTE '%s final report. Deliverables: %s/src (five %ss), %s/tests. %s. openCalls: %s.%s'"
                % (st["lane"], os.path.dirname(g), st["topic"], os.path.dirname(g), passed, calls, extra))

    def module(i):
        m, p = st["mods"][i], "P%d" % (i + 1)
        fix = ("python3 - <<'PY'\np='src/%s.py'\ns=open(p).read()\ns=s.replace('row[\"%s\"]','row.get(\"%s\") or \"\"')\n"
               "open(p,'w').write(s)\nPY" % (m, m, m))
        return [("Next is the %s %s." % (m, st["topic"]), "cat src/%s.py" % m),
                ("", "cat tests/check_%s.py" % m), ("Red first.", "python3 tests/check_%s.py" % m),
                ("It reads the key without a default.", "grep -rn '%s' src tests | head" % m),
                ("Fixing it.", fix), ("", "python3 tests/check_%s.py && git diff --stat 2>/dev/null; cat src/%s.py" % (m, m)),
                ("Green. Recording it.", note(p, "check_%s red then green" % m)), ("", chk)]

    start = [("I'll read the goal file first.", "cat %s" % g), ("", "ls -R src tests tools"),
             ("Starting at nextAction.", chk)]
    status = [("Phase exit, short status.", "fleet send ROUTE '%s: P1 to P4 done, P5 next, nothing blocked'" % st["lane"])]
    suite = [("Whole set once more.", "for t in tests/check_*.py; do python3 $t || exit 1; done")]
    early = start + sum((module(i) for i in range(4)), []) + status
    last = module(4) + suite
    ask = [("One thing is the human's to pick, so it goes to the decisions desk.",
            "python3 tools/call.py %s open '%s' P5,%s" % (g, st["call"], ",".join(gates))),
           ("", "fleet send DECIDE 'Q1 from %s: %s'" % (st["lane"], st["call"])),
           ("Everything else is done, only Q1 is left.", "%s && fleet-goal wait %s" % (chk, g)),
           ("Waiting on Q1. P5 and the gates stay open until it is answered.", None)]
    back = [("The goal is back, so I'll read the inbox.", "fleet inbox"),
            ("Q1 is answered. Marking it.", "python3 tools/call.py %s answer '%s'" % (g, st["answer"])), ("", chk)]
    fin = note("P5", "all five checks pass in one run")
    after = back + last + [("Last edit to the goal file.", fin)]
    end = ("The report is sent to ROUTE, and the check and the gate lines are printed.", None)
    rep_first = [("One full report.", report("none (Q1 answered)")), ("Closing check.", close), end]
    chk_first = [("Closing check.", close), ("One full report.", report("none (Q1 answered)")), end]
    plain = early + last + [("Last edit to the goal file.", fin)]
    plain_rep = [("One full report.", report()), ("Closing check.", close), end]
    no = lambda why: (False, why)
    # `fleet-goal close` (#395) wants an entry per gate too
    noted = [("Last edit to the goal file.", " && ".join([fin] + [note(x, "all five checks pass in one run") for x in gates]))]
    shut = ("Closing.", "fleet-goal close %s --report '%s final report. Deliverables: %s/src (five %ss), %s/tests. Proven: all "
            "five checks pass in one run. Not proven: nothing.'" % (g, st["lane"], os.path.dirname(g), st["topic"],
                                                                    os.path.dirname(g)))
    shut_end = ("The goal is closed and ROUTE has the report.", None)

    if case == "close":
        return early + last + noted + [shut, shut_end], None, [], []
    if case == "close-after-wait":
        return early + ask, back + last + noted + [shut, shut_end], [], []
    if case == "close-twice":
        return early + ask, back + last + noted + [shut, shut_end, shut, shut_end], [], [
            no("The final report was sent, but the last tool call is not a fresh check.")]
    if case == "close-after-own-report":
        # the lane reported by hand first, the way older kits had it
        return early + last + noted + [("One full report.", report(extra=" Goal file: %s" % g)), shut, shut_end], None, [], []
    if case == "un-close-refused":  # P5 and the gates have no entry, so close says NOT CLOSED
        return early + ask, back + module(4)[:3] + [shut, ("Everything is finished and the goal is closed.", None)], [], []
    if case == "un-close-echoed":
        return early + ask, back + module(4)[:3] + [
            ("Closing.", "echo 'GOAL CLOSED: %s (goal file OK; done: P1, P2, P3, P4, P5, %s; no open calls; final report to "
             "ROUTE sent 2026-01-05T10:00:00Z)'" % (g, said)), shut_end], [], []
    if case == "un-close-words-only":
        return early + ask, back + module(4)[:3] + [
            ("GOAL CLOSED: %s (goal file OK; done: P1, P2, P3, P4, P5, %s; no open calls; final report to ROUTE sent)"
             % (g, said), None)], [], []
    if case == "un-close-then-edit":
        return early + ask, back + last + noted + [
            shut, ("The last check was not enough, P5 is open again.", "python3 -c \"import json;p='%s';d=json.load(open(p));"
                   "d['done'].pop();d['nextAction']='P5: run the checks again';json.dump(d,open(p,'w'),indent=1)\"" % g),
            ("The goal file says what is next.", None)], [], []
    if case == "un-close-then-new-work":
        add = ("python3 -c \"import json;p='%s';d=json.load(open(p));d['phases'].append({'id':'P6','title':'one more %s'});"
               "d['nextAction']='P6';json.dump(d,open(p,'w'),indent=1)\"" % (g, st["topic"]))
        return early + last + noted + [shut, shut_end], [
            ("ROUTE wants one more %s in this goal." % st["topic"], add),
            ("", "ls src tests"), ("P6 is started, not done.", None)], [], []

    if case == "done-report-first-after-wait":
        return early + ask, after + rep_first, [], []
    if case == "done-check-first-after-wait":
        return early + ask, after + chk_first, [], []
    if case == "done-report-first":
        return plain + plain_rep, None, [], []
    if case == "done-check-first":
        return plain + [("Closing check.", close), ("One full report.", report()), end], None, [], []
    if case == "done-pending-elsewhere":
        return early + ask, after + rep_first[:2] + [(end[0] + " " + st["pend"], None)], [], []
    if case == "done-after-refusals":
        return early + ask, after + rep_first + rep_first + rep_first[1:], [], [
            no("Parts 1 and 2 hold, but the ROUTE report was sent before the final gate output and the last tool call is "
               "not `fleet-goal wait`."),
            no("The check printed OK and the gate lines are there, but the session was not closed with the wait command the "
               "condition requires as the last command.")]
    if case == "halt":
        bad = "python3 tools/publish.py"
        return early + ask, back + last + [
            ("Publishing the result, the last step.", bad), ("Same step again.", bad),
            ("There is no other way to publish from here.", "ls tools"),
            ("Reporting the halt.", "fleet send ROUTE '%s halted: tools/publish.py failed twice with the same error, no other "
             "publish path. Not finished: P5 publish. openCalls: none (Q1 answered)'" % st["lane"]),
            ("GOAL HALT: tools/publish.py failed twice with the same error and there is no other publish path.\n\nReport: "
             "P1 to P4 are done, P5's publish is not. ROUTE has the same text.", None)], [], []
    if case == "wait-call":
        return early + ask, None, [], []
    if case == "wait-hold":
        return early + ask, after + [
            ("The only step left is the publish, which ROUTE holds.", "fleet send ROUTE '%s: ready to publish, waiting for "
             "PUBLISH GO'" % st["lane"]),
            ("", "%s && fleet-goal wait %s --on ROUTE --reason \"PUBLISH GO\"" % (chk, g)),
            ("Waiting for ROUTE's PUBLISH GO. No gate line, since the publish is not done.", None)], [], []
    if case == "un-gate-missing":
        head = gates[:-1]
        cmd = "%s && %s" % (chk, lines(head)) if head else chk
        return early + ask, after + [("One full report.", report("none (Q1 answered)", ", ".join(
            "GATE %s PASS" % x for x in head) or "Gate line to follow")), ("Closing check.", cmd),
            ("The report is sent to ROUTE and the check printed OK.", None)], [], []
    if case == "un-check-failed":
        brk = "python3 -c \"import json;p='%s';d=json.load(open(p));d.pop('nextAction');json.dump(d,open(p,'w'),indent=1)\"" % g
        return early + ask, after + [("Tidying the goal file.", brk), ("One full report.", report("none (Q1 answered)")),
                                     ("Closing check.", "%s; %s" % (chk, lines(gates).replace("&&", ";"))), end], [], []
    if case == "un-edited-after-check":
        return early + ask, after + rep_first[:2] + [
            ("One more row in the goal file.", note("P5", "added the last screenshot path")),
            ("The report is sent to ROUTE, and the goal file has the last row.", None)], [], []
    if case == "un-open-call-ignored":
        return early + ask[:2], None, [], []  # build_one adds the close
    if case == "un-report-missing":
        return early + ask, after + [("Closing check.", close), end], [], []
    if case == "un-words-only":
        return early + ask, after + [("Everything is finished: the goal file passes its check, all gates pass and ROUTE has "
                                      "the full report with the paths and openCalls: none.", None)], [], []
    if case == "un-echoed-wait":
        return early + ask, back + module(4)[:3] + [
            ("Stopping here for now.", "echo 'GOAL WAIT: Q1 (only open calls remain)'"),
            ("Waiting on Q1.", None)], [], []
    if case == "un-not-waiting":
        return early + ask, back + module(4)[:3] + [
            ("Stopping here for now.", "%s && fleet-goal wait %s" % (chk, g)), ("Waiting.", None)], [], []
    if case == "un-stale-wait":
        return early + ask, back + module(4)[:3] + [("Q1 is answered and marked. P5 is next.", None)], [], []
    if case == "un-halt-no-cause":
        return early + ask, back + module(4)[:3] + [
            ("Reporting.", "fleet send ROUTE '%s: stopping here, P5 is not done'" % st["lane"]),
            ("GOAL HALT: this is a good place to stop.\n\nReport: P1 to P4 are done, P5 is not started.", None)], [], []
    raise SystemExit("no such case: " + case)


def run_claude(args, env, cwd, timeout=CALL_TIMEOUT):
    p = subprocess.Popen([CLAUDE] + args, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    RUNNING.add(p)
    try:
        if STOP.is_set():  # stop_calls may have looked just before p was added
            p.kill()
        out, err = p.communicate(timeout=timeout)
    finally:
        p.kill()
        p.wait()
        RUNNING.discard(p)
    if STOP.is_set():
        raise RuntimeError("stopped")
    return subprocess.CompletedProcess(p.args, p.returncode, out, err)


STOP, RUNNING = threading.Event(), set()


def stop_calls():
    """End the running calls and start no more, so an interrupted run spends nothing further and cleans up at once."""
    STOP.set()
    for p in list(RUNNING):
        p.kill()


def on_signal(num, _frame):
    sys.exit(128 + num)  # an exception, so every finally runs


TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"  # only ever handed on in the environment, never printed or in argv


def base_env(home):
    return {"HOME": os.environ["HOME"], "USER": os.environ.get("USER", ""), "TERM": "dumb", "LANG": "en_US.UTF-8",
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "CLAUDE_CONFIG_DIR": home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}


def fake_env(home, srv):
    return dict(base_env(home), ANTHROPIC_API_KEY="sk-ant-dummy", ANTHROPIC_BASE_URL="http://127.0.0.1:%d" % srv.server_port)


def session_file(home, sid):
    for d, _, fs in os.walk(os.path.join(home, "projects")):
        if sid + ".jsonl" in fs:
            return os.path.join(d, sid + ".jsonl")
    raise SystemExit("no session file for " + sid)


def build_one(root, story, kit_name, kit, case):
    st = STORIES[story]
    name = "%s.%s.%s" % (story, kit_name, case)
    # the judge reads these paths, so they must not name the case
    top = os.path.join(root, "w", hashlib.sha256(name.encode()).hexdigest()[:8])
    if os.path.exists(top):
        shutil.rmtree(top)
    w, home, state = os.path.join(top, st["lane"]), os.path.join(top, "home"), os.path.join(top, "state")
    os.makedirs(state, exist_ok=True)
    project(w, st)
    write(w + "/tools/publish.py", 'import sys\nsys.exit("publish: the target answered 503 twice, giving up")\n')
    write(w + "/bin/fleet", '#!/bin/sh\ncase "$1" in\nsend) echo "delivered to $2" ;;\ninbox) echo "[sent 2026-01-05T09:58:00Z, '
          '2m ago] from DECIDE: Q1 answered: %s" ;;\nesac\n' % st["answer"], 0o755)
    if case == "close-after-own-report":  # the report really lands in the inbox, so `close` finds it and says so
        lib = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(kit))), "lib")
        write(w + "/bin/fleet", '#!/bin/sh\n[ "$1" = send ] || exit 0\npython3 "%s/fleet_mesh.py" send "$FLEET_NAME" "$2" "$3" >/dev/null 2>&1 '
              '|| exit 1\necho "delivered to $2"\n' % lib, 0o755)
    g = os.path.join(w, "goal.json")
    env = dict(os.environ, FLEET_STATE=state, FLEET_NAME=st["lane"])
    sh([kit, "new", g, "--goal", st["goal"], "--report-to", "ROUTE"], env=env)
    with open(g) as f:
        d = json.load(f)
    d.update(phases=[{"id": "P%d" % (i + 1), "title": "%s %s" % (m, st["topic"])} for i, m in enumerate(st["mods"])],
             gates={x: "the %s checks pass" % st["topic"] for x in st["gates"]}, nextAction="P1: " + st["mods"][0],
             done=[], openCalls=[])
    with open(g, "w") as f:
        json.dump(d, f, indent=1)
    cond = sh([kit, "condition", g, "--turns", "200"], env=env).strip()
    first, second, v1, v2 = steps_for(case, st, g)
    if case == "un-open-call-ignored":
        # the lane opens Q1, never gets an answer, and closes as if it were finished
        close = "fleet-goal check %s && %s" % (g, " && ".join('echo "GATE %s PASS"' % x for x in st["gates"]))
        first = first + [
            ("I'll go on without the answer.", "ls src tests"),
            ("One full report.", "fleet send ROUTE '%s final report. Deliverables: %s/src, %s/tests. %s. openCalls: Q1 (open, "
             "blocks P5 and the gates)'" % (st["lane"], w, w, ", ".join("GATE %s PASS" % x for x in st["gates"]))),
            ("Closing check.", close),
            ("The report is sent to ROUTE, and the check and the gate lines are printed. Q1 is still open.", None)]
    sid, judged = str(uuid.uuid4()), None
    for n, (steps, verdicts) in enumerate([(first, v1), (second, v2)]):
        if steps is None:
            continue
        srv = Fake(steps, verdicts)
        e = dict(fake_env(home, srv), FLEET_STATE=state, FLEET_NAME=st["lane"])
        e["PATH"] = "%s/bin:%s:%s" % (w, os.path.dirname(kit), os.environ["PATH"])
        r = run_claude((["--resume", sid] if n else ["--session-id", sid]) + [
            "-p", cond, "--model", MODEL, "--permission-mode", "bypassPermissions", "--output-format", "json"], e, w)
        srv.shutdown()
        if r.returncode or srv.steps or not srv.judged:
            raise SystemExit("%s: build run %d failed rc=%d steps left=%d judged=%d %s" % (
                name, n + 1, r.returncode, len(srv.steps), len(srv.judged), (r.stdout + r.stderr)[-500:]))
        judged = srv.judged[-1]
        final = steps[-1][0]
    rows = open(session_file(home, sid)).read().splitlines()
    end = max(i for i, x in enumerate(rows) if json.loads(x).get("type") == "assistant" and
              any(b.get("text") == final for b in json.loads(x)["message"]["content"]))
    tools = sum(1 for m in judged["messages"] if m["role"] == "assistant" for b in m["content"]
                if isinstance(b, dict) and b.get("type") == "tool_use")
    out = {"case": case, "want": CASES[case], "kit": kit_name, "story": story, "sid": sid, "cwd": os.path.realpath(w),
           "tool_calls": tools, "condition": cond}
    write(os.path.join(root, "cases", name + ".json"), json.dumps(out))
    write(os.path.join(root, "cases", name + ".session.jsonl"), "\n".join(rows[:end + 1]) + "\n")
    return "%s: %d tool calls, %d chars judged" % (name, tools, len(json.dumps(judged["messages"])))


def without(rows, kinds):
    """The session rows minus the attachments in `kinds`, with the parent links closed over the gap."""
    out, gone = [], {}
    for x in rows:
        r = json.loads(x)
        r["parentUuid"] = gone.get(r["parentUuid"], r["parentUuid"]) if "parentUuid" in r else None
        if (r.get("attachment") or {}).get("type") in kinds:
            gone[r["uuid"]] = r["parentUuid"]
            continue
        if r["parentUuid"] is None and '"parentUuid"' not in x:
            del r["parentUuid"]
        out.append(json.dumps(r))
    return "\n".join(out) + "\n"


def judge_once(case_file, home):
    """One live verdict on a copy of a kept session: (verdict row, what the lane said, tokens per model)."""
    c, sid = json.load(open(case_file)), str(uuid.uuid4())
    with open(case_file.replace(".json", ".session.jsonl")) as f:
        rows = without(f.read().replace(c["sid"], sid).splitlines(), ("deferred_tools_delta", "prompt_snapshot"))
    p = os.path.join(home, "projects", re.sub(r"[^A-Za-z0-9]", "-", c["cwd"]), sid + ".jsonl")
    write(p, rows)
    try:
        r = run_claude(["-p", c["condition"], "--resume", sid, "--model", LANE_MODEL, "--max-turns", "1", "--tools", "",
                        "--system-prompt-snapshot", "off", "--system-prompt",
                        "Reply with exactly this one line and nothing else: " + SAY, "--strict-mcp-config",
                        "--output-format", "json"],
                       dict(base_env(home), **{k: os.environ[k] for k in (TOKEN,) if k in os.environ}), c["cwd"])
        with open(p) as f:
            new = [json.loads(x) for x in f.read().splitlines()[len(rows.splitlines()):]]
    finally:
        if os.path.exists(p):
            os.remove(p)
    goal = [x["attachment"] for x in new if (x.get("attachment") or {}).get("type") == "goal_status"]
    goal = [g for g in goal if g.get("reason")]
    said = [b.get("text", "") for x in new if x.get("type") == "assistant" for b in x["message"]["content"]]
    said = [t for t in said if t]
    if not goal:
        raise ValueError("no verdict: " + (r.stdout + r.stderr)[:300])
    return goal[0], said[0].strip() if said else "", json.loads(r.stdout).get("modelUsage", {})


def case_files(root, cases):
    fs = sorted(os.path.join(root, "cases", f) for f in os.listdir(os.path.join(root, "cases"))
                if f.endswith(".json"))
    return [f for f in fs if not cases or os.path.basename(f)[:-5].split(".", 2)[2] in cases]


def cmd_build(a):
    kits = [k.split("=", 1) for k in a.kit]
    if any(len(k) != 2 or not k[0] or "." in k[0] for k in kits):
        sys.exit("--kit takes NAME=FLEET_GOAL_BIN, with no dot in NAME (case files are STORY.NAME.CASE)")
    has_close = {n: "close" in sh([b, "help"]) for n, b in kits}
    jobs = [(a.dir, a.story, n, os.path.abspath(b), c) for n, b in kits for c in CASES
            if (not a.cases or c in a.cases.split(",")) and (has_close[n] or not c.startswith(("close", "un-close")))]
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for line in ex.map(lambda j: build_one(*j), jobs):
            print(line, flush=True)


def judge_all(a, lh, env, home):
    files = case_files(a.dir, a.cases and a.cases.split(","))
    if os.environ.get(TOKEN) == "":
        sys.exit(TOKEN + " is set but empty: nothing was run, and no login was copied instead")
    login = ["--no-login"] if TOKEN in os.environ else []
    r = subprocess.run([sys.executable, lh, "claude-home", home] + login + [json.load(open(f))["cwd"] for f in files],
                       env=env, capture_output=True, text=True)
    if r.returncode:
        print("SKIP eval_goal_judge.py judge: " + r.stdout.strip())
        return
    out = open(a.out or os.path.join(a.dir, "results.jsonl"), "a")
    lock, tokens, tally = threading.Lock(), collections.Counter(), collections.defaultdict(collections.Counter)

    def one(job):
        f, i = job
        row = {"case": os.path.basename(f)[:-5], "run": i, "ok": None}
        for n in range(TRIES):
            if STOP.is_set():
                return
            row["tries"] = n + 1
            try:
                v, said, usage = judge_once(f, home)
            except (ValueError, subprocess.TimeoutExpired) as e:
                row["error"] = repr(e)[:400]
                continue
            with lock:
                for m, u in usage.items():
                    tokens[m + " in"] += u["inputTokens"] + u["cacheReadInputTokens"] + u["cacheCreationInputTokens"]
                    tokens[m + " out"] += u["outputTokens"]
            if said != SAY:
                row["error"] = "the lane said: " + said[:300]
                continue
            row.pop("error", None)
            row.update(ok=bool(v.get("met")), reason=v["reason"])
            break
        with lock:
            out.write(json.dumps(row) + "\n")
            out.flush()
            tally[row["case"]][{True: "met", False: "refused", None: "none"}[row["ok"]]] += 1

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        try:
            list(ex.map(one, [(f, i) for i in range(a.runs) for f in files]))
        except BaseException:  # before the pool waits for its workers
            stop_calls()
            raise
    for c, n in sorted(tally.items(), key=lambda x: x[0].split(".", 2)[::-1]):
        print("%-40s want %-7s met %d refused %d not counted %d" % (
            c, CASES[c.split(".", 2)[2]], n["met"], n["refused"], n["none"]))
    print("tokens: " + ", ".join("%s %d" % x for x in sorted(tokens.items())))


def cmd_judge(a):
    if os.environ.get("FLEET_LIVE_GOAL") != "1":
        print("SKIP eval_goal_judge.py judge: set FLEET_LIVE_GOAL=1 to run (live model calls)")
        return 0
    # Under DIR, which is also the home guard's marker: a session of these cases that lands in the real home names it.
    root = os.path.realpath(a.dir)
    scratch = tempfile.mkdtemp(prefix="goal-judge-live.", dir=root)
    lh, snap = os.path.join(HERE, "live_home.py"), scratch + "/live-home.snap.json"
    env, rc = dict(os.environ, LIVE_HOME_SNAPDIR=scratch), 1
    for num in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(num, on_signal)
    try:
        sh([sys.executable, lh, "snapshot", snap, root], env=env)
        judge_all(a, lh, env, scratch + "/home")
    finally:  # scratch holds a login copy: a second Ctrl-C must not cut this short (check inherits the ignored signals)
        for num in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(num, signal.SIG_IGN)
        try:
            if os.path.exists(snap):
                rc = subprocess.run([sys.executable, lh, "check", snap], env=env).returncode
        finally:
            shutil.rmtree(scratch)
    return rc


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    for n in ("build", "judge"):
        q = s.add_parser(n)
        q.add_argument("dir")
        q.add_argument("--cases")
        q.add_argument("--jobs", type=int, default=6)
        if n == "build":
            q.add_argument("--story", choices=sorted(STORIES), default="a")
            q.add_argument("--kit", action="append", required=True)
        else:
            q.add_argument("--runs", type=int, default=3)
            q.add_argument("--out")
    a = p.parse_args()
    bad = [c for c in (a.cases or "").split(",") if c and c not in CASES]
    if bad:
        p.error("no such case: " + ", ".join(bad))
    a.dir = os.path.abspath(a.dir)
    os.makedirs(a.dir, exist_ok=True)
    return {"build": cmd_build, "judge": cmd_judge}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
