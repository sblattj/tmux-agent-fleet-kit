"""Mock data for the info pane's status line pieces (issue #659): a Claude home with one lane's transcript and a live
subagent, a git work tree with one staged, one modified and one new file, an account vault with three accounts and a
stand-in `ach` that prints 5h and 7d rows. build(root, now) returns the env and the roster entry to point the pane at.
"""
import json
import os
import stat
import subprocess

SID = "0e6f4b1c-9a7d-4c1e-8b2f-659000000001"


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def build(root, now):
    home = os.path.join(root, "claude")
    work = os.path.join(root, "work", "kit")
    os.makedirs(work)
    git = lambda *a: subprocess.run(["git", "-C", work] + list(a), check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "feature/659-mock")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "base")
    _write(os.path.join(work, "tracked.txt"), "a\n")
    git("add", "tracked.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "tracked")
    _write(os.path.join(work, "tracked.txt"), "b\n")          # modified
    _write(os.path.join(work, "staged.txt"), "s\n")
    git("add", "staged.txt")                                   # staged
    _write(os.path.join(work, "new.txt"), "n\n")               # untracked
    proj = os.path.join(home, "projects", "-mock-kit")
    rows = [
        {"type": "user", "sessionId": SID, "cwd": work, "gitBranch": "feature/659-mock", "permissionMode": "bypassPermissions",
         "effort": "high", "sandboxed": False, "message": {"role": "user", "content": "go"}},
        {"type": "assistant", "sessionId": SID, "cwd": work, "gitBranch": "feature/659-mock",
         "message": {"model": "claude-opus-5-5", "role": "assistant", "content": [],
                     "usage": {"input_tokens": 2, "cache_read_input_tokens": 80000, "cache_creation_input_tokens": 3000,
                               "output_tokens": 500}}},
    ]
    _write(os.path.join(proj, SID + ".jsonl"), "".join(json.dumps(r) + "\n" for r in rows))
    helper = os.path.join(proj, SID, "subagents", "agent-1.jsonl")
    _write(helper, json.dumps({"type": "assistant", "isSidechain": True}) + "\n")
    os.utime(helper, (now - 30, now - 30))
    vault = os.path.join(root, "vault")
    for n in ("main", "spare", "third"):
        _write(os.path.join(vault, "accounts", n + ".json"), "{}")
    _write(os.path.join(vault, "config.json"), json.dumps({"activeAccount": "main"}))
    _write(os.path.join(vault, "usage.json"), json.dumps({
        "spare": {"weekly": {"pct": 31, "resetsAt": (now + 2 * 86400) * 1000}, "fetchedAt": now * 1000},
        "third": {"weekly": {"pct": 88, "resetsAt": (now + 86400) * 1000}, "fetchedAt": (now - 3600) * 1000}}))
    ach = os.path.join(root, "bin", "ach")
    _write(ach, "#!/bin/sh\ncat <<'EOF'\n" + json.dumps([
        {"agent": "claude", "available": True, "window": "5h", "usedPercent": 42, "resetsAt": now + 7200},
        {"agent": "claude", "available": True, "window": "7d", "usedPercent": 56, "resetsAt": now + 3 * 86400},
        {"agent": "codex", "available": True, "window": "7d", "usedPercent": 9, "resetsAt": now + 5 * 86400},
        {"agent": "kiro", "available": False}]) + "\nEOF\n")
    os.chmod(ach, os.stat(ach).st_mode | stat.S_IXUSR)
    env = {"FLEET_CLAUDE_HOME": home, "FLEET_ACCOUNT_VAULT": vault, "FLEET_INFO_ACH": ach}
    entry = {"session_id": SID, "cli": "claude", "role": "worker"}
    return env, entry, work
