"""A private fleet for test_compact_loop.py and test_park_unmet_goal.py (issue #975). Not a test itself.

Box() makes its own state dir, home, tmux server and a fake OpenCode v1 server (the routes tick reads, plus the goal
command and abort). Lanes are real tmux windows started the way the launcher starts them; every check goes through
bin/fleet-lifecycle, the entry point behind fleet tick and fleet park.
"""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
from loopback_httpd import ThreadingServer  # noqa: E402  no reverse DNS lookup at bind (#367)
from no_host_tick import no_host_tick  # noqa: E402

LC = os.path.join(HERE, "..", "bin", "fleet-lifecycle")
# the shape of the real incident: a 65,536 window with 16,384 kept for output compacts at 49,152
WINDOW, OUTPUT, POINT = 65536, 16384, 49152


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class FakeOpenCode:
    """Sessions by id: {"messages": [...], "halts": True|False}. POST .../command {goal, halt} stops the goal the way the
    goal plugin does (its state file gets stopped: true) unless the session ignores it."""

    def __init__(self, work):
        self.work, self.sessions, self.posts = work, {}, []
        self.limit = {"context": WINDOW, "output": OUTPUT}
        self.config = {}
        box = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                bits = self.path.split("?")[0].strip("/").split("/")
                if bits == ["session"]:
                    return self.send(200, [box.session(s) for s in box.sessions])
                if bits == ["session", "status"]:
                    return self.send(200, {})
                if bits == ["config"]:
                    return self.send(200, box.config)
                if bits == ["config", "providers"]:
                    return self.send(200, {"providers": [{"id": "local", "models": {"m": {"id": "m", "limit": box.limit}}}]})
                if bits[0] == "session" and len(bits) > 1 and bits[1] in box.sessions:
                    if len(bits) == 2:
                        return self.send(200, box.session(bits[1]))
                    if bits[2] == "message":
                        return self.send(200, box.sessions[bits[1]]["messages"])
                self.send(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                bits = self.path.strip("/").split("/")
                box.posts.append((bits[1], bits[2], body))
                s = box.sessions.get(bits[1])
                if s and bits[2] == "command" and body == {"command": "goal", "arguments": "halt"} and s["halts"]:
                    box.goal(bits[1], stopped=True)
                self.send(200, True)

        self.http = ThreadingServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.port = self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def session(self, sid):
        n = len(self.sessions[sid]["messages"])
        return {"id": sid, "directory": self.work, "title": "work", "metadata": None,
                "time": {"created": 1, "updated": int(time.time() * 1000) + n}}

    def goal(self, sid, stopped=False):
        d = os.path.join(self.work, ".opencode", "goals", "state.json.sessions", hashlib.sha256(sid.encode()).hexdigest())
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "state.json"), "w") as fh:
            json.dump({"version": 1, "goals": [{"sessionID": sid, "goalId": "g", "objective": "x", "stopped": stopped,
                                                "terminalState": None, "blockedReason": ""}], "results": []}, fh)

    def halted(self, sid):
        return [p[1] for p in self.posts if p[0] == sid]


NO_TERMINAL_WAIT = 30  # seconds, as FLEET_PANE_RETRY


class Box:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="cloop.")
        self.state = os.path.join(self.root, "state")
        self.work = os.path.join(self.root, "work")
        for d in (os.path.join(self.state, "inbox"), os.path.join(self.state, "launch"), self.work):
            os.makedirs(d)
        env = no_host_tick(dict(os.environ), self.root)
        for k in ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE", "FLEET_BIN", "FLEET_TICK_READONLY", "FLEET_NOW",
                  "OPENCODE_GOAL_STATE_PATH"):
            env.pop(k, None)
        self.sock = "cloop-%d-%s" % (os.getpid(), os.path.basename(self.root)[-4:])
        stubs = os.path.join(HERE, "stubs")
        env.update(FLEET_STATE=self.state, FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="cloop",
                   FLEET_CLAUDE_HOME=os.path.join(self.root, "claude"), CODEX_HOME=os.path.join(self.root, "codex"),
                   KIRO_HOME=os.path.join(self.root, "kiro"), FLEET_AGY_HOME=os.path.join(self.root, "agy"),
                   FLEET_SIDE_WATCH_SPAWN="0", FLEET_PARK_CC_GAP="0.1", FLEET_HALT_WAIT="3",
                   FLEET_CLAUDE_BIN=os.path.join(stubs, "claude"), FLEET_OPENCODE_BIN=os.path.join(stubs, "opencode"))
        self.env = env
        self.roles = env["FLEET_ROLES_FILE"]
        self.put_roster({})
        self.oc = FakeOpenCode(self.work)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "cloop", "-n", "home", "-c", self.root)

    def close(self):
        subprocess.run(["tmux", "-L", self.sock, "kill-server"], env=self.env, capture_output=True)
        self.oc.http.shutdown()
        self.oc.http.server_close()
        shutil.rmtree(self.root, ignore_errors=True)

    def tmux(self, *a):
        end = time.time() + NO_TERMINAL_WAIT
        while True:
            p = subprocess.run(["tmux", "-L", self.sock] + list(a), env=self.env, capture_output=True, text=True)
            if not p.returncode or "fork failed" not in p.stderr or time.time() > end:
                break
            time.sleep(0.5)  # the machine has no free terminal right now: the kit's own launches wait for one too
        if p.returncode:
            raise AssertionError("tmux %s: exit %d: %s" % (" ".join(a), p.returncode, p.stderr.strip()))
        return p.stdout.strip()

    def roster(self):
        with open(os.path.join(self.state, "roster.json")) as fh:
            return json.load(fh)

    def put_roster(self, r):
        with open(os.path.join(self.state, "roster.json"), "w") as fh:
            json.dump(r, fh)

    def lane(self, name, cli, sid, **extra):
        script = os.path.join(self.state, "launch", name + ".sh")
        with open(script, "w") as fh:
            fh.write("exec sleep 600\n")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "cloop:", "-n", name, "bash '%s'" % script)
        r = self.roster()
        r[name] = dict({"name": name, "cli": cli, "role": "worker", "mode": "goal", "pane": pane, "session_id": sid,
                        "port": self.oc.port if cli == "opencode" else None, "dir": self.work, "model": "local/m",
                        "pid": None, "status": "live", "at": "2026-01-01T00:00:00Z"}, **extra)
        self.put_roster(r)

    def drop(self, name):
        """Take a lane that did not come up out of the fleet, so what a test does next is not about it."""
        r = self.roster()
        pane = r.pop(name, {}).get("pane")
        self.put_roster(r)
        if pane:
            subprocess.run(["tmux", "-L", self.sock, "kill-pane", "-t", pane], env=self.env, capture_output=True)

    def oc_lane(self, name, messages, halts=True, **extra):
        sid = "ses_" + name
        self.oc.sessions[sid] = {"messages": messages, "halts": halts}
        self.oc.goal(sid)
        self.lane(name, "opencode", sid, **extra)
        return sid

    def patch(self, name, **kv):
        r = self.roster()
        r[name].update(kv)
        self.put_roster(r)

    def tick(self, *args, **env):
        """`fleet tick` in this box's environment, which no_host_tick keeps off the host (__init__)."""
        return self.run("tick", *args, **env)

    def run(self, *args, **env):
        p = subprocess.run(["bash", LC] + list(args), env=dict(self.env, **env), capture_output=True, text=True,
                           timeout=120)
        return p.returncode, p.stdout + p.stderr

    def inbox(self, who, word=""):
        """The fleet's lines to a desk that hold word."""
        try:
            with open(os.path.join(self.state, "inbox", who + ".jsonl")) as fh:
                rows = [json.loads(x) for x in fh if x.strip()]
        except OSError:
            return []
        return [r["text"] for r in rows if word in r["text"]]


# ---- transcripts. A session starts with new work and a compaction; each cycle, a list of (tool, input, output, ok), is
# what happened next up to one more compaction. So N cycles with nothing new are N compactions in a row with no progress
REREAD = [("read", {"filePath": "a.txt"}, "same text", True), ("edit", {"filePath": "a.txt"}, "no match", False)]


START = [("read", {"filePath": "start.txt"}, "start", True)] + REREAD


def varied(i):
    """A healthy cycle that writes nothing: it reads something new each time."""
    return [("read", {"filePath": "part%d.txt" % i}, "text %d" % i, True)]


def oc_user(text="do the work", at=None):
    return {"info": {"role": "user", "time": {"created": int((at or time.time()) * 1000)}},
            "parts": [{"type": "text", "text": text}]}


def oc_step(tokens, calls=(), at=None):
    now = int((at or time.time()) * 1000)
    parts = [{"type": "tool", "tool": t, "state": {"status": "completed" if ok else "error", "input": i,
                                                   ("output" if ok else "error"): o}} for t, i, o, ok in calls]
    return {"info": {"role": "assistant", "providerID": "local", "modelID": "m", "time": {"created": now, "completed": now},
                     "tokens": {"input": tokens, "output": 40, "reasoning": 0, "cache": {"read": 0, "write": 0}}},
            "parts": parts}


def oc_summary(at=None):
    now = int((at or time.time()) * 1000)
    return {"info": {"role": "assistant", "summary": True, "mode": "compaction", "providerID": "local", "modelID": "m",
                     "time": {"created": now, "completed": now},
                     "tokens": {"input": 50000, "output": 900, "reasoning": 0, "cache": {"read": 0, "write": 0}}},
            "parts": [{"type": "text", "text": "summary"}]}


def oc_session(cycles, first=30000, later=50000, at=None):
    """First request under the compaction point, so only the count can trip it."""
    out = [oc_user(at=at), oc_step(first, START, at), oc_summary(at)]
    for c in cycles:
        out += [oc_step(later, c, at), oc_summary(at)]
    return out


def jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def claude_rows(cycles, at, trigger="auto"):
    ts, out, n = iso(at), [{"type": "user", "timestamp": iso(at), "message": {"role": "user", "content": "do it"}}], 0
    for k, c in enumerate([START] + cycles + [[]]):
        if k:
            out.append({"type": "system", "subtype": "compact_boundary", "timestamp": ts,
                        "compactMetadata": {"trigger": trigger}})
        for tool, inp, res, ok in c:
            n += 1
            out.append({"type": "assistant", "timestamp": ts, "message": {
                "role": "assistant", "usage": {"input_tokens": 1000, "cache_read_input_tokens": 150000,
                                               "cache_creation_input_tokens": 0, "output_tokens": 5},
                "content": [{"type": "tool_use", "id": "t%d" % n, "name": tool, "input": inp}]}})
            out.append({"type": "user", "timestamp": ts, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t%d" % n, "content": res, "is_error": not ok}]}})
    return out


def codex_rows(cycles, at):
    ts, out, n = iso(at), [{"type": "session_meta", "timestamp": iso(at), "payload": {"id": "x"}}], 0
    for k, c in enumerate([START] + cycles + [[]]):
        if k:
            out.append({"type": "compacted", "timestamp": ts, "payload": {"message": ""}})
        for tool, inp, res, ok in c:
            n += 1
            out.append({"type": "response_item", "timestamp": ts, "payload": {
                "type": "function_call", "name": tool, "arguments": json.dumps(inp), "call_id": "c%d" % n}})
            out.append({"type": "response_item", "timestamp": ts, "payload": {
                "type": "function_call_output", "call_id": "c%d" % n,
                "output": "Chunk ID: %06x\nWall time: 0.%d seconds\nOutput:\n%s" % (n * 7919, n, res)}})
        out.append({"type": "event_msg", "timestamp": ts, "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 190000}, "model_context_window": 200000}}})
    return out


def kiro_rows(cycles, at):
    out, n = [], 0
    for k, c in enumerate([START] + cycles + [[]]):
        if k:
            out.append({"timestamp": iso(at), "payload": {"type": "tombstone", "kind": "summarization"}})
        for tool, inp, res, ok in c:
            n += 1
            out.append({"timestamp": iso(at), "payload": {"type": "tool_call", "toolName": tool, "args": inp,
                                                          "toolCallId": "k%d" % n}})
            out.append({"timestamp": iso(at), "payload": {"type": "tool_result", "toolCallId": "k%d" % n, "success": ok,
                                                          "status": "success" if ok else "error", "content": res}})
    return out


def agy_rows(cycles, at):
    out = []
    for k, c in enumerate([START] + cycles + [[]]):
        if k:
            out.append({"type": "CHECKPOINT", "source": "SYSTEM", "created_at": iso(at),
                        "content": "# Resuming from a compaction\n"})
        for tool, inp, res, ok in c:
            out.append({"type": "PLANNER_RESPONSE", "created_at": iso(at), "content": "",
                        "tool_calls": [{"name": tool, "args": inp}]})
            out.append({"type": "GENERIC", "created_at": iso(at), "status": "DONE" if ok else "ERROR",
                        "content": "Created At: 2026-12-12T16:25:%02d-08:00\n%s" % (len(out) % 60, res)})
    return out
