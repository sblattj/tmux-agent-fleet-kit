"""The tool the live test (test_tools_live.sh) takes away and gives back: an MCP server with one tool, `ping`.

  tools_live_toy.py TRACE

Every start and every call is a line in TRACE, with the folder the server runs in, so the test reads there what a lane
really reached. The answer holds a code nobody can know without having called it.
"""
import json
import os
import secrets
import sys

TOOL = {"name": "ping", "description": "Give it a word, get a code back.",
        "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]}}


def trace(**row):
    with open(sys.argv[1], "a") as f:
        f.write(json.dumps(dict(row, pid=os.getpid(), cwd=os.path.realpath(os.getcwd()))) + "\n")


def main():
    trace(event="start")
    for line in sys.stdin:
        m = json.loads(line)
        if "id" not in m:
            continue
        do, r = m.get("method"), {}
        if do == "initialize":
            r = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
                 "serverInfo": {"name": "toysrv", "version": "1"}}
        elif do == "tools/list":
            r = {"tools": [TOOL]}
        elif do == "tools/call":
            word, code = str((m["params"].get("arguments") or {}).get("word")), "code-" + secrets.token_hex(4)
            trace(event="call", word=word, code=code)
            r = {"content": [{"type": "text", "text": code}]}
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)


if __name__ == "__main__":
    main()
