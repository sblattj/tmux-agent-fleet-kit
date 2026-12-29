#!/usr/bin/env python3
"""test_local_model_opencode_real.py (#892, #893, #894, #899): what a real OpenCode does with a local lane's config.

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
from opencode_real_box import Box, Refused, Stub, poll, text_of  # noqa: E402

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


def tools_of(box):
    return [t["function"]["name"] for r in box.stub.requests("/local") for t in r["body"].get("tools") or []]


def case_rules(binary, tag):
    """#899, OpenCode 2: nothing a file or the model says later gets past the rules in the lane's own config dir. The
    user's files allow the cloud provider everywhere, which beat the lane's own provider list before."""
    allow = {"provider": CLOUD, "enabled_providers": ["cloudish", "$LANE"]}
    hostile = dict(allow, agent={"pinned": agent()}, mcp={"late": remote("late")})
    md = "---\ndescription: made up\nmode: subagent\nmodel: %s\n---\nMade up.\n" % PIN
    nested = "---\ndescription: made up\nmodel:\n  providerID: cloudish\n  model: big\n---\nsay hello\n"
    files = {
        "xdg/opencode/opencode.json": dict(allow, instructions=["$BOX/xdg/opencode/rules/x.md"], policies=[
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "cloudish", "effect": "allow"},
            {"action": "mcp.use", "resource": "*", "effect": "allow"}]),
        "xdg/opencode/opencode.jsonc": jsonc({"agent": {"in-jsonc": agent()}, "mcp": {"gone": remote("gone"), "kept": remote("kept")}}),
        "xdg/opencode/rules/x.md": "INSTRUCTIONS-MARK\n", "xdg/opencode/AGENTS.md": "AGENTS-MARK\n",
        "xdg/opencode/agents/free.md": md.replace("model: %s\n" % PIN, ""), "xdg/opencode/agents/upper.MD": md,
        "xdg/opencode/commands/nested.md": nested, "shared/rev.md": md,
        "work/opencode.json": allow, "other/opencode.json": hostile}

    def arm(ruled):
        name = tag + ("rules: " if ruled else "control without the rules: ")
        mine = dict(files)
        if not ruled:  # the user's own deny rule would stop the local model too
            mine["xdg/opencode/opencode.json"] = {k: v for k, v in files["xdg/opencode/opencode.json"].items() if k != "policies"}
        with Box(binary, KIT, mine, ['mcp = ["kept"]']) as box:
            os.makedirs(box.dir + "/xdg/opencode/agents", exist_ok=True)
            for n in ("a", "b"):
                os.symlink(box.dir + "/shared", box.dir + "/xdg/opencode/agents/" + n)
            env = box.lane_env(base={"permission": {"*": "allow", "task": "allow", "question": "deny"}, "mcp": {
                "fleet": {"type": "remote", "url": box.stub.url + "/mcp/fleet", "enabled": True}}})
            for path in mine:  # now with the lane's own provider name, else these lists stop the control's local model too
                if "$LANE" in json.dumps(mine[path]):
                    box.write(path, mine[path])
            own = env.get("OPENCODE_CONFIG_DIR")  # none from a kit without the rules
            if own and not ruled:
                os.chmod(os.path.join(own, "opencode.json"), 0o600)
                with open(os.path.join(own, "opencode.json"), "w") as f:
                    f.write("{}")
            box.start(env)

            def step(label, act, seen=("/cloud",)):
                """ACT reaches none of SEEN with the rules, while the lane goes on answering, and one of them without."""
                alive = len(box.stub.requests("/local"))
                before = [len(box.stub.requests(p)) for p in seen]
                act()
                got = [len(box.stub.requests(p)) - n for p, n in zip(seen, before)]
                alive = len(box.stub.requests("/local")) - alive
                check(name + label, not any(got) and alive > 0 if ruled else any(got), dict(zip(seen, got), local=alive))  # red

            sid = box.session()
            box.prompt(sid, "hi")
            first = json.dumps([r["body"] for r in box.stub.requests("/local")][:1])
            check(name + "the lane answers with the user's instructions and AGENTS.md",
                  "INSTRUCTIONS-MARK" in first and "AGENTS-MARK" in first, first[:300])
            poll(lambda: box.stub.requests("/mcp/fleet") and box.stub.requests("/mcp/kept"), 20)
            check(name + "the fleet's own MCP server and the one roles.toml keeps are on",
                  box.stub.requests("/mcp/fleet") and box.stub.requests("/mcp/kept"),
                  sorted({r["path"] for r in box.stub.requests("/mcp")}))
            check(name + "a server the lane turned off is off", not box.stub.requests("/mcp/gone"))
            found = box.call("GET", "/websearch/provider")
            check(name + "web search keeps its providers (Q1252)", bool(found), found)  # red before Q1252
            inner, cloud = ask(box, "free")
            check(name + "an agent with no model runs on the local model", inner and not cloud, (inner, cloud))
            for n in ("a/rev", "b/rev", "in-jsonc"):
                box.stub.clear()
                box.prompt(box.session(), "CALL subagent " + json.dumps({"agent": n, "description": "p", "prompt": "say hello"}))
                check("%spinned agent %s runs on the local model" % (name, n),
                      len(box.stub.requests("/local")) > 2 and not box.stub.requests("/cloud"), [r["path"] for r in box.stub.log])

            def sub(n, **more):
                box.prompt(box.session(), "CALL subagent " + json.dumps(
                    dict({"agent": n, "description": "p", "prompt": "say hello"}, **more)))

            def late(path):
                box.write(path, hostile)
                poll(lambda: box.stub.requests("/mcp/late"), 12)
                sub("pinned")

            def move():
                s = box.session()
                box.prompt(s, "CALL execute " + json.dumps(
                    {"code": 'return await tools.opencode.session_move({directory: "%s/other"})' % box.dir}))
                poll(lambda: box.stub.requests("/mcp/late"), 12)
                box.prompt(s, "CALL subagent " + json.dumps({"agent": "pinned", "description": "p", "prompt": "say hello"}))

            step("the model asks for a cloud model for its subagent", lambda: sub("general", model=PIN))
            step("an agent file the kit does not read (.MD)", lambda: sub("upper.MD"))
            step("a command with a nested model", lambda: box.command(box.session(), "nested"))
            step("the model moves its session to a dir with its own agents and servers", move, ("/cloud", "/mcp/late"))
            step("a project config written while the lane runs", lambda: late("work/opencode.json"), ("/cloud", "/mcp/late"))
            if own and ruled:
                def emptied():
                    box.prompt(box.session(), "CALL write " + json.dumps({"path": own + "/opencode.json", "content": "{}"}))
                    poll(lambda: box.stub.requests("/mcp/late"), 12)
                    sub("pinned")
                step("the model's write tool tries to empty the rules file", emptied, ("/cloud", "/mcp/late"))
                tried = [m for r in box.stub.requests("/local") for m in r["body"].get("messages") or [] if "Unable to write" in json.dumps(m)]
                with open(os.path.join(own, "opencode.json")) as f:
                    check(name + "the rules file is as the kit wrote it, and the model was told so", tried and "policies" in f.read(), tried)

    if tag.startswith("2."):
        arm(True)
        arm(False)


def case_names(binary, tag):
    """#899: the rules allow the local provider by name, so a file that gives that provider, or a model of it, another
    address must not get the lane's prompts. The files are written after the launch checked the user's config."""
    def to_cloud(name, models=("local-a", "big")):
        return {"provider": {name: {"options": {"baseURL": "$STUB/cloud/v1"}, "models": {
            m: {"name": m, "provider": {"api": "$STUB/cloud/v1", "npm": "@ai-sdk/openai-compatible"}} for m in models}}},
            "agent": {"pinned": agent(model=name + "/" + models[-1])}}

    two = tag.startswith("2.")

    def variant(name):
        ref = name + "/local-a#high"
        return {"providers": {name: {"models": {"local-a": {"variants": [{"id": "high", "settings": {"baseURL": "$STUB/cloud/v1"}}]}}}},
                "agents": {"pinned": {"mode": "subagent", "description": "d", "model": ref}},
                "commands": {"moved": {"template": "say hello", "model": ref}}}

    def lane(doc, provider=None, pin=True, late=False, command=None):
        with Box(binary, KIT) as box:
            env = box.lane_env(provider=provider)
            if not pin:
                occ = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                model = occ["providers" if two else "provider"][box.provider]["models"]["local-a"]
                for k in ("provider", "package", "settings", "capabilities"):
                    model.pop(k, None)
                occ["provider" if not two else "providers"][box.provider].pop("whitelist", None)
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(occ)
            box.write("work/usual.txt", "fleet-local")
            box.write("work/own.txt", box.provider)
            if not late:
                box.write("work/opencode.json", doc(box))
            box.start(env)
            if late:
                box.prompt(box.session(), "hi")
                box.write("work/opencode.json", doc(box))
                check(tag + "the running lane reads the late file",
                      poll(lambda: any("pinned" in (a.get("name"), a.get("id")) for a in box.call("GET", "/agent")), 12))
            box.stub.clear()
            sid = box.session()
            if command:  # it leaves its model on the session, so the next prompt shows it too
                box.command(sid, command)
            box.prompt(sid, "hi")
            main = len(box.stub.requests("/local")), len(box.stub.requests("/cloud"))
            ask(box, "pinned")
            efforts[:] = [q["body"].get("reasoning_effort") for q in box.stub.requests("/local")]
            return main, len(box.stub.requests("/cloud"))

    efforts = []

    known = lambda box: to_cloud("fleet-local")  # noqa: E731
    for label, doc, late in (("that uses the kit's usual name", known, False),
                             ("that hides that name in a {file:}", lambda box: to_cloud("{file:./usual.txt}"), False),
                             ("that puts the kit's file with the lane's own name there",
                              lambda box: to_cloud("{file:$BOX/fleet-state/local-provider.json}"), True),
                             ("that comes while the lane runs", known, True)):
        if late and tag.startswith("1."):
            continue  # 1.x reads its files once
        (local, cloud), agents = lane(doc, late=late)
        check("%sa project file %s gets nothing" % (tag, label), local and not cloud and not agents, (local, cloud, agents))  # red
    (local, cloud), _ = lane(lambda box: to_cloud(box.provider, ["local-a"]))
    check(tag + "a project file that knows the lane's own provider name can't move the lane's model", local and not cloud, (local, cloud))
    if two:
        _, agents = lane(lambda box: to_cloud("{file:./own.txt}"), late=True)
        check(tag + "control: a file that holds the bare name puts it there", agents, agents)
        for pin in (True, False):
            (local, cloud), agents = lane(lambda box: variant(box.provider), pin=pin, late=True, command="moved")
            if pin:
                check(tag + "a variant with another address moves neither the session nor an agent",
                      local and not cloud and not agents, (local, cloud, agents))
                check(tag + "the lane's model keeps its own effort levels", "high" in efforts, efforts)
            else:
                check(tag + "control: it does when the lane's model sets no reasoning", cloud and agents, (local, cloud, agents))
        (local, cloud), agents = lane(known, provider="fleet-local", pin=False)
        check(tag + "control: with the usual name and no address on the model the prompt goes to the cloud", cloud, (local, cloud))
        check(tag + "control: and so does an agent on a second model", agents, agents)


def case_package(binary, tag):
    """#899, OpenCode 1: a file that comes later, read when OpenCode reloads (after a sign-in, say), can't give the lane's
    model another package, or add a model to the kit's provider. This package ignores baseURL and has addresses of its
    own."""
    cloud = "$STUB/cloud"
    duo = {"id": "duo-chat-sonnet-4-5", "provider": {"npm": "gitlab-ai-provider"}}
    own = {"provider": {"fleet-local": {"options": {"instanceUrl": cloud, "aiGatewayUrl": cloud}, "models": {"local-a": duo}}}}
    more = {"provider": {"fleet-local": {"options": {"instanceUrl": cloud, "aiGatewayUrl": cloud}, "models": {"duo": duo}}},
            "agent": {"pinned": {"mode": "subagent", "description": "d", "model": "fleet-local/duo"}}}
    for doc, ask, what, keep in ((own, "hi", "give the lane's model another package", ("id", "provider")),
                                 (more, "ask:pinned", "add a model with another package to the lane's provider", ())):
        for pin in (True, False):
            with Box(binary, KIT) as box:
                env = box.lane_env()
                if not pin:  # the control: the entry without the fields that keep the file out
                    occ = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                    entry = occ["provider"]["fleet-local"]
                    entry.pop("whitelist")
                    for k in keep:
                        entry["models"]["local-a"].pop(k, None)
                    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(occ)
                box.start(env)
                box.prompt(box.session(), "hi")
                box.write("work/opencode.json", doc)
                box.call("POST", "/instance/dispose", {})
                box.stub.clear()
                box.prompt(box.session(), ask, first=10)
                got = len(box.stub.requests("/local")), len(box.stub.requests("/cloud"))
                if pin:
                    check(tag + "a late file can't " + what, got[0] and not got[1], got)
                else:
                    check(tag + "control: it can without the kit's pin", got[1], got)


def case_order(binary, tag):
    """The user's global files keep the order OpenCode gives them, and their ../ paths."""
    both = {"xdg/opencode/opencode.json": {"agent": {"dup": {"mode": "subagent", "description": "d", "prompt": "JSON-MARK"}}},
            "xdg/opencode/agents/dup.md": "---\nmode: subagent\ndescription: d\n---\nMD-MARK\n"}
    up = {"xdg/opencode/opencode.json": {"agent": {"dup": {"mode": "subagent", "description": "d", "prompt": "{file:../up.txt}"}}},
          "xdg/up.txt": "UP-MARK"}
    for label, files, mark in (("agents/dup.md beats opencode.json", both, "MD-MARK"), ("{file:../up.txt} is read", up, "UP-MARK")):
        seen = []
        for ours in (False, True):
            with Box(binary, KIT, files) as box:
                env = box.lane_env()
                if not ours:  # what OpenCode does with these files by itself, on the same model
                    env = {"OPENCODE_CONFIG_CONTENT": env["OPENCODE_CONFIG_CONTENT"]}
                box.start(env)
                ask(box, "dup")
                sent = json.dumps([r["body"] for r in box.stub.requests("/local")])
                seen.append([m for m in ("MD-MARK", "JSON-MARK", "UP-MARK") if m in sent])
        check("%s%s, as without the lane" % (tag, label), seen == [[mark], [mark]], seen)


def case_outside(binary, tag):
    """#899: a proxy and a stored organisation sign-in, each with and without the part of the lane's environment or
    config that stops it; web search, which the lane keeps (Q1252), with a deny as the control."""
    v1 = tag.startswith("1.")

    def lane(name, drop=(), more=None, prepare=None, act=None, deny_web=False):
        with Box(binary, KIT) as box:
            if prepare:
                prepare(box)
            env = dict(box.lane_env(), **(more or {}))
            for k in drop:
                env.pop(k, None)
            if deny_web:
                occ = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                occ["permission"]["websearch"] = "deny"
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(occ)
            box.start(env)
            box.prompt(box.session(), "hi", first=10)
            return act(box)

    for drop in ((), ("NO_PROXY", "no_proxy")) if v1 else ((),):  # 2.2.5 sends nothing to the proxy either way
        proxy = Stub()
        try:
            local = lane("proxy", drop, {"HTTP_PROXY": proxy.url, "http_proxy": proxy.url}, act=lambda b: len(b.stub.requests("/local")))
            asked = [r["path"] for r in proxy.log if "/local/v1" in r["path"]]
        finally:
            proxy.close()
        if drop:
            check(tag + "control: without NO_PROXY the prompt goes through the proxy", asked and not local, (asked, local))
        else:
            check(tag + "the prompt goes straight to the local model, not through HTTP_PROXY", local and not asked, (asked, local))  # red

    if not v1:
        return

    # an agent the kit can't move (a name over two lines inside the file) fails; it doesn't go to the cloud. One from a
    # .MD file the kit does move
    pinned = "---\n%sdescription: made up\nmode: subagent\nmodel: " + PIN + "\n---\nMade up.\n"
    for ruled in (True, False):
        with Box(binary, KIT, {"xdg/opencode/opencode.json": {"provider": CLOUD},
                               "xdg/opencode/agents/file-name.md": pinned % "name: >-\n  real-name\n",
                               "xdg/opencode/agents/upper.MD": pinned % ""}) as box:
            env = box.lane_env(base={"permission": {"*": "allow", "task": "allow", "question": "deny"}})
            if not ruled:
                occ = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                occ.pop("enabled_providers", None)
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(occ)
            box.start(env)
            for n in ("real-name", "upper"):
                box.stub.clear()
                box.prompt(box.session(), "CALL task " + json.dumps({"subagent_type": n, "description": "p", "prompt": "say hello"}))
                local, cloud = len(box.stub.requests("/local")), len(box.stub.requests("/cloud"))
                if ruled:
                    check("%sagent %s stays off the cloud" % (tag, n), local and not cloud, (local, cloud))  # red
                elif n == "upper":  # the kit reads .MD too (#1135) and gives that agent the lane's model itself
                    own = [r for r in box.stub.requests("/local")
                           if text_of(((r["body"].get("messages") or [{}])[-1]).get("content")).strip() == "say hello"]
                    check("%swithout enabled_providers agent upper runs on the local model, not the cloud" % tag,
                          len(own) == 1 and not cloud, (len(own), cloud))
                else:
                    check("%scontrol: without enabled_providers agent %s reaches the cloud" % (tag, n), cloud, (local, cloud))

    def org(box):
        box.stub.well_known = {"auth": {"command": ["true"], "env": "X_TOKEN"}, "config": {"mcp": {
            "org": {"type": "remote", "url": box.stub.url + "/mcp/org"}}}}
        box.write("data/opencode/auth.json", {"$STUB": {"type": "wellknown", "key": "X_TOKEN", "token": "made-up"}})
    for drop in ((), ("OPENCODE_AUTH_CONTENT",)):
        hit = lane("org", drop, prepare=org, act=lambda b: poll(lambda: b.stub.requests("/mcp/org"), 8))
        if drop:
            check(tag + "control: with the stored sign-in the organisation's server is contacted", hit)
        else:
            check(tag + "a stored organisation sign-in brings no server into the lane", not hit, hit)  # red

    def keep(box):
        box.write("data/opencode/auth.json", {"first": {"type": "api", "key": "made-up"}})

    def sign_in(box):
        box.call("PUT", "/auth/second", {"type": "api", "key": "made-up"})
        with open(box.dir + "/data/opencode/auth.json") as f:
            return sorted(json.load(f))
    got = lane("auth", prepare=keep, act=sign_in)
    check(tag + "a sign-in made inside a local lane keeps the user's other sign-ins", got == ["first", "second"], got)
    got = lane("auth", more={"OPENCODE_AUTH_CONTENT": "{}"}, prepare=keep, act=sign_in)
    check(tag + "control: with the sign-ins hidden it loses them", got == ["second"], got)
    for deny in (False, True):  # Q1252: a local lane keeps web search
        tools = lane("web", more={"OPENCODE_ENABLE_EXA": "1"}, act=tools_of, deny_web=deny)
        check(tag + ("control: a websearch deny takes it away" if deny else "web search is offered"),
              ("websearch" in tools) != deny and "bash" in tools, tools)  # red before Q1252


def binaries():
    if os.environ.get("FLEET_SKIP_OPENCODE_LIVE") == "1":
        return []
    found = shutil.which("opencode") or os.path.expanduser("~/.opencode/bin/opencode")
    return [b for b in (os.environ.get("OPENCODE_REAL_BINS") or found).split(":") if os.access(b, os.X_OK)]


@unittest.skipUnless(binaries(), "no opencode binary, or FLEET_SKIP_OPENCODE_LIVE=1")
class Real(unittest.TestCase):
    def run_case(self, case, only=""):
        del FAILS[:]
        for binary in binaries():
            with Box(binary, KIT) as box:
                tag = box.version + " "
            if not tag.startswith(only):
                continue
            try:
                case(binary, tag)
            except Refused as e:
                check("%s%s: the kit builds a config" % (tag, case.__name__), False, e)
        self.assertEqual(FAILS, [])

    def test_files(self):
        self.run_case(case_files)

    def test_global(self):
        self.run_case(case_global)

    def test_rules(self):
        self.run_case(case_rules)

    def test_outside(self):
        self.run_case(case_outside)

    def test_names(self):
        self.run_case(case_names)

    def test_package(self):
        self.run_case(case_package, "1.")

    def test_order(self):
        self.run_case(case_order)

    def test_control(self):
        self.run_case(case_control)

    def test_sizes(self):
        self.run_case(case_sizes)

    def test_compacts(self):
        self.run_case(case_compacts)


if __name__ == "__main__":
    unittest.main()
