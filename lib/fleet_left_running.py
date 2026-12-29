"""What a CLI left running below its pane or ACP agent, by the process list (issue #1077). Only Claude in a pane says that
itself (facts: shell). Python 3.8+ stdlib only."""
import json
import os
import re

import fleet_pause as fp
import fleet_rows


def agent_pid(n):
    """The CLI's process of an ACP lane: it has no pane of its own to look below."""
    try:
        with open(os.path.join(fp.state_dir(), "acp", "%s.status.json" % n)) as f:
            return int(json.load(f)["agentPid"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _elapsed(text):
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, _, rest = text.rpartition("-")
    n = 0
    for part in rest.split(":"):
        n = n * 60 + int(part)
    return n + int(days or 0) * 86400


SHELLS = ("sh", "bash", "zsh", "dash", "fish", "ksh")
RUNS_A_SCRIPT = re.compile(r"(?i)^(node|nodejs|bun|bunx|npx|npm|pnpm|deno|uv|uvx|ruby|python[0-9.]*)$")
HELPER = re.compile(r"(?i)^(?!.*test)(mcp|lsp|gopls|tsserver|rust-analyzer|pyright|caffeinate|fleet_mesh(_serve)?|.*[-_.]mcp|mcp[-_]server.*|"
                    r".*mcp-server|.*[-_]lsp|.*(language[-_]?server|langserver)|.*crashpad.*)$")
ENTRY = ("index", "server", "cli", "main", "start", "__main__")  # files named for their folder


def _stem(path):
    return re.sub(r"\.(py|js|mjs|cjs|ts|mts|rb|exe)$", "", path.rstrip("/").rsplit("/", 1)[-1])


def helper(cmd):
    """An MCP or language server, by the name of its program or script. Never by a word further on: `make -C some-mcp` and
    `python3 test_mcp.py` are work. A shell is never one."""
    a = cmd.split()
    if not a or _stem(a[0]).lstrip("-") in SHELLS:
        return False
    if HELPER.match(_stem(a[0])) or "--stdio" in a[1:]:
        return True
    if not RUNS_A_SCRIPT.match(_stem(a[0])):
        return False
    words = [w for w in a[1:] if not w.startswith("-") and w not in ("run", "exec", "tool", "x")]
    if not words:
        return False
    parts = words[0].rstrip("/").split("/")
    while len(parts) > 1 and (_stem(parts[-1]) in ENTRY or parts[-1] in ("dist", "build", "lib", "src", "bin")):
        parts.pop()
    return bool(HELPER.match(_stem(parts[-1])) or HELPER.match(_stem(words[0])))


def trees(mesh, rows):
    """name -> [(pid, seconds, seconds of the CLI, command)] below each lane's pane, or below its ACP agent."""
    panes = {x["pane"]: n for n, x in rows.items() if x.get("pane")}
    roots, kids, ps = {n: agent_pid(n) for n, x in rows.items() if x.get("acp")}, {}, {}
    if panes:
        for ln in fleet_rows.split(fp._lines(mesh._tmux_argv("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"), timeout=15)):
            a = ln.split()
            if len(a) == 2 and a[0] in panes:
                roots[panes[a[0]]] = int(a[1])
    for ln in fleet_rows.split(fp._lines(["ps", "-axww", "-o", "pid=,ppid=,stat=,etime=,command="])):
        a = ln.split(None, 4)
        if len(a) == 5 and a[0].isdigit() and a[1].isdigit() and not a[2].startswith("Z"):  # a zombie runs nothing
            kids.setdefault(int(a[1]), []).append(int(a[0]))
            ps[int(a[0])] = (_elapsed(a[3]), a[4])
    out = {}
    for n, root in roots.items():
        todo, found = [root], []
        while todo:
            pid = todo.pop()
            todo += kids.get(pid, [])
            if pid in ps:
                found.append((pid, ps[pid][0], ps[root][0] if root in ps else 0, ps[pid][1]))
        out[n] = found
    return out


def commands(n, cli, tree, acp=False):
    """A command a CLI left running. Claude in a pane says it itself (facts: shell); the others don't, so it is
    each program that started a minute or more after the lane and is not the CLI, an MCP server or a language server. In
    the first minute the CLI starts its own servers, so then only a shell with a command line of its own (sh -c) is one."""
    if cli == "claude" and not acp:
        return []
    for pid, secs, top, cmd in tree:
        head = cmd.split(None, 1)[0].rsplit("/", 1)[-1].lstrip("-")
        if head.startswith(cli) or helper(cmd):
            continue
        if top - secs < fp._float("FLEET_RESTART_LATE", 60.0):
            a = cmd.split(None, 2)
            if head not in SHELLS or len(a) < 3 or not re.match(r"^-[a-z]*c$", a[1]) or re.search(r"(?i)mcp|lsp|language.?server", a[2]):
                continue
        return [fp.item("background", n, "%s has a command running (%s)" % (n, head))]
    return []
