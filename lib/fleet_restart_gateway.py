#!/usr/bin/env python3
"""Does this box's model gateway answer from here? (issue #404, the last line of `fleet restart`)

Settings: gateway.json in the fleet config dir (FLEET_CONFIG_DIR, else ~/.config/fleet), never the code:

    {"address": "HOST:PORT or http(s)://HOST[:PORT]/...", "model": "PROVIDER/MODEL", "timeout": 120}

`model` is what `opencode run -m` takes; `timeout` is seconds for the model call (default 120, 5 to 600). No file, or no
OpenCode on the box: the check is skipped, which is neither a pass nor a fail.

`probe OUT` runs in a pane of the new tmux server: first a connection to the address, then one small model call through
`opencode run --standalone` with stdin closed. Without --standalone the call can go through OpenCode's background
service, which may be older than the server, so its answer would say nothing about the new one. OpenCode has no option
for a token limit, so the prompt asks for one word and the deadline ends the call.

OUT gets one JSON object {"result": "PASS|FAIL|SKIP", "text"}. Python 3.8+ stdlib only.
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

CONNECT_SECS = 10
CALL_SECS = 120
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


def load():
    """(config, None), or (None, (result, text)) when there is nothing to run."""
    path = config_path()
    if not os.path.exists(path):
        return None, ("SKIP", "gateway not checked: no %s on this box" % path)
    try:
        with open(path) as f:
            c = json.load(f)
        if not (isinstance(c, dict) and isinstance(c.get("address"), str) and isinstance(c.get("model"), str)
                and "/" in c["model"] and not c["model"].startswith("-")):
            raise ValueError('it needs "address" and "model" (PROVIDER/MODEL)')
        t = c.get("timeout", CALL_SECS)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 5 <= t <= 600:
            raise ValueError("timeout is 5 to 600 seconds")
        host, port = host_port(c["address"])
    except (OSError, ValueError) as e:
        return None, ("FAIL", "gateway not checked: %s is not usable: %s" % (path, e))
    oc = shutil.which(os.environ.get("FLEET_OPENCODE_BIN") or "opencode")
    if not oc:
        return None, ("SKIP", "gateway not checked: OpenCode is not installed on this box")
    return {"host": host, "port": port, "model": c["model"], "timeout": t, "opencode": os.path.abspath(oc)}, None


def reach(c):
    """None when something accepts a connection at the address, else the error text."""
    try:
        socket.create_connection((c["host"], c["port"]), timeout=CONNECT_SECS).close()
    except (OSError, UnicodeError) as e:
        return str(e) or type(e).__name__
    return None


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
    with tempfile.TemporaryDirectory(prefix="fleet-gateway.") as d, tempfile.TemporaryFile() as of, \
            tempfile.TemporaryFile() as ef:  # files, not pipes: a helper that outlives the call can't hold us here
        try:
            p = subprocess.Popen([c["opencode"], "run", "--standalone", "--format", "json", "--title",
                                  "fleet restart gateway check", "-m", c["model"], PROMPT], cwd=d,
                                 stdin=subprocess.DEVNULL, stdout=of, stderr=ef, start_new_session=True)
        except OSError as e:
            return 0, "OpenCode did not start: %s" % e
        late = False
        try:
            p.wait(timeout=c["timeout"])
        except subprocess.TimeoutExpired:
            late = True
        try:
            os.killpg(p.pid, signal.SIGKILL)  # the private server too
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
    if len(argv) != 2 or argv[0] != "probe":
        print("usage: fleet_restart_gateway.py probe OUT", file=sys.stderr)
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
