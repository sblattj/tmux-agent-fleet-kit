"""The new data of the burn pane (refs #644, design 5): read-only collectors on top of `fleet burn`.

  collect(now, state_dir, report=None) -> {lane: {...}, "_fleet": {...}}

Per lane and desk (any value the kit cannot know is None):
  projected_rest, projected_low, projected_high  {in, cacheWrite, cacheRead, out} tokens the goal still uses; the kinds
      are never summed. The rest is fleet burn's own estimate; the band (low, high) is new:
        phases basis: this lane's own cost per finished phase (tokens between the done[] times of its phases), the
          cheapest and the dearest phase times the phases left, stretched to hold the rest. Needs 2 timed phases.
        median basis: p25 and p75 of the same finished lanes the median comes from.
      projection_basis says which, in words.
  wait_age_s   seconds since the lane went into GOAL WAIT (its goal-wait marker, valid only while the goal file is not
      newer than it, as `fleet lane-view` checks), else since its oldest open call's `at`. None when it waits on no one.
  waits        the open calls behind it: [{id, on, question, age_s}].
  so_far_total the lane's all-sessions total (fleet burn's total). A desk's is its current session since it started
      (so_far_since); a desk on a CLI fleet can't read is None.
"_fleet":
  so_far_total / so_far_lanes_unknown  sum of every row's so_far_total, and how many rows had none (a lower bound).
  claude_weekly_share_left  percent 0-100 from the latest Claude reading: $FLEET_STATE/claude-limits.json (or
      $FLEET_BURN_LIMITS) and the claude rows of burn-weekly.jsonl. None when there is none for the current week.
      Claude Code gives the share only to the status line command; pipe its JSON into
      `fleet burn weekly record --account claude` to save both.
  reset_at  ISO time of that reading's weekly reset.
  tokens_per_percent  out tokens of every Claude transcript since the week began, over the percent used. Transcripts
      are a floor and other machines on the account are not seen, so it runs low; a Claude account switched in mid-week
      counts both accounts' tokens over one account's percent, so it runs high (and fits_before_reset leans to yes).
      The week is rescanned at most every 10 minutes (about 7 s on a busy box; 0.6 s for a cached call).
  rest_out  the out tokens the live Claude lanes still need (lanes with no estimate are left out: a lower bound).
  fits_before_reset  rest_out <= tokens_per_percent * share left. None when any of them is unknown or under 1% is used.
No model call, nothing written, tokens only.
"""
import contextlib
import math
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_burn as burn  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

KINDS = burn.KINDS
OPEN = ("open", "pending", "asked")
MIN_TIMED_PHASES = 2
MIN_USED_PERCENT = 1.0
_TPP = {}  # (reset, 10-minute slot) -> tokens per percent: a --watch loop rescans the week at most every 10 minutes


@contextlib.contextmanager
def _state(state_dir):
    old = os.environ.get("FLEET_STATE")
    os.environ["FLEET_STATE"] = state_dir
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("FLEET_STATE", None)
        else:
            os.environ["FLEET_STATE"] = old


def _kinds(f):
    return {k: max(0, round(f(k))) for k in KINDS}


def _quartiles(xs):
    xs = sorted(xs)
    if len(xs) == 1:
        return xs[0], xs[0]
    q = statistics.quantiles(xs, n=4, method="inclusive")
    return q[0], q[2]


# ---------------------------------------------------------------- projection band

def _phase_ids(g):
    return [str(p["id"]) for p in g.get("phases") or [] if isinstance(p, dict) and p.get("id")]


def _phase_times(g, ids):
    """phase id -> the first time a done[] entry closed it (same keys fleet burn's estimate() matches)."""
    out = {}
    for x in g.get("done") or []:
        if not isinstance(x, dict):
            continue
        at = to_epoch(x.get("at"))
        for key in ("phase", "step", "id"):
            v = x.get(key)
            if isinstance(v, str) and v in ids and at:
                out[v] = min(out.get(v, at), at)
    return out


def _lane_events(cl, name, owner, heads):
    """Claude events of one lane, all its sessions: the roster's, its side runs', and transcripts named for it."""
    if not heads:
        heads.update({sid: cl.head_name(p) for p, sid, helper, mt, _ in cl.files if not helper and sid not in owner})
        heads.setdefault(None, None)  # read once per collect(), even when no file is unowned
    sids = {s for s, n in owner.items() if n == name} | {s for s, n in heads.items() if s and n == name}
    cl.scan(lambda p, sid, helper, mt: sid in sids)
    return [e for e in cl.msgs.values() if e.sid in sids]


def phase_band(rest, g, events):
    """(low, high, why) from this lane's own cost per finished phase; low/high None with the reason when it can't."""
    ids = _phase_ids(g)
    times = _phase_times(g, ids)
    start = to_epoch(g.get("createdAt"))
    marks = sorted(t for t in times.values() if t > start)
    if not start or len(marks) < MIN_TIMED_PHASES:
        return None, None, "no band: fewer than %d phases with a done time" % MIN_TIMED_PHASES
    done = {x.get(k) for x in g.get("done") or [] if isinstance(x, dict) for k in ("phase", "step", "id")
            if isinstance(x.get(k), str)}
    left = len(ids) - sum(1 for i in ids if i in done)  # as fleet burn's estimate() counts them, timed or not
    edges = [start] + marks
    costs = [burn.add([e for e in events if a < e.ts <= b]) for a, b in zip(edges, edges[1:])]
    low = _kinds(lambda k: min(min(c[k] for c in costs) * left, rest[k]))
    high = _kinds(lambda k: max(max(c[k] for c in costs) * left, rest[k]))
    return low, high, "band: its cheapest and dearest of %d timed phases, times %d left" % (len(costs), left)


def median_band(row, finished):
    more = [f for f in finished if f["out"] > row["total"]["out"]]
    if len(more) < burn.MIN_FINISHED:
        return None, None, "no band"
    qs = {k: _quartiles([max(0, f[k] - row["total"][k]) for f in more]) for k in KINDS}
    return _kinds(lambda k: qs[k][0]), _kinds(lambda k: qs[k][1]), "band: p25 to p75 of the same %d lanes" % len(more)


def projection(row, entry, finished, events_of):
    est = row.get("estimate") or {}
    rest, basis = est.get("tokens"), est.get("basis")
    out = {"projected_rest": rest, "projected_low": None, "projected_high": None, "projection_basis": basis}
    if not isinstance(rest, dict):
        return out
    if str(basis).startswith("median of"):
        low, high, why = median_band(row, finished)
    elif row.get("cli", "claude") != "claude":
        low, high, why = None, None, "no band: per-phase use is read for Claude lanes only"
    else:
        g = burn._json(entry.get("goalFile")) if entry.get("goalFile") else {}
        low, high, why = phase_band(rest, g, events_of(row["name"]))
    out.update(projected_low=low, projected_high=high, projection_basis="%s; %s" % (basis, why))
    return out


# ---------------------------------------------------------------- waits

def waits(name, entry, state_dir, now):
    """(wait_age_s, [open calls with ages]) for one lane."""
    path = entry.get("goalFile")
    marker = burn._json(os.path.join(state_dir, "goal-wait", name + ".json"))
    if marker.get("lane") != name:
        marker = {}
    path = path or marker.get("goal")
    g = burn._json(path) if isinstance(path, str) and path else {}
    calls = g.get("openCalls", g.get("openForHuman"))
    calls = [c for c in calls if isinstance(c, dict) and str(c.get("status", "")).lower() in OPEN] \
        if isinstance(calls, list) else []
    rows = []
    for c in calls:
        at = to_epoch(c.get("at"))
        rows.append({"id": c.get("id"), "on": c.get("on") or c.get("to"), "question": c.get("question"),
                     "age_s": max(0, round(now - at)) if at else None})
    age = None
    at = to_epoch(marker.get("at"))
    if at and isinstance(marker.get("goal"), str):
        try:
            fresh = os.path.samefile(path, marker["goal"]) and os.path.getmtime(path) <= float(marker["goalMtime"]) + 1
        except (OSError, TypeError, ValueError, KeyError):
            fresh = False
        if fresh and math.isfinite(at):
            age = max(0, round(now - at))
    if age is None:
        ages = [r["age_s"] for r in rows if r["age_s"] is not None]
        age = max(ages) if ages else None
    return age, rows


# ---------------------------------------------------------------- weekly share

def claude_reading(state_dir, now):
    """(at, used, resets) of the latest Claude weekly reading whose reset is still ahead, else None."""
    samples = []
    s = burn.claude_limit_sample()
    if s:
        samples.append(s)
    for r in mesh._parse_lines(os.path.join(state_dir, "burn-weekly.jsonl")):
        if isinstance(r, dict) and r.get("account") == "claude":
            s = burn.limit_sample(r.get("at"), r.get("usedPercent"), r.get("resetsAt"))
            if s:
                samples.append(s)
    live = [s for s in samples if s[2] > now and s[2] - burn.WEEK <= s[0] <= now]
    return max(live) if live else None


def tokens_per_percent(cl, reading, now):
    at, used, resets = reading
    if used < MIN_USED_PERCENT:
        return None
    key = (resets, int(now // 600))
    if key not in _TPP:
        start = resets - burn.WEEK
        cl.scan(lambda p, sid, helper, mt: mt >= start)
        out = sum(e.v[3] for e in cl.msgs.values() if start <= e.ts <= at)
        _TPP.clear()
        _TPP[key] = round(out / used) if out else None
    return _TPP[key]


# ---------------------------------------------------------------- collect

def collect(now, state_dir, report=None):
    with _state(state_dir):
        return _collect(now, state_dir, report)


def _collect(now, state_dir, report):
    d = report if report is not None else burn.report(now)
    roster, sides, owner, side_sids, cx_sids = burn.usage_scope()
    cl = burn.Claude(now)
    finished = [r["total"] for r in d.get("lanes", []) if r.get("total") and r.get("state") == "parked"
                and (roster.get(r["name"]) or {}).get("goalState") == "achieved"]
    out, so_far, unknown, heads = {}, dict.fromkeys(KINDS, 0), 0, {}

    for r in d.get("lanes", []):
        entry = roster.get(r["name"]) or {}
        x = projection(r, entry, finished, lambda n: _lane_events(cl, n, owner, heads))
        x["wait_age_s"], x["waits"] = waits(r["name"], entry, state_dir, now)
        x["so_far_total"] = r.get("total")
        out[r["name"]] = x

    for r in d.get("desks", []):
        entry = roster.get(r["name"]) or {}
        x = {"projected_rest": None, "projected_low": None, "projected_high": None,
             "projection_basis": "a desk has no goal", "so_far_total": None, "so_far_since": None}
        x["wait_age_s"], x["waits"] = waits(r["name"], entry, state_dir, now)
        sid = entry.get("session_id")
        if r.get("cli", "claude") == "claude" and sid:
            cl.scan(lambda p, s, helper, mt: s == sid)
            evs = [e for e in cl.msgs.values() if e.sid == sid]
            if evs:
                x["so_far_total"] = burn.add(evs)
                x["so_far_since"] = burn.iso(min(e.ts for e in evs))
        out[r["name"]] = x

    for x in out.values():
        t = x["so_far_total"]
        if isinstance(t, dict):
            so_far = {k: so_far[k] + t.get(k, 0) for k in KINDS}
        else:
            unknown += 1

    fleet = {"so_far_total": so_far, "so_far_lanes_unknown": unknown, "claude_weekly_share_left": None,
             "reset_at": None, "tokens_per_percent": None, "rest_out": None, "fits_before_reset": None,
             "fits_basis": "no Claude weekly reading for this week; pipe the status line JSON into "
                           "`fleet burn weekly record --account claude`"}
    rest = [out[r["name"]]["projected_rest"]["out"] for r in d.get("lanes", [])
            if r.get("cli", "claude") == "claude" and r.get("state") != "parked"
            and isinstance(out[r["name"]]["projected_rest"], dict)]
    fleet["rest_out"] = sum(rest) if rest else None
    reading = claude_reading(state_dir, now)
    if reading:
        at, used, resets = reading
        left = max(0.0, 100.0 - used)
        tpp = tokens_per_percent(cl, reading, now)
        fleet.update(claude_weekly_share_left=round(left, 1), reset_at=burn.iso(resets), tokens_per_percent=tpp)
        if tpp is None:
            fleet["fits_basis"] = "under %g%% used this week, or no Claude out tokens since the week began" \
                                  % MIN_USED_PERCENT
        elif fleet["rest_out"] is None:
            fleet["fits_basis"] = "no live Claude lane has an estimate"
        else:
            fleet["fits_before_reset"] = fleet["rest_out"] <= tpp * left
            fleet["fits_basis"] = ("rest of %d Claude lanes %d out vs %g%% left at %d out per %% (out since the week "
                                   "began over %% used; transcripts are a floor)" % (len(rest), fleet["rest_out"],
                                                                                    left, tpp))
    out["_fleet"] = fleet
    return out


if __name__ == "__main__":
    import json
    import time

    print(json.dumps(collect(to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time(), mesh.state_dir()), indent=1))
