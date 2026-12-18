"""Kiro's plan reading for the info pane's view 5 (issue #743, follow-up to #686).

#686 gave the kiro row the credits its lanes used (fleet_burn.kiro_credits) but no limit, left or reset: kiro-cli keeps
no limit in its local data. The one source is kiro-cli's own `/usage`, which asks the Kiro service and prints

  Estimated Usage | resets on 2027-01-01 | <PLAN NAME>
  Credits (1234.5 of 2000 covered in plan), 61.7%

So, like Claude's status-line reading (claude-limits.json), a recorder saves the reading and the pane only reads the
file. The pane never runs kiro-cli.

  fleet burn kiro record [--if-older SECS] [--stdin] [--force] [--json]
      run `kiro-cli chat --v2 --no-interactive /usage` (FLEET_KIRO_BIN picks the binary) with a time limit, parse it and
      save $FLEET_STATE/kiro-usage.json (FLEET_KIRO_USAGE overrides the path). --stdin parses /usage text piped in
      instead. --if-older skips the run while the last check is younger than SECS. With no Kiro lane on the roster
      (live or parked) and no Kiro role in roles.toml it does nothing, and while `fleet auto off kiro-usage` it does
      nothing unless --force. The schedule's kiro-usage job runs it every 15 minutes.

Why --v2 and never the default engine: kiro-cli 3.x's default V3 engine sends a non-interactive `/usage` to the model
as a prompt (a real model turn); V2 runs it as a command with no model turn. Output that does not parse is never retried
on another engine: the reading stays as it was and the run exits 1 with the reason, so the schedule tells ROUTE after
three in a row.

A missing kiro-cli or a kiro-cli that is not logged in is a state, not a failure: the file records `no kiro` or
`no login`, the run exits 0 (the schedule pages nobody) and the row says so. A login is AUTH's to fix.

Issue #911: a check that fails (a timeout, a nonzero exit that is not a login message, output with no Credits line)
still exits 1, and it also records state `failed` with a fixed word in `why` (timeout, exit, no credits line) and, for
an exit, the number in `exitCode`, so view 5 names the failure instead of a bare `no reading`. With `fleet auto off
kiro-usage` and a Kiro user the run records state `off`. Both keep the last good reading.

The child runs from $FLEET_STATE/kiro-usage-run, a dir with no AGENTS.md or .kiro, without KIRO_API_KEY (as every
kiro-cli child the kit starts). kiro-cli keeps a session pair (<id>.json naming the cwd, <id>.jsonl) for each one-shot
chat; the recorder removes only the pairs that appeared during its own run, name its run dir and have no turns.

The file is numbers and fixed words only: {at, used, plan, percent, resetsAt} from the last good reading, plus
{checkedAt, state} from the last check (state ok, no login, no kiro, failed or off), plus {why, exitCode} for a failed
one. No plan name, account, org or error text.
Python 3.9+ stdlib only.
"""
import argparse
import calendar
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

TIMEOUT = 60
AUTO = "kiro-usage"  # the `fleet auto` switch
ARGV = ("chat", "--v2", "--no-interactive", "/usage")
READING_KEYS = ("at", "used", "plan", "percent", "resetsAt")
STATES = ("ok", "no login", "no kiro", "failed", "off")
FAILED_WHY = ("timeout", "exit", "no credits line")  # issue #911: fixed words only, never kiro-cli's text
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
CREDITS = re.compile(r"Credits\s*\(\s*([\d,]+(?:\.\d+)?)\s+of\s+([\d,]+(?:\.\d+)?)\s+covered in plan\s*\)"
                     r"(?:\s*,\s*([\d.]+)\s*%)?", re.I)
RESETS = re.compile(r"resets on\s+(\d{4}-\d{2}-\d{2})", re.I)
NO_LOGIN = re.compile(r"not logged in|kiro-cli login", re.I)


def path():
    if os.environ.get("FLEET_KIRO_USAGE"):
        return os.environ["FLEET_KIRO_USAGE"]
    import fleet_mesh as mesh
    return os.path.join(mesh.state_dir(), "kiro-usage.json")


def run_dir():
    import fleet_mesh as mesh
    return os.path.join(mesh.state_dir(), "kiro-usage-run")


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _epoch(s):
    try:
        from fleet_probe import to_epoch
        return to_epoch(s) or None
    except Exception:
        return None


def _f(s):
    return float(s.replace(",", ""))


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def parse(text, at):
    """The reading in /usage TEXT read at AT (epoch seconds): {at, used, plan, percent, resetsAt}, or None."""
    t = ANSI.sub("", text or "")
    m = CREDITS.search(t)
    if not m:
        return None
    used, plan = _f(m.group(1)), _f(m.group(2))
    if plan <= 0 or used < 0:
        return None
    pct = float(m.group(3)) if m.group(3) else round(100.0 * used / plan, 1)
    r = RESETS.search(t)
    resets = None
    if r:
        try:
            resets = _iso(calendar.timegm(time.strptime(r.group(1), "%Y-%m-%d")))
        except ValueError:
            resets = None
    return {"at": _iso(at), "used": used, "plan": plan, "percent": pct, "resetsAt": resets}


def load_raw():
    """The saved file as a dict (possibly a state with no reading), or None."""
    try:
        with open(path()) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def reading(got):
    """GOT's reading when it holds a usable one (numbers used and plan, plan above 0), else None."""
    if isinstance(got, dict) and _num(got.get("used")) and _num(got.get("plan")) and got["plan"] > 0:
        return got
    return None


def load():
    """The saved reading, or None."""
    return reading(load_raw())


def save(d):
    p = path()
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    tmp = "%s.%d.tmp" % (p, os.getpid())
    with open(tmp, "w") as f:
        json.dump(d, f, sort_keys=True)
    os.replace(tmp, p)


def _record_state(state, now, **extra):
    """Keep the last good reading's numbers and stamp this check's state (EXTRA: a failed check's why and exitCode)."""
    before = reading(load_raw()) or {}
    d = {k: before[k] for k in READING_KEYS if k in before}
    d.update(checkedAt=_iso(now), state=state, **extra)
    save(d)


def _sessions_dir():
    return os.path.join(os.environ.get("KIRO_HOME") or os.path.join(os.path.expanduser("~"), ".kiro"),
                        "sessions", "cli")


def _session_files():
    try:
        return set(os.listdir(_sessions_dir()))
    except OSError:
        return set()


def prune_sessions(before, cwd):
    """Remove the session pairs kiro-cli left during this run: new <id>.json files whose cwd is CWD and whose <id>.jsonl
    is missing or empty. Never a file that was there before, another cwd's, or one with a turn in it. Returns the count."""
    d, gone, want = _sessions_dir(), 0, os.path.realpath(cwd)
    for name in sorted(_session_files() - set(before)):
        if not name.endswith(".json"):
            continue
        meta, turns = os.path.join(d, name), os.path.join(d, name[:-5] + ".jsonl")
        try:
            with open(meta) as f:
                got = json.load(f)
            if not isinstance(got, dict) or not isinstance(got.get("cwd"), str):
                continue
            if os.path.realpath(got["cwd"]) != want:
                continue
            if os.path.exists(turns) and os.path.getsize(turns) > 0:
                continue
            os.remove(meta)
            if os.path.exists(turns):
                os.remove(turns)
            gone += 1
        except (OSError, ValueError):
            continue
    return gone


def run_usage(timeout=TIMEOUT):
    """(text, state, why, failed): `/usage` on kiro-cli's V2 engine, never the default (V3 sends it to the model).
    state is "no kiro" or "no login" for those two cases; on any other failure why is the message and failed the
    fixed words the file keeps ({"why": "timeout"} or {"why": "exit", "exitCode": N})."""
    exe = os.environ.get("FLEET_KIRO_BIN") or "kiro-cli"
    env = dict(os.environ, NO_COLOR="1", TERM="dumb")
    env.pop("KIRO_API_KEY", None)  # as bin/fleet and fleet_kiro_compact do for every kiro-cli child
    cwd = run_dir()
    os.makedirs(cwd, exist_ok=True)
    before = _session_files()
    try:
        p = subprocess.run([exe] + list(ARGV), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, env=env, cwd=cwd)
    except FileNotFoundError:
        return None, "no kiro", None, None
    except PermissionError:
        return None, "no kiro", None, None
    except subprocess.TimeoutExpired:
        prune_sessions(before, cwd)
        return None, None, "/usage took over %ds" % timeout, {"why": "timeout"}
    prune_sessions(before, cwd)
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0:
        if NO_LOGIN.search(ANSI.sub("", out)):
            return None, "no login", None, None
        return None, None, "/usage exited %d" % p.returncode, {"why": "exit", "exitCode": p.returncode}
    return out, None, None, None


def used_by_kiro():
    """True when a roster lane (live or parked) or a roles.toml role runs Kiro."""
    import fleet_mesh as mesh
    import fleet_usage_subs as subs
    try:
        roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
    except Exception:
        roster = {}
    return any(d["cli"] == "kiro" for d in subs.depends(roster))


def record(now, if_older=None, stdin=False, timeout=TIMEOUT, force=False):
    """(code, message). Saves the reading on success; a state for no kiro, no login, off or a failed check (#911)."""
    if not stdin:
        if not used_by_kiro():
            return 0, "skipped: no Kiro lane or role"
        if not force:
            import fleet_auto
            if not fleet_auto.is_on(AUTO):
                _record_state("off", now)  # issue #911: view 5 says the job is off, not a bare no reading
                return 0, fleet_auto.why_skipped(AUTO, "kiro usage record")
        got = load_raw() or {}
        checked = _epoch(got.get("checkedAt")) if got.get("state") != "off" else None  # an off stamp is no check
        last = max(checked or 0, _epoch(got.get("at")) or 0)
        if if_older is not None and last and 0 <= now - last < if_older:
            return 0, "skipped: last check is %ds old" % (now - last)
    if stdin:
        text, state, why, failed = sys.stdin.read(), None, None, None
    else:
        text, state, why, failed = run_usage(timeout)
    if state:
        _record_state(state, now)
        return 0, "%s: recorded for the info pane%s" % (
            state, ", AUTH fixes a login (fleet auth ask)" if state == "no login" else "")
    if why:
        if failed:
            _record_state("failed", now, **failed)
        return 1, "no reading: " + why
    r = parse(text, now)
    if r is None:
        if not stdin:
            _record_state("failed", now, why="no credits line")
        return 1, "no reading: /usage printed no 'Credits (USED of PLAN covered in plan)' line"
    r.update(checkedAt=_iso(now), state="ok")
    save(r)
    return 0, "saved: %g of %g credits (%g%%), resets %s" % (r["used"], r["plan"], r["percent"],
                                                           r["resetsAt"] or "?")


def main(argv, now):
    ap = argparse.ArgumentParser(prog="fleet burn kiro record",
                                 description="Save Kiro's plan reading from `kiro-cli chat --v2 --no-interactive "
                                             "/usage` for the info pane (no model call).")
    ap.add_argument("--if-older", type=int, metavar="SECS", help="skip while the last check is younger than SECS")
    ap.add_argument("--stdin", action="store_true", help="parse /usage text from stdin instead of running kiro-cli")
    ap.add_argument("--force", action="store_true", help="run even while `fleet auto off kiro-usage`")
    ap.add_argument("--timeout", type=int, default=TIMEOUT)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    code, msg = record(now, a.if_older, a.stdin, a.timeout, a.force)
    if a.json:
        print(json.dumps({"ok": code == 0, "message": msg, "saved": load_raw()}, sort_keys=True))
    else:
        print(msg, file=sys.stdout if code == 0 else sys.stderr)
    return code
