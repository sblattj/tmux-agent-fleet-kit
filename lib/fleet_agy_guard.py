#!/usr/bin/env python3
"""The kit's role guard (lib/fleet_role_guard.py) as an agy (Antigravity CLI) PreToolUse hook.

agy sends its own shape on stdin, {"toolCall": {"name": "run_command", "args": {"CommandLine": "..."}}, ...}, and wants
{"decision": "deny", "reason": "..."} back, so this file only translates; the rules and the shell reading are the guard's.

  fleet_agy_guard.py hook <role>          reads the call on stdin; prints a deny decision when the role denies it, else
                                          nothing (never "allow": that would skip agy's own checks). Exit 0. A call it
                                          can't read is denied.
  fleet_agy_guard.py hooks-json <role>    the hooks.json fleet launch writes in the lane's own agy folder
  fleet_agy_guard.py check <role>         runs the hook command of that hooks.json on a call it must deny and on one it
                                          must allow; exit 1 with a reason when either answer is wrong

agy lets a call through when a hook crashes, is missing, times out or prints something it can't read. So the hook command
ends in `|| printf <deny>`, which covers a missing python3 or guard file and a crash, and the hook denies by itself after
OWN_LIMIT seconds. Still open: a python3 that does not even start within agy's limit, and agy not loading the file.
"""
import json
import os
import shlex
import signal
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TIMEOUT = 30  # agy's limit on the hook, seconds
OWN_LIMIT = 15  # the hook's own, shorter: it answers deny while agy still listens
BROKEN = "fleet role guard could not run, so this call is denied (fix: fleet doctor install)"
# agy's tool -> the names the guard files use. The write_file/edit_file names are what agent files call the same tools.
WRITES = {"write_to_file": "Write", "write_file": "Write", "replace_file_content": "Edit",
          "multi_replace_file_content": "Edit", "edit_file": "Edit", "edit_notebook": "NotebookEdit"}
# A command that must be denied for every role but probe, and never does anything: hook input only, no shell sees it.
CHECK_DENY = "true && sh -c 'tmux kill-server'"


def roles():
    """Every role with a guard file."""
    d = os.path.join(ROOT, "roles")
    return sorted(n[:-len(".guard.json")] for n in os.listdir(d) if n.endswith(".guard.json"))


def deny(reason):
    return json.dumps({"decision": "deny", "reason": reason})


def answer(role, text):
    """agy's hook input -> the text to print ('' = no objection)."""
    call = json.loads(text)["toolCall"]
    tool, args = call["name"], call.get("args") or {}
    if not isinstance(tool, str) or not isinstance(args, dict):
        raise ValueError("unknown call shape")
    import fleet_role_guard as guard
    if not os.path.isfile(guard.guard_file(role)):
        raise ValueError("no guard file for role %s" % role)
    command = None
    if tool == "run_command":
        command = args["CommandLine"]
        if not isinstance(command, str):
            raise ValueError("CommandLine is not text")
        tool = "Bash"
    elif tool == "manage_task" and isinstance(args.get("Input"), str):
        command, tool = args["Input"], "Bash"  # text for a running task, which may be a shell
    rule = guard.decide(role, WRITES.get(tool, tool), command, args)
    if not rule:
        return ""
    where = "lib/fleet_role_guard.py" if rule.startswith("built-in:") else "roles/%s.guard.json" % role
    return deny("fleet role %s denies this (%s in %s)" % (role, rule, where))


def hook_command(role):
    return "python3 %s hook %s || printf '%%s' %s" % (
        shlex.quote(os.path.join(ROOT, "lib", "fleet_agy_guard.py")), shlex.quote(role), shlex.quote(deny(BROKEN)))


def hooks_json(role):
    return {"fleet-role-guard": {"PreToolUse": [
        {"matcher": "*", "hooks": [{"type": "command", "command": hook_command(role), "timeout": TIMEOUT}]}]}}


def check(role):
    for command, want in ((CHECK_DENY, "deny"), ("true", "")):
        call = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
        try:
            p = subprocess.run(["sh", "-c", hook_command(role)], input=call, capture_output=True, text=True, timeout=TIMEOUT)
            got = json.loads(p.stdout)["decision"] if p.stdout.strip() else ""
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
            return "the hook gave no usable answer (%s)" % type(e).__name__
        if got != want:
            return "the hook answered %r to a call it must %s" % (got or "nothing", "deny" if want else "allow")
    return None


def main(argv):
    if len(argv) != 3 or argv[1] not in ("hook", "hooks-json", "check"):
        sys.stderr.write(__doc__)
        return 2
    verb, role = argv[1:]
    if verb == "hooks-json":
        print(json.dumps(hooks_json(role), indent=2))
        return 0
    if verb == "check":
        why = check(role)
        print("FAIL %s" % why if why else "ok")
        return 1 if why else 0
    def late(*_):
        raise TimeoutError
    try:
        signal.signal(signal.SIGALRM, late)
        signal.alarm(int(os.environ.get("FLEET_AGY_GUARD_SECONDS") or OWN_LIMIT))
        out = answer(role, sys.stdin.read())
        signal.alarm(0)
    except Exception:  # any failure here would let the call through in agy, so it is a deny
        out = deny(BROKEN)
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
