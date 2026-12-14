#!/usr/bin/env python3
"""fleet_acp_attach: headed mode for an ACP lane, the mirror client (issue #297, design 2.3 shape 1).

    fleet acp attach NAME [--here] [--focus] [--from LABEL] [--replay N]

opens a tmux window (in $FLEET_TMUX_SESSION on the $FLEET_TMUX_SOCKET server, detached unless --focus) that
subscribes to NAME's host socket, renders the stream, and sends each typed line to the host as a `prompt`. --here
runs the mirror in this terminal instead of a new window. It is the same code path for every CLI (claude, kiro, codex,
opencode): the mirror only talks to the host, never to the agent.

The mirror is not a writer of the session: the host stays the only process on the agent's stdio and holds the
<sid>.writer lock (design 2.4, issue #298 owns it). Each typed line becomes one host `prompt` with "from" set to the
mirror's label (default mirror:<tmux pane id>), which the frame log records on that session/prompt frame. The host's
one prompter sends its queue in order, so prompts from two attached panes (or a pane and the mesh) queue and never
interleave. Leaving the mirror (/quit, ctrl-d, closing the window) never stops the lane.

Pane commands: a plain line is a prompt; /now TEXT cancels the running turn and puts TEXT first; /cancel; /status;
/quit (or /detach); /help. Start a prompt with // to send a literal leading slash.
"""
import json
import os
import select
import shlex
import socket
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_acp_host as host  # noqa: E402

LIB = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- rendering (pure: frame records in, text out)

def _text(content):
    if isinstance(content, dict):
        return content.get("text") or ""
    if isinstance(content, list):
        return "".join(_text(c) for c in content)
    return ""


class Renderer:
    """Turns frame-log records ({"t", "dir", "msg", "from"?}) into pane text. Chunks stream on one line; every other
    event starts on a fresh line. The same records feed it from the frame log (replay) and the subscription."""

    def __init__(self):
        self.prompt_ids = {}  # session/prompt request id -> from label
        self.perm_ids = set()
        self.col = 0  # characters on the current line (0: at a line start)
        self.stream = None  # "agent" | "thought" while chunks of that kind are streaming

    def _line(self, s):
        out = ("\n" if self.col else "") + s + "\n"
        self.col = 0
        self.stream = None
        return out

    def _chunk(self, kind, s):
        if not s:
            return ""
        out = ""
        if self.stream != kind:
            out += "\n" if self.col else ""
            out += "(thinking) " if kind == "thought" else ""
            self.col = 0
        self.stream = kind
        out += s
        self.col = 0 if s.endswith("\n") else self.col + len(s)
        return out

    def feed(self, rec):
        d, m = rec.get("dir"), rec.get("msg") or {}
        if not isinstance(m, dict):
            return ""
        meth, mid = m.get("method"), m.get("id")
        if d == ">":
            if meth == "session/prompt":
                self.prompt_ids[mid] = rec.get("from")
                text = "".join(b.get("text", "") for b in (m.get("params") or {}).get("prompt", [])
                               if isinstance(b, dict) and b.get("type") == "text")
                return self._line("» [%s] %s" % (rec.get("from") or "?", text))
            if meth == "session/cancel":
                return self._line("· cancel sent")
            if meth is None and mid in self.perm_ids:  # the host's answer to a permission request
                self.perm_ids.discard(mid)
                out = (m.get("result") or {}).get("outcome") or {}
                return self._line("· permission answered: %s" % (out.get("optionId") or out.get("outcome") or "?"))
            return ""
        if d != "<":
            return ""
        if meth == "session/update":
            u = (m.get("params") or {}).get("update") or {}
            k = u.get("sessionUpdate")
            if k == "agent_message_chunk":
                return self._chunk("agent", _text(u.get("content")))
            if k == "agent_thought_chunk":
                return self._chunk("thought", _text(u.get("content")))
            if k == "user_message_chunk":
                return self._line("» (session) %s" % _text(u.get("content")))
            if k == "tool_call":
                return self._line("· tool %s: %s" % (u.get("kind") or "call", u.get("title") or u.get("toolCallId")))
            if k == "tool_call_update" and u.get("status") in ("completed", "failed"):
                return self._line("· tool %s %s" % (u.get("toolCallId") or "", u.get("status")))
            if k == "plan":
                return self._line("· plan: %d step(s)" % len(u.get("entries") or []))
            if k == "current_mode_update":
                return self._line("· mode: %s" % u.get("currentModeId"))
            return ""
        if meth == "session/request_permission":
            self.perm_ids.add(mid)
            tc = (m.get("params") or {}).get("toolCall") or {}
            return self._line("· permission asked: %s" % (tc.get("title") or tc.get("kind") or "?"))
        if meth is None and mid in self.prompt_ids:
            frm = self.prompt_ids.pop(mid)
            if "error" in m:
                return self._line("· turn error [%s]: %s" % (frm or "?", (m.get("error") or {}).get("message")))
            return self._line("· turn ended [%s]: %s" % (frm or "?", (m.get("result") or {}).get("stopReason")))
        return ""


# ---------------------------------------------------------------- the mirror (runs in the pane)

def sock_path(name):
    p = host.paths(name)["sock"]
    return os.path.realpath(p) if os.path.islink(p) else p


def subscribe(name):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(sock_path(name))
    s.sendall(b'{"verb": "subscribe"}\n')
    f = s.makefile("r", encoding="utf-8", errors="replace")
    ack = f.readline()
    if not ack.strip() or not json.loads(ack).get("ok"):
        raise OSError("subscribe refused: %s" % ack.strip())
    return s, f


def tail_lines(path, n):
    if n <= 0:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


class Mirror:
    def __init__(self, name, label, replay=200, out=None):
        self.name, self.label, self.replay = name, label, replay
        self.out = out or sys.stdout
        self.r = Renderer()
        self.wlock = threading.Lock()
        self.done = threading.Event()

    def write(self, s):
        if not s:
            return
        with self.wlock:
            self.out.write(s)
            self.out.flush()

    def note(self, s):
        with self.wlock:
            self.out.write(("\n" if self.r.col else "") + s + "\n")
            self.r.col, self.r.stream = 0, None
            self.out.flush()

    def pump(self, f, seen):
        try:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                if line in seen:  # already shown by the replay: the host wrote the same string to both
                    seen.discard(line)
                    continue
                try:
                    self.write(self.r.feed(json.loads(line)))
                except ValueError:
                    continue
        except OSError:
            pass
        self.note("· the %s host closed the stream (lane stopped or parked); the mirror is done" % self.name)
        self.done.set()

    def command(self, line):
        """One typed line. Returns False to leave the mirror."""
        if not line.strip():
            return True
        if line.startswith("//"):
            req = {"verb": "prompt", "text": line[1:]}
        elif line.startswith("/"):
            cmd, _, rest = line[1:].partition(" ")
            if cmd in ("quit", "detach", "exit"):
                return False
            if cmd == "help":
                self.note(__doc__.split("Pane commands: ", 1)[1].strip())
                return True
            if cmd == "now":
                if not rest.strip():
                    self.note("· /now needs text")
                    return True
                req = {"verb": "prompt", "text": rest, "now": True}
            elif cmd in ("cancel", "status"):
                req = {"verb": cmd}
            else:
                self.note("· unknown command /%s (/help); start with // to send a leading slash" % cmd)
                return True
        else:
            req = {"verb": "prompt", "text": line}
        if req["verb"] == "prompt":
            req["from"] = self.label
        try:
            ans = host.request(self.name, req, 10.0)
        except (OSError, ValueError) as e:
            self.note("· no answer from the %s host: %s" % (self.name, e))
            return True
        if req["verb"] == "status":
            self.note("· status: %s" % json.dumps({k: ans.get(k) for k in (
                "state", "turn", "turnFrom", "queue", "lastStop", "sessionId", "observedMode") if k in ans}))
        elif req["verb"] == "cancel":
            self.note("· cancel: %s" % ("sent" if ans.get("cancelled") else "waits until the agent reads again" if ans.get("pending")
                                             else "no turn running"))
        elif ans.get("ok"):
            self.note("· queued (%s in the queue)" % ans.get("queued"))
        else:
            self.note("· refused: %s" % ans.get("error"))
        return True

    def run(self, stdin=None):
        stdin = stdin or sys.stdin
        try:
            s, f = subscribe(self.name)  # subscribe first, then replay: nothing falls in the gap, dups are dropped
        except (OSError, ValueError) as e:
            self.note("FAIL no ACP host for %s: %s" % (self.name, e))
            return 1
        seen = set()
        for line in tail_lines(host.paths(self.name)["frames"], self.replay):
            seen.add(line)
            try:
                self.write(self.r.feed(json.loads(line)))
            except ValueError:
                pass
        try:
            st = host.request(self.name, {"verb": "status"}, 5.0)
        except (OSError, ValueError):
            st = {}
        self.note("· attached to %s as %s (session %s, turn %s, queue %s). Type a prompt; /help for commands."
                  % (self.name, self.label, st.get("sessionId"), st.get("turn"), st.get("queue")))
        threading.Thread(target=self.pump, args=(f, seen), daemon=True).start()
        try:
            while not self.done.is_set():
                try:  # wait in slices, so a host that closes the stream ends the mirror while nobody types
                    ready = select.select([stdin], [], [], 0.5)[0]
                except (ValueError, OSError, TypeError):
                    ready = [stdin]  # no fileno (a test's StringIO): read directly
                if not ready:
                    continue
                line = stdin.readline()
                if not line:
                    break
                if not self.command(line.rstrip("\n")):
                    break
        except KeyboardInterrupt:
            pass
        try:
            s.close()
        except OSError:
            pass
        if not self.done.is_set():
            self.note("· detached from %s (the lane keeps running)" % self.name)
        return 0


# ---------------------------------------------------------------- fleet acp attach

def tmux(*args):
    import fleet_mesh  # issue #725: a new-session inside a systemd .service unit starts its server in a scope
    sock = os.environ.get("FLEET_TMUX_SOCKET")
    return fleet_mesh.scoped_tmux_argv(["tmux"] + (["-uL", sock] if sock else ["-u"]) + list(args))


def default_label():
    pane = os.environ.get("TMUX_PANE")
    return "mirror:%s" % pane if pane else "mirror:pid%d" % os.getpid()


def open_window(name, label, replay, focus):
    sess = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    py = shlex.quote(os.path.join(LIB, "fleet_acp_attach.py"))
    envs = "FLEET_STATE=%s" % shlex.quote(os.path.dirname(host.acp_dir()))
    for v in ("FLEET_TMUX_SOCKET", "FLEET_TMUX_SESSION"):
        if os.environ.get(v):
            envs += " %s=%s" % (v, shlex.quote(os.environ[v]))
    lab = (" --from %s" % shlex.quote(label)) if label else ""
    cmd = "env %s python3 %s mirror %s --replay %d%s" % (envs, py, shlex.quote(name), replay, lab)
    if subprocess.run(tmux("has-session", "-t", "=" + sess), capture_output=True).returncode != 0:
        r = subprocess.run(tmux("new-session", "-d", "-s", sess, "-n", "acp:" + name, "-P", "-F",
                                "#{pane_id} #{window_id}", cmd), capture_output=True, text=True)
    else:
        r = subprocess.run(tmux("new-window", *([] if focus else ["-d"]), "-t", "=" + sess + ":", "-n", "acp:" + name,
                                "-P", "-F", "#{pane_id} #{window_id}", cmd), capture_output=True, text=True)
    if r.returncode != 0:
        print("FAIL could not open a tmux window for %s: %s" % (name, r.stderr.strip()), file=sys.stderr)
        return 1
    pane, win = (r.stdout.split() + ["?", "?"])[:2]
    # keep the last lines visible when the lane stops and the mirror exits
    subprocess.run(tmux("set-option", "-p", "-t", pane, "remain-on-exit", "on"), capture_output=True)
    print("OK %s mirror pane=%s window=%s session=%s" % (name, pane, win, sess))
    return 0


def usage():
    sys.exit("usage: fleet acp attach NAME [--here] [--focus] [--from LABEL] [--replay N]")


def parse(argv):
    o = {"name": None, "here": False, "focus": False, "from": None, "replay": 200}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--here":
            o["here"] = True
        elif a == "--focus":
            o["focus"] = True
        elif a in ("--from", "--replay") and i + 1 < len(argv):
            i += 1
            o[a[2:]] = argv[i]
        elif a.startswith("-") or o["name"]:
            usage()
        else:
            o["name"] = a
        i += 1
    if not o["name"]:
        usage()
    try:
        o["replay"] = int(o["replay"])
    except ValueError:
        usage()
    return o


def main(argv):
    if argv[:1] == ["mirror"]:  # the pane side: mirror NAME [--from L] [--replay N]
        o = parse(argv[1:])
        return Mirror(o["name"], o["from"] or default_label(), o["replay"]).run()
    if argv[:1] == ["attach"]:
        argv = argv[1:]
    o = parse(argv)
    if not host.alive(o["name"]):
        print("FAIL no ACP host answers for %s (%s): attach works on a live --transport acp lane"
              % (o["name"], host.paths(o["name"])["sock"]), file=sys.stderr)
        return 1
    if o["here"]:
        return Mirror(o["name"], o["from"] or default_label(), o["replay"]).run()
    return open_window(o["name"], o["from"], o["replay"], o["focus"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
