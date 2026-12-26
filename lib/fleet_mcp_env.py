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
"""
import json
import os
import stat
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records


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


def main(argv):
    if len(argv) < 6 or argv[0] != "--file" or argv[2] != "--server" or argv[4] != "--":
        die("usage: fleet_mcp_env.py --file FILE --server NAME -- COMMAND [ARG ...]")
    cmd = argv[5:]
    os.environ.update(read_env(argv[1], argv[3]))
    try:
        os.execvp(cmd[0], cmd)
    except OSError as e:
        die("can't start %s (%s)" % (cmd[0], e.strerror), 127)


if __name__ == "__main__":
    main(sys.argv[1:])
