#!/usr/bin/env python3
"""Issue #662: limit_resume for codex lanes (roles.toml `limit_resume = "on"`), next to Claude's and agy's.

  stopped       codex ended its last turn on its usage limit. Two things must agree, since neither is enough alone:
                  - the rollout ($CODEX_HOME/sessions/**/rollout-*-<thread>.jsonl): the last turn row is a
                    task_complete with no last_agent_message (a turn the model never answered). Codex keeps no error
                    row in the rollout (its Error event is transient), so this alone can't say why.
                  - the pane: one of the last lines is codex's own error cell, `■ You've hit your usage limit...`
                    (the TUI draws errors with ■; a reply quoting the text starts with •, so it doesn't count).
                A credits or spend-cap stop (rate_limit_reached_type *_credits_depleted, spend_control_reached) is
                never woken: no reset brings it back, a person does.
  works again   the reset time is over (plus GRACE): the rate_limits of the token_count codex writes on the stop
                (a window at 100% used, resets_at), else the "Try again at ..." time on the error line. With neither:
                RETRY s after the stop.
  the wake      the limit_resume line, through mesh.deliver (an inbox line plus `codex queue --thread`, which starts
                the turn; nothing is typed into the pane, so a DECIDE desk on codex is woken too).
  stagger, giving up   as agy's (fleet_cli_limit.py): one codex lane at a time, GAP s apart, MAX_TRIES wakes on one
                stop, then one LIMIT-RESUME line to ROUTE.

The account dialog watcher stays Claude-only: codex 0.174 has no "this session belongs to another account" prompt on
resume (searched its TUI and resume path), so there is nothing to answer. fleet doctor says so (doctor_line).
State: the codex rows of $FLEET_STATE/limit-resume/state.json ("codexLanes", "codexLast"). Python 3.9+ stdlib only.
"""
import datetime
import glob
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

FROM = "limit-resume-codex"
TAIL = 12  # pane lines read for the error cell
# codex's error cell for a usage limit (codex-rs protocol error.rs UsageLimitReachedError, tui new_error_event). The
# apostrophe is U+2019 in codex; any one character is accepted.
LIMIT = re.compile(r"^\s*■\s*You.{1,2}ve hit your usage limit\b(?P<rest>.*)$")
TRY_AT = re.compile(r"try again at (?P<when>[A-Z][a-z]{2} \d{1,2}(?:st|nd|rd|th), \d{4} \d{1,2}:\d{2} [AP]M|"
                    r"\d{1,2}:\d{2} [AP]M)", re.I)
NO_RESET = ("credits_depleted",)
STARTS, ENDS = ("task_started", "turn_started"), ("task_complete", "turn_complete")


def _home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def rollout(sid):
    if not sid:
        return None
    fs = glob.glob(os.path.join(glob.escape(_home()), "sessions", "**", "rollout-*%s.jsonl" % glob.escape(sid)),
                   recursive=True)
    return max(fs, key=os.path.getmtime) if fs else None


def events(sid):
    """The rollout's event_msg rows: [(timestamp, payload)], oldest first; [] when there is none."""
    p = rollout(sid)
    out = []
    try:
        with open(p or "", encoding="utf-8", errors="replace") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                pl = r.get("payload") if isinstance(r, dict) else None
                if r.get("type") == "event_msg" and isinstance(pl, dict):
                    out.append((r.get("timestamp"), pl))
    except OSError:
        return []
    return out


def row_id(ts, pl):
    return "%s@%s" % (pl.get("turn_id"), ts)


def unanswered_end(ev):
    """The index of the last turn row when it is a task_complete with no agent message, else None."""
    i = next((k for k in range(len(ev) - 1, -1, -1) if ev[k][1].get("type") in STARTS + ENDS + ("turn_aborted",)),
             None)
    if i is None or ev[i][1].get("type") not in ENDS or (ev[i][1].get("last_agent_message") or "").strip():
        return None
    return i


def limit_line(screen):
    """The rest of codex's usage-limit error cell in the pane's last TAIL lines, or None."""
    lines = [ln for ln in mesh._SGR.sub("", screen or "").splitlines() if ln.strip()][-TAIL:]
    for ln in reversed(lines):
        m = LIMIT.match(ln)
        if m:
            return m.group("rest")
    return None


def try_at(rest, now):
    """Epoch of the "Try again at ..." time on the error line (local time, as codex prints it), or None."""
    m = TRY_AT.search(rest or "")
    if not m:
        return None
    w = re.sub(r"(\d)(st|nd|rd|th),", r"\1,", m.group("when"))
    try:
        if "," in w:
            t = datetime.datetime.strptime(w, "%b %d, %Y %I:%M %p")
        else:
            day = datetime.datetime.fromtimestamp(now)
            t = datetime.datetime.strptime(w, "%I:%M %p").replace(year=day.year, month=day.month, day=day.day)
    except ValueError:
        return None
    return time.mktime(t.timetuple())


def limits(ev, since):
    """(resetsAt or None, no-reset reason or None) from the rate_limits of the token_count rows after index `since`."""
    rl = next((pl.get("rate_limits") for _, pl in reversed(ev[since:])
               if pl.get("type") == "token_count" and isinstance(pl.get("rate_limits"), dict)), None)
    if not rl:
        return None, None
    kind = str(rl.get("rate_limit_reached_type") or "")
    if any(k in kind for k in NO_RESET) or rl.get("spend_control_reached") is True:
        return None, kind or "spend_control_reached"
    full = [w.get("resets_at") for w in (rl.get("primary"), rl.get("secondary"))
            if isinstance(w, dict) and (w.get("used_percent") or 0) >= 100 and w.get("resets_at")]
    return (max(full) if full else None), None


def stop_row(sid, pane, ev=None):
    """The usage-limit stop the lane sits at: {"row", "at", "resetsAt", "noReset"}, or None."""
    ev = events(sid) if ev is None else ev
    i = unanswered_end(ev)
    if i is None:
        return None
    screen = mesh._pane_text(pane)
    rest = limit_line(screen) if screen else None
    if rest is None:
        return None
    ts, pl = ev[i]
    at = to_epoch(ts) or time.time()
    start = next((k for k in range(i, -1, -1) if ev[k][1].get("type") in STARTS), 0)
    resets, no_reset = limits(ev, start)
    return {"row": row_id(ts, pl), "at": at, "resetsAt": resets or try_at(rest, at), "noReset": no_reset}


def outcome(sid, row, ev=None):
    """After the stop `row`: "ok" (a turn the model answered), "again" (another unanswered turn) or "pending"."""
    seen = False
    for ts, pl in events(sid) if ev is None else ev:
        if not seen:
            seen = pl.get("type") in ENDS and row_id(ts, pl) == row
        elif pl.get("type") in ENDS:
            return "ok" if (pl.get("last_agent_message") or "").strip() else "again"
    return "pending" if seen else "ok"


def quota_back(stop, at, secs):
    if stop.get("noReset"):
        return False, "codex says %s: no reset brings it back" % stop["noReset"]
    if stop.get("resetsAt"):
        if at >= stop["resetsAt"] + secs("GRACE"):
            return True, "the usage limit reset at %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                      time.gmtime(stop["resetsAt"]))
        return False, "the usage limit resets at %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stop["resetsAt"]))
    if at >= stop["at"] + secs("RETRY"):
        return True, "no reset time from codex; RETRY s have passed"
    return False, "no reset time from codex"


def entry_of(name):
    """(entry, sid, pane) of a live codex tmux lane in its own pane, or None."""
    e = mesh.load_roster().get(name)
    if (not isinstance(e, dict) or e.get("cli") != "codex" or e.get("transport") == "acp"
            or e.get("status", "live") != "live" or not e.get("pane") or not e.get("session_id")
            or mesh.not_own_pane(name, e)):
        return None
    return e, e["session_id"], e["pane"]


def _wake(name, entry, sid, pane, stop, text):
    res = mesh.deliver(FROM, name, text)
    if "FAILED" in res or res.startswith("queued"):
        return False, res
    return True, "codex queue"


class _Codex:
    """limit_resume's adapter for codex lanes (fleet_cli_limit.py runs the state machine)."""
    FROM, KEY, LABEL, NO_HOOK = FROM, "codex", "codex", None

    @staticmethod
    def entry_of(name):
        return entry_of(name)

    @staticmethod
    def stop_row(sid, pane):
        return stop_row(sid, pane)

    @staticmethod
    def outcome(sid, row):
        return outcome(sid, row)

    @staticmethod
    def quota_back(stop, at, secs):
        return quota_back(stop, at, secs)

    @staticmethod
    def wake(name, entry, sid, pane, stop, text):
        return _wake(name, entry, sid, pane, stop, text)


def step(name):
    """The watcher's step for one codex lane: "none" when there is nothing to do now, else what happened."""
    import fleet_cli_limit
    return fleet_cli_limit.step(_Codex, name)


def doctor_line():
    """(ok?, detail) for fleet doctor."""
    return True, ("limit_resume wakes a codex lane that stopped on its usage limit (codex queue, once the reset time "
                  "is over); the account dialog watcher stays Claude-only: codex has no account-mismatch prompt on "
                  "resume to answer")
