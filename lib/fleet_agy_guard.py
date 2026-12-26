#!/usr/bin/env python3
"""The kit's role guard (lib/fleet_role_guard.py) as an agy (Antigravity CLI) PreToolUse hook.

agy sends its own shape on stdin, {"toolCall": {"name": "run_command", "args": {"CommandLine": "..."}}, ...}, and wants
{"decision": "deny", "reason": "..."} back, so this file only translates; the rules and the shell reading are the guard's.

  fleet_agy_guard.py hook <role>          reads the call on stdin; prints a deny decision when the role denies it, else
                                          nothing (never "allow": that would skip agy's own checks). Exit 0. A call it
                                          can't read is denied.
  fleet_agy_guard.py hooks-json <role>    the hooks.json fleet launch writes in the lane's own agy folder
  fleet_agy_guard.py check <role>         runs the hook command of that hooks.json on a call it must deny and on one it
                                          must allow, and that the role's own guard file denies its first rule; exit 1 with a reason
                                          when an answer is wrong

agy lets a call through when a hook crashes, is missing, times out or prints something it can't read. So the hook command
ends in `|| printf <deny>`, which covers a missing python3 or guard file and a crash, and the hook denies by itself after
OWN_LIMIT seconds. Still open: a python3 that does not even start within agy's limit, and agy not loading the file.
"""
import json
import os
import re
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

# An escape sequence with its parameters (CSI, OSC, SS3, then the short ones; 7-bit or C1), and any control character but tab and line feed.
SEQUENCE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d]*(?:\x07|\x1b\\|\x9c)"
                      r"|(?:\x1bO|\x8f)[A-Za-z]|\x1b[ -/]*[0-~]")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def readings(text):
    """The text as sent, then with control characters as line breaks: each one alone, with an escape sequence as one break,
    and with the sequences left out. A call is denied when any reading is, so this only ever adds a denial."""
    out = [text]
    for t in (CONTROL.sub("\n", t) for t in (text, SEQUENCE.sub("\n", text), SEQUENCE.sub("", text))):
        if t not in out:
            out.append(t)
    return out


def roles():
    """Every role with a guard file."""
    d = os.path.join(ROOT, "roles")
    return sorted(n[:-len(".guard.json")] for n in os.listdir(d) if n.endswith(".guard.json"))


def deny(reason):
    return json.dumps({"decision": "deny", "reason": reason})


class Late(BaseException):
    """The time limit. Not an OSError like TimeoutError: a file reader would take that for a missing file and go on."""


def own_rules(guard, role):
    """The role's deny rules. Raises when the file is missing, damaged or empty or a rule can't be read: never "no rules"."""
    with open(guard.guard_file(role), encoding="utf-8") as f:
        rules = json.load(f)["deny"]
    if not isinstance(rules, list) or not rules or not all(isinstance(r, str) and guard.RULE.match(r.strip()) for r in rules):
        raise ValueError("no deny rules for role %s" % role)
    return rules


def answer(role, text):
    """agy's hook input -> the text to print ('' = no objection)."""
    call = json.loads(text)["toolCall"]
    tool, args = call["name"], call.get("args") or {}
    if not isinstance(tool, str) or not isinstance(args, dict):
        raise ValueError("unknown call shape")
    import fleet_role_guard as guard
    rules = own_rules(guard, role)
    guard.load_rules = lambda _role: rules  # its own reader takes a damaged file for "no rules"
    command = None
    if tool == "run_command":
        command = args["CommandLine"]
        if not isinstance(command, str):
            raise ValueError("CommandLine is not text")
        tool = "Bash"
    elif tool == "manage_task" and args.get("Input") is not None:
        if not isinstance(args["Input"], str):
            raise ValueError("Input is not text")
        command, tool = args["Input"], "Bash"  # text for a running task, which may be a shell
    elif tool == "call_mcp_tool":  # {ServerName, ToolName, Arguments}: under the name Claude gives the same call
        tool, args = "mcp__%s__%s" % (args["ServerName"], args["ToolName"]), args.get("Arguments") or {}
        if isinstance(args, str):
            args = json.loads(args)
        if not isinstance(args, dict):
            raise ValueError("Arguments is not an object")
    tool = WRITES.get(tool, tool)
    rule = next((r for c in ([None] if command is None else readings(command)) for r in [guard.decide(role, tool, c, args)] if r), None)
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


def first_rule_call(role):
    """A call the first rule of the role's own guard file must deny."""
    import fleet_role_guard as guard
    rule = guard.RULE.match(own_rules(guard, role)[0].strip())
    if rule.group(1) == "Bash":
        return {"name": "run_command", "args": {"CommandLine": re.sub(r":?\*$", "", rule.group(2) or "true")}}
    return {"name": next(k for k, v in WRITES.items() if v == rule.group(1)), "args": {}}


def check(role):
    try:
        own = first_rule_call(role)
    except Exception as e:
        return "roles/%s.guard.json can't be used (%s)" % (role, type(e).__name__)
    run = lambda c: {"name": "run_command", "args": {"CommandLine": c}}
    for tool_call, want in ((run(CHECK_DENY), "deny"), (own, "deny"), (run("true"), "")):
        call = json.dumps({"toolCall": tool_call})
        try:
            p = subprocess.run(["sh", "-c", hook_command(role)], input=call, capture_output=True, text=True, timeout=TIMEOUT)
            got = json.loads(p.stdout)["decision"] if p.stdout.strip() else ""
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
            return "the hook gave no usable answer (%s)" % type(e).__name__
        if got != want:
            return "the hook answered %r to a call it must %s" % (got or "nothing", "deny" if want else "allow")
    return None


def lane_hook_fault(path, role):
    """Why a live lane's hooks.json does not guard that role, or None. A script in another checkout of the kit is fine."""
    try:
        with open(path) as f:
            d = json.load(f)
        entry = d["fleet-role-guard"]["PreToolUse"][0]
        command, limit = entry["hooks"][0]["command"], float(entry["hooks"][0]["timeout"])
        script, verb, own = shlex.split(command)[1:4]
        if os.path.basename(script) != "fleet_agy_guard.py" or verb != "hook":
            raise ValueError
    except FileNotFoundError:
        return "started without the hook, so only agy's own deny rules hold there"
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError):
        return "its hook file can't be read, so only agy's own deny rules hold there"
    if own != role:
        return "its hook guards the role %s, not %s" % (own, role)
    if entry.get("matcher") != "*" or "|| printf" not in command or not limit > OWN_LIMIT:
        return "its hook does not cover every call, or lets one through when it breaks"
    if not os.path.isfile(script):
        return "its hook names a script that is gone, so every call there is refused"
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
        raise Late
    try:
        signal.signal(signal.SIGALRM, late)
        signal.alarm(max(1, min(OWN_LIMIT, int(os.environ.get("FLEET_AGY_GUARD_SECONDS") or OWN_LIMIT))))
        out = answer(role, sys.stdin.buffer.read().decode("utf-8", "replace"))
        signal.alarm(0)
    except (Exception, Late):  # any failure here would let the call through in agy, so it is a deny
        out = deny(BROKEN)
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
