#!/usr/bin/env python3
"""Does this box's model gateway answer from the new tmux server? (issue #790, the last line of
`fleet tmux-socket restart --apply`; from PR #409's #404.)

The fault the restart fixes on macOS is a tmux server that lost local-network access, so the check runs in a pane of
the new server: first a connection to the gateway's address, then one small model call through `opencode run` with
stdin closed.

Settings: gateway.json in the fleet config dir (FLEET_CONFIG_DIR, else $XDG_CONFIG_HOME/fleet, else ~/.config/fleet),
never the code:

    {"address": "HOST:PORT or http(s)://HOST[:PORT]/...", "model": "PROVIDER/MODEL", "timeout": 120}

`model` is what `opencode run -m` takes; `timeout` is seconds for the model call (default 120, 5 to 600). No file, or
no OpenCode on the box (FLEET_OPENCODE_BIN, else opencode on PATH): SKIP, which is neither a pass nor a fail.

When the installed OpenCode's `run --help` lists --standalone (2.x), the call runs with it, so it can't go through an
OpenCode background service that is older than the new server and would say nothing about it. OpenCode has no
token-limit option, so the prompt asks for one word and the deadline ends the call.

CLI: probe OUT   writes one JSON object {"result": "PASS|FAIL|SKIP", "text"} to OUT (via OUT.t, then a rename)
     bound       seconds the restart waits for OUT: the call timeout plus the connect and start margins
Python 3.8+ stdlib only.
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

CONNECT_SECS = 10
CALL_SECS = 120
MARGIN_SECS = 30
PROMPT = "Reply with the single word OK."


def config_path():
    return os.path.join(os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet"), "gateway.json")


def host_port(address):
    """(host, port) of HOST:PORT or a URL. ValueError when it is neither."""
    u = urllib.parse.urlsplit(address if "://" in address else "//" + address)
    port = u.port or {"http": 80, "https": 443}.get(u.scheme)
    if not u.hostname or not port:
        raise ValueError("address needs HOST:PORT or a URL")
    return u.hostname, port


def call_timeout(c):
    t = c.get("timeout", CALL_SECS) if isinstance(c, dict) else CALL_SECS
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not 5 <= t <= 600:
        raise ValueError("timeout is 5 to 600 seconds")
    return t


def load():
    """(config, None), or (None, (result, text)) when there is nothing to run."""
    path = config_path()
    if not os.path.exists(path):
        return None, ("SKIP", "gateway not checked: no gateway.json in the fleet config dir")
    try:
        with open(path) as f:
            c = json.load(f)
        if not (isinstance(c, dict) and isinstance(c.get("address"), str) and isinstance(c.get("model"), str)
                and "/" in c["model"] and not c["model"].startswith("-")):
            raise ValueError('it needs "address" and "model" (PROVIDER/MODEL)')
        t = call_timeout(c)
        host, port = host_port(c["address"])
    except (OSError, ValueError) as e:
        return None, ("FAIL", "gateway not checked: gateway.json is not usable: %s" % e)
    oc = shutil.which(os.environ.get("FLEET_OPENCODE_BIN") or "opencode")
    if not oc:
        return None, ("SKIP", "gateway not checked: OpenCode is not installed on this box")
    return {"host": host, "port": port, "model": c["model"], "timeout": t, "opencode": os.path.abspath(oc)}, None


def bound():
    try:
        with open(config_path()) as f:
            t = call_timeout(json.load(f))
    except (OSError, ValueError):
        t = CALL_SECS
    return int(t + CONNECT_SECS + MARGIN_SECS)


def reach(c):
    """None when something accepts a connection at the address, else the error text."""
    try:
        socket.create_connection((c["host"], c["port"]), timeout=CONNECT_SECS).close()
    except (OSError, UnicodeError) as e:
        return str(e) or type(e).__name__
    return None


def standalone(oc):
    """Does this OpenCode's `run` take --standalone (2.x)? 1.x has no such flag and would refuse it."""
    try:
        out = subprocess.run([oc, "run", "--help"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "--standalone" in out


def read_answer(out):
    """(answer text, error text) from `opencode run --format json` output."""
    text, err = "", ""
    for ln in out.splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        part, e = d.get("part"), d.get("error")
        if d.get("type") == "text" and isinstance(part, dict):
            text += str(part.get("text") or "")
        elif d.get("type") == "error":
            err = str((e.get("message") or e.get("type") or e) if isinstance(e, dict) else e)
    return text.strip(), err


def call(c):
    """(seconds, None) when the model answered, else (seconds, why not)."""
    t0 = time.time()
    argv = [c["opencode"], "run"] + (["--standalone"] if standalone(c["opencode"]) else []) + [
        "--format", "json", "--title", "fleet restart gateway check", "-m", c["model"], PROMPT]
    with tempfile.TemporaryDirectory(prefix="fleet-gateway.") as d, tempfile.TemporaryFile() as of, \
            tempfile.TemporaryFile() as ef:  # files, not pipes: a helper that outlives the call can't hold us here
        try:
            p = subprocess.Popen(argv, cwd=d, stdin=subprocess.DEVNULL, stdout=of, stderr=ef, start_new_session=True)
        except OSError as e:
            return 0, "OpenCode did not start: %s" % e
        late = False
        try:
            p.wait(timeout=c["timeout"])
        except subprocess.TimeoutExpired:
            late = True
        try:
            os.killpg(p.pid, signal.SIGKILL)  # a private server it started too
        except OSError:
            pass
        p.wait()
        secs = time.time() - t0
        of.seek(0), ef.seek(0)
        text, err = read_answer(of.read().decode("utf-8", "replace"))
        tail = (ef.read().decode("utf-8", "replace").strip().splitlines() or [""])[-1][:200]
    if late:
        return secs, "no answer in %g s" % c["timeout"]
    if p.returncode != 0 or err or not text:
        return secs, err or tail or ("exit %s with no answer text" % p.returncode)
    return secs, None


def check():
    c, done = load()
    if done:
        return done
    e = reach(c)
    if e:
        return "FAIL", "the new server can't reach the gateway's address: %s" % e
    secs, e = call(c)
    if e:
        return "FAIL", "the gateway's address answers, but the model call (%s) failed: %s" % (c["model"], e)
    return "PASS", "the gateway answered a model call from the new server (%s, %.0f s)" % (c["model"], secs)


def main(argv):
    if argv == ["bound"]:
        print(bound())
        return 0
    if len(argv) != 2 or argv[0] != "probe":
        print("usage: fleet_tmux_restart_gateway.py probe OUT | bound", file=sys.stderr)
        return 2
    try:
        r, text = check()
    except Exception as e:  # the restart waits for this file
        r, text = "FAIL", "the gateway check broke: %s: %s" % (type(e).__name__, e)
    with open(argv[1] + ".t", "w") as f:
        json.dump({"result": r, "text": text}, f)
    os.replace(argv[1] + ".t", argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
