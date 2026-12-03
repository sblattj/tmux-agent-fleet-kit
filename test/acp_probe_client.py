#!/usr/bin/env python3
"""acp_probe_client.py: a minimal ACP (Agent Client Protocol) client for live probes (issue #301).

Spawns one ACP agent over stdio, logs every JSON-RPC frame to --log (jsonl: t, dir in|out|in-raw, msg), runs
initialize -> session/new (or session/load with --load) -> optional set_mode / set_config_option -> one session/prompt per --prompt, answers
session/request_permission with --perm approve|reject (logged), and prints one labeled line per fact.

Usage: acp_probe_client.py --log F --cwd D [--load SID] [--perm approve|reject] [--meta JSON] [--mcp JSON] [--mode M]
       [--set-config K=V ...] [--prompt P ...] [--timeout S] [--snap-children] -- AGENT ARGV...

Output lines (stable, tests grep them): INIT, SESSION, MODES, SET_MODE, SET_CONFIG, CHILD, PROMPT, TOOL_CALL,
UPDATE_KINDS, PERMISSION_REQUESTS, AGENT_TEXT, STOP. No third-party imports; stdlib only."""
import argparse
import json
import queue
import subprocess
import sys
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--log", required=True)
ap.add_argument("--cwd", required=True)
ap.add_argument("--perm", choices=["approve", "reject"], default="reject")
ap.add_argument("--meta", default="{}")
ap.add_argument("--mcp", default="[]")
ap.add_argument("--mode")
ap.add_argument("--load", help="session/load this session id instead of session/new (a reopen)")
ap.add_argument("--set-config", action="append", default=[])
ap.add_argument("--prompt", action="append", default=[])
ap.add_argument("--timeout", type=float, default=240)
ap.add_argument("--snap-children", action="store_true", help="print the argv of every descendant process after the first prompt")
ap.add_argument("agent", nargs=argparse.REMAINDER)
a = ap.parse_args()
argv = a.agent[1:] if a.agent[:1] == ["--"] else a.agent
if not argv:
    sys.exit("usage: acp_probe_client.py ... -- AGENT ARGV")

logf = open(a.log, "w")
loglock = threading.Lock()


def log(direction, obj):
    with loglock:
        logf.write(json.dumps({"t": round(time.time(), 3), "dir": direction, "msg": obj}) + "\n")
        logf.flush()


p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(a.log + ".stderr", "w"),
                     cwd=a.cwd, text=True, bufsize=1)
print("AGENT_PID", p.pid, flush=True)
nid = [0]
pending = {}
perm_reqs = []
updates = []
lock = threading.Lock()


def send(obj):
    log("out", obj)
    p.stdin.write(json.dumps(obj) + "\n")
    p.stdin.flush()


def request(method, params, timeout=None):
    with lock:
        nid[0] += 1
        i = nid[0]
        q = queue.Queue()
        pending[i] = q
    send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
    try:
        return q.get(timeout=timeout or a.timeout)
    except queue.Empty:
        return {"error": {"message": "client timeout on " + method}}


def pick(opts, prefix):
    return next((o for o in opts if o.get("kind") == prefix + "_once"), None) or \
        next((o for o in opts if str(o.get("kind", "")).startswith(prefix)), None)


def on_request(m):
    if m.get("method") == "session/request_permission":
        perm_reqs.append(m["params"])
        o = pick(m["params"].get("options", []), "allow" if a.perm == "approve" else "reject")
        res = {"outcome": {"outcome": "selected", "optionId": o["optionId"]}} if o else {"outcome": {"outcome": "cancelled"}}
        send({"jsonrpc": "2.0", "id": m["id"], "result": res})
    else:
        send({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "not supported by probe client"}})


def reader():
    for line in p.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except ValueError:
            log("in-raw", line)
            continue
        log("in", m)
        if "method" in m and "id" in m:
            on_request(m)
        elif m.get("method") == "session/update":
            updates.append(m["params"].get("update", {}))
        elif "id" in m and m["id"] in pending:
            pending.pop(m["id"]).put(m)


threading.Thread(target=reader, daemon=True).start()


def descendants(pid):
    out, todo = [], [str(pid)]
    while todo:
        kids = subprocess.run(["pgrep", "-P", todo.pop()], capture_output=True, text=True).stdout.split()
        out += kids
        todo += kids
    return out


def snap():
    for c in descendants(p.pid):
        cmd = subprocess.run(["ps", "-ww", "-o", "command=", "-p", c], capture_output=True, text=True).stdout.strip()
        if cmd:
            print("CHILD", c, cmd[:700], flush=True)


def short(x, n=400):
    return json.dumps(x)[:n]


r = request("initialize", {"protocolVersion": 1,
                           "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                           "clientInfo": {"name": "fleet-acp-probe", "version": "0"}}, timeout=60)
print("INIT", short(r.get("result", r), 700), flush=True)
meta = json.loads(a.meta)
sparams = {"cwd": a.cwd, "mcpServers": json.loads(a.mcp), **({"_meta": meta} if meta else {})}
if a.load:
    r = request("session/load", {"sessionId": a.load, **sparams})
    res = r.get("result") or {}
    sid = a.load if not r.get("error") else None
else:
    r = request("session/new", sparams)
    res = r.get("result") or {}
    sid = res.get("sessionId")
print("SESSION", sid, "error=", short(r["error"]) if r.get("error") else None, flush=True)
modes = res.get("modes") or {}
print("MODES current=", modes.get("currentModeId"), "available=", [m.get("id") for m in modes.get("availableModes", [])], flush=True)
for co in res.get("configOptions") or []:
    print("CONFIG_OPTION", co.get("id"), "current=", co.get("currentValue"), flush=True)
if sid and a.mode:
    r = request("session/set_mode", {"sessionId": sid, "modeId": a.mode})
    print("SET_MODE", a.mode, "->", short(r.get("result", r), 200), flush=True)
for kv in a.set_config if sid else []:
    k, v = kv.split("=", 1)
    r = request("session/set_config_option", {"sessionId": sid, "configId": k, "value": v})
    cur = [c.get("currentValue") for c in ((r.get("result") or {}).get("configOptions") or []) if c.get("id") == k]
    print("SET_CONFIG", k, v, "->", cur, short(r["error"], 200) if r.get("error") else "", flush=True)
for i, pr in enumerate(a.prompt if sid else []):
    if i == 0 and a.snap_children:
        threading.Timer(8, snap).start()  # the agent may start its model child only on the first prompt
    r = request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": pr}]})
    print("PROMPT", i, "stopReason=", (r.get("result") or {}).get("stopReason"),
          "error=", short(r["error"], 300) if r.get("error") else None, flush=True)
    if i == 0 and a.snap_children:
        snap()  # again after the turn: the model child is up by now
for u in updates:
    if u.get("sessionUpdate") == "tool_call":
        print("TOOL_CALL", short({"title": u.get("title"), "kind": u.get("kind"), "status": u.get("status")}, 300), flush=True)
kinds = {}
for u in updates:
    kinds[u.get("sessionUpdate")] = kinds.get(u.get("sessionUpdate"), 0) + 1
print("UPDATE_KINDS", json.dumps(kinds), flush=True)
print("PERMISSION_REQUESTS", len(perm_reqs), short([{"title": q.get("toolCall", {}).get("title"),
                                                    "options": [o.get("kind") for o in q.get("options", [])]} for q in perm_reqs], 900), flush=True)
text = "".join((u.get("content") or {}).get("text", "") for u in updates if u.get("sessionUpdate") == "agent_message_chunk")
print("AGENT_TEXT", text[-1500:].replace("\n", " | "), flush=True)
p.stdin.close()
try:
    p.wait(10)
    print("STOP clean exit", p.returncode, flush=True)
except subprocess.TimeoutExpired:
    p.terminate()
    try:
        p.wait(5)
        print("STOP terminated", p.returncode, flush=True)
    except subprocess.TimeoutExpired:
        p.kill()
        print("STOP killed", flush=True)
