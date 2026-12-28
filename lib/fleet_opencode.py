#!/usr/bin/env python3
"""OpenCode v1 and v2 behind one set of calls (issue #389).

v1: the TUI itself serves HTTP on --port, with no password, and takes --agent and -m.
v2: the TUI is a client. `opencode serve --port P` is the server, its API is under /api behind basic auth (user
    opencode), and the agent and model belong to the session. The old v1 paths still answer 200 there, with an HTML
    page, so every read here parses JSON and checks the id.

A v2 lane is `run`: its own loopback server, a session made with the lane's role agent and model, and the TUI attached
to it. The server stops when the TUI does. The lane's files are in $FLEET_STATE/opencode/<lane>/ (dir 0700):
  opencode/service.json  0600 {url, password}. OpenCode's own file name and place under XDG_STATE_HOME, because the
                         goal plugin finds its server there; a private `serve` does not write it. The password is
                         made per start. The server and the TUI get it through their environment; the server runs
                         with --stdio, which drops it there, so the agent's shell commands don't inherit it. The kit
                         never puts it in argv, a log, the roster or the pane.
  lane.json              {port, serverPid, sid} or {port, error}: what the launch proof reads
  serve.log              the server's output

CLI (bin/fleet and bin/fleet-lifecycle):
  detect BIN                         print v1 or v2, from the flags BIN --help lists; exit 1 when it is neither
  run NAME --bin B --port P --dir D [--agent A] [--model M] [--sid S] [--prompt-file F]
  session NAME PORT                  print the session `run` made or resumed; exit 1 not yet, exit 3 + reason: it failed
  goal-active NAME PORT SID          exit 0 when the goal plugin shows an active goal on the v2 session
  compact NAME PORT SID              ask the v2 server to compact the session; it finishes later (see messages)
"""
import argparse
import base64
import fnmatch
import json
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ACTIVE_ICON = "▶"
START_WAIT = 45  # seconds for the server to answer, and for its config (agents) to load


class OpenCodeError(Exception):
    pass


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.expanduser("~/.local/state/fleet")


def lane_dir(name):
    return os.path.join(state_dir(), "opencode", name)


def service_file(name):
    return os.path.join(lane_dir(name), "opencode", "service.json")


def is_v2(entry):
    return entry.get("opencodeApi") == "v2"


def detect(binary):
    """By what the binary offers, never by a version number."""
    try:
        p = subprocess.run([binary, "--help"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OpenCodeError("could not run %s --help: %s" % (binary, e))
    flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", p.stdout.decode("utf-8", "replace")))
    if {"--port", "--agent", "--model"} <= flags:
        return "v1"
    if {"--server", "--session"} <= flags:
        return "v2"
    raise OpenCodeError("%s --help lists neither v1's --port, --agent and --model nor v2's --server and --session; "
                        "the kit supports OpenCode v1 and v2" % binary)


def write_private(path, obj):
    """JSON, 0600 from the first byte, swapped in whole."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d)  # mkstemp makes it 0600
    with os.fdopen(fd, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def api(name, port, method, path, body=None, timeout=5):
    """One v2 call -> the parsed body (None when empty). The port must be the one service.json was written for, so a
    stale file never sends a lane's password to another process."""
    svc = read_json(service_file(name))
    url = "http://127.0.0.1:%s" % port
    if svc.get("url") != url or not svc.get("password"):
        raise OpenCodeError("no OpenCode server on record for %s on port %s" % (name, port))
    tok = base64.b64encode(("opencode:" + svc["password"]).encode()).decode()
    req = urllib.request.Request(url + "/api" + path, method=method,
                                 data=None if body is None else json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": "Basic " + tok})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else None


def quoted(sid):
    return urllib.parse.quote(str(sid), safe="")


def get_session(name, port, sid, timeout=5):
    d = (api(name, port, "GET", "/session/" + quoted(sid), timeout=timeout) or {}).get("data")
    return d if isinstance(d, dict) and d.get("id") == sid else None


def send_prompt(name, port, sid, text, timeout=5):
    api(name, port, "POST", "/session/%s/prompt" % quoted(sid), {"text": text}, timeout)


def v1_shape(m):
    """One v2 message as the v1 {info, parts} the kit's readers take. None for the kinds they never read."""
    t, when = m.get("type"), m.get("time") or {}
    if t == "user":
        return {"info": {"role": "user", "time": when}, "parts": [{"type": "text", "text": m.get("text") or ""}]}
    if t == "assistant":
        info = {"role": "assistant", "time": when}
        if isinstance(m.get("tokens"), dict):  # issue #975: the compaction-loop check reads the context size
            info["tokens"] = m["tokens"]
        return {"info": info, "parts": m.get("content") or []}
    if t == "compaction" and m.get("status") == "completed":  # v1: an assistant message with summary true
        return {"info": {"role": "assistant", "summary": True, "time": {"completed": when.get("created")}},
                "parts": [{"type": "text", "text": m.get("summary") or ""}]}
    return None


def messages(entry):
    """Every message of a v2 lane, oldest first, in v1's shape: from its live server, else `session export`.
    None when neither can be read."""
    name, port, sid = entry.get("name"), entry.get("port"), entry.get("session_id")
    try:
        out, q = [], "order=asc&limit=200"
        for _ in range(1000):
            d = api(name, port, "GET", "/session/%s/message?%s" % (quoted(sid), q))
            out += d["data"]
            nxt = (d.get("cursor") or {}).get("next")
            if not d["data"] or not nxt:
                break
            q = "limit=200&cursor=" + urllib.parse.quote(nxt, safe="")
    except (OpenCodeError, OSError, ValueError, KeyError, TypeError):
        out = export(sid)
    return None if out is None else [x for x in map(v1_shape, out) if x]


def export(sid):
    """--standalone: without it the CLI would start the user's shared background server. A file, not a pipe: v1 cut
    its export short on a pipe."""
    b = os.environ.get("FLEET_OPENCODE_BIN") or "opencode"
    try:
        with tempfile.TemporaryFile(mode="w+") as tf:
            subprocess.run([b, "session", "export", "--standalone", sid], stdout=tf, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=60)
            tf.seek(0)
            got = json.loads(tf.read()).get("messages")
        return got if isinstance(got, list) else None
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None


def goal_active(name, port, sid):
    s = get_session(name, port, sid) or {}
    meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
    return (s.get("title") or "").startswith(ACTIVE_ICON) or (meta.get("goal") or {}).get("state") == "active"


# ---------------------------------------------------------------- the lane


def wait_server(name, port, proc):
    end = time.time() + START_WAIT
    while time.time() < end:
        if proc.poll() is not None:
            raise OpenCodeError("opencode serve exited rc=%s; see %s" % (proc.returncode, os.path.join(lane_dir(name), "serve.log")))
        try:
            if isinstance(api(name, port, "GET", "/info", timeout=3), dict):
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.2)
    raise OpenCodeError("opencode serve did not answer on port %s after %ss" % (port, START_WAIT))


def configured_denies(agent):
    """(action, resource) for every deny and every tool turned off that the agent has in opencode.json, by v2's names."""
    v2 = {"bash": "shell", "write": "edit", "patch": "edit", "task": "subagent"}
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    conf = (read_json(os.path.join(base, "opencode", "opencode.json")).get("agent") or {}).get(agent) or {}
    perm = conf.get("permission")
    out = [(v2.get(tool, tool), "*") for tool, on in (conf.get("tools") or {}).items() if on is False]
    for action, rule in (perm if isinstance(perm, dict) else {}).items():
        action = v2.get(action, action)
        out += [(action, res) for res, eff in (rule if isinstance(rule, dict) else {"*": rule}).items() if eff == "deny"]
    return out


def denied(rules, action, resource):
    """What v2 decides: the last rule that matches wins."""
    eff = None
    for r in rules:
        if fnmatch.fnmatchcase(action, r.get("action") or "") and fnmatch.fnmatchcase(resource, r.get("resource") or ""):
            eff = r.get("effect")
    return eff == "deny"


def check_agent(name, port, cwd, agent):
    """v2 makes a session with an agent that does not exist and runs it without the role's limits, so look first: the
    server must have the agent, and each deny of its config must hold there. (v2 adds denies of its own to every agent, so
    "has a deny" proves nothing.)"""
    path = "/agent?" + urllib.parse.urlencode({"location[directory]": cwd})
    end = time.time() + START_WAIT
    while True:
        try:
            got = [a for a in (api(name, port, "GET", path, timeout=10) or {}).get("data") or [] if a.get("id") == agent]
        except (OSError, ValueError):
            got = []
        if got:
            break
        if time.time() > end:
            raise OpenCodeError("the server did not load agent %s; not starting the lane without its role's limits" % agent)
        time.sleep(0.5)
    want = configured_denies(agent)
    lost = [w for w in want if not denied(got[0].get("permissions") or [], *w)]
    if lost or not want:
        what = "the server does not enforce %d of its %d deny rules (first: %s %s)" % ((len(lost), len(want)) + lost[0]) if lost \
            else "it has no deny rule in opencode.json (run install/opencode.sh)"
        raise OpenCodeError("agent %s: %s; not starting the lane without its role's limits" % (agent, what))


def open_session(name, port, cwd, agent, model, sid):
    mref = None
    if model:
        provider, _, mid = model.partition("/")
        if not provider or not mid:
            raise OpenCodeError("model %r is not provider/model" % model)
        mref = {"providerID": provider, "id": mid}
    if agent:
        check_agent(name, port, cwd, agent)
    if not sid:
        body = {"location": {"directory": cwd}}
        if agent:
            body["agent"] = agent
        if mref:
            body["model"] = mref
        sid = ((api(name, port, "POST", "/session", body, 15) or {}).get("data") or {}).get("id")
        if not sid:
            raise OpenCodeError("the server made no session")
    else:  # the TUI would make a missing session, so a resume looks first
        try:
            found = get_session(name, port, sid, 15)
        except urllib.error.HTTPError:
            found = None
        if not found:
            raise OpenCodeError("opencode never served session %s for %s (resume): it is not in the session store" % (sid, name))
        if agent:
            api(name, port, "POST", "/session/%s/agent" % quoted(sid), {"agent": agent}, 15)
        if mref:
            api(name, port, "POST", "/session/%s/model" % quoted(sid), {"model": mref}, 15)
    if agent and (get_session(name, port, sid, 15) or {}).get("agent") != agent:
        raise OpenCodeError("session %s did not take agent %s; not starting the lane without its role's limits" % (sid, agent))
    return sid


def stop(proc):
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def reap_stale(name):
    """A server whose lane was killed outright (SIGKILL) is still up: stop it, when the pid is still that server."""
    old = read_json(os.path.join(lane_dir(name), "lane.json"))
    pid, port = old.get("serverPid"), old.get("port")
    if not pid or not port:
        return
    args = subprocess.run(["ps", "-p", str(pid), "-o", "args="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode("utf-8", "replace")
    if "serve --port %s " % port in args + " ":
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass


def wait_tui(tui):
    """The TUI's exit code, or 129 once the pane is gone: closing a pane signals only the wrapper shell, which waits for
    this process, so nothing else would end the server."""
    gone = select.poll()  # isatty stays true on a closed pty; POLLHUP on the output side shows it
    gone.register(1, select.POLLOUT)
    while True:
        try:
            return tui.wait(1)
        except subprocess.TimeoutExpired:
            if any(ev & select.POLLHUP for _, ev in gone.poll(0)):
                return 128 + signal.SIGHUP


def run(o):
    return _serve(o, _tui)


def _tui(o, d, url, env, senv):
    sid = open_session(o.name, o.port, o.dir, o.agent, o.model, o.sid)
    if o.prompt_file:  # over the API, where the goal plugin reads a /goal line
        with open(o.prompt_file) as fh:
            send_prompt(o.name, o.port, sid, fh.read().rstrip("\n"), 30)

    def start():
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C belongs to the TUI
        return subprocess.Popen([o.bin, "--server", url, "--session", sid, o.dir], env=env,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    return sid, start


def _acp(o, d, url, env, senv):
    """Issue #801: v2's `opencode acp` takes no --port and starts no server: it talks to the one named in
    $XDG_STATE_HOME/opencode/service.json. So the lane's own server runs first, as for the TUI, and the ACP agent gets the
    same state dir. The ACP host makes the session and sets the role agent as its mode; the agent is checked here first,
    since v2 would run an agent it doesn't have without the role's limits. stdout stays the agent's: JSON-RPC."""
    if o.agent:
        check_agent(o.name, o.port, o.dir, o.agent)

    def start():
        return subprocess.Popen([o.bin, "acp"], cwd=o.dir, env=senv)
    return None, start


def _serve(o, prepare):
    d = lane_dir(o.name)
    os.makedirs(os.path.join(d, "opencode"), mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    reap_stale(o.name)
    lane, password = os.path.join(d, "lane.json"), secrets.token_urlsafe(32)
    url = "http://127.0.0.1:%s" % o.port
    write_private(service_file(o.name), {"url": url, "password": password})
    env = dict(os.environ, OPENCODE_PASSWORD=password)
    env.pop("OPENCODE_SERVER_PASSWORD", None)
    senv = dict(env, XDG_STATE_HOME=d)  # the goal plugin, in the server, reads $XDG_STATE_HOME/opencode/service.json
    server = tui = None

    def quit_on(sig, _frame):
        raise SystemExit(128 + sig)

    signal.signal(signal.SIGTERM, quit_on)
    signal.signal(signal.SIGHUP, quit_on)
    try:
        fd = os.open(os.path.join(d, "serve.log"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as log:
            # --stdio: the server drops the password from its environment once read, so the agent's shell commands don't
            # inherit it (a plain `env` would print it). It also exits when this pipe closes, so it can't outlive us.
            server = subprocess.Popen([o.bin, "serve", "--port", str(o.port), "--hostname", "127.0.0.1", "--stdio"], cwd=o.dir,
                                      env=senv, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
        rec = {"port": o.port, "serverPid": server.pid}
        write_private(lane, rec)
        try:
            wait_server(o.name, o.port, server)
            sid, start = prepare(o, d, url, env, senv)
        except (OpenCodeError, OSError, ValueError) as e:
            write_private(lane, dict(rec, error=str(e)))
            print("FAIL %s" % e, file=sys.stderr)
            return 1
        if sid:
            write_private(lane, dict(rec, sid=sid))
        tui = start()
        return wait_tui(tui)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        stop(tui)
        stop(server)
        try:
            os.unlink(service_file(o.name))  # the password ends with its server
        except OSError:
            pass


def main(argv):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("detect").add_argument("bin")
    r = sub.add_parser("run")
    r.add_argument("name")
    for f in ("--bin", "--dir"):
        r.add_argument(f, required=True)
    r.add_argument("--port", type=int, required=True)
    for f in ("--agent", "--model", "--sid", "--prompt-file"):
        r.add_argument(f)
    a = sub.add_parser("acp")
    a.add_argument("name")
    for f in ("--bin", "--dir"):
        a.add_argument(f, required=True)
    a.add_argument("--port", type=int, required=True)
    a.add_argument("--agent")
    s = sub.add_parser("session")
    s.add_argument("name")
    s.add_argument("port", type=int)
    for c in ("goal-active", "compact"):
        g = sub.add_parser(c)
        g.add_argument("name")
        g.add_argument("port", type=int)
        g.add_argument("sid")
    o = p.parse_args(argv)
    if o.cmd == "run":
        return run(o)
    if o.cmd == "acp":
        return _serve(o, _acp)
    if o.cmd == "session":
        rec = read_json(os.path.join(lane_dir(o.name), "lane.json"))
        if rec.get("port") != o.port:  # an earlier start's record
            return 1
        if rec.get("error"):
            print(rec["error"])
            return 3
        if not rec.get("sid"):
            return 1
        print(rec["sid"])
        return 0
    try:
        if o.cmd == "detect":
            print(detect(o.bin))
            return 0
        if o.cmd == "compact":
            # v2 compacts in the middle of a turn, so a busy lane would be compacted and then stopped mid-work
            if o.sid in (api(o.name, o.port, "GET", "/session/active").get("data") or {}):
                raise OpenCodeError("busy: a turn is running")
            api(o.name, o.port, "POST", "/session/%s/compact" % quoted(o.sid), {}, 15)
            return 0
        return 0 if goal_active(o.name, o.port, o.sid) else 1
    except (OpenCodeError, OSError, ValueError) as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
