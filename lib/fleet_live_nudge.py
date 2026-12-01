#!/usr/bin/env python3
"""fleet watch live-nudge: keep WATCH on the live call across resumes (issue #134).

A Claude Code Monitor dies with its session (a resume, an account swap) and stops by itself after 60 minutes, so a
WATCH desk that relies on one alone misses calls. Two pieces close that gap; neither needs an LLM:

  fleet watch live-nudge hook     WATCH's SessionStart hook (startup, resume; roles/watch.claude.json). Prints the
                                  "arm the live-call watch now" context for the session, naming the newest live
                                  transcript when one is fresh, and runs `ensure`. Never fails loud.
  fleet watch live-nudge ensure   start `run` in a window of its own tmux session (`<fleet session>-bg`) unless
                                  one already runs
  fleet watch live-nudge run [--once] [--poll S]
                                  poll the live transcript glob; a new file (not announced before, modified within
                                  FRESH seconds) sends WATCH one LIVE-CALL message through the mesh (inbox + wake)
  fleet watch live-nudge status   the glob, the target, the pid and the announced files

Config: $FLEET_LIVE_GLOB, else "glob" in $FLEET_STATE/live-nudge.json, else ~/Recordings/.live/*.jsonl (where
`whosaid live` writes). Target: $FLEET_LIVE_TO, else "to" in that file, else WATCH. FRESH: $FLEET_LIVE_FRESH_SECS
(default 900), so a restart neither re-fires on old calls nor misses one in progress.
State: $FLEET_STATE/live-nudge/{seen.json, run.pid, run.lock}; log lines go to the mesh log.
While WATCH is stopped or parked (an account swap in progress) a new file stays pending and is announced once WATCH
is live again: the watcher never reopens a desk. Python 3.8+ stdlib only.
"""
import argparse
import fcntl
import glob
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("fleet_mesh", os.path.join(HERE, "fleet_mesh.py"))
mesh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mesh)

FROM = "live-nudge"
DEFAULT_GLOB = "~/Recordings/.live/*.jsonl"
FRESH = 900
POLL = 5
ARM = ("[fleet] WATCH session %s: arm the live-call watch now, before anything else. Follow the newest live transcript"
       " (your live-call Monitor, `whosaid live follow --agent --cursor-file <f>`), and re-arm it whenever it ends (a"
       " Monitor stops after 60 minutes, and a resume does not bring it back). The kit's live-nudge watcher also"
       " messages you (LIVE-CALL) when a new live transcript appears.")


def _cfg():
    p = os.path.join(mesh.state_dir(), "live-nudge.json")
    try:
        with open(p) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def live_glob():
    return os.path.expanduser(os.environ.get("FLEET_LIVE_GLOB") or _cfg().get("glob") or DEFAULT_GLOB)


def target():
    return mesh._check_name(os.environ.get("FLEET_LIVE_TO") or _cfg().get("to") or "WATCH")


def fresh_secs():
    try:
        return float(os.environ.get("FLEET_LIVE_FRESH_SECS") or FRESH)
    except ValueError:
        return FRESH


def _dir():
    d = os.path.join(mesh.state_dir(), "live-nudge")
    os.makedirs(d, exist_ok=True)
    return d


def _seen_path():
    return os.path.join(_dir(), "seen.json")


def load_seen():
    try:
        with open(_seen_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def fresh_files(now=None):
    """[(mtime, path)] of live transcripts modified within FRESH seconds, oldest first."""
    now = time.time() if now is None else now
    out = []
    for p in glob.glob(live_glob()):
        try:
            m = os.path.getmtime(p)
        except OSError:
            continue
        if os.path.isfile(p) and now - m <= fresh_secs():
            out.append((m, p))
    return sorted(out)


def target_live(to):
    """True when the roster row is live and tmux lists its pane (never reopen a stopped or parked desk)."""
    e = mesh.load_roster().get(to) or {}
    if e.get("status") not in (None, "", "live") or not e.get("pane"):
        return False
    out = mesh._tmux_out("list-panes", "-a", "-F", "#{pane_id}")
    return out is not None and e["pane"] in out.split()


def scan(now=None):
    """One pass. Returns a list of (path, result) for files announced this pass ('pending' rows when WATCH is down)."""
    to = target()
    seen = load_seen()
    globbed = set(glob.glob(live_glob()))
    gone = [p for p in seen if p not in globbed]
    for p in gone:
        del seen[p]
    new = [(m, p) for m, p in fresh_files(now) if p not in seen]
    done = []
    if new and not target_live(to):
        done = [(p, "pending: %s is not live" % to) for _, p in new]
        new = []
    for m, p in new:
        msg = ("LIVE-CALL new live transcript: %s. Arm the live-call watch on it now (your first standing duty):"
               " follow it with your live-call Monitor until the call ends." % p)
        res = mesh.deliver(FROM, to, msg)
        seen[p] = mesh.now()
        mesh.log("live-nudge: %s -> %s: %s" % (os.path.basename(p), to, res.split("\n")[0][:160]))
        done.append((p, res))
    if new or gone:
        mesh._atomic_write(_seen_path(), json.dumps(seen, indent=2, sort_keys=True) + "\n")
    return done


def run(once=False, poll=POLL):
    lk = open(os.path.join(_dir(), "run.lock"), "a+")
    try:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("live-nudge: another watcher already runs (pid %s)" % _pid())
        return 0
    mesh._atomic_write(os.path.join(_dir(), "run.pid"), "%d\n" % os.getpid())
    print("live-nudge: watching %s for %s" % (live_glob(), target()))
    sys.stdout.flush()
    while True:
        try:
            for p, res in scan():
                print("%s %s: %s" % (mesh.now(), os.path.basename(p), res.split("\n")[0][:160]))
                sys.stdout.flush()
        except Exception as e:  # a bad file or a roster race must not end the watcher
            mesh.log("live-nudge: scan failed: %s" % e)
        if once:
            return 0
        time.sleep(poll)


def _pid():
    try:
        with open(os.path.join(_dir(), "run.pid")) as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def running():
    """True when some process holds the run lock."""
    try:
        lk = open(os.path.join(_dir(), "run.lock"), "a+")
    except OSError:
        return False
    try:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    lk.close()
    return False


def bg_session():
    """The watcher's own tmux session on the fleet's server: `<fleet session>-bg`, so the fleet session's windows,
    indices and `fleet cleanup` scan never see it, and it outlives any desk process (a resume, an account swap)."""
    return (os.environ.get("FLEET_TMUX_SESSION") or "fleet") + "-bg"


def ensure():
    """Start `run` in a detached tmux window of bg_session() unless one already runs. Returns a status line."""
    if running():
        return "live-nudge: already running (pid %s)" % _pid()
    bg = bg_session()
    env = "FLEET_STATE=%s" % shlex.quote(mesh.state_dir())
    for k in ("FLEET_LIVE_GLOB", "FLEET_LIVE_TO", "FLEET_LIVE_FRESH_SECS", "FLEET_TMUX_SOCKET", "FLEET_TMUX_SESSION"):
        if os.environ.get(k):
            env += " %s=%s" % (k, shlex.quote(os.environ[k]))
    cmd = "env %s %s %s run" % (env, shlex.quote(sys.executable), shlex.quote(os.path.abspath(__file__)))
    if mesh._run(mesh._tmux_argv("has-session", "-t", "=" + bg))[0]:
        argv = ("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=%s:" % bg, "-n", "live-nudge", cmd)
    else:
        argv = ("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", bg, "-n", "live-nudge", cmd)
    pane = (mesh._tmux_out(*argv) or "").strip()
    if not pane:
        return "live-nudge: could not start its tmux window in session %s" % bg
    return "live-nudge: started in tmux session %s (pane %s)" % (bg, pane)


def hook(stdin_text):
    try:
        src = (json.loads(stdin_text or "{}") or {}).get("source") or "start"
    except ValueError:
        src = "start"
    text = ARM % src
    try:
        files = fresh_files()
        if files:
            text += " Newest live transcript: %s." % files[-1][1]
        text += " (%s)" % ensure()
    except Exception as e:
        text += " (live-nudge watcher not checked: %s)" % e
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet watch live-nudge", description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd")
    r = sp.add_parser("run")
    r.add_argument("--once", action="store_true")
    r.add_argument("--poll", type=float, default=POLL)
    sp.add_parser("ensure")
    sp.add_parser("hook")
    sp.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return run(a.once, a.poll)
    if a.cmd == "ensure":
        print(ensure())
        return 0
    if a.cmd == "hook":
        try:
            print(hook(sys.stdin.read() if not sys.stdin.isatty() else ""))
        except Exception:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": ARM % "start"}}))
        return 0
    if a.cmd == "status":
        print("glob %s\nto %s\nrunning %s (pid %s)" % (live_glob(), target(), running(), _pid()))
        for p, at in sorted(load_seen().items()):
            print("announced %s %s" % (at, p))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
