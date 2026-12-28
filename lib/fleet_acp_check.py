#!/usr/bin/env python3
"""fleet_acp_check: the env check and launch proof for ACP lanes (issue #299).

The tmux env_check (bin/fleet env_check) reads the CLI process's argv and env: --dangerously-skip-permissions and
CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1. Under ACP that is a false green: the adapter's SDK always adds a
permission prompt tool, which turns the env var off, so the rm waiver depends on the lane host answering instead. This
check never looks at the env var. An ACP lane passes only when all of these hold, read from the live host:

  host-dead            the host answers `status` on NAME.sock
  state=X              the host's state is ready
  no-session           session/new (or session/load on a reopen) returned a session id: the claude and kiro proof,
                       in place of the TUI dialogs (claude) and the lease pid under a pane (kiro)
  perm-policy=V        the policy the host runs (status permCanary, lib/fleet_acp_perm.canary) approves the unguarded
                       dangerous rm with allow_once; a host with no policy, a role that rejects, or a perm.deny rule
                       that catches it all fail
  mode=M               claude: the agent itself reports bypassPermissions; codex: agent-full-access (status
                       observedMode, never the config echo; absent fails closed)
  set_mode-error       the host's session/set_mode, or a mode config option, raised an error
  preset=allow-all     kiro: the lane home's settings/permissions.yaml carries the allow-all policy (issue #294)
  AskUserQuestion-allowed  claude: the session's _meta disallows AskUserQuestion (issue #296)
  probe-perm-policy=V  role probe (issue #318): the canary must be rejected instead (perm-policy=V above is skipped)
  probe-tools          claude role probe: the _meta carries only read-only tools from the fixed list and strictMcpConfig true
  unexpected-requests=N  rows in NAME.perm.jsonl since this host started flagged downgrade, timedOut or noOption

    fleet_acp_check.py check NAME [--json]   exit 0 and "OK NAME session=SID ..." when all hold, else exit 1 and
                                             "FAIL NAME: miss miss ..." (--json: the record)
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_acp_host  # noqa: E402
import fleet_acp_perm  # noqa: E402

# the mode the agent must report, per CLI (design section 3); opencode and kiro carry the role as a mode config option
# agy (issue #320): default, the mode that asks, so every tool call reaches the host policy and its deny rules
MODE = {"claude": "bypassPermissions", "codex": "agent-full-access", "agy": "default"}
KIRO_PRESET = "  - allow-all"


def probe_tools_ok(tools):
    """Issue #318: a claude probe's built-ins over ACP are all on the read-only list (lib/fleet_tools.py), its base is there."""
    import fleet_tools
    base = fleet_tools.PROBE_BASE["claude"]
    known = base + tuple(t for x in fleet_tools.PROBE_EXTRAS.values() for t in x.get("claude", ()) if t in fleet_tools.PROBE_READS["claude"])
    return isinstance(tools, list) and set(base) <= set(tools) <= set(known)


def perm_rows(name, since, sid=None):
    """This start's rows of NAME.perm.jsonl (t >= since; a row of another session is skipped)."""
    out = []
    try:
        with open(fleet_acp_host.paths(name)["perm"]) as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if (r.get("t") or 0) < (since or 0):
                    continue
                if sid and r.get("sessionId") and r.get("sessionId") != sid:
                    continue
                out.append(r)
    except OSError:
        pass
    return out


def kiro_preset(cfg):
    home = cfg.get("kiroHome") or (cfg.get("env") or {}).get("KIRO_HOME")
    if not home:
        return False
    try:
        with open(os.path.join(home, "settings", "permissions.yaml")) as f:
            return any(ln.rstrip("\n") == KIRO_PRESET for ln in f)
    except OSError:
        return False


def evaluate(status, cfg, rows, preset_ok=None):
    """Pure: the list of misses for one ACP lane. status is the host's live status record (None: no answer), cfg the
    lane's host config, rows this start's perm rows, preset_ok the kiro preset result (None: not read)."""
    if not status or not status.get("ok"):
        return ["host-dead"]
    miss = []
    cli = cfg.get("cli") or ""
    if status.get("state") != "ready":
        miss.append("state=%s" % (status.get("state") or "none"))
    if not status.get("sessionId"):
        miss.append("no-session")
    probe = cfg.get("role") == "probe"
    pc = status.get("permCanary")
    if not isinstance(pc, dict):
        miss.append("perm-policy=none")
    elif probe:  # issue #318: a probe's host must refuse the canary (role:probe reject), never approve it
        if pc.get("verdict") != "reject":
            miss.append("probe-perm-policy=%s(%s)" % (pc.get("verdict") or "none", pc.get("rule") or "?"))
    elif pc.get("verdict") != "allow" or pc.get("pick") != "allow_once":
        miss.append("perm-policy=%s(%s)" % (pc.get("verdict") or "none", pc.get("rule") or "?"))
    want = MODE.get(cli)
    if want:
        got = status.get("observedMode")
        if got != want:
            miss.append("mode=%s" % (got or "none"))
    for e in status.get("configErrors") or []:
        if isinstance(e, dict) and ("mode" in e or e.get("configId") == "mode"):
            miss.append("set_mode-error")
            break
    if cli == "kiro" and not preset_ok:
        miss.append("preset=allow-all")
    if cli == "claude":
        opts = ((cfg.get("meta") or {}).get("claudeCode") or {}).get("options") or {}
        if "AskUserQuestion" not in (opts.get("disallowedTools") or []):
            miss.append("AskUserQuestion-allowed")
        # issue #318: under bypass the tools allowlist is a probe's only guard (#301 Q2), so the session must carry it
        if probe and (not probe_tools_ok(opts.get("tools")) or opts.get("strictMcpConfig") is not True):
            miss.append("probe-tools")
    n = sum(1 for r in rows if fleet_acp_perm.flagged(r))
    if n:
        miss.append("unexpected-requests=%d" % n)
    return miss


def check(name):
    """The record for NAME: {name, cli, sessionId, observedMode, miss[]} read from the live host."""
    try:
        status = fleet_acp_host.request(name, {"verb": "status"}, 5.0)
    except (OSError, ValueError):
        status = None
    try:
        with open(fleet_acp_host.paths(name)["config"]) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    st = status or {}
    rows = perm_rows(name, st.get("startedAt"), st.get("sessionId")) if status else []
    preset = kiro_preset(cfg) if cfg.get("cli") == "kiro" else None
    return {"name": name, "cli": cfg.get("cli"), "sessionId": st.get("sessionId"),
            "observedMode": st.get("observedMode"), "permCanary": st.get("permCanary"),
            "miss": evaluate(status, cfg, rows, preset)}


def main(argv):
    if len(argv) < 2 or argv[0] != "check":
        sys.exit(__doc__)
    rec = check(argv[1])
    if "--json" in argv[2:]:
        print(json.dumps(rec))
    elif rec["miss"]:
        print("FAIL %s: %s" % (rec["name"], " ".join(rec["miss"])))
    else:
        print("OK %s session=%s cli=%s mode=%s policy=%s" % (rec["name"], rec["sessionId"], rec["cli"],
                                                              rec["observedMode"] or "-", rec["permCanary"]["rule"]))
    return 1 if rec["miss"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
