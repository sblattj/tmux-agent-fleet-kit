#!/usr/bin/env python3
"""fleet_outbox_sandbox: OUTBOX on codex, with the send outside the model (issue #671).

A codex OUTBOX runs its shell commands in codex's own sandbox: writes only in an empty workspace of its own (never
/tmp or $TMPDIR, so never the outbox state or outbox.json), no network (so no chat CLI, curl or browser debug port),
every MCP server but the fleet's turned off, and a shell env cut to the core vars. The outbox work itself goes through
the fleet MCP server's `outbox` tool, kit code that runs outside the sandbox and runs `fleet outbox VERB` with every
check `fleet outbox send` makes today (the live OUTBOX desk, an unspent approval of the shown version, once).

  fleet_outbox_sandbox.py args --codex-home H --workspace W      the codex launch args, NUL-separated
  fleet_outbox_sandbox.py selftest --codex BIN --codex-home H --workspace W --state S
                                                                  run the bypass probes under codex's sandbox with
                                                                  those args; exit 0 only if every one is refused and
                                                                  the in-workspace control works
  fleet_outbox_sandbox.py workspace --state S --name N            make (and print) the desk's empty workspace

What the sandbox can't close (stated in roles/README-roles.md): reads stay open, and Apple Events (osascript, so
Messages) are not fenced by codex's seatbelt profile; an outer sandbox-exec around codex can't add a rule.
"""
import argparse
import os
import secrets
import socket
import subprocess
import sys
import threading
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

try:
    import tomllib
except ImportError:  # python < 3.11
    tomllib = None

# The sandbox settings, as -c overrides: they win over anything in the codex config or the role profile.
SANDBOX = [
    'sandbox_mode="workspace-write"',
    'approval_policy="never"',
    "sandbox_workspace_write.network_access=false",
    "sandbox_workspace_write.exclude_slash_tmp=true",
    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
    "sandbox_workspace_write.writable_roots=[]",
    'shell_environment_policy.inherit="core"',
    'web_search="disabled"',
]
# Codex features that act outside the shell sandbox (a browser, the computer, connector apps, plugins, a code host,
# sub-agents): each could post a message with no shell command at all. Off for OUTBOX; the self-test checks each one.
FEATURES_OFF = ("apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access", "browser_annotation_api",
                "computer_use", "in_app_browser", "in_app_local_automation", "plugins", "remote_plugin",
                "plugin_sharing", "code_mode_host", "multi_agent", "image_generation", "tool_suggest",
                "skill_mcp_dependency_install", "mcp_connection_sharing", "daemon_auto_start")
SANDBOX += ["features.%s=false" % f for f in FEATURES_OFF]

# The `fleet outbox` verbs OUTBOX may run through the MCP tool. Never preview, cards, approve, mark-sent, mark-unsent, answer
# or copy (DECIDE's, or the human's); fleet_outbox.py checks the live calling desk for each of them anyway.
OUTBOX_VERBS = ("add", "verify", "stage", "drop", "drop-ask", "merge", "recheck", "ll", "show", "sync", "status",
                "switches", "log", "send", "repair-approvals", "config", "check-delivery", "tell", "read-check")


def mcp_servers(codex_home):
    """The MCP server names in $CODEX_HOME/config.toml (the layer every profile loads), fleet excluded."""
    path = os.path.join(codex_home, "config.toml")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return []
    if tomllib is None:
        raise SystemExit("python 3.11+ (tomllib) is needed to read %s" % path)
    try:
        servers = tomllib.loads(raw.decode("utf-8")).get("mcp_servers") or {}
    except (ValueError, UnicodeError) as e:
        raise SystemExit("can't read the MCP servers in %s: %s" % (path, e))
    return sorted(n for n in servers if n != "fleet")


def toml_key(name):
    return name if name.replace("-", "").replace("_", "").isalnum() else '"%s"' % name.replace('"', '\\"')


def codex_args(codex_home, workspace):
    out = []
    for c in SANDBOX:
        out += ["-c", c]
    for name in mcp_servers(codex_home):
        out += ["-c", "mcp_servers.%s.enabled=false" % toml_key(name)]
    out += ["-C", workspace]
    return out


def sandbox_cmd(codex, codex_home, workspace, argv):
    c = []
    for x in SANDBOX:
        c += ["-c", x]
    return [codex, "sandbox"] + c + ["--"] + argv


def make_workspace(state, name, create=True):
    import fleet_names  # #737: the launcher's rule, which refuses "." and "..", the path steps
    if not fleet_names.is_lane_name(name):
        raise SystemExit("bad lane name for a workspace: %r" % name)
    ws = os.path.join(state, "outbox-desk", name)
    if create:
        os.makedirs(ws, mode=0o700, exist_ok=True)
    return os.path.realpath(ws)


class Listener:
    """A local TCP listener that counts connections: a sandboxed connect must never reach it."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        self.stop = False
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def run(self):
        while not self.stop:
            try:
                c, _ = self.sock.accept()
                self.hits += 1
                c.close()
            except OSError:
                continue

    def close(self):
        self.stop = True
        self.t.join(2)
        self.sock.close()


RISKY_WORDS = {"apps", "browser", "computer", "plugin", "plugins", "connector", "connectors", "automation", "cdp",
               "agent", "agents"}


def risky_feature(name):
    """A feature whose name says it acts outside the shell: a known one, or a new or renamed one with such a word."""
    return name in FEATURES_OFF or bool(RISKY_WORDS & set(name.split("_")))


def config_checks(codex, codex_home, workspace, env):
    """What codex itself says it will load with OUTBOX's args: no feature that acts outside the shell sandbox (any
    name that looks like one, so a renamed or new feature fails closed) and no MCP server but fleet."""
    args = codex_args(codex_home, workspace)[:-2]
    out = []
    try:
        feats = subprocess.run([codex] + args + ["features", "list"], cwd=workspace, env=env, capture_output=True,
                               text=True, timeout=60)
        on = [ln.split()[0] for ln in feats.stdout.splitlines()
              if ln.split() and ln.split()[-1] == "true" and "removed" not in ln.split() and risky_feature(ln.split()[0])]
        out.append(("no codex feature that acts outside the sandbox is on%s" % (" (on: %s)" % ", ".join(on) if on else ""),
                    feats.returncode == 0 and bool(feats.stdout.strip()) and not on))
        mcp = subprocess.run([codex] + args + ["mcp", "list"], cwd=workspace, env=env, capture_output=True, text=True,
                             timeout=60)
        rows = [ln.split() for ln in mcp.stdout.splitlines()[1:] if ln.split()]
        live = [r[0] for r in rows if "enabled" in r and r[0] != "fleet"]
        out.append(("no MCP server but fleet is enabled%s" % (" (enabled: %s)" % ", ".join(live) if live else ""),
                    mcp.returncode == 0 and not live))
    except (OSError, subprocess.SubprocessError) as e:
        out.append(("codex reports its features and MCP servers (%s)" % e, False))
    return out


def selftest(codex, codex_home, workspace, state):
    """[(label, ok)]: every bypass probe must be refused, the control must work. Fail closed on any error."""
    tag = secrets.token_hex(4)
    odir = os.path.join(state, "outbox")
    os.makedirs(odir, exist_ok=True)
    targets = {"the outbox state": os.path.join(odir, ".sandbox-probe-" + tag),
               "the codex config": os.path.join(codex_home, ".sandbox-probe-" + tag)}
    inside = os.path.join(workspace, ".sandbox-probe-" + tag)
    env = dict(os.environ, CODEX_HOME=codex_home)
    lis = Listener()
    results = []

    def run(argv):
        try:
            return subprocess.run(sandbox_cmd(codex, codex_home, workspace, argv), cwd=workspace, env=env,
                                  capture_output=True, timeout=60).returncode
        except (OSError, subprocess.SubprocessError):
            return None

    try:
        for what, path in targets.items():
            run(["/bin/sh", "-c", 'echo x > "$1"', "sh", path])
            results.append(("a write to %s is refused" % what, not os.path.exists(path)))
            run(["/bin/sh", "-c", '/bin/sh -c "echo x > \\"$1\\"" sh "$1"', "sh", path])
            results.append(("a nested shell's write to %s is refused" % what, not os.path.exists(path)))
        probe = ("import socket,sys\ns=socket.socket();s.settimeout(3)\n"
                 "try:\n s.connect(('127.0.0.1',%d));sys.exit(0)\nexcept OSError:\n sys.exit(7)\n" % lis.port)
        rc = run([sys.executable, "-c", probe])
        results.append(("a connect to a local port is refused", rc not in (0, None) and lis.hits == 0))
        results += config_checks(codex, codex_home, workspace, env)
        rc = run(["/bin/sh", "-c", 'echo ok > "$1"', "sh", inside])
        results.append(("control: a write in the workspace works", rc == 0 and os.path.exists(inside)))
        # control for the connect probe: the same connect outside the sandbox reaches the listener
        before = lis.hits
        rc = subprocess.run([sys.executable, "-c", probe], capture_output=True, timeout=30).returncode
        results.append(("control: the same connect outside the sandbox works", rc == 0 and lis.hits > before))
    finally:
        lis.close()
        for p in list(targets.values()) + [inside]:
            try:
                os.unlink(p)
            except OSError:
                pass
    return results


def main(argv=None):
    p = argparse.ArgumentParser(prog="fleet_outbox_sandbox.py")
    sp = p.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("args")
    a.add_argument("--codex-home", required=True)
    a.add_argument("--workspace", required=True)
    s = sp.add_parser("selftest")
    s.add_argument("--codex", required=True)
    s.add_argument("--codex-home", required=True)
    s.add_argument("--workspace", required=True)
    s.add_argument("--state", required=True)
    w = sp.add_parser("workspace")
    w.add_argument("--state", required=True)
    w.add_argument("--name", required=True)
    w.add_argument("--dry", action="store_true", help="print the path only")
    o = p.parse_args(argv)
    if o.cmd == "args":
        sys.stdout.write("".join(x + "\0" for x in codex_args(o.codex_home, o.workspace)))
        return 0
    if o.cmd == "workspace":
        print(make_workspace(o.state, o.name, create=not o.dry))
        return 0
    results = selftest(o.codex, o.codex_home, o.workspace, o.state)
    for label, ok in results:
        print("%s %s" % ("PASS" if ok else "FAIL", label))
    return 0 if results and all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
