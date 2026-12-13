#!/usr/bin/env python3
"""Call one fleet MCP tool through the real entry point (`lib/fleet_mesh.py serve` over stdio JSON-RPC), the way a
codex session's MCP client does (issue #671). The server is this process's child, so its process ancestry is the
caller's: run from a lane's pane, the server runs under that lane.

  outbox_mcp_call.py TOOL 'JSON-ARGS'
  outbox_mcp_call.py --list            (prints the listed tool names, one per line)

Prints the tool's text. Exit 0 when the call returned isError false, 1 when it returned isError true, 2 on a
protocol failure.
"""
import json
import os
import subprocess
import sys

MESH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib", "fleet_mesh.py")


def main():
    listing = sys.argv[1] == "--list"
    tool, args = (None, None) if listing else (sys.argv[1], json.loads(sys.argv[2]))
    env = dict(os.environ, FLEET_WAKE_SPAWN="0")
    reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"} if listing else
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}]
    p = subprocess.Popen([sys.executable, MESH, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, env=env)
    try:
        for r in reqs:
            p.stdin.write(json.dumps(r) + "\n")
            p.stdin.flush()
        while True:
            line = p.stdout.readline()
            if not line:
                print("no reply from the mesh server")
                return 2
            msg = json.loads(line)
            if msg.get("id") == 2:
                break
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
    res = msg.get("result") or {}
    if listing:
        print("\n".join(t["name"] for t in res.get("tools") or []))
        return 0
    print("".join(c.get("text", "") for c in res.get("content") or []))
    return 1 if res.get("isError") else 0


if __name__ == "__main__":
    sys.exit(main())
