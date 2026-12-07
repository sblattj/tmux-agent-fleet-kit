#!/usr/bin/env python3
"""The hold `fleet restart` puts on every automatic reopen (issue #404).

While the fleet's tmux server is being replaced, nothing else may bring a lane or desk up: a message delivered to a
desk whose pane is gone reopens that desk, which starts the new server from the wrong process and takes pane ids that
old roster rows still name. $FLEET_STATE/restart-hold.json says a restart is on:

    {"owner": {"pid", "start"}, "token", "since", "expiresAt", "stage", "socket"}

The owner moves expiresAt on (HOLD_SECS ahead, every BEAT_SECS). If it dies the hold ends by itself at expiresAt, so at
most HOLD_SECS later; until then a rerun of `fleet restart` takes it over. A missing, broken or expired file holds
nothing. FLEET_RESTART_TOKEN equal to the file's token lets the restart's own `fleet restore` through; a reopen for a
message never uses it (bin/fleet passes --no-token).

Enforced in bin/fleet (launch, reopen, restore, desks up|on|restart) and where a pane is made (lib/fleet_tmux_pane.sh,
fleet_mesh.tmux_new_pane, the two ACP window openers), so a reopen that was already under way can't start a server.

Python 3.8+ stdlib only. CLI: check [--no-token] (exit 1 and the reason on stdout when held) | tick (lines for `fleet tick`)
"""
import datetime
import json
import os
import subprocess
import sys
import time

HOLD_SECS = 600
BEAT_SECS = 20
UNFINISHED_SECS = 24 * 3600  # an older unfinished restart is forgotten: tick stops naming it and a rerun starts over


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def hold_path():
    return os.path.join(state_dir(), "restart-hold.json")


def run_path():
    return os.path.join(state_dir(), "restart.json")


def read_json(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, doc):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def pid_start(pid):
    """The start time ps gives for pid, '' when it is not running. One pid can be reused; pid plus start can't."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True, timeout=15,
                             env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return ""
    return " ".join(out.split())


def same_start(a, b):
    """Two lstart texts of one process. Linux works it out from the boot time, so it can move by a second."""
    if a == b:
        return bool(a)
    try:
        f = "%a %b %d %H:%M:%S %Y"
        return abs((datetime.datetime.strptime(a, f) - datetime.datetime.strptime(b, f)).total_seconds()) <= 2
    except (TypeError, ValueError):
        return False


def runs(proc):
    """Is this {"pid", "start"} still the same running process?"""
    return bool(isinstance(proc, dict) and proc.get("pid")) and same_start(pid_start(proc["pid"]), proc.get("start"))


def active(now=None):
    """The hold file's content while it holds, else None."""
    d = read_json(hold_path())
    now = time.time() if now is None else now
    # a clock set back must not make it last longer than it could have
    return d if d.get("token") and now < num(d.get("expiresAt")) <= now + HOLD_SECS + 60 else None


def reason(token=True, now=None):
    """Why a lane or desk must not be brought up right now, or None. token=False: the restart's own token is no pass."""
    d = active(now)
    if not d or (token and os.environ.get("FLEET_RESTART_TOKEN") == d["token"]):
        return None
    return "fleet restart is running (stage %s): no lane or desk is started until it is done" % (d.get("stage") or "?")


def clock(t):
    return time.strftime("%H:%M:%S", time.localtime(num(t)))


def tick_lines(now=None):
    """`fleet tick`: a restart that is running, or one that stopped halfway. [] when there is nothing to say."""
    now = time.time() if now is None else now
    d, run = active(now), read_json(run_path())
    if d and runs(d.get("owner")):
        return ["RESTART running (pid %s, stage %s): messages wait in the inboxes, no lane or desk is started until it is done"
                % (d["owner"]["pid"], d.get("stage"))]
    again = "run fleet restart again from a plain terminal, it goes on from there"
    if d:
        return ["WARN fleet restart stopped halfway (stage %s, its process is gone): lane starts are held until %s at the "
                "latest; %s" % (d.get("stage"), clock(d["expiresAt"]), again)]
    if run and not run.get("finishedAt") and 0 <= now - num(run.get("since")) < UNFINISHED_SECS:
        return ["WARN the fleet restart of %s did not finish (stage %s): %s" % (clock(run["since"]), run.get("stage"), again)]
    return []


def main(argv):
    if argv[:1] == ["check"]:
        why = reason(token="--no-token" not in argv)
        if why:
            print(why)
        return 1 if why else 0
    if argv == ["tick"]:
        for ln in tick_lines():
            print(ln)
        return 0
    print("usage: fleet_restart_hold.py check [--no-token] | tick", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
