"""A real OpenCode server on a local lane's config (from lib/fleet_local_model.py merge), cut off from this box. Not a
test itself: test_local_model_opencode_real.py runs it.

Everything is made up and on loopback: one stub HTTP server plays the local model (/local/v1), the user's cloud provider
(/cloud/v1) and any remote MCP server (/mcp/NAME), and records each request. The server runs with a fresh environment
(no key of this box), its own HOME and XDG dirs, and the models fetch off. No real model is ever called.
"""
import base64
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

from loopback_httpd import ThreadingServer  # no reverse DNS lookup at bind (#367)

SUBAGENT_TOOLS = ("task", "subagent")


def text_of(content):
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or [] if isinstance(p, dict))


class Stub:
    """ask:NAME in the newest user message of a /local request makes the model call the subagent tool with that agent;
    `CALL TOOL {json}` makes it call that tool. well_known is the config an organisation would serve here. As an
    HTTP_PROXY it records the full URLs asked of it."""

    def __init__(self):
        self.log, self.lock = [], threading.Lock()
        self.prompt_tokens = 100
        self.well_known = None
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.note({})
                if stub.well_known and self.path.endswith("/.well-known/opencode"):
                    return self.reply(200, json.dumps(stub.well_known).encode(), "application/json")
                self.reply(404, b"{}", "application/json")

            def note(self, body):
                with stub.lock:
                    stub.log.append({"path": self.path, "body": body, "headers": dict(self.headers)})

            def reply(self, code, data, kind):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                self.note(body)
                if "/chat/completions" not in self.path:
                    return self.reply(404, b"{}", "application/json")
                self.reply(200, stub.answer(self.path, body), "text/event-stream")

        self.http = ThreadingServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.port = self.http.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def answer(self, path, body):
        msgs = body.get("messages") or []
        tools = {(t.get("function") or {}).get("name"): t["function"] for t in body.get("tools") or []}
        tool = next((t for t in SUBAGENT_TOOLS if t in tools), None)
        last = msgs[-1] if msgs else {}
        asked = re.search(r"ask:([\w-]+)", text_of(last.get("content"))) if last.get("role") == "user" else None
        call = re.search(r"CALL (\w+) (\{.*\})", text_of(last.get("content"))) if last.get("role") == "user" else None
        if path.startswith("/local") and (asked and tool or call and call.group(1) in tools):
            if call:
                tool, args = call.group(1), json.loads(call.group(2))
            else:
                props = ((tools[tool].get("parameters") or {}).get("properties") or {})
                args = {"description": "probe", "prompt": "say hello"}
                args["subagent_type" if "subagent_type" in props else "agent"] = asked.group(1)
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_%d" % time.time_ns(), "type": "function",
                                                         "function": {"name": tool, "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        else:
            text = text_of(last.get("content"))
            said = "## Goal\n\nprobe\n\n## Next Steps\n\n- none" if "summar" in text.lower() else "DONE"
            delta, finish = {"role": "assistant", "content": said}, "stop"
        base = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body.get("model") or "m"}
        n = self.prompt_tokens
        chunks = [dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}]),
                  dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": finish}],
                       usage={"prompt_tokens": n, "completion_tokens": 5, "total_tokens": n + 5})]
        return ("".join("data: %s\n\n" % json.dumps(c) for c in chunks) + "data: [DONE]\n\n").encode()

    def requests(self, prefix):
        with self.lock:
            return [r for r in self.log if r["path"].startswith(prefix)]

    def clear(self):
        """Forget the model requests. What a remote MCP server got stays: most of it comes at boot."""
        with self.lock:
            self.log[:] = [r for r in self.log if r["path"].startswith("/mcp")]

    def close(self):
        self.http.shutdown()
        self.http.server_close()


def poll(fn, timeout=60, step=0.1):
    end = time.time() + timeout
    while True:
        got = fn()
        if got or time.time() > end:
            return got
        time.sleep(step)


class Refused(Exception):
    pass


class Box:
    """One isolated user of one OpenCode binary. files: {path under the box: text or object}; $STUB in a text becomes the
    stub's URL, $BOX the box's dir and $LANE the lane's provider (known once lane_env ran)."""

    def __init__(self, binary, kit, files=None, roles=()):
        self.bin, self.kit = binary, kit
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="ocreal."))
        self.stub = Stub()
        self.proc = self.password = None
        self.provider = "fleet-local"
        for d in ("home", "xdg/opencode", "data", "state", "cache", "work", "managed", "fleet-cfg"):
            os.makedirs(os.path.join(self.dir, d), exist_ok=True)
        self.version = subprocess.run([binary, "--version"], env=self.env(), stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, text=True, timeout=60).stdout.split()[-1].lstrip("v")
        self.v2 = self.version.startswith("2.")
        for p in ("opencode-compact-at-token-limit", "opencode-goal-pro-max-complete-plugin"):
            self.write("data/%s/package.json" % p, {"name": p, "version": "0.0.0", "main": "index.js"})
            self.write("data/%s/index.js" % p, "export default async () => ({})\n")
        self.write("fleet-cfg/roles.toml", "\n".join(
            ["[local_models]", "enabled = true", 'endpoint = "%s/local/v1"' % self.stub.url, 'default = "local-a"',
             *roles]) + "\n")
        self.write("prompt.txt", "check prompt\n")
        for path, what in (files or {}).items():
            self.write(path, what)

    def env(self, **more):
        d = self.dir
        e = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": d + "/home", "XDG_CONFIG_HOME": d + "/xdg",
             "XDG_DATA_HOME": d + "/data", "XDG_STATE_HOME": d + "/state", "XDG_CACHE_HOME": d + "/cache",
             "TMPDIR": d, "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
             "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1", "OPENCODE_TEST_MANAGED_CONFIG_DIR": d + "/managed"}
        e.update(more)
        return e

    def write(self, path, what):
        path = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        text = what if isinstance(what, str) else json.dumps(what)
        with open(path, "w") as f:
            f.write(text.replace("$STUB", self.stub.url).replace("$BOX", self.dir).replace("$LANE", self.provider))

    def lane_env(self, spec="local", base=None, provider=None, **more):
        """The OPENCODE_* variables of a local lane: bin/fleet's base config put through the kit's two merges. Raises
        Refused with the kit's output. `provider` replaces the name the kit picks; `more` is extra lane env (an
        OPENCODE_CONFIG_DIR, say)."""
        perm = {"*": "allow", "task": "allow", "question": "deny"}
        occ = json.dumps(base or {"autoupdate": False, "permission": perm})
        lane = self.env(**more)
        env = dict(lane, FLEET_CONFIG_DIR=self.dir + "/fleet-cfg", FLEET_LOCAL_RAM_GIB="64", PATH=os.environ["PATH"])
        args = [spec, "--dir", self.dir + "/work", "--gen", "v2" if self.v2 else "v1", "--text-bytes", "13"]
        p = subprocess.run([sys.executable, os.path.join(self.kit, "lib/fleet_local_model.py"), "model", spec, "--gen", args[4]],
                           env=dict(env, FLEET_STATE=self.dir + "/fleet-state"), stdout=subprocess.PIPE, text=True, timeout=60)
        if p.returncode:
            raise Refused(p.stdout)
        self.provider = provider or p.stdout.partition("/")[0]
        args += ["--provider", self.provider]
        for k in sorted(lane):
            args += ["--env", "%s=%s" % (k, lane[k])]
        for lib, argv in (("fleet_local_model.py", args), ("fleet_opencode_compact.py", [])):
            p = subprocess.run([sys.executable, os.path.join(self.kit, "lib", lib), "merge", *argv], env=env, input=occ,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
            if p.returncode:
                raise Refused(p.stdout + p.stderr)
            occ = p.stdout
        out = dict(more, OPENCODE_CONFIG_CONTENT=occ)
        with open(os.path.join(self.kit, "lib/fleet_local_model.py")) as f:
            if "lane-env" in f.read():  # not in v1.0.32 (#899)
                out.update(self.lane_fixed(dict(env, OPENCODE_CONFIG_CONTENT=occ), args[4]))
        return out

    def lane_fixed(self, env, gen):
        """What the lane's script exports last: `lane-env`, with the arguments bin/fleet gives it."""
        def run(*argv):
            p = subprocess.run([sys.executable, os.path.join(self.kit, "lib/fleet_local_model.py"), *argv], stdout=subprocess.PIPE,
                               env=dict(env, FLEET_STATE=self.dir + "/fleet-state"), text=True, timeout=60)
            if p.returncode:
                raise Refused(p.stdout)
            return shlex.split(p.stdout)
        got = run("lane-env", "--lane", "real", "--gen", gen, "--provider", self.provider, "--dir",
                  self.dir + "/work", *run("lane-args"))
        return dict(w.split("=", 1) for w in got if w != "export")

    def seed_npm(self):
        """OpenCode 1.x installs @opencode-ai/plugin from npm into each config dir at boot; with these files it does not
        (see test_opencode_noblock.sh)."""
        dep = {"dependencies": {"@opencode-ai/plugin": self.version}}
        for d in ("xdg/opencode", "work/.opencode", "home/.opencode", "extra"):
            if not os.path.isdir(os.path.join(self.dir, d)):
                continue
            self.write(d + "/package.json", dep)
            self.write(d + "/package-lock.json", {"name": "opencode", "lockfileVersion": 3, "requires": True, "packages": {
                "": dep, "node_modules/@opencode-ai/plugin": {"version": self.version}}})
            self.write(d + "/node_modules/@opencode-ai/plugin/package.json",
                       {"name": "@opencode-ai/plugin", "version": self.version})

    def start(self, lane_env):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = self.env(**lane_env)
        if self.v2:
            self.password = env["OPENCODE_PASSWORD"] = "pw-ocreal"
        else:
            self.seed_npm()
        with open(self.dir + "/serve.log", "wb") as out:
            self.proc = subprocess.Popen([self.bin, "serve", "--port", str(self.port), "--hostname", "127.0.0.1"],
                                         cwd=self.dir + "/work", env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                         start_new_session=True)
        if not poll(self.up, 180):  # a busy Mac has needed more than 60 s; each probe has its own short timeout
            with open(self.dir + "/serve.log") as f:
                raise RuntimeError("opencode did not answer: " + f.read()[-2000:])
        return self

    def up(self):
        try:
            return isinstance(self.call("GET", "/agent", timeout=20), list)
        except (OSError, ValueError):
            return False

    def call(self, method, path, body=None, timeout=60):
        where = urllib.parse.quote(self.dir + "/work", safe="")
        path += ("&" if "?" in path else "?") + ("location%5Bdirectory%5D=" if self.v2 else "directory=") + where
        req = urllib.request.Request("http://127.0.0.1:%d%s%s" % (self.port, "/api" if self.v2 else "", path), method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        if self.v2:
            req.add_header("Authorization", "Basic " + base64.b64encode(("opencode:" + self.password).encode()).decode())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode()
        except urllib.error.HTTPError as e:
            raise OSError("%s %s: %s %s" % (method, path, e.code, e.read()[:500]))
        got = json.loads(raw) if raw.strip() else None
        return got["data"] if self.v2 and isinstance(got, dict) and "data" in got else got

    def session(self, agent=None):
        if not self.v2:
            return self.call("POST", "/session", {})["id"]
        body = {"location": {"directory": self.dir + "/work"}, "model": {"providerID": self.provider, "id": "local-a"}}
        if agent:
            body["agent"] = agent
        return self.call("POST", "/session", body)["id"]

    def command(self, sid, name):
        """Run a slash command, then wait as prompt() does. The server may refuse it: its model has no provider."""
        try:
            self.call("POST", "/session/%s/command" % sid,
                      {"name": name, "text": ""} if self.v2 else {"command": name, "arguments": ""})
        except OSError:
            pass
        return self.settle(5)

    def prompt(self, sid, text, agent=None, first=30):
        """Send a prompt and wait until the session is idle and the stub has been quiet for a second."""
        if self.v2:
            self.call("POST", "/session/%s/prompt" % sid, {"text": text})
        else:
            body = {"parts": [{"type": "text", "text": text}], "model": {"providerID": self.provider, "modelID": "local-a"}}
            if agent:
                body["agent"] = agent
            self.call("POST", "/session/%s/prompt_async" % sid, body)
        return self.settle(first)

    def settle(self, first=30):
        poll(lambda: self.stub.requests("/local") or self.stub.requests("/cloud"), first)
        seen = {"n": -1, "since": time.time()}

        def quiet():
            n = len(self.stub.log)
            if n != seen["n"] or self.call("GET", "/session/active" if self.v2 else "/session/status"):
                seen.update(n=n, since=time.time())
            return time.time() - seen["since"] > 1
        return poll(quiet, 60)

    def close(self):
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.stub.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
