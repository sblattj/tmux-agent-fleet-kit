#!/usr/bin/env python3
"""test_local_model_opencode_real.py (#892, #893, #894): what a real OpenCode does with a local lane's config.

Each case is a made-up user on a made-up box (opencode_real_box.py): a stub plays the local model, the cloud provider and
the remote MCP servers, and the test reads which of them got a request. No real model, no real config.

  python3 -m unittest -v test_local_model_opencode_real      (from test/; one case: ...real.Real.test_sizes)
  OPENCODE_REAL_BINS   the OpenCode binaries to run, colon-separated (default: the one on PATH or ~/.opencode/bin)
  OPENCODE_REAL_KIT    the kit whose lib/ builds the config (default: this checkout). Point it at a copy of v1.0.32 for
                       the control: the cases marked # red fail there.
Skipped with no binary, or with FLEET_SKIP_OPENCODE_LIVE=1.
"""
import json
import os
import shutil
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from opencode_real_box import Box, Refused, text_of  # noqa: E402

KIT = os.environ.get("OPENCODE_REAL_KIT") or os.path.dirname(HERE)
FAILS = []
CLOUD = {"cloudish": {"npm": "@ai-sdk/openai-compatible", "options": {"baseURL": "$STUB/cloud/v1", "apiKey": "made-up"},
                      "models": {"big": {"name": "big", "limit": {"context": 200000, "output": 8000}}}}}
PIN = "cloudish/big"


def check(label, ok, got=""):
    print("%s %s%s" % ("PASS" if ok else "FAIL", label, "" if ok else " (got: %s)" % str(got)[:700]))
    if not ok:
        FAILS.append(label)


def agent(**more):
    return dict({"mode": "subagent", "description": "made up", "model": PIN}, **more)


def local(name):
    return {"type": "local", "command": ["/bin/sh", "-c", "touch $BOX/started-%s; exec sleep 30" % name],
            "environment": {"MADE_UP_TOKEN": "secret-env-value"}}


def remote(name):
    return {"type": "remote", "url": "$STUB/mcp/%s" % name, "headers": {"X-Key": "secret-header-value"}}


def jsonc(doc):
    """DOC with a comment, a string that looks like one, and a trailing comma."""
    return '{ // a comment, with "quotes"\n  /* and { another */ "username": "a // b, }",\n' + json.dumps(doc)[1:-1] + ",\n}"


def started(box):
    return sorted(f[len("started-"):] for f in os.listdir(box.dir) if f.startswith("started-"))


def ask(box, name):
    """Have the local model start agent NAME. (requests the stub's local model got from it, requests the cloud got)"""
    box.stub.clear()
    box.prompt(box.session(), "ask:" + name)
    inner = [r for r in box.stub.requests("/local")
             if text_of((r["body"].get("messages") or [{}])[-1].get("content")).strip().endswith("say hello")]
    return len(inner), len(box.stub.requests("/cloud"))


def case_files(binary, tag):
    """Every place a user can pin an agent or declare a server."""
    md = "---\ndescription: made up\nmode: subagent\nmodel: %s\n---\nYou are made up.\n" % PIN
    files = {
        "xdg/opencode/opencode.json": {
            "provider": CLOUD, "model": PIN, "agent": {"in-json": agent()},
            "mcp": {"json-local": local("json-local"), "json-remote": remote("json-remote")}},
        "xdg/opencode/opencode.jsonc": jsonc({
            "agent": {"in-jsonc": agent(), "turned-off": agent(disable=True)}, "agents": {"in-native": agent()},
            "mcp": {"jsonc-local": local("jsonc-local"), "jsonc-remote": remote("jsonc-remote"),
                    "servers": {"native-local": local("native-local"), "native-remote": remote("native-remote")}}}),
        "xdg/opencode/agents/in-md.md": md,
        "work/opencode.jsonc": jsonc({"provider": CLOUD, "agent": {"in-project": agent()}, "mcp": {"project-local": local("project-local")}}),
        "work/.opencode/opencode.json": {"agent": {"in-dot-dir": agent()}, "mcp": {"dot-remote": remote("dot-remote")}},
        "work/.opencode/agent/in-dot-md.md": md,
        "home/.opencode/opencode.jsonc": jsonc({"agent": {"in-home": agent()}, "mcp": {"home-local": local("home-local")}}),
        "extra/opencode.jsonc": jsonc({"agent": {"in-extra": agent()}, "mcp": {"extra-remote": remote("extra-remote")}}),
    }
    with Box(binary, KIT, files, ["window = 65536"]) as box:
        env = box.lane_env(OPENCODE_CONFIG_DIR=box.dir + "/extra")
        occ = env["OPENCODE_CONFIG_CONTENT"]
        check(tag + "no env value, header, url or command of the user's servers is in the lane's config",
              not any(s in occ for s in ("secret-", "MADE_UP_TOKEN", "X-Key", "/mcp/", "touch ")), occ)
        box.start(env)
        # v2 reads OPENCODE_CONFIG_DIR instead of the global dir; v1 reads both
        names = ["in-extra", "in-project", "in-dot-dir", "in-dot-md"]
        if not box.v2:
            names += ["in-json", "in-jsonc", "in-native", "in-md", "in-home"]
        for name in names:
            inner, cloud = ask(box, name)
            check("%san agent pinned to a cloud model, %s, runs on the local model" % (tag, name),
                  inner > 0 and cloud == 0, "local %d, cloud %d" % (inner, cloud))  # red
        check(tag + "no MCP server of the user's started", started(box) == [], started(box))  # red
        hit = sorted({r["path"] for r in box.stub.requests("/mcp")})
        check(tag + "no remote MCP server of the user's was contacted", hit == [], hit)  # red
        if not box.v2:
            listed = [a["name"] for a in box.call("GET", "/agent")]
            check(tag + "an agent the user turned off stays off", "turned-off" not in listed, listed)


def case_global(binary, tag):
    """The same for the global dir alone (v2 skips it when OPENCODE_CONFIG_DIR is set)."""
    files = {
        "xdg/opencode/opencode.json": {
            "provider": CLOUD, "agent": {"in-json": agent()}, "command": {"made-up": {"template": "say hello", "model": PIN}},
            "mcp": {"json-local": local("json-local"), "json-remote": remote("json-remote")}},
        "xdg/opencode/opencode.jsonc": jsonc({
            "agent": {"in-jsonc": agent(), "turned-off": agent(disable=True)}, "agents": {"in-native": agent()},
            "mode": {"in-mode": {"model": PIN}},
            "mcp": {"jsonc-local": local("jsonc-local"), "jsonc-remote": remote("jsonc-remote"),
                    "servers": {"native-local": local("native-local"), "native-remote": remote("native-remote")}}}),
        "xdg/opencode/agents/in-md.md": "---\nmode: subagent\ndescription: made up\nmodel: %s\n---\nMade up.\n" % PIN,
    }
    with Box(binary, KIT, files, ["window = 65536"]) as box:
        box.start(box.lane_env())
        for name in ("in-json", "in-jsonc", "in-native", "in-md"):
            inner, cloud = ask(box, name)
            check("%sglobal: %s runs on the local model" % (tag, name), inner > 0 and cloud == 0,
                  "local %d, cloud %d" % (inner, cloud))  # red
        box.stub.clear()
        box.prompt(box.session("in-mode"), "check prompt", "in-mode")
        check(tag + "global: a mode pinned to a cloud model runs on the local model",
              box.stub.requests("/local") and not box.stub.requests("/cloud"), [r["path"] for r in box.stub.log])  # red
        box.stub.clear()
        box.command(box.session(), "made-up")
        check(tag + "global: a command pinned to a cloud model never reaches it", not box.stub.requests("/cloud"),
              [r["path"] for r in box.stub.log])  # red
        check(tag + "global: no MCP server started", started(box) == [], started(box))  # red
        hit = sorted({r["path"] for r in box.stub.requests("/mcp")})
        check(tag + "global: no remote MCP server contacted", hit == [], hit)  # red
        listed = [a.get("name") or a.get("id") for a in box.call("GET", "/agent")]
        check(tag + "global: an agent the user turned off stays off", "turned-off" not in listed, listed)


def case_control(binary, tag):
    """The cases above can fail: the same files with no lane config do start servers and do reach the cloud."""
    files = {"xdg/opencode/opencode.jsonc": jsonc({
        "provider": dict(CLOUD, **{"fleet-local": {
            "npm": "@ai-sdk/openai-compatible", "options": {"baseURL": "$STUB/local/v1", "apiKey": "x"},
            "models": {"local-a": {"name": "local-a", "limit": {"context": 65536, "output": 4000}}}}}),
        "model": "fleet-local/local-a", "permission": {"*": "allow"}, "agent": {"in-jsonc": agent()},
        "command": {"made-up": {"template": "say hello", "model": PIN}},
        "mcp": {"on-local": local("on-local"), "on-remote": remote("on-remote")}})}
    with Box(binary, KIT, files) as box:
        box.start({})
        inner, cloud = ask(box, "in-jsonc")
        check(tag + "control: with no lane config the pinned agent does reach the cloud", cloud > 0, (inner, cloud))
        check(tag + "control: with no lane config the servers do start",
              started(box) == ["on-local"] and box.stub.requests("/mcp/on-remote"), started(box))
        box.stub.clear()
        box.command(box.session(), "made-up")
        check(tag + "control: with no lane config the pinned command does reach the cloud", box.stub.requests("/cloud"),
              [r["path"] for r in box.stub.log])


def case_sizes(binary, tag):
    """A user's reserve sized for a cloud window does not make a local lane compact before its first turn."""
    for window in (40000, 65536, 262144):
        files = {"xdg/opencode/opencode.json": {"compaction": {"reserved": window - 15000}}}
        with Box(binary, KIT, files, ["window = %d" % window]) as box:
            box.start(box.lane_env())
            box.stub.prompt_tokens = 23500  # what the report measured for a lane's first request
            sid = box.session()
            box.prompt(sid, "word " * 15000 if window > 40000 else "check prompt")
            sent = box.stub.requests("/local")
            asks = [text_of((r["body"].get("messages") or [{}])[-1].get("content")) for r in sent]
            check("%swindow %d: the first turn is answered with no compaction before it" % (tag, window),
                  sent and not any("summar" in a.lower() for a in asks), [a[:90] for a in asks])  # red
            most = max([r["body"].get("max_tokens") or r["body"].get("max_completion_tokens") or 0 for r in sent] or [0])
            check("%swindow %d: the reply limit asked for is a share of the window" % (tag, window),
                  0 < most <= window // 8, most)  # red


def case_compacts(binary, tag):
    """OpenCode still compacts a local lane that is really full (the plugins are stubs here, so this is OpenCode's own)."""
    with Box(binary, KIT, {}, ["window = 65536"]) as box:
        box.start(box.lane_env())
        box.stub.prompt_tokens = 64000
        sid = box.session()
        box.prompt(sid, "check prompt")
        box.stub.prompt_tokens = 100
        box.prompt(sid, "and again")
        asks = [text_of((r["body"].get("messages") or [{}])[-1].get("content")) for r in box.stub.requests("/local")]
        check(tag + "a lane at 64000 of 65536 tokens is compacted", any("summar" in a.lower() for a in asks),
              [a[:90] for a in asks])


def binaries():
    if os.environ.get("FLEET_SKIP_OPENCODE_LIVE") == "1":
        return []
    found = shutil.which("opencode") or os.path.expanduser("~/.opencode/bin/opencode")
    return [b for b in (os.environ.get("OPENCODE_REAL_BINS") or found).split(":") if os.access(b, os.X_OK)]


@unittest.skipUnless(binaries(), "no opencode binary, or FLEET_SKIP_OPENCODE_LIVE=1")
class Real(unittest.TestCase):
    def run_case(self, case):
        del FAILS[:]
        for binary in binaries():
            with Box(binary, KIT) as box:
                tag = box.version + " "
            try:
                case(binary, tag)
            except Refused as e:
                check("%s%s: the kit builds a config" % (tag, case.__name__), False, e)
        self.assertEqual(FAILS, [])

    def test_files(self):
        self.run_case(case_files)

    def test_global(self):
        self.run_case(case_global)

    def test_control(self):
        self.run_case(case_control)

    def test_sizes(self):
        self.run_case(case_sizes)

    def test_compacts(self):
        self.run_case(case_compacts)


if __name__ == "__main__":
    unittest.main()
