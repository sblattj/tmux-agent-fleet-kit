#!/usr/bin/env python3
"""Issue #662: agy's account quota, read from agy itself, and the agy lane that stopped on it.

agy (Antigravity CLI 1.5.x) publishes its quota with `agy usage --json`: groups of models (such as Gemini Models, Claude and
GPT models), each with a weekly and a 5-hour bucket that carry `remaining_fraction` (0 to 1) and `reset_time` (ISO). agy
leaves either out when it does not know it, so the kit keeps that unknown (None, `?`), never 0. An API-key login has no
account quota (agy usage exits 2); the kit then says so (fleet doctor, fleet desks up) instead of showing nothing.

  read(max_age)   the latest reading, from $FLEET_STATE/agy-usage/latest.json when it is under max_age s old, else one
                  `agy usage --json` (no model call, a TIMEOUT s bound). Each changed weekly reading is also one row of
                  burn-weekly.jsonl (account agy-<group>), so `fleet burn weekly` can follow the week.
  accounts(now)   the weekly rows of `fleet burn` (account agy-<group>), only where the roster has an agy lane or desk
  step(name)      the limit_resume watcher's row for an agy lane (roles.toml `limit_resume = "on"`):
    stopped       the last step of its transcript (brain/<conversation>/.system_generated/logs/transcript*.jsonl) is agy's
                  quota error: an error step whose text says the quota or usage limit was hit. agy ends the turn on it
                  at once, at its own idle prompt, so there is no dialog to close. The screen never decides it.
    works again   every bucket of the stopped model's group that agy reports has quota left again, read after the stop,
                  or its reset time (plus GRACE) has passed. With no reading at all: RETRY s after the stop.
    the wake      the limit_resume line, typed into agy's empty, quiet input box (mesh.type_wake, agy's blocking screens
                  checked first). A pane that never gets typed keys (DECIDE) gets an inbox line, and ROUTE is told once:
                  agy has no hook that starts that turn by itself.
    stagger, giving up   as Claude's (fleet_cli_limit.py, shared with codex): one agy lane at a time, GAP s apart,
                  MAX_TRIES wakes on one stop, then one LIMIT-RESUME line to ROUTE.
  python3 fleet_agy_quota.py read [--json] [--fresh] | desks-warn CLI

Env: FLEET_AGY_BIN (the agy to run; a FLEET_AGY_HOME away from ~/.gemini without it runs none, since agy reads
~/.gemini), FLEET_AGY_USAGE_TIMEOUT (s, default 10), FLEET_AGY_USAGE_MAX_AGE (s, default 300).
State: $FLEET_STATE/agy-usage/latest.json, and the agy rows of $FLEET_STATE/limit-resume/state.json ("agyLanes", "agyLast").
Python 3.9+ stdlib only.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

FROM = "limit-resume-agy"
TIMEOUT, MAX_AGE, STEP_AGE = 10.0, 300.0, 60.0
# agy's own words for a turn that ended on quota (agy 1.5.x changelog: "You have exhausted your quota on this model.",
# "5-hour usage limit reached", weekly quota errors stop the turn at once). A prepaid or spend-cap stop is not here: no
# reset brings that back, a person does.
QUOTA = re.compile(r"exhausted your quota|usage limit reached|weekly (?:usage )?limit|quota (?:exceeded|exhausted)|"
                   r"QUOTA_EXCEEDED|RESOURCE_EXHAUSTED", re.I)
NO_QUOTA = "agy has no account quota for this login (an API-key login: agy usage exits 2)"


# ---------------------------------------------------------------- the reading

def agy_bin():
    """(path or None, why none)."""
    b = os.environ.get("FLEET_AGY_BIN")
    if b:
        return (b, None) if os.access(b, os.X_OK) else (None, "FLEET_AGY_BIN is not an executable file")
    ah = os.environ.get("FLEET_AGY_HOME")
    if ah and os.path.realpath(ah) != os.path.realpath(os.path.join(os.path.expanduser("~"), ".gemini")):
        return None, "FLEET_AGY_HOME points away from ~/.gemini and FLEET_AGY_BIN is unset (agy usage reads ~/.gemini)"
    b = shutil.which("agy")
    return (b, None) if b else (None, "no agy on PATH")


def _frac(v):
    return round(v * 100, 1) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1 else None


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower().replace(" models", "")).strip("-")
    return ("agy-" + s)[:32].rstrip("-") if s else "agy"


def parse(doc, at):
    """`agy usage --json` -> {"at", "groups": [{"name", "account", "buckets": [{"id", "window", "leftPercent",
    "resetsAt"}]}]}, or None when it holds no groups. leftPercent and resetsAt are None when agy leaves them out."""
    data = ((doc.get("command") or {}).get("data") or {}) if isinstance(doc, dict) else {}
    groups = []
    for g in data.get("groups") or []:
        if not isinstance(g, dict) or not isinstance(g.get("name"), str):
            continue
        bs = []
        for b in g.get("buckets") or []:
            if isinstance(b, dict):
                r = to_epoch(b.get("reset_time")) if isinstance(b.get("reset_time"), str) else 0
                bs.append({"id": b.get("id"), "window": b.get("window"),
                           "leftPercent": _frac(b.get("remaining_fraction")), "resetsAt": r or None})
        groups.append({"name": g["name"], "account": slug(g["name"]), "buckets": bs})
    return {"at": at, "groups": groups} if groups else None


def _run():
    """(reading or None, why)."""
    b, why = agy_bin()
    if not b:
        return None, why
    try:
        p = subprocess.run([b, "usage", "--json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True,
                           timeout=mesh._env_float("FLEET_AGY_USAGE_TIMEOUT", TIMEOUT))
    except subprocess.TimeoutExpired:
        return None, "agy usage gave no answer in %gs" % mesh._env_float("FLEET_AGY_USAGE_TIMEOUT", TIMEOUT)
    except OSError as e:
        return None, "agy usage did not run: %s" % e.strerror
    if p.returncode == 2:
        return None, NO_QUOTA
    try:
        doc = json.loads(p.stdout)
    except ValueError:
        doc = None
    if p.returncode or not isinstance(doc, dict) or doc.get("status", "SUCCESS") != "SUCCESS":
        said = next((ln.strip() for ln in (p.stderr or "").splitlines() if ln.strip()), "")[:160]
        return None, "agy usage failed (exit %d%s)" % (p.returncode, ": " + said if said else "")
    r = parse(doc, time.time())
    return (r, None) if r else (None, "agy usage shows no quota groups")


def _path():
    return os.path.join(mesh.state_dir(), "agy-usage", "latest.json")


def _weekly(reading):
    """{account: (at, used, resets)} of each group's weekly bucket with a known share and reset."""
    out = {}
    for g in (reading or {}).get("groups", []):
        for b in g["buckets"]:
            if b["window"] == "weekly" and b["leftPercent"] is not None and b["resetsAt"]:
                out[g["account"]] = (reading["at"], round(100 - b["leftPercent"], 1), b["resetsAt"])
    return out


def _history(before, now):
    """One burn-weekly.jsonl row per weekly bucket whose share or reset changed since the last saved reading."""
    old = {k: v[1:] for k, v in _weekly(before).items()}
    for acct, s in sorted(_weekly(now).items()):
        if old.get(acct) != s[1:]:
            mesh._append_line(os.path.join(mesh.state_dir(), "burn-weekly.jsonl"), json.dumps(
                {"at": _iso(s[0]), "usedPercent": s[1], "remainingPercent": round(max(0, 100 - s[1]), 1),
                 "resetsAt": _iso(s[2]), "account": acct}))


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def cached():
    try:
        with open(_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("at"), (int, float)) else None
    except (OSError, ValueError):
        return None


def read(max_age=None):
    """{"at", "reading" (or None), "why" (or None)}. max_age 0 always runs agy usage."""
    max_age = mesh._env_float("FLEET_AGY_USAGE_MAX_AGE", MAX_AGE) if max_age is None else max_age
    c = cached()
    if c and time.time() - c["at"] < max_age:
        return c
    reading, why = _run()
    d = {"at": time.time(), "reading": reading, "why": why}
    try:
        os.makedirs(os.path.dirname(_path()), exist_ok=True)
        mesh._atomic_write(_path(), json.dumps(d, sort_keys=True) + "\n")
        if reading:
            last = next((x for x in [c] if x and x.get("reading")), None) or {}
            _history(last.get("reading"), reading)
    except OSError:
        pass
    return d


def in_use():
    return any(isinstance(e, dict) and e.get("cli") == "agy" for e in mesh.load_roster().values())


# ---------------------------------------------------------------- fleet burn, fleet burn weekly

def accounts(now, pace):
    """fleet burn's weekly rows for agy: {account: row}, {} with no agy lane or desk. `pace` is fleet_burn.pace."""
    if not in_use():
        return {}
    d = read()
    if not d.get("reading"):
        return {"agy": {"usedPercent": None, "why": d.get("why") or "no reading"}}
    out = {}
    for g in d["reading"]["groups"]:
        week = next((b for b in g["buckets"] if b["window"] == "weekly"), None)
        five = next((b for b in g["buckets"] if b["window"] == "5h"), None)
        at = d["reading"]["at"]
        if not week or week["leftPercent"] is None:
            row = {"usedPercent": None, "why": "agy gives no weekly share for this group"}
        elif week["resetsAt"]:
            row = pace(round(100 - week["leftPercent"], 1), at, week["resetsAt"], now)
        else:  # an untouched week: agy shows the share but no reset time
            row = {"usedPercent": round(100 - week["leftPercent"], 1), "readAt": _iso(at), "resetsAt": None,
                   "atReset": None, "lasts": None, "basis": "agy gives no reset time for this week yet"}
        row["fiveHourLeftPercent"] = five["leftPercent"] if five else None
        out[g["account"]] = row
    return out


def weekly_samples():
    """{account: [(at, used, resets)]} from the latest reading, for fleet burn weekly (the history is in the store)."""
    if not in_use():
        return {}
    return {k: [v] for k, v in _weekly(read().get("reading")).items()}


# ---------------------------------------------------------------- the transcript

def transcript(sid):
    if not sid or not re.match(r"^[0-9a-f-]{36}$", sid):
        return None
    home = os.environ.get("FLEET_AGY_HOME") or os.path.join(os.path.expanduser("~"), ".gemini")
    d = os.path.join(home, "antigravity-cli", "brain", sid, ".system_generated", "logs")
    for n in ("transcript_full.jsonl", "transcript.jsonl"):
        if os.path.isfile(os.path.join(d, n)):
            return os.path.join(d, n)
    return None


def rows(sid):
    p = transcript(sid)
    out = []
    try:
        with open(p, errors="replace") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except (OSError, TypeError):
        pass
    return out


def quota_error(r):
    if r.get("type") != "ERROR_MESSAGE" and r.get("status") != "ERROR":
        return False
    return bool(QUOTA.search("%s %s" % (r.get("content") or "", r.get("error") or "")))


def row_id(r):
    return "%s@%s" % (r.get("step_index"), r.get("created_at"))


def stop_row(sid, rs=None):
    """The quota stop the conversation sits at: {"row", "at", "model"}, or None. Only the last step counts."""
    rs = rows(sid) if rs is None else rs
    if not rs or not quota_error(rs[-1]):
        return None
    model = next((r.get("model") for r in reversed(rs) if r.get("type") == "PLANNER_RESPONSE" and r.get("model")), None)
    return {"row": row_id(rs[-1]), "at": to_epoch(rs[-1].get("created_at")) or time.time(), "model": model}


def outcome(sid, row, rs=None):
    """After the stop `row`: "ok" (the model answered), "again" (another quota stop) or "pending"."""
    seen = False
    for r in rows(sid) if rs is None else rs:
        if not seen:
            seen = row_id(r) == row
        elif r.get("type") == "PLANNER_RESPONSE" and r.get("status") == "DONE":
            return "ok"
        elif quota_error(r):
            return "again"
    return "pending" if seen else "ok"


def group_of(model, groups):
    """The reading's group for an agy model id (gemini-4-carbon-high), or None when it can't be told."""
    m = (model or "").lower()
    key = "gemini" if m.startswith("gemini") else "claude" if m.startswith(("claude", "gpt")) else None
    hits = [g for g in groups if key and key in g["name"].lower()]
    return hits[0] if len(hits) == 1 else None


def quota_back(stop, at, secs):
    """(True, why) once the stopped model's quota is back, else (False, why). Reads agy again when the reading is older
    than the stop."""
    d = read(STEP_AGE)
    if d.get("at", 0) <= stop["at"]:
        d = read(0)
    reading = d.get("reading")
    if not reading:
        if at >= stop["at"] + secs("RETRY"):
            return True, "no quota reading (%s); RETRY s have passed" % d.get("why")
        return False, "no quota reading (%s)" % d.get("why")
    g = group_of(stop["model"], reading["groups"])
    groups = [g] if g else reading["groups"]
    for grp in groups:
        for b in grp["buckets"]:
            if b["leftPercent"] is not None and b["leftPercent"] <= 0 and not (
                    b["resetsAt"] and at >= b["resetsAt"] + secs("GRACE")):
                return False, "%s %s: no quota left until %s" % (grp["name"], b["window"],
                                                                 _iso(b["resetsAt"]) if b["resetsAt"] else "unknown")
    return True, "quota left again in %s" % ", ".join(x["name"] for x in groups)


# ---------------------------------------------------------------- the watcher's row

def entry_of(name):
    """(entry, sid, pane) of a live agy tmux lane in its own pane, or None."""
    e = mesh.load_roster().get(name)
    if (not isinstance(e, dict) or e.get("cli") != "agy" or e.get("transport") == "acp"
            or e.get("status", "live") != "live" or not e.get("pane") or not e.get("session_id")
            or mesh.not_own_pane(name, e)):
        return None
    return e, e["session_id"], e["pane"]


def _wake(name, entry, sid, pane, stop, text):
    """(True | False | None = can't take it now, detail)."""
    if mesh.no_type(entry):
        mesh.deliver(FROM, name, text)
        return True, "inbox line (this pane never gets typed keys)"
    screen = mesh._pane_text(pane)
    if screen is None:
        return None, "could not read the pane"
    hit = mesh.agy_blocking_screen(screen)
    if hit:
        return None, "agy shows a %r screen" % hit

    def still():
        s = stop_row(sid)
        return bool(s) and s["row"] == stop["row"]
    ok, why = mesh.type_wake(pane, text, "agy", still)
    if ok is None and "in flight" in why:
        return False, why
    return ok, why


class _Agy:
    """limit_resume's adapter for agy lanes (fleet_cli_limit.py runs the state machine)."""
    FROM, KEY, LABEL = FROM, "agy", "agy"
    NO_HOOK = ("agy's quota is back (%s), but agy has no hook that starts a turn in a pane that never gets typed keys: "
               "it has an inbox line, and its next typed key goes on")

    @staticmethod
    def entry_of(name):
        return entry_of(name)

    @staticmethod
    def stop_row(sid, pane):
        return stop_row(sid)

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
    """The watcher's step for one agy lane: "none" when there is nothing to do now, else what happened."""
    import fleet_cli_limit
    return fleet_cli_limit.step(_Agy, name)


# ---------------------------------------------------------------- doctor, desks up

def doctor_line():
    """(ok?, detail) for fleet doctor."""
    d = read()
    if d.get("reading"):
        g = d["reading"]["groups"]
        return True, "agy usage reads %d model group(s): %s" % (len(g), ", ".join(x["name"] for x in g))
    return False, ("agy shows no quota data (%s): fleet burn shows the agy account as unknown, and limit_resume wakes "
                   "an agy lane that stopped on its quota only RETRY s after the stop" % d.get("why"))


def desks_warn(cli):
    """WARN lines for fleet desks up on agy desks: what limit_resume can't do there."""
    import fleet_roles
    if cli != "agy" or fleet_roles.resolve("limit_resume")[0] != "on":
        return []
    out = ["WARN agy DECIDE: limit_resume can leave it only an inbox line after a quota stop; agy has no hook that "
           "starts its turn, so the next key typed there goes on"]
    ok, why = doctor_line()
    if not ok:
        out.append("WARN " + why)
    return out


def main(argv):
    if argv[:1] == ["read"]:
        d = read(0 if "--fresh" in argv else None)
        if "--json" in argv:
            print(json.dumps(d, indent=1, sort_keys=True))
        elif d.get("reading"):
            for g in d["reading"]["groups"]:
                for b in g["buckets"]:
                    print("%s %s: %s left, resets %s" % (g["account"], b["window"],
                                                         "?" if b["leftPercent"] is None else "%g%%" % b["leftPercent"],
                                                         _iso(b["resetsAt"]) if b["resetsAt"] else "?"))
        else:
            print("agy quota: unknown (%s)" % d.get("why"))
        return 0
    if argv[:1] == ["desks-warn"] and len(argv) == 2:
        for ln in desks_warn(argv[1]):
            print(ln)
        return 0
    print(__doc__.split("\n\n")[0], file=sys.stderr)
    print("usage: fleet_agy_quota.py read [--json] [--fresh] | desks-warn CLI", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
