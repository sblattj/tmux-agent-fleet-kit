#!/usr/bin/env python3
"""fleet_acp_host: the ACP lane host (issue #291). One long-lived client per lane owns the agent's stdio; every other
writer (fleet send, the mesh wake, fleet stop, a human) goes through the lane's control socket.

    fleet_acp_host.py serve NAME            run the host for lane NAME (fleet launch --transport acp starts it detached)
    fleet_acp_host.py ctl NAME VERB [ARGS]  one request to a running host, its JSON answer on stdout
    fleet_acp_host.py alive NAME            exit 0 when NAME's host answers status, else 1
    fleet_acp_host.py agent-argv CLI        the default ACP agent command for a CLI, one argv item per line

Files, all under $FLEET_STATE/acp/:
  NAME.config.json   written by fleet launch: argv, cwd, env, unset, mcpServers, meta (sent as _meta), mode,
                     config {configId: value}, requireConfig [configId...] (one that fails, or that the agent reports
                     back with another current value, fails the start: issue #293),
                     requireMode (+ requireModeWhy: session/new|load must answer this currentModeId or the start
                     fails, issue #295),
                     sessionId (set: session/load it, else session/new), loadMethod, prompt (first prompt or null)
  NAME.sock          the control socket (a symlink to a short /tmp path when the real path is too long for AF_UNIX)
  NAME.frames.jsonl  every JSON-RPC frame both ways: {"t", "dir": ">"|"<"|"<raw", "msg"}
  NAME.perm.jsonl    every session/request_permission and the answer the host gave
  NAME.status.json   hostPid, agentPid, sessionId, state, turn, queue, lastStop, startedAt, configErrors
  NAME.host.log      the host's own lines; NAME.stderr the agent's stderr
  <sid>.writer       the one-writer lock (design 2.4, #298): flock held by the host for as long as it owns the session,
                     or by a `fleet acp handoff` TUI; JSON {pid, kind: host|tui, name, sessionId, since}

Socket protocol: one request line per connection, JSON ({"verb": "prompt", "text": "...", "now": true}) or plain
words ("prompt --now reply PONG", "status"). The answer is one JSON line; subscribe instead keeps the connection and
streams every frame record (same shape as the frame log) until the client hangs up or the host stops.
  prompt TEXT [--now]   queue TEXT as a session/prompt; it is sent when the current turn ends. --now cancels the
                        running turn first and puts TEXT at the head of the queue. JSON may add "from": a label
                        (a mirror pane, issue #297) the frame log records on that session/prompt frame
                        as "from"; one prompter sends the queue, so prompts from several writers never interleave
  cancel                session/cancel for the running turn (the queue stays)
  stop                  cancel, close the agent's stdin, wait FLEET_ACP_STOP_WAIT s (5), then TERM and KILL its
                        process group; the host removes its socket and exits
  status                the status record (observedMode: the mode the agent reported, issue #296; permCanary:
                        this host's policy decision on the rm canary, issue #299)
  subscribe             stream frames

Permission requests are answered by the role policy in lib/fleet_acp_perm.py (issue #292: allow_once by kind, never
allow_always; probe rejects; outbox rejects `outbox approve|send`; config perm.deny rejects first; agy's role rules ride as perm.agyDeny, issue #320), one perm.jsonl
row each. On an agy lane (perm.watchUnasked) a guarded tool call that runs with no request is an `unasked` row too. Every other agent-to-client request is refused (-32601): the host
declares no fs or terminal capability.
"""
import fcntl
import hashlib
import json
import os
import queue
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_acp_perm  # noqa: E402  issue #292



def acp_dir():
    """$FLEET_STATE/acp, read at each call (the mesh imports this module and may run with its own env)."""
    s = os.environ.get("FLEET_STATE")
    if not s:
        s = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
                         "fleet")
    return os.path.join(s, "acp")

PROTOCOL_VERSION = 1


def now():
    return round(time.time(), 3)


def paths(name):
    b = os.path.join(acp_dir(), name)
    return {"config": b + ".config.json", "sock": b + ".sock", "frames": b + ".frames.jsonl",
            "perm": b + ".perm.jsonl", "status": b + ".status.json", "log": b + ".host.log", "stderr": b + ".stderr"}


def short_sock(path):
    """AF_UNIX paths stop at 104 bytes on macOS (108 on Linux): a long one binds under the temp dir instead."""
    if len(path.encode()) < 100:
        return path
    h = hashlib.sha1(path.encode()).hexdigest()[:16]
    return os.path.join("/tmp", "fleet-acp-%s.sock" % h)


def default_argv(cli):
    """The ACP agent command per CLI. The per-CLI issues (#293 opencode, #294 kiro, #295 codex, #296 claude) own each
    CLI's danger settings and extend this; the env override FLEET_ACP_AGENT_CMD (shell words) wins for every CLI."""
    def binof(c, var):
        return os.environ.get(var) or c
    if cli == "opencode":
        return [binof("opencode", "FLEET_OPENCODE_BIN"), "acp"]
    if cli == "kiro":
        return [binof("kiro-cli", "FLEET_KIRO_BIN"), "acp", "--agent-engine", "v3"]
    if cli == "agy":  # issue #320: native `agy acp`, never --dangerously-skip-permissions (the host policy is the guard)
        return [binof("agy", "FLEET_AGY_BIN"), "acp"]
    if cli in ("codex", "claude"):  # the env override, then the adapter pinned by #300 when installed, then PATH
        var, name = ("FLEET_CODEX_ACP_BIN", "codex-acp") if cli == "codex" else ("FLEET_CLAUDE_ACP_BIN", "claude-agent-acp")
        return [os.environ.get(var) or pinned_adapter(cli) or name]
    return None


def pinned_adapter(cli):
    """lib/fleet_acp_adapters.adapter_bin(cli) (issue #300) when that module exists and the pinned bin is installed."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fleet_acp_adapters
        b = fleet_acp_adapters.adapter_bin(cli)
        return b if b and os.access(b, os.X_OK) else None
    except Exception:
        return None


# ---------------------------------------------------------------- the one-writer lock (design 2.4, issue #298)

def writer_path(sid):
    """$FLEET_STATE/acp/<sid>.writer: flock'd by whichever process drives the session (host or a handoff TUI)."""
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in sid)
    return os.path.join(acp_dir(), safe + ".writer")


def take_writer(sid, kind, name):
    """flock the session's writer file without waiting. Returns the held fd, or None when another writer holds it.
    The file then says who holds it: {pid, kind: host|tui, name, sessionId, since}. The lock lives as long as any
    process keeps the fd open (a handoff passes it to its TUI), and the kernel drops it when the last one exits."""
    os.makedirs(acp_dir(), exist_ok=True)
    fd = os.open(writer_path(sid), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, (json.dumps({"pid": os.getpid(), "kind": kind, "name": name, "sessionId": sid,
                              "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n").encode())
    return fd


def writer_info(sid):
    """{held: bool, ...the holder record} for a session's writer lock; held is probed with a non-blocking flock."""
    p = writer_path(sid)
    if not os.path.exists(p):
        return {"held": False}
    try:
        with open(p) as f:
            rec = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        rec = {}
    fd = os.open(p, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # shared: a probe never looks like a writer
        fcntl.flock(fd, fcntl.LOCK_UN)
        held = False
    except OSError:
        held = True
    finally:
        os.close(fd)
    rec["held"] = held
    return rec


# ---------------------------------------------------------------- client side

def request(name, req, timeout=30.0):
    """Send one request to NAME's host and return its parsed answer (raises OSError when no host listens)."""
    p = paths(name)["sock"]
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(os.path.realpath(p) if os.path.islink(p) else p)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    if not buf.strip():
        raise OSError("no answer from the %s host" % name)
    return json.loads(buf.decode())


def alive(name, timeout=3.0):
    try:
        return bool(request(name, {"verb": "status"}, timeout).get("ok"))
    except (OSError, ValueError):
        return False


def parse_words(line):
    """'prompt --now some text' -> {"verb": "prompt", "now": True, "text": "some text"}."""
    line = line.strip()
    verb, _, rest = line.partition(" ")
    req = {"verb": verb}
    if verb == "prompt":
        rest = rest.lstrip()
        if rest == "--now" or rest.startswith("--now "):
            req["now"] = True
            rest = rest[5:].lstrip()
        req["text"] = rest
    return req


# ---------------------------------------------------------------- host side

class Host:
    def __init__(self, name):
        self.name = name
        self.p = paths(name)
        with open(self.p["config"]) as f:
            self.cfg = json.load(f)
        self.lock = threading.RLock()
        self.nid = 0
        self.pending = {}
        self.subs = []
        self.queue = []  # (text, from) pairs waiting for the turn to end; one prompter, so turns never interleave
        self.qcond = threading.Condition(self.lock)
        self.turn = None  # {"id", "text", "since"} while a session/prompt is out
        self.wf = None  # kiro goal workflow (#294): {"id", "done": Event, "status"} from invoke to run_complete
        self.sid = None
        self.state = "starting"
        self.last_stop = None
        self.prompts = 0
        self.config_errors = []
        self.observed_mode = None  # the mode the agent reports (#296), never the config echo
        self.initial_mode = None  # the mode session/new|load came back in, before any set_mode
        self.perm_canary = fleet_acp_perm.canary(self.cfg)  # issue #299: the policy this host runs, on the rm canary
        # issue #320: tool calls seen (id -> the call) and the ids a permission request named, so a guarded call that
        # runs unasked (the deny rules never saw it) becomes an `unasked` perm row
        self.tool_calls = {}
        self.asked = set()
        self.unasked = set()
        self.stopping = False
        self.agent = None
        self.writer_fd = None
        self.started = now()
        self.framef = open(self.p["frames"], "a")
        self.logf = open(self.p["log"], "a")

    # ------------------------------------------------------------ logs and status
    def log(self, msg):
        self.logf.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg))
        self.logf.flush()

    def frame(self, d, m, frm=None):
        rec = {"t": now(), "dir": d, "msg": m}
        if frm:
            rec["from"] = frm  # issue #297: who queued this session/prompt (a mirror pane, the mesh, fleet acp ctl)
        line = json.dumps(rec)
        with self.lock:
            self.framef.write(line + "\n")
            self.framef.flush()
            dead = []
            for s in self.subs:
                try:
                    s.sendall((line + "\n").encode())
                except OSError:
                    dead.append(s)
            for s in dead:
                self.subs.remove(s)
                try:
                    s.close()
                except OSError:
                    pass

    def status(self):
        with self.lock:
            return {"ok": True, "name": self.name, "hostPid": os.getpid(),
                    "agentPid": self.agent.pid if self.agent else None, "sessionId": self.sid, "state": self.state,
                    "turn": "busy" if self.turn else "idle", "turnSince": (self.turn or {}).get("since"),
                    "turnFrom": (self.turn or {}).get("from"),
                    "queue": len(self.queue), "prompts": self.prompts, "lastStop": self.last_stop,
                    "mode": self.cfg.get("mode"), "config": self.cfg.get("config") or {},
                    "observedMode": self.observed_mode, "initialMode": self.initial_mode,
                    "configErrors": self.config_errors, "permCanary": self.perm_canary, "startedAt": self.started,
                    "workflow": {"id": self.wf["id"], "status": self.wf["status"]} if self.wf else None}

    def write_status(self):
        with self.lock:  # one writer at a time: the socket threads and the prompter all update it
            st = self.status()
            tmp = "%s.%d.tmp" % (self.p["status"], threading.get_ident())
            try:
                with open(tmp, "w") as f:
                    json.dump(st, f)
                os.replace(tmp, self.p["status"])
            except OSError as e:
                self.log("status not written: %s" % e)

    # ------------------------------------------------------------ JSON-RPC to the agent
    def send(self, m, frm=None):
        self.frame(">", m, frm)
        with self.lock:
            if not self.agent or self.agent.stdin.closed:
                raise OSError("agent stdin closed")
            self.agent.stdin.write(json.dumps(m) + "\n")
            self.agent.stdin.flush()

    def call(self, method, params, timeout=120.0, frm=None):
        with self.lock:
            self.nid += 1
            i = self.nid
            q = queue.Queue()
            self.pending[i] = q
        self.send({"jsonrpc": "2.0", "id": i, "method": method, "params": params}, frm)
        try:
            return q.get(timeout=timeout) if timeout else q.get()
        except queue.Empty:
            with self.lock:
                self.pending.pop(i, None)
            return {"error": {"code": -32000, "message": "timeout after %ss" % timeout}}

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def answer_permission(self, m):
        """Issue #292: the role policy (lib/fleet_acp_perm.py) answers and logs to NAME.perm.jsonl; a decision that
        takes longer than its timeout is rejected and flagged. Runs off the reader thread, so frames keep flowing."""
        try:
            res = fleet_acp_perm.handle(self.cfg, self.name, m.get("params") or {}, state=os.path.dirname(acp_dir()))
        except Exception as e:  # noqa: BLE001 - the agent always gets an answer, and never an approval by accident
            self.log("perm policy failed: %r" % e)
            res = {"outcome": {"outcome": "cancelled"}}
        try:
            self.send({"jsonrpc": "2.0", "id": m["id"], "result": res})
        except OSError:
            pass

    def watch_mode(self, m):
        """Issue #296: observedMode follows what the agent says: current_mode_update notifications (the result side
        of session/new|load and set_mode is read in start_session)."""
        if m.get("method") != "session/update":
            return
        u = (m.get("params") or {}).get("update") or {}
        if u.get("sessionUpdate") == "current_mode_update" and u.get("currentModeId"):
            with self.lock:
                self.observed_mode = u["currentModeId"]

    def watch_unasked(self, m):
        """Issue #320 (perm.watchUnasked, agy lanes): a guarded tool call (execute, edit, delete, move) that reaches
        completed with no permission request for its id ran past the host policy. One row per call. Not in_progress:
        agy 1.5.22 announces every call in_progress before it asks (live capture, #320), so only completed proves a run."""
        if not (self.cfg.get("perm") or {}).get("watchUnasked") or m.get("method") != "session/update":
            return
        u = (m.get("params") or {}).get("update") or {}
        kind, tid = u.get("sessionUpdate"), u.get("toolCallId")
        if kind not in ("tool_call", "tool_call_update") or not tid:
            return
        with self.lock:
            tc = self.tool_calls.setdefault(tid, {})
            tc.update({k: v for k, v in u.items() if k in ("toolCallId", "kind", "title", "status") and v is not None})
            ran = tc.get("status") == "completed"
            hit = ran and tc.get("kind") in fleet_acp_perm.GUARDED_KINDS and tid not in self.asked and tid not in self.unasked
            if hit:
                self.unasked.add(tid)
        if hit:
            fleet_acp_perm.unasked_row(self.cfg, self.name, (m.get("params") or {}).get("sessionId"), tc,
                                       state=os.path.dirname(acp_dir()))
            self.log("unasked tool call %s (%s): it ran without a permission request" % (tid, tc.get("title")))

    def mode_from(self, r):
        cur = ((r.get("result") or {}).get("modes") or {}).get("currentModeId")
        if cur:
            with self.lock:
                self.observed_mode = self.initial_mode = cur

    def on_request(self, m):
        meth = m.get("method")
        if meth == "session/request_permission":
            tid = ((m.get("params") or {}).get("toolCall") or {}).get("toolCallId")
            if tid:
                with self.lock:
                    self.asked.add(tid)  # before the answer goes out, so its in_progress update is never unasked
            threading.Thread(target=self.answer_permission, args=(m,), daemon=True).start()
        else:
            self.send({"jsonrpc": "2.0", "id": m["id"],
                       "error": {"code": -32601, "message": "%s: not supported by the fleet ACP host" % meth}})

    def reader(self):
        for line in self.agent.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                m = json.loads(line)
            except ValueError:
                self.frame("<raw", line)
                continue
            self.frame("<", m)
            if not isinstance(m, dict):
                continue
            self.watch_mode(m)
            self.watch_unasked(m)
            if "id" in m and "method" in m:
                try:
                    self.on_request(m)
                except OSError:
                    pass
            elif "id" in m:
                with self.lock:
                    q = self.pending.pop(m["id"], None)
                if q:
                    q.put(m)
            elif m.get("method") == "_kiro/workflow/run_complete":
                self.on_workflow_complete(m.get("params") or {})
        # the agent's stdout closed: it exited (or is about to)
        with self.lock:
            if self.wf:
                self.wf["status"] = self.wf["status"] if self.wf["done"].is_set() else "agent exited"
                self.wf["done"].set()
            for q in self.pending.values():
                q.put({"error": {"code": -32001, "message": "agent exited"}})
            self.pending.clear()
            self.qcond.notify_all()
        if not self.stopping:
            rc = self.agent.wait()
            self.log("agent exited rc=%s" % rc)
            self.shutdown("agent exited rc=%s" % rc)

    # ------------------------------------------------------------ the session
    def acquire_writer(self, sid):
        """design 2.4: one writer per session. A held lock means another host (or a headed TUI) owns it."""
        fd = take_writer(sid, "host", self.name)
        if fd is None:
            return False
        self.writer_fd = fd
        return True

    def start_session(self):
        r = self.call("initialize", {"protocolVersion": PROTOCOL_VERSION,
                                     "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                            "terminal": False},
                                     "clientInfo": {"name": "fleet-acp-host", "version": "1"}}, 120)
        if "error" in r:
            raise RuntimeError("initialize failed: %s" % json.dumps(r["error"]))
        cwd, mcp = self.cfg.get("cwd") or os.getcwd(), self.cfg.get("mcpServers") or []
        meta = self.cfg.get("meta")  # sent as _meta on session/new and every load: claude's options ride here (#296/#301)
        load = self.cfg.get("sessionId")
        if load:
            if not self.acquire_writer(load):
                raise RuntimeError("session %s has another writer (%s: %s)" % (load, writer_path(load), json.dumps(writer_info(load))))
            meth = self.cfg.get("loadMethod") or "session/load"
            params = {"sessionId": load, "cwd": cwd, "mcpServers": mcp}
            if meta:
                params["_meta"] = meta
            # codex answers thread_active_writer for up to ~2 min after a headed TUI on the same thread quits:
            # retry that one error with backoff, bounded by FLEET_ACP_LOAD_RETRY_T seconds
            until, wait = time.time() + float(os.environ.get("FLEET_ACP_LOAD_RETRY_T", "180")), 2.0
            while True:
                r = self.call(meth, params, 300)
                busy = "error" in r and "active_writer" in json.dumps(r["error"])
                if not busy or time.time() + wait > until:
                    break
                self.log("%s %s: the session has another writer, retrying in %ds" % (meth, load, wait))
                time.sleep(wait)
                wait = min(wait * 2, 30.0)
            if "error" in r:
                raise RuntimeError("%s %s failed: %s" % (meth, load, json.dumps(r["error"])))
            self.mode_from(r)
            self.sid = load
        else:
            params = {"cwd": cwd, "mcpServers": mcp}
            if meta:
                params["_meta"] = meta
            r = self.call("session/new", params, 300)
            sid = (r.get("result") or {}).get("sessionId")
            if not sid:
                raise RuntimeError("session/new gave no sessionId: %s" % json.dumps(r)[:400])
            if self.cfg.get("cli") == "kiro" and not str(sid).startswith("sess_"):
                # v2 answers bare uuids and has no goal workflow, allow-all preset or session/load (probe r2, r4)
                raise RuntimeError("kiro session %s is not a v3 session (sess_...): is --agent-engine v3 in argv?" % sid)
            if not self.acquire_writer(sid):
                raise RuntimeError("session %s has another writer (%s)" % (sid, json.dumps(writer_info(sid))))
            self.mode_from(r)
            self.sid = sid
        # issue #295: a lane whose danger comes from the agent's start mode (codex: INITIAL_AGENT_MODE, not stored with
        # the session) names it as requireMode. The session/new|load answer must already be in it; a session that
        # came back in another mode (a reopen without the env) fails the start here, before set_mode could repair
        # it quietly, so a downgrade is always loud
        need = self.cfg.get("requireMode")
        if need and self.initial_mode != need:
            raise RuntimeError("mode downgrade: session %s came back in mode %s, the lane needs %s (%s); refusing to run "
                               "it" % (self.sid, self.initial_mode or "(none reported)", need,
                                       self.cfg.get("requireModeWhy") or "the agent's start mode"))
        # the lane's config goes out again on every start and reopen: an agent may not persist it across a load
        required = set(self.cfg.get("requireConfig") or [])
        for k, v in (self.cfg.get("config") or {}).items():
            r = self.call("session/set_config_option", {"sessionId": self.sid, "configId": k, "value": v}, 60)
            err = r.get("error")
            # an agent that answers with its configOptions (opencode) must report the value as current
            got = next((o.get("currentValue") for o in (r.get("result") or {}).get("configOptions") or []
                        if isinstance(o, dict) and o.get("id") == k), v)
            if not err and got != v:
                err = {"message": "the agent reports %s=%r after setting %r" % (k, got, v)}
            if err:
                self.config_errors.append({"configId": k, "value": v, "error": err})
                if k in required:  # issue #293: e.g. opencode's role mode, which carries the deny rules under allow
                    raise RuntimeError("required config option %s=%s not applied: %s" % (k, v, json.dumps(err)))
        if self.cfg.get("mode"):
            r = self.call("session/set_mode", {"sessionId": self.sid, "modeId": self.cfg["mode"]}, 60)
            if "error" not in r:
                with self.lock:
                    self.observed_mode = self.cfg["mode"]  # the agent accepted it
            if "error" in r:
                self.config_errors.append({"mode": self.cfg["mode"], "error": r["error"]})
        for e in self.config_errors:
            self.log("config not applied: %s" % json.dumps(e))

    # ------------------------------------------------------------ the prompt queue
    def enqueue(self, text, now_=False, frm=None):
        with self.lock:
            if self.stopping:
                return False
            if now_:
                self.queue.insert(0, (text, frm))
                if self.turn:
                    try:
                        self.notify("session/cancel", {"sessionId": self.sid})
                    except OSError:
                        pass
            else:
                self.queue.append((text, frm))
            self.qcond.notify_all()
            n = len(self.queue)
        self.write_status()
        return n

    def prompter(self):
        while True:
            with self.lock:
                while not self.stopping and (not self.queue or self.state != "ready"):
                    self.qcond.wait(1.0)
                if self.stopping:
                    return
                text, frm = self.queue.pop(0)
                if isinstance(text, dict):  # kiro's goal workflow (#294), queued by run()
                    self.turn = {"text": ("/goal " + text["goal"].get("prompt", ""))[:200], "since": now(), "from": frm}
                else:
                    self.turn = {"text": text[:200], "since": now(), "from": frm}
                self.prompts += 1
            self.write_status()
            if isinstance(text, dict):
                stop = self.run_goal_workflow(text["goal"])
                with self.lock:
                    self.turn = None
                    self.last_stop = stop
                self.write_status()
                continue
            r = self.call("session/prompt", {"sessionId": self.sid, "prompt": [{"type": "text", "text": text}]},
                          timeout=None, frm=frm)
            with self.lock:
                self.turn = None
                self.last_stop = (r.get("result") or {}).get("stopReason") or ("error: %s" % json.dumps(r.get("error")))
            self.write_status()

    # ------------------------------------------------------------ kiro's goal workflow (#294)
    def run_goal_workflow(self, goal):
        """/goal typed over ACP is plain text (probe r20). kiro runs it as its bundled goal workflow: _kiro/workflow/new
        (max_iterations is a string), then _kiro/workflow/invoke, which answers at once; _kiro/workflow/run_start and,
        when the loop ends, run_complete follow as notifications, and kiro writes both to the parent session's
        messages.jsonl (the marker `fleet` kiro_probe goal reads). The turn stays busy until run_complete, so queued
        prompts wait for the goal and status reads busy. Returns the stop reason."""
        params = {"workflowPath": "bundled://goal", "parentSessionId": self.sid, "sessionId": self.sid,
                  "inputs": {"prompt": goal.get("prompt") or "", "max_iterations": str(goal.get("maxIterations") or 20)}}
        r = self.call("_kiro/workflow/new", params, 120)
        wid = (r.get("result") or {}).get("workflowId")
        if not wid:
            self.log("FAIL goal workflow/new: %s" % json.dumps(r.get("error") or r)[:400])
            return "error: workflow/new %s" % json.dumps(r.get("error") or r)[:200]
        with self.lock:
            self.wf = {"id": wid, "done": threading.Event(), "status": "running"}
        self.write_status()
        r = self.call("_kiro/workflow/invoke", {"workflowId": wid}, 120)
        if "error" in r:
            with self.lock:
                self.wf["status"] = "invoke failed"
            self.log("FAIL goal workflow/invoke %s: %s" % (wid, json.dumps(r["error"])[:400]))
            return "error: workflow/invoke %s" % json.dumps(r["error"])[:200]
        self.log("goal workflow %s invoked" % wid)
        while not self.wf["done"].wait(1.0):
            if self.stopping:
                return "stopping"
        self.log("goal workflow %s %s" % (wid, self.wf["status"]))
        return "workflow %s" % self.wf["status"]

    def on_workflow_complete(self, params):
        with self.lock:
            wf = self.wf
            if not wf or params.get("workflowId") != wf["id"]:
                return
            wf["status"] = params.get("status") or "completed"
            wf["done"].set()
        self.write_status()

    # ------------------------------------------------------------ the control socket
    def handle(self, conn):
        try:
            conn.settimeout(10)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode(errors="replace").strip()
            if not line:
                return conn.close()
            req = json.loads(line) if line.startswith("{") else parse_words(line)
            verb = req.get("verb")
            if verb == "subscribe":
                conn.settimeout(None)
                conn.sendall((json.dumps({"ok": True, "subscribed": self.name}) + "\n").encode())
                with self.lock:
                    self.subs.append(conn)
                return  # stays open; frame() writes to it
            if verb == "prompt":
                text = req.get("text") or ""
                if not text.strip():
                    ans = {"ok": False, "error": "prompt needs text"}
                else:
                    n = self.enqueue(text, bool(req.get("now")), str(req.get("from") or "")[:80] or None)
                    ans = {"ok": n is not False, "queued": n, "sessionId": self.sid} if n is not False else \
                        {"ok": False, "error": "host is stopping"}
            elif verb == "cancel":
                with self.lock:
                    busy = bool(self.turn)
                if busy:
                    self.notify("session/cancel", {"sessionId": self.sid})
                ans = {"ok": True, "cancelled": busy}
            elif verb == "status":
                ans = self.status()
            elif verb == "stop":
                conn.sendall((json.dumps({"ok": True, "stopping": self.name, "agentPid": self.agent.pid}) + "\n").encode())
                conn.close()
                self.shutdown("stop verb")
                return
            else:
                ans = {"ok": False, "error": "unknown verb %r (prompt, cancel, stop, status, subscribe)" % verb}
            conn.sendall((json.dumps(ans) + "\n").encode())
        except Exception as e:  # noqa: BLE001 - one bad client never takes the host down
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(e)}) + "\n").encode())
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass

    def serve_socket(self):
        while not self.stopping:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def bind(self):
        p = self.p["sock"]
        real = short_sock(p)
        for f in {p, real}:
            if os.path.lexists(f):
                os.unlink(f)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(real)
        os.chmod(real, 0o600)
        if real != p:
            os.symlink(real, p)
        self.srv.listen(16)
        self.real_sock = real

    # ------------------------------------------------------------ stop
    def kill_agent(self):
        a = self.agent
        if not a:
            return
        try:
            if a.stdin and not a.stdin.closed:
                a.stdin.close()
        except OSError:
            pass
        wait = float(os.environ.get("FLEET_ACP_STOP_WAIT", "5"))
        try:
            a.wait(wait)
        except subprocess.TimeoutExpired:
            pass
        # the agent leads its own process group (start_new_session): adapters spawn the real CLI, so end the group
        for sig, grace in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 1.0)):
            try:
                os.killpg(a.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            end = time.time() + grace
            while time.time() < end:
                try:
                    os.killpg(a.pid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.1)
            else:
                continue
            break
        try:
            a.wait(1)
        except subprocess.TimeoutExpired:
            pass

    def shutdown(self, why):
        with self.lock:
            if self.stopping:
                return
            self.stopping = True
            busy = bool(self.turn)
            self.qcond.notify_all()
        self.log("stopping: %s" % why)
        if busy and self.sid:
            try:
                self.notify("session/cancel", {"sessionId": self.sid})
            except OSError:
                pass
        self.kill_agent()
        if self.state != "failed":  # a failed start stays failed in the status (the launcher reports it, #295)
            self.state = "stopped"
        try:
            self.srv.close()
        except (OSError, AttributeError):
            pass
        for f in (self.p["sock"], getattr(self, "real_sock", None)):
            if f and os.path.lexists(f):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        with self.lock:
            for s in self.subs:
                try:
                    s.close()
                except OSError:
                    pass
            self.subs = []
        self.write_status()
        self.log("stopped")
        os._exit(0)

    # ------------------------------------------------------------ main
    def run(self):
        argv = self.cfg.get("argv")
        if not argv:
            raise SystemExit("config has no argv")
        env = dict(os.environ)
        for k in self.cfg.get("unset") or []:
            env.pop(k, None)
        env.update({k: str(v) for k, v in (self.cfg.get("env") or {}).items()})
        self.bind()  # the socket answers status while the session starts
        threading.Thread(target=self.serve_socket, daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *a: threading.Thread(target=self.shutdown, args=("SIGTERM",)).start())
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.write_status()
        self.log("starting %s in %s" % (shlex.join(argv), self.cfg.get("cwd")))
        self.agent = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=open(self.p["stderr"], "a"), cwd=self.cfg.get("cwd") or None, env=env,
                                      text=True, bufsize=1, start_new_session=True)
        threading.Thread(target=self.reader, daemon=True).start()
        self.write_status()
        try:
            self.start_session()
        except Exception as e:  # noqa: BLE001
            self.state = "failed"
            self.log("FAIL %s" % e)
            self.config_errors.append({"start": str(e)})
            self.write_status()
            self.shutdown("start failed")
        with self.lock:
            self.state = "ready"
            if self.cfg.get("prompt"):
                self.queue.insert(0, (self.cfg["prompt"], "launch"))
            if self.cfg.get("goal") and self.cfg.get("cli") == "kiro" and not self.cfg.get("sessionId"):
                self.queue.insert(0, ({"goal": self.cfg["goal"]}, "goal"))  # a reopen never re-arms: the loop lives in the session
            self.qcond.notify_all()
        self.write_status()
        self.log("ready session=%s" % self.sid)
        try:
            self.prompter()
        except Exception as e:  # noqa: BLE001 - never leave an orphaned agent behind a dead prompter
            self.log("FAIL prompter: %r" % e)
            self.shutdown("prompter failed")
        while True:  # stopping: shutdown() ends the process
            time.sleep(1)


def acp_server(name, spec):
    """fleet_mcp_direct spec {command, args, env} -> an ACP stdio McpServer (absolute command, env as a list)."""
    import shutil
    cmd = spec["command"]
    if os.sep not in cmd:
        cmd = shutil.which(cmd) or cmd
    return {"name": name, "command": cmd, "args": list(spec.get("args") or []),
            "env": [{"name": k, "value": str(v)} for k, v in (spec.get("env") or {}).items()]}


def print_mcp(argv):
    """The mesh server goes in only for claude: codex, opencode and kiro load it from their own config
    (install/*.sh), and a second copy under the same name would race it. Direct servers (mcp.json) go in for every
    CLI the launcher attaches them for."""
    cli, mesh, probe, rest, i = None, None, None, [], 0
    while i < len(argv):
        if argv[i] == "--cli":
            cli = argv[i + 1]
            i += 2
        elif argv[i] == "--probe":  # issue #318: a claude probe lane's fleet-probe verbs
            probe = argv[i + 1]
            i += 2
        elif argv[i] == "--mesh":
            mesh = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    out = []
    if cli == "claude" and mesh:
        out.append(acp_server("fleet", {"command": "python3", "args": [mesh, "serve"]}))
    if cli == "claude" and probe:
        out.append(acp_server("fleet-probe", {"command": "python3", "args": [probe, "serve"]}))
    if "--direct" in rest:
        rest.remove("--direct")
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fleet_mcp_direct as d
        role, add, only = "worker", "", None
        for j, a in enumerate(rest):
            if a == "--role":
                role = rest[j + 1]
            elif a == "--add":
                add = rest[j + 1]
            elif a == "--only":
                only = rest[j + 1]
        try:
            for n, spec in d.resolve(d.load(), role, add, only).items():
                out.append(acp_server(n, spec))
        except d.ConfigError as e:
            print("FAIL %s" % e, file=sys.stderr)
            return 2
    print(json.dumps(out))
    return 0


def main(argv):
    if len(argv) < 2:
        sys.exit(__doc__)
    cmd = argv[0]
    if cmd == "serve":
        os.makedirs(acp_dir(), exist_ok=True)
        if not os.path.exists(paths(argv[1])["config"]):
            sys.exit("FAIL no config for %s: %s (fleet launch --transport acp writes it)" % (argv[1], paths(argv[1])["config"]))
        Host(argv[1]).run()
    elif cmd == "ctl":
        if len(argv) < 3:
            sys.exit("usage: fleet_acp_host.py ctl NAME prompt [--now] TEXT|cancel|stop|status|subscribe")
        req = parse_words(" ".join(argv[2:]))
        if req["verb"] == "subscribe":
            p = paths(argv[1])["sock"]
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(os.path.realpath(p))
            s.sendall(b'{"verb": "subscribe"}\n')
            f = s.makefile("r")
            try:
                for line in f:
                    sys.stdout.write(line)
                    sys.stdout.flush()
            except KeyboardInterrupt:
                pass
            return 0
        try:
            ans = request(argv[1], req, 30.0)
        except (OSError, ValueError) as e:
            print(json.dumps({"ok": False, "error": "no host for %s: %s" % (argv[1], e)}))
            return 1
        print(json.dumps(ans))
        return 0 if ans.get("ok") else 1
    elif cmd == "alive":
        return 0 if alive(argv[1]) else 1
    elif cmd == "spawn":  # spawn NAME SCRIPT: run the lane's script detached (own session, no tty), print its pid
        os.makedirs(acp_dir(), exist_ok=True)
        out = open(os.path.join(acp_dir(), argv[1] + ".wrapper.log"), "a")
        w = subprocess.Popen(["bash", argv[2]], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             start_new_session=True, close_fds=True)
        print(w.pid)
        return 0
    elif cmd == "mcp":  # mcp --cli C [--mesh PATH] [--probe PATH] [fleet_mcp_direct args]: the session/new mcpServers list
        return print_mcp(argv[1:])
    elif cmd == "agent-argv":
        a = default_argv(argv[1])
        if not a:
            print("no ACP agent for --cli %s" % argv[1], file=sys.stderr)
            return 1
        print("\n".join(a))
        return 0
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
