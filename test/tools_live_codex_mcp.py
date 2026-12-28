"""Has Codex start its MCP servers, with no session and no model (test_tools_live.sh, issue #1170): codex_mcp.py CODEX"""
import json
import subprocess
import sys
import threading

p = subprocess.Popen([sys.argv[1], "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
threading.Timer(60, p.kill).start()


def say(**m):
    p.stdin.write(json.dumps(m) + "\n")
    p.stdin.flush()


say(id=1, method="initialize", params={"clientInfo": {"name": "tools-live", "version": "0"}})
for line in p.stdout:
    m = json.loads(line)
    if m.get("id") == 1:
        say(method="initialized")
        say(id=2, method="mcpServerStatus/list", params={})
    elif m.get("id") == 2:
        print([(x["name"], len(x.get("tools") or {})) for x in (m.get("result") or {}).get("data", [])] or m)
        break
p.kill()
__import__("os")._exit(0)
