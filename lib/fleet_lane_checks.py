#!/usr/bin/env python3
"""The lane checks for a codex or opencode that a lane or its helper starts (issue #1127), for lib/pr-shim/codex.

  fleet_lane_checks.py codex BIN     two lines, each the value of one `-c`: the hook that runs fleet_role_guard.py
                                     `hook lane` before a shell command, and Codex's trust in that one hook
  fleet_lane_checks.py opencode      $OPENCODE_CONFIG_CONTENT with the guard's plugin added

Exit 1 with one line on stderr when the check can't be added: the shim then doesn't start the CLI.

Codex runs a hook only once it is trusted. --dangerously-bypass-hook-trust would trust every hook, a cloned repo's too,
so BIN itself is asked (app-server, hooks/list) for this hook's key and hash, and asked again whether it is trusted with
them. A Codex that changes how it does this is refused here instead of running with a hook it ignores.
Nothing is written: no Codex or OpenCode config file changes.
"""
import json
import os
import shlex
import signal
import subprocess
import sys
import threading

from fleet_browser_need import load_jsonc

HERE = os.path.dirname(os.path.realpath(__file__))
GUARD = os.path.join(HERE, "fleet_role_guard.py")
PLUGIN = "file://" + os.path.join(HERE, "fleet_lane_guard_opencode.js")
LIMIT = 30  # seconds for one answer from codex


class Refused(Exception):
    pass


def with_plugin(config):
    """An OpenCode config with the guard's plugin last, once. The other entries keep their order."""
    if not os.path.isfile(PLUGIN[len("file://"):]):
        raise Refused("the lane guard's OpenCode plugin is missing from this kit")
    plugins = config.get("plugin")
    plugins = plugins if isinstance(plugins, list) else []
    config["plugin"] = [p for p in plugins if (p[0] if isinstance(p, list) and p else p) != PLUGIN] + [PLUGIN]
    return config


def opencode():
    try:
        config = load_jsonc(os.environ.get("OPENCODE_CONFIG_CONTENT") or "{}")  # OpenCode reads comments in it
    except ValueError:
        config = None
    if not isinstance(config, dict):
        raise Refused("OPENCODE_CONFIG_CONTENT is not a JSON object")
    return [json.dumps(with_plugin(config), separators=(",", ":"))]


def listed(binary, overrides):
    """This hook as `binary` lists it: {"key", "currentHash", "trustStatus", ...}."""
    argv = [binary] + [a for o in overrides for a in ("-c", o)] + ["app-server"]
    try:
        # FLEET_RM_DIALOG_GATE: a wrapper of the user's can come back to the shim, and this question needs no checks
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             start_new_session=True, env=dict(os.environ, FLEET_RM_DIALOG_GATE="off"))
    except OSError as e:
        raise Refused("%s does not start (%s)" % (binary, e.strerror))

    def stop():  # with its children: an npm-installed codex is a launcher that starts the real one
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            p.kill()

    for sig in (signal.SIGTERM, signal.SIGHUP):  # it is in a session of its own, so it would outlive this process
        signal.signal(sig, lambda *_: sys.exit(1))
    timer = threading.Timer(LIMIT, stop)
    timer.start()
    try:
        for m in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "fleet", "version": "1"}}},
                  {"method": "initialized"}, {"id": 2, "method": "hooks/list", "params": {"cwds": [os.getcwd()]}}):
            p.stdin.write(json.dumps(m) + "\n")
        p.stdin.flush()
        for line in p.stdout:
            if not line.startswith("{"):  # a warning the CLI or a wrapper printed
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("id") == 2:
                for h in (h for d in m["result"]["data"] for h in d["hooks"]):
                    if h.get("source") == "sessionFlags" and h.get("command") == command():
                        return h
                raise Refused("codex does not list the lane guard's hook")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    finally:
        timer.cancel()
        stop()
        p.wait()
    raise Refused("codex gave no list of its hooks")


def command():
    return "python3 %s hook lane" % shlex.quote(GUARD)


def codex(binary):
    hook = 'hooks.PreToolUse=[{matcher="Bash",hooks=[{type="command",command=%s,timeout=10}]}]' % json.dumps(command())
    h = listed(binary, [hook])
    trust = "hooks.state={%s={trusted_hash=%s}}" % (json.dumps(h.get("key")), json.dumps(h.get("currentHash")))
    h = listed(binary, [hook, trust])
    if h.get("trustStatus") != "trusted" or h.get("enabled") is False:
        raise Refused("codex does not trust the lane guard's hook")
    return [hook, trust]


def main(argv):
    try:
        if len(argv) == 3 and argv[1] == "codex":
            out = codex(argv[2])
        elif argv[1:] == ["opencode"]:
            out = opencode()
        else:
            sys.stderr.write(__doc__)
            return 2
    except Refused as e:
        sys.stderr.write("fleet lane checks: %s\n" % e)
        return 1
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
