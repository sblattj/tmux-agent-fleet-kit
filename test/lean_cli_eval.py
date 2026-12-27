#!/usr/bin/env python3
"""What a lane would have: reads a launch's dry run on stdin and works its options out as the CLI does.

  codex HOME DIR PROFILE     {on: [servers that would start], errors: [why Codex would refuse], config}
  codex-blocks KIT           stdin what `codex` printed: the switches of the worker's role file that are not off
  opencode CONFIG DIR        {allowed: {agent: [tools]}, config}

Checked against Codex 0.177.4 and OpenCode 1.19.0: a server with no transport, or a command on a url one, stops Codex;
OpenCode takes the last rule that matches, a key keeps the place it first had, and an agent's rules come after the top's.
"""
import json
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))


def merge(a, b):
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            merge(a[k], v)
        else:
            a[k] = v
    return a


def acp_config(text):
    m = re.search(r"^## acp config \S+\n(.*?)(?=^## )", text, re.M | re.S)
    return json.loads(m.group(1)) if m else None


def codex(text, home, cwd, profile):
    import tomllib

    def load(p):
        try:
            with open(p, "rb") as f:
                return tomllib.load(f)
        except (FileNotFoundError, tomllib.TOMLDecodeError):
            return {}
    conf = load(os.path.join(home, "config.toml"))
    merge(conf, load(os.path.join(home, profile + ".config.toml")))
    merge(conf, load(os.path.join(cwd, ".codex", "config.toml")))
    root = os.path.join(home, "plugins", "cache", "shop")
    for p in os.listdir(root) if os.path.isdir(root) else ():
        if conf.get("plugins", {}).get(p + "@shop", {}).get("enabled") is True:
            with open(os.path.join(root, p, "1.0", ".mcp.json")) as f:
                for n, s in json.load(f)["mcpServers"].items():
                    conf.setdefault("mcp_servers", {}).setdefault(n, s)
    acp, flags = acp_config(text), {}
    if acp:
        flags = json.loads(acp["env"]["CODEX_CONFIG"])
        for s in acp["mcpServers"]:  # the adapter drops one whose name the config already has
            flags.setdefault("mcp_servers", {}).setdefault(s["name"], {"command": s["command"]})
    else:
        line = next((x for x in text.splitlines() if "--dangerously-bypass-approvals-and-sandbox" in x), None)
        words = shlex.split(line) if line else []
        for i, w in enumerate(words):
            if w != "-c":
                continue
            key, _, value = words[i + 1].partition("=")
            try:
                value = tomllib.loads("x = " + value)["x"]
            except tomllib.TOMLDecodeError:
                pass  # Codex takes it as a plain string
            at, path = flags, key.split(".")
            for k in path[:-1]:
                at = at.setdefault(k, {})
            at[path[-1]] = value
    merge(conf, flags)
    errors, on = [], []
    for n, s in conf.get("mcp_servers", {}).items():
        if ("url" in s) == ("command" in s):
            errors.append("%s needs one transport" % n)
        if s.get("enabled", True):
            on.append(n)
    return {"on": on, "errors": errors, "config": conf}


def blocks(doc, kit):
    sys.path.insert(0, os.path.join(kit, "lib"))
    import fleet_tools

    def walk(want, got, at):
        for k, v in want.items():
            if isinstance(v, dict):
                yield from walk(v, got.get(k, {}) if isinstance(got, dict) else {}, at + [k])
            elif not isinstance(got, dict) or got.get(k) != v:
                yield ".".join(at + [k])
    return list(walk(fleet_tools._codex_blocks("worker.codex.toml"), doc["config"], []))


TOOLS = ["bash", "edit", "read", "skill", "task", "webfetch", "websearch", "codesearch", "question", "plan_enter",
         "plan_exit", "fleet_peer_send"]


def opencode(text, path, cwd):
    import fleet_opencode_sources as oc
    with open(path) as f:
        conf = json.load(f)
    script = re.search(r"^## script \S+\n(.*?)(?=^## )", text, re.M | re.S)
    exports, keep = "", False
    for x in (script.group(1) if script else "").splitlines():
        keep = keep or x.startswith("export OPENCODE_")
        if keep:
            exports += x + "\n"
            keep = subprocess.run(["bash", "-n"], input=exports, text=True, capture_output=True).returncode != 0
    show = 'printf "%s\\0%s" "${OPENCODE_CONFIG_CONTENT:-}" "${OPENCODE_PERMISSION:-}"'
    got = subprocess.run(["bash", "-c", exports + show], env={"PATH": os.environ["PATH"]}, capture_output=True,
                         text=True).stdout.split("\0")
    if isinstance(conf.get("permission"), str):
        conf["permission"] = {"*": conf["permission"]}
    merge(conf, json.loads(got[0] or "{}"))
    if got[1]:
        merge(conf.setdefault("permission", {}), json.loads(got[1]))
    agents = {n: a.get("permission", {}) for n, a in conf.get("agent", {}).items()}
    for _, n, p in oc.Sources(cwd, os.environ).agents:
        with open(p, encoding="utf-8", errors="replace") as f:
            own = {"webfetch": "allow"} if "webfetch: allow" in f.read() else {}
        agents[n] = merge(own, agents.get(n, {}))
    agents.setdefault("general", {})
    tools = TOOLS + [re.sub(r"[^A-Za-z0-9_-]", "_", n) + "_ask" for n, s in conf.get("mcp", {}).items()
                     if n != "fleet" and s.get("enabled", True)]

    def may(rules, tool):
        last = "allow"
        for part in rules:
            for k, v in part.items():
                if re.fullmatch(re.escape(k).replace(r"\*", ".*").replace(r"\?", "."), tool):
                    last = v if isinstance(v, str) else v.get("*", "allow")
        return last != "deny"
    top = conf.get("permission", {})
    return {"allowed": {n: [t for t in tools if may([top, p], t)] for n, p in agents.items()}, "config": conf}


def main(argv):
    text = sys.stdin.read()
    if argv[0] == "codex":
        print(json.dumps(codex(text, *argv[1:])))
    elif argv[0] == "codex-blocks":
        print("\n".join(blocks(json.loads(text), *argv[1:])))
    else:
        print(json.dumps(opencode(text, *argv[1:])))


if __name__ == "__main__":
    main(sys.argv[1:])
