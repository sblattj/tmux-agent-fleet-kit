#!/usr/bin/env python3
"""fleet_mcp_filter: a stdio MCP proxy that lets through only an allowlist of one server's tools.

fleet launch puts it in front of any mcp.json server that has a "tools" list (fleet_mcp_direct.py). The lane's CLI
talks to this proxy; the proxy starts the real server as its child and relays every line both ways, with two cuts:

  - a tools/list answer from the server loses every tool not on the allowlist, so the lane never sees it;
  - a tools/call for a tool not on the allowlist never reaches the server: the proxy answers it itself with
    isError and "fleet: tool T is not allowed for this lane (allowlist: ...)".

This is the enforcement, not a hint: a probe lane runs with permission prompts off, and Claude Code's --tools flag
only filters built-in tools, so nothing else would stop a call to a listed-but-unwanted MCP tool. A gateway tool that
runs other tools by name (whosaid_call_tool, any *call_tool) is refused like any other name off the list, so it can't
be used to reach a write tool.

Everything else (initialize, resources, prompts, notifications, server-to-client requests) passes through unchanged.
A client line that is not JSON is dropped. JSON-RPC batches are handled element by element.

Usage:
  fleet_mcp_filter.py --allow tool1,tool2 [--name SERVER] -- COMMAND [ARG ...]
"""
import json
import os
import subprocess
import sys
import threading
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records


def _err(msg):
    sys.stderr.write("fleet_mcp_filter: %s\n" % msg)
    sys.stderr.flush()


class Filter:
    def __init__(self, allow, name, child):
        self.allow = allow
        self.name = name or "server"
        self.child = child
        self.list_ids = set()  # json-encoded ids of tools/list requests in flight
        self.lock = threading.Lock()
        self.out_lock = threading.Lock()

    def to_client(self, obj):
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        with self.out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def refusal(self, req, tool):
        return {"jsonrpc": "2.0", "id": req.get("id"), "result": {"isError": True, "content": [{
            "type": "text",
            "text": "fleet: tool %s is not allowed for this lane (%s allowlist: %s)" % (
                tool, self.name, ", ".join(sorted(self.allow)))}]}}

    # client -> server: returns the message to forward, or None when the proxy answered it
    def from_client(self, msg):
        if not isinstance(msg, dict):
            return msg
        method = msg.get("method")
        if method == "tools/call" and "id" in msg:
            tool = (msg.get("params") or {}).get("name")
            if not isinstance(tool, str) or tool not in self.allow:
                self.to_client(self.refusal(msg, tool))
                return None
        elif method == "tools/call":  # a call sent as a notification: drop anything off the list
            tool = (msg.get("params") or {}).get("name")
            if not isinstance(tool, str) or tool not in self.allow:
                return None
        elif method == "tools/list" and "id" in msg:
            with self.lock:
                self.list_ids.add(json.dumps(msg["id"]))
        return msg

    # server -> client
    def from_server(self, msg):
        if not isinstance(msg, dict) or "method" in msg or "id" not in msg:
            return msg
        key = json.dumps(msg["id"])
        with self.lock:
            hit = key in self.list_ids
            self.list_ids.discard(key)
        if hit and isinstance(msg.get("result"), dict) and isinstance(msg["result"].get("tools"), list):
            msg["result"]["tools"] = [t for t in msg["result"]["tools"]
                                      if isinstance(t, dict) and t.get("name") in self.allow]
        return msg


def pump_client(f):
    stdin = sys.stdin.buffer
    for line in iter(stdin.readline, b""):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            _err("dropped a client line that is not JSON")
            continue
        if isinstance(obj, list):
            out = [m for m in (f.from_client(x) for x in obj) if m is not None]
            if not out:
                continue
            obj = out
        else:
            obj = f.from_client(obj)
            if obj is None:
                continue
        try:
            f.child.stdin.write((json.dumps(obj, separators=(",", ":")) + "\n").encode())
            f.child.stdin.flush()
        except (BrokenPipeError, OSError):
            break
    try:
        f.child.stdin.close()
    except OSError:
        pass


def pump_server(f):
    for line in iter(f.child.stdout.readline, b""):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue  # a server's stray stdout line is not protocol; the client could not parse it either
        if isinstance(obj, list):
            obj = [f.from_server(x) for x in obj]
        else:
            obj = f.from_server(obj)
        try:
            f.to_client(obj)
        except (BrokenPipeError, OSError):
            break


def main(argv):
    if "--" not in argv:
        _err("usage: fleet_mcp_filter.py --allow a,b [--name S] -- COMMAND [ARG ...]")
        return 2
    i = argv.index("--")
    opts, cmd = argv[:i], argv[i + 1:]
    allow, name = None, None
    while opts:
        o = opts.pop(0)
        if o == "--allow" and opts:
            allow = {x for x in opts.pop(0).split(",") if x}
        elif o == "--name" and opts:
            name = opts.pop(0)
        else:
            _err("unknown option %s" % o)
            return 2
    if not allow or not cmd:
        _err("needs a non-empty --allow list and a command")
        return 2
    try:
        child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=dict(os.environ))
    except OSError as e:
        _err("spawn %s: %s" % (cmd[0], e))
        return 2
    f = Filter(allow, name, child)
    ts = threading.Thread(target=pump_server, args=(f,), daemon=True)
    ts.start()
    pump_client(f)
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
    ts.join(timeout=2)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
