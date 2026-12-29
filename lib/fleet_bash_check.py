#!/usr/bin/env python3
"""One program for the two checks before a Bash call in a Claude lane (issue #1183): the role guard
(lib/fleet_role_guard.py, from the role's settings file) and the rm-dialog gate (lib/fleet_rm_dialog_gate.py, from the
plugin's hooks). Both stay as they are; this runs the second one in the first one's process and joins the answers.

Where: the lane's start script puts Claude's own pid in FLEET_CLAUDE_PID. Only where that pid is the hook's own parent does
the role hook run both checks, and the plugin's hook (hooks/hooks.json) start nothing. A Claude session that a lane starts
inherits the variable but has another pid, and no role hook: there the plugin's hook runs as before. The plugin's hook also
looks for this file, so a kit put back to an older version keeps both hooks.

  fleet_bash_check.py may-join SETTINGS   exit 0 when a lane with this role settings file gets FLEET_CLAUDE_PID: the file
      has the role guard on Bash, and no managed setting may keep Claude from running a settings file's hooks (then the
      plugin's hook could be the only one left). Exit 1 otherwise, also when a file can't be read.
"""
import contextlib
import glob
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

LIMIT = 10  # seconds
GIVE_UP, LOOK_AGAIN = 8.5, 0.2  # seconds
LONG = 20000  # characters of a hook call; from there each check has a process of its own, as before
PLUGIN_VARS = ("CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA")  # Claude sets both for a plugin's hook; the gate's rule D2 looks
PROFILE = "/Library/Managed Preferences/com.anthropic.claudecode.plist"  # for the machine; per person one folder down
HOOK_LIMITS = ("strictPluginOnlyCustomization", "allowManagedHooksOnly")


def joined():
    """True in a role hook of the very Claude process the lane's start script started."""
    return os.environ.get("FLEET_CLAUDE_PID") == str(os.getppid())


def _ask(check, raw):
    """(the JSON object a check prints, or {}; the error it ended on, or None)"""
    out, stdin = io.StringIO(), sys.stdin
    sys.stdin = io.StringIO(raw)
    try:
        with contextlib.redirect_stdout(out):
            check()
        return json.loads(out.getvalue() or "{}"), None
    except (Exception, SystemExit) as e:  # the other check still answers
        return {}, e
    finally:
        sys.stdin = stdin


def _gate():
    import fleet_rm_dialog_gate
    added = [name for name in PLUGIN_VARS if name not in os.environ]
    os.environ.update(dict.fromkeys(added, "set"))
    try:
        fleet_rm_dialog_gate.main(["fleet_rm_dialog_gate.py", "hook"])
    finally:
        for name in added:
            del os.environ[name]


class _Beside:
    """The gate in a process of its own beside the role check, as two hooks run. For a very long command."""

    def __init__(self, raw):
        self.out = tempfile.TemporaryFile("w+")
        with tempfile.TemporaryFile("w+") as given:
            given.write(raw)
            given.seek(0)
            self.process = subprocess.Popen(
                [sys.executable, os.path.join(os.path.dirname(os.path.realpath(__file__)), "fleet_rm_dialog_gate.py"), "hook"],
                stdin=given, stdout=self.out, stderr=subprocess.DEVNULL,
                preexec_fn=lambda: signal.alarm(LIMIT),
                env=dict(dict.fromkeys(PLUGIN_VARS, "set"), **os.environ))

    def __call__(self, wait=None):
        """The gate's refusal, or {}."""
        try:
            self.process.wait(wait)
        except subprocess.TimeoutExpired:
            return {}
        self.out.seek(0)
        return json.loads(self.out.read() or "{}")


def _gate_answer(raw):
    """(a function that gives the gate's refusal, or {}; one that ends its process)"""
    if len(raw) > LONG:
        try:
            beside = _Beside(raw)
            return beside, beside.process.kill
        except (OSError, ValueError, SystemExit):  # ask it here
            pass
    refusal, _ = _ask(_gate, raw)
    return lambda wait=None: refusal, lambda: None


def hook(role_check):
    """Run role_check and the gate on one hook call. When both refuse, the role's reason is given."""
    try:
        raw = sys.stdin.read()
    except ValueError:  # not a hook call
        return 0
    begun = time.monotonic()
    gate, stop_gate = _gate_answer(raw)
    answered = False

    def late(*_):  # the gate's answer, before the role check's
        if answered:
            return
        refusal = gate(0)
        if refusal:
            os.write(1, (json.dumps(refusal) + "\n").encode())
            os._exit(0)
        signal.setitimer(signal.ITIMER_REAL, LOOK_AGAIN)
    signal.signal(signal.SIGALRM, late)
    signal.setitimer(signal.ITIMER_REAL, max(0.01, GIVE_UP - (time.monotonic() - begun)))
    said, error = _ask(role_check, raw)
    answered = True
    signal.setitimer(signal.ITIMER_REAL, 0)
    if "hookSpecificOutput" in said:
        stop_gate()
    else:
        said.update(gate())
    if error and not said:
        raise error
    if error:  # Claude reads an answer only from a hook that ends with 0
        traceback.print_exception(type(error), error, error.__traceback__)
    if said:
        print(json.dumps(said))
    return 0


def may_join(settings):
    import fleet_claude_mesh
    with open(settings) as f:
        hooks = json.load(f).get("hooks", {}).get("PreToolUse", [])
    if not any('fleet_role_guard.py" hook' in h.get("command", "") for m in hooks
               if re.search(r"\bBash\b", m.get("matcher", "")) for h in m.get("hooks", [])):
        return False
    if "FLEET_CLAUDE_MANAGED_DIRS" not in os.environ and glob.glob(PROFILE) + glob.glob(PROFILE.replace("/com.", "/*/com.")):
        return False  # a macOS profile manages Claude: it may hold a limit
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    for path in fleet_claude_mesh.managed_files() + [os.path.join(home, "remote-settings.json")]:  # its copy of the org's
        if os.path.exists(path):
            with open(path) as f:
                doc = json.load(f)
            if any(name in doc for name in HOOK_LIMITS):
                return False
    return True


if __name__ == "__main__":
    if sys.argv[1:2] != ["may-join"] or len(sys.argv) != 3:
        sys.exit("usage: fleet_bash_check.py may-join SETTINGS")
    try:
        sys.exit(0 if may_join(sys.argv[2]) else 1)
    except (OSError, ValueError, AttributeError, TypeError):
        sys.exit(1)
