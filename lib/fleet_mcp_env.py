#!/usr/bin/env python3
"""fleet_mcp_env: start one direct MCP server with its env values read from a private file (issue #1024).

Codex takes a server's env only on its command line (-c mcp_servers.<name>.env={..}, which any local `ps` can read) or
from its own environment by the same name (env_vars, no rename). So a codex lane's server starts through this file:

  fleet_mcp_env.py --file FILE --server NAME -- COMMAND [ARG ...]

FILE is the lane's $FLEET_STATE/launch/<lane>.mcp.json, written 0600 by fleet launch: {"mcpServers": {NAME: {"env":
{KEY: value}}}}. The values are added to the environment and COMMAND replaces this process (exec), so the server keeps
codex's stdio and signals and no extra process stays. A file that is missing, not yours, readable by others or without
NAME stops the start: one "FAIL fleet_mcp_env: ..." line on stderr, which never holds a value, and exit 2 (127 when COMMAND
can't be started).

  fleet_mcp_env.py --keys A,B --given A --fill KEY,... -- COMMAND [ARG ...]

The other form (issue #1209), for every CLI: a server that uses one of the person's secret keys. fleet launch writes
@@NAME@@ where mcp.json has ${NAME}, so no launch file holds the value. The keys this lane was given are filled in here, from
the environment, or from the person's own shell when the CLI starts its servers without it. --fill names the env entries
with a key in them: each waits as FLEET_MCP_FILL_<KEY>, so its text is on no command line. A key the lane was not given
is left out: a KEY that would be empty is not set, and one line on stderr names it.
"""
import json
import os
import re
import stat
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records


FILL = "FLEET_MCP_FILL_"  # the same in fleet_mcp_direct.py


def die(msg, rc=2):
    sys.stderr.write("FAIL fleet_mcp_env: %s\n" % msg)
    sys.exit(rc)


def read_env(path, server):
    try:
        with open(path) as f:
            st = os.fstat(f.fileno())
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
                die("%s must be yours alone (mode 0600)" % path)
            doc = json.load(f)
    except OSError as e:
        die("can't read %s (%s); start the lane again with fleet launch or fleet reopen" % (path, e.strerror))
    except ValueError:
        die("%s is not JSON" % path)
    try:
        env = doc["mcpServers"][server]["env"]
        ok = isinstance(env, dict) and all(isinstance(v, str) for v in env.values())
    except (KeyError, TypeError):
        ok = False
    if not ok:
        die("%s has no env for server %s" % (path, server))
    return env


def fill(argv):
    """The second form: the environment changes and the command, with the keys filled in."""
    opt, i = {}, 0
    while i + 1 < len(argv) and argv[i] in ("--keys", "--given", "--fill"):
        opt[argv[i]] = [n for n in argv[i + 1].split(",") if n]
        i += 2
    if "--keys" not in opt or argv[i:i + 1] != ["--"] or not argv[i + 1:]:
        die("usage: fleet_mcp_env.py --keys A,B --given A --fill KEY,... -- COMMAND [ARG ...]")
    keys, given = opt["--keys"], opt.get("--given", [])
    have = {n: os.environ[n] for n in keys if os.environ.get(n)}
    ask = [n for n in given if n not in have]
    if ask:
        import fleet_secret_env
        have.update({n: os.fsdecode(v) for n, v in (fleet_secret_env.fetch(ask) or {}).items()})
    gone = [n for n in keys if n not in have]
    if gone:
        sys.stderr.write("fleet_mcp_env: started without key %s\n" % ", ".join(gone))

    def text(t):
        return re.sub(r"@@(%s)@@" % "|".join(map(re.escape, keys)), lambda m: have.get(m[1], ""), t)
    for k in opt.get("--fill", []):
        v = text(os.environ.pop(FILL + k, ""))
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)
    return [text(a) for a in argv[i + 1:]]


def main(argv):
    if argv[:1] == ["--keys"]:
        return run(fill(argv))
    if len(argv) < 6 or argv[0] != "--file" or argv[2] != "--server" or argv[4] != "--":
        die("usage: fleet_mcp_env.py --file FILE --server NAME -- COMMAND [ARG ...]")
    cmd = argv[5:]
    os.environ.update(read_env(argv[1], argv[3]))
    run(cmd)


def run(cmd):
    try:
        os.execvp(cmd[0], cmd)
    except OSError as e:
        die("can't start %s (%s)" % (cmd[0], e.strerror), 127)


if __name__ == "__main__":
    main(sys.argv[1:])
