#!/usr/bin/env python3
"""A stub Responses API for a codex run that costs no model turn (issue #672).

The first POST to .../responses answers one tool call: exec_command {"cmd": $STUB_CMD} or, with STUB_TOOL=apply_patch,
a custom apply_patch call whose input is $STUB_CMD. Every later POST answers a plain assistant "done". Each request
body is appended to $STUB_LOG as one line, so a test can read what codex told the model about the call (a hook's deny
reason, the command's output). Prints its port on stdout, then serves until killed.
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from loopback_httpd import ThreadingServer  # no reverse DNS lookup at bind (#367)

CMD = os.environ["STUB_CMD"]
LOG = os.environ["STUB_LOG"]
TOOL = os.environ.get("STUB_TOOL", "exec_command")
state = {"n": 0}


def sse(events):
    return "".join("event: %s\ndata: %s\n\n" % (ev["type"], json.dumps(ev)) for ev in events).encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, ctype, body):
        self.send_response(200)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply("application/json", json.dumps({"data": [], "models": []}).encode())

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        with open(LOG, "ab") as f:
            f.write(raw.replace(b"\n", b" ") + b"\n")
        if not self.path.endswith("/responses"):
            self.send_response(404)
            self.end_headers()
            return
        state["n"] += 1
        rid = "resp_%d" % state["n"]
        if state["n"] == 1 and TOOL == "exec_command":
            item = {"type": "function_call", "call_id": "call_1", "name": TOOL, "arguments": json.dumps({"cmd": CMD})}
        elif state["n"] == 1:
            item = {"type": "custom_tool_call", "call_id": "call_1", "name": TOOL, "input": CMD}
        else:
            item = {"type": "message", "role": "assistant", "id": "m%d" % state["n"],
                    "content": [{"type": "output_text", "text": "done"}]}
        usage = {"input_tokens": 0, "input_tokens_details": None, "output_tokens": 0, "output_tokens_details": None,
                 "total_tokens": 0}
        self.reply("text/event-stream", sse([
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": rid, "usage": usage}}]))


srv = ThreadingServer(("127.0.0.1", 0), Handler)
print(srv.server_address[1], flush=True)
srv.serve_forever()
