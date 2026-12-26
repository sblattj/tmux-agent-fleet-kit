#!/usr/bin/env python3
"""The OpenCode goal plugin's own record of a session's goal (issue #794).

The plugin keeps one state file per session in the session's project directory:
    <directory>/.opencode/goals/state.json.sessions/<sha256(session id)>/state.json
({"version": 1, "goals": [...], "results": [...], "archives": [...]}). A goal entry in "goals" for the session is live:
active unless it carries "terminalState", "blockedReason" or "stopped" (the same rule as the plugin's own sidebar state);
a "results" entry is an ended goal: achieved when its "state" is "achieved" (seen live on 1.19.0), else stopped. OPENCODE_GOAL_STATE_PATH (in this process's env)
moves the file the way it moves the plugin's: the per-session files then sit under "<that path>.sessions".

The session title's play icon and metadata.goal are the plugin's other two marks; OpenCode 1.19 can drop both, so the
launch proof and fleet-lifecycle read this file too.

    fleet_oc_goal_state.py state DIR SID        prints active | stopped | achieved | none
    fleet_oc_goal_state.py proof PORT SID DIR   exit 0 when the session's goal is active by any of the three marks:
                                                metadata.goal.state, the title's play icon (GET /session on PORT) or
                                                this file (in the session's own directory, else DIR)
"""
import hashlib
import json
import os
import sys
import urllib.request
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ACTIVE_ICON = "▶"


def state_file(directory, sid, env=None):
    env = os.environ if env is None else env
    base = (env.get("OPENCODE_GOAL_STATE_PATH") or "").strip()
    if base:
        base = base if os.path.isabs(base) else os.path.join(directory, base)
    else:
        base = os.path.join(directory, ".opencode", "goals", "state.json")
    return os.path.join(base + ".sessions", hashlib.sha256(sid.encode()).hexdigest(), "state.json")


def file_state(directory, sid, env=None):
    """active | stopped | achieved from the plugin's state file, or None (no file, unreadable, no goal for sid)."""
    if not directory or not sid:
        return None
    try:
        with open(state_file(directory, sid, env)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for g in data.get("goals") or []:
        if isinstance(g, dict) and g.get("sessionID") == sid:
            if g.get("terminalState") == "completed":
                return "achieved"
            if g.get("terminalState") or g.get("blockedReason") or g.get("stopped"):
                return "stopped"
            return "active"
    ended = [r for r in data.get("results") or [] if isinstance(r, dict) and r.get("sessionID") == sid]
    if ended:  # the last result is the latest goal; the plugin writes "state" (achieved, blocked, ...) there
        r = ended[-1]
        return "achieved" if r.get("state") == "achieved" or r.get("terminalState") == "completed" else "stopped"
    return None


def session(port, sid):
    """The session object from the lane's server: the /session list (as the proof always read it), else /session/<id>."""
    for path in ("/session", "/session/" + sid):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%s%s" % (port, path), timeout=3) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            continue
        for s in data if isinstance(data, list) else [data]:
            if isinstance(s, dict) and s.get("id") == sid:
                return s
    return None


def proof(port, sid, directory):
    s = session(port, sid) or {}
    meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
    if ((meta.get("goal") or {}) if isinstance(meta.get("goal"), dict) else {}).get("state") == "active":
        return True
    if isinstance(s.get("title"), str) and s["title"].startswith(ACTIVE_ICON):
        return True
    own = s.get("directory") if isinstance(s.get("directory"), str) else ""
    return any(file_state(d, sid) == "active" for d in dict.fromkeys(x for x in (own, directory) if x))


def main(argv):
    if len(argv) == 3 and argv[0] == "state":
        print(file_state(argv[1], argv[2]) or "none")
        return 0
    if len(argv) == 4 and argv[0] == "proof":
        return 0 if proof(argv[1], argv[2], argv[3]) else 1
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
