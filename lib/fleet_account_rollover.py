#!/usr/bin/env python3
"""fleet account-rollover (issue #862): move the whole fleet to the next Claude account before the active one hits its
limit, in order, so no turn is cut and nobody races the limit dialog.

  fleet account-rollover status [--json]                        the setting, the phase, the holds, the last outcomes
  fleet account-rollover plan [--at N] [--usage-file F] [--json] dry run: the reading, the target, the preconditions and
                                                                the ordered per-lane plan; swaps, presses and writes nothing
  fleet account-rollover run [--once]                           one step now (what the tick hook runs; ROUTE or the human)

Setting, roles.toml top level:
  account_rollover = "off"     off (kit default) | dry-run (log the plan once per episode, tell ROUTE, act on nothing) | on
  account_rollover_at = 98     percent (50..100) of the active account's limit that starts a rollover
  Changing to dry-run or off during a rollover ends it; a login already swapped stays swapped.

Driven by `fleet tick` and the schedule's tick-hooks job (lib/fleet_tick_hooks.py, under its hooks lock). One step per
run; the state is a small machine in $FLEET_STATE/account-rollover/state.json:

  idle    read `macsub usage --json` (at most every READ_EVERY s; FLEET_MACSUB names the binary). The active account's
          share is the larger of its weekly percent and its 5-hour session percent (a session past its reset counts 0).
          A reading must be fresh (FLEET_ROLLOVER_STALE, default 900 s), newer than the last swap, and the dwell since
          the last swap (FLEET_ROLLOVER_DWELL, default 1800 s) must be over; otherwise nothing happens. At or past the
          threshold: pick the target (below), check the preconditions, then go to drain (dry-run: log and tell ROUTE once).
  drain   wait for a moment when no live Claude lane or desk has an open turn, so the swap cuts no turn. Bounded by
          FLEET_ROLLOVER_DRAIN (default 600 s), and cut short once the share reaches HARD (99.5): the swap then goes ahead
          and account-dialog's "nothing was sent" path covers a lane caught in a turn.
  swap    `macsub refresh TARGET` first (a plain token refresh: a failure goes to AUTH with `fleet auth ask`, no swap),
          then `macsub swap TARGET` with CDP_BASE pointed at a closed port, so macsub's auto-login can never drive a
          browser, and a timeout. Checked with a new reading: the target must be the active account.
  moving  the login is machine-wide, so a lane moves when it gets past Claude's account dialog. The account-dialog
          watcher holds that dialog (holds()) for every lane the rollover has not reached yet. The rollover takes the
          groups in order: idle workers, busy workers (each at its next idle point), the other desks, ROUTE, DECIDE last;
          a group starts once the ones before it are through; a lane whose dialog waits for a background command holds
          back only itself. Each lane gets fleet_account_dialog.handle() with the
          account_dialog mode, so Copy, Continue or a fresh start do exactly what that setting does (Copy forks a new
          session id the roster follows; an active goal is set again). A lane with no dialog and no refused turn is
          released and moves on its next turn. Bounded by FLEET_ROLLOVER_MOVE (default 1800 s): then every hold is lifted.
  done    one summary to ROUTE; the next rollover needs a new reading past the threshold after the dwell.

Target: a vaulted account other than the active one whose share is under the threshold and that has at least MIN_LEFT
percent of its week left; of those the one whose week resets soonest (weekly allowance is use-it-or-lose-it), then the
one with the most left. The kit never runs `macsub swap --best`: near its reset macsub's rule keeps the active account.

Preconditions: macsub installed, account_dialog not off (the lanes need it to get past Claude's account dialog). A
WARN, not a stop: macsub's own watcher is on (it can swap at its own point, often before the threshold).

Unread accounts: `macsub usage --json` exits 2, with the whole list, when any one account could not be read live (its
entry carries `error`, and cached numbers if macsub has some); such a reading is used. That account's numbers are
dropped: it is never a target and never counts as empty or full, and neither is one with no numbers or numbers older
than the stale bound. With no numbers for the active account nothing starts, and a drain waits for them (up to its bound).
A reading with a passing failure in it is reused for a minute only. A target whose token did not refresh is left out
until it reads live again, then tried after the others for a day. `run` takes the tick's hooks lock. An expired sign-in (invalid_grant, or a
401 from the usage endpoint) or a target whose token does not refresh is one `fleet auth ask` per account (asked.json),
asked again only after that account worked in between; dry-run asks nothing. Any other exit code, or output that is not
the whole JSON, is a failed read (read.json keeps why until a read works).

Per-lane outcomes: one JSON row each in $FLEET_STATE/account-rollover/lanes.jsonl ({at, episode, lane, group, result}).
Account names come from the vault; e-mail addresses are never kept, printed or logged. Python 3.9+ stdlib only.
"""
import argparse
import fcntl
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
import fleet_roles  # noqa: E402

FROM = "account-rollover"
MODES = ("off", "dry-run", "on")
DEFAULT_AT = 98
HARD = 99.5
MIN_LEFT = 10
READ_EVERY = 300
READ_RETRY = 60  # a reading with a passing failure in it is read again after this
TIMEOUT = 30
SWAP_TIMEOUT = 120
CLOSED_PORT = "http://127.0.0.1:9"  # the discard port: nothing listens, so a browser login fails at once
GROUPS = ("idle workers", "busy workers", "desks", "ROUTE", "DECIDE")
DESK_ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "listen", "outbox", "inbox")


def _env_secs(name, default):
    try:
        v = float(os.environ.get(name) or "")
        return v if v >= 0 else default
    except ValueError:
        return default


def drain_secs():
    return _env_secs("FLEET_ROLLOVER_DRAIN", 600)


def move_secs():
    return _env_secs("FLEET_ROLLOVER_MOVE", 1800)


def dwell_secs():
    return _env_secs("FLEET_ROLLOVER_DWELL", 1800)


def stale_secs():
    return _env_secs("FLEET_ROLLOVER_STALE", 900)


def now():
    return float(os.environ.get("FLEET_NOW") or time.time())


def _state_dir():
    d = os.path.join(os.environ.get("FLEET_STATE") or os.path.join(os.path.expanduser("~"), ".local", "state", "fleet"),
                     "account-rollover")
    os.makedirs(d, exist_ok=True)
    return d


def _read_json(path, default):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path, doc):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def load_state():
    return _read_json(os.path.join(_state_dir(), "state.json"), {})


def save_state(st):
    _write_json(os.path.join(_state_dir(), "state.json"), st)


def _append(name, row):
    with open(os.path.join(_state_dir(), name), "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _mesh_log(msg):
    try:
        import fleet_mesh
        fleet_mesh.log("%s: %s" % (FROM, msg))
    except Exception:  # noqa: BLE001  a log line never breaks a step
        pass


# ---- settings --------------------------------------------------------------------------------------------------

def settings():
    """(mode, threshold). A roles.toml that fails its check gives the kit defaults (off)."""
    try:
        s = fleet_roles.load(warn=False)[0]
    except Exception:  # noqa: BLE001
        return "off", DEFAULT_AT
    m = s.get("account_rollover", "off")
    at = s.get("account_rollover_at", DEFAULT_AT)
    return (m if m in MODES else "off"), at


def account_dialog_mode():
    try:
        return fleet_roles.load(warn=False)[0].get("account_dialog", "off")
    except Exception:  # noqa: BLE001
        return "off"


# ---- macsub ----------------------------------------------------------------------------------------------------

def macsub_bin():
    return os.environ.get("FLEET_MACSUB") or shutil.which("macsub")


def _macsub(args, timeout=TIMEOUT, env=None):
    """(rc, stdout). rc 127 with no macsub, 124 on timeout. The child gets its own process group."""
    exe = macsub_bin()
    if not exe:
        return 127, ""
    try:
        p = subprocess.Popen([exe] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True, start_new_session=True,
                             env=dict(os.environ, NO_COLOR="1", **(env or {})))
    except OSError:
        return 127, ""
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
        p.communicate()
        return 124, ""


SIGNIN_GONE = re.compile(r"invalid_grant|usage request failed \(HTTP 401\)")
BAD = {"expired": "its sign-in expired", "unread": "macsub could not read its usage"}


def _pct(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def normalize(doc, t):
    """macsub's `usage --json` as {active, at, accounts: {name: {weekly, session, used, left, resets, fetched}}}, or None.
    E-mail addresses are dropped here."""
    if not isinstance(doc, dict) or not isinstance(doc.get("accounts"), list):
        return None
    out = {"active": None, "at": t, "accounts": {}}
    for a in doc["accounts"]:
        if not isinstance(a, dict) or not isinstance(a.get("name"), str):
            continue
        u = a.get("usage") if isinstance(a.get("usage"), dict) else {}
        w = u.get("weekly") if isinstance(u.get("weekly"), dict) else {}
        s = u.get("session") if isinstance(u.get("session"), dict) else {}
        weekly = _pct(w.get("pct"))
        resets = (_pct(w.get("resetsAt")) or 0) / 1000.0
        session = _pct(s.get("pct"))
        err = a.get("error") if isinstance(a.get("error"), str) else ""
        bad = None
        if err or a.get("cached") is True:  # macsub's error text may name an address: only its class is kept
            bad = "expired" if SIGNIN_GONE.search(err) else "unread"
            weekly, session, resets = None, None, 0.0
        if session is not None and (_pct(s.get("resetsAt")) or 0) / 1000.0 <= t:
            session = 0.0  # its 5 hours are over
        if weekly is not None and resets and resets <= t:
            weekly = 0.0  # a new week
        used = None if weekly is None else max(weekly, session or 0.0)
        out["accounts"][a["name"]] = {"weekly": weekly, "session": session, "used": used,
                                     "left": None if weekly is None else 100.0 - weekly, "resets": resets,
                                     "bad": bad, "fetched": (_pct(u.get("fetchedAt")) or 0) / 1000.0}
        if a.get("active") is True:
            out["active"] = a["name"]
    return out


def reading(t=None, usage_file=None, fresh=False):
    """The normalized usage, (None, why) style: returns (reading or None, why). Cached READ_EVERY s in usage.json (no
    addresses). usage_file: read that JSON instead of macsub (the plan's --usage-file)."""
    t = now() if t is None else t
    if usage_file:
        doc = _read_json(usage_file, {})
        r = normalize(doc, t)
        return (r, "") if r else (None, "%s is not macsub usage JSON" % usage_file)
    cache = os.path.join(_state_dir(), "usage.json")
    c = _read_json(cache, {})
    if not fresh and c.get("accounts"):
        passing = any(a.get("bad") == "unread" for a in c["accounts"].values())
        if t - float(c.get("at") or 0) < (READ_RETRY if passing else READ_EVERY):
            return c, ""
    rc, out = _macsub(["usage", "--json"])
    r, why = None, ""
    if rc == 127:
        why = "macsub is not installed (FLEET_MACSUB or macsub on PATH)"
    elif rc not in (0, 2):  # 2: warnings only, e.g. one account that could not be read live
        why = "macsub usage --json failed (rc=%d)" % rc
    else:
        try:
            r = normalize(json.loads(out), t)
        except ValueError:
            r = None
        if not r or (rc == 2 and not r["accounts"]):
            r, why = None, "macsub usage --json gave no account list (rc=%d)" % rc
    failed = os.path.join(_state_dir(), "read.json")
    if not r:
        _write_json(failed, {"at": t, "why": why})
        return None, why
    _write_json(cache, r)
    try:
        os.remove(failed)
    except OSError:
        pass
    return r, ""


def unusable(a, t):
    """Why this account's numbers can't be used, or ""."""
    if a.get("bad"):
        return BAD.get(a["bad"], BAD["unread"])
    if a.get("used") is None:
        return "no usage numbers"
    if t - (a.get("fetched") or 0) > stale_secs():
        return "its numbers are old"
    return ""


def _skipped(r, stuck=()):
    """"name: why; ..." for every account but the active one that can't be a target because it can't be used."""
    t = float(r.get("at") or now())
    rows = [(n, unusable(a, t) or ("its token did not refresh, AUTH was asked" if n in stuck else ""))
            for n, a in sorted(r["accounts"].items()) if n != r.get("active")]
    return "; ".join("%s: %s" % (n, w) for n, w in rows if w)


def no_swap(r, at, stuck=()):
    """One line on what the accounts keep the rollover from doing, or "" when nothing does."""
    if not r or not r.get("active"):
        return "no swap: no active account in the reading" if r else ""
    active = r["accounts"].get(r["active"]) or {}
    why = unusable(active, float(r.get("at") or now()))
    skipped = _skipped(r, stuck)
    if why:
        return "no swap: no numbers for the active account %s (%s)%s" % (
            r["active"], why, "; " + skipped if skipped else "")
    if not skipped:
        return ""
    return "%s: %s" % ("no spare account is usable" if pick(r, at, stuck)[0] is None else "not a swap target", skipped)


# ---- asking AUTH -----------------------------------------------------------------------------------------------

def _asked(change):
    """Run change(asked) on asked.json ({account: {by, at}}) under its lock, so two runs at once file one ask."""
    path = os.path.join(_state_dir(), "asked.json")
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = _read_json(path, {})
        before = json.dumps(d, sort_keys=True)
        out = change(d)
        if json.dumps(d, sort_keys=True) != before:
            _write_json(path, d)
        return out


def ask_signin(name, by, what, t):
    """One `fleet auth ask` for account `name` until it has worked again. by "read": its sign-in expired, and a live
    read after the ask ends that. by "refresh": its token did not refresh; only a refresh that works ends it (a failing
    one must not ask again every time its usage reads), but it is tried again after a live read ("live")."""
    def change(d):
        old = d.get(name)
        if old and by == "refresh":
            old.update(by=by, at=t, live=False)
            return False
        if old and not old.get("worked"):
            old["by"] = by
            return False
        if _fleet(["auth", "ask", "--what", what]) not in (0, 124):
            return False  # not filed: asked again on the next run
        d[name] = {"by": by, "at": t}
        return True
    return _asked(change)


def worked(names):
    """Forget the asks of accounts whose token just refreshed."""
    def change(d):
        for n in names:
            d.pop(n, None)
    _asked(change)


def read_live(names, at):
    """These accounts were read live at `at`: an expired sign-in asked about before then is over, and a token that did
    not refresh before then is worth another try."""
    def change(d):
        for n in names:
            v = d.get(n)
            if not v:
                continue
            if v.get("by") == "read" and at >= float(v.get("at") or 0):
                del d[n]
            elif at > float(v.get("at") or 0):
                v.update(live=True, worked=True)  # live: retry the refresh; worked: a later expiry is a new one
    _asked(change)


def failed_refresh(t):
    """{account: when} for tokens that did not refresh in the last day. pick() tries these after the others, the one
    that failed longest ago first."""
    d = _read_json(os.path.join(_state_dir(), "asked.json"), {})
    return {n: float(v.get("at") or 0) for n, v in d.items()
            if v.get("by") == "refresh" and t - float(v.get("at") or 0) < 86400}


def stuck_refresh():
    """Accounts whose token did not refresh and that were not read live since: not a swap target."""
    d = _read_json(os.path.join(_state_dir(), "asked.json"), {})
    return frozenset(n for n, v in d.items() if v.get("by") == "refresh" and not v.get("live"))


def ask_expired(r, t, emit, ask=True):
    """Note what reads live again, in every mode; with `ask`, ask AUTH about each expired sign-in."""
    read_live([n for n, a in r["accounts"].items() if not a.get("bad")], float(r.get("at") or t))
    for n, a in sorted(r["accounts"].items()):
        if ask and a.get("bad") == "expired" and ask_signin(
                n, "read", "Claude account %s: its sign-in expired, so the fleet account rollover cannot use it; "
                "sign it in again (macsub)" % n, t):
            emit("ROLLOVER asked AUTH to sign account %s in again (its sign-in expired)" % n)


def macsub_watch_on():
    """True when macsub's own watcher can swap the login by itself. A macsub that reports `leaveVia: fleet`
    (`macsub watch status --json`, macsub 0.8.0+) defers moves off a working account to the fleet, so it does not
    count; an older macsub answers the JSON form with an error, and the text form decides."""
    rc, out = _macsub(["watch", "status", "--json"], timeout=10)
    if rc == 0:
        try:
            d = json.loads(out)
        except ValueError:
            d = None
        if isinstance(d, dict):
            return bool(d.get("enabled", d.get("on"))) and d.get("leaveVia") != "fleet"
    rc, out = _macsub(["watch", "status"], timeout=10)
    return rc == 0 and any(ln.strip() == "watch: on" for ln in out.splitlines())


# ---- the decision ----------------------------------------------------------------------------------------------

def trigger(r, at, st, t):
    """(start, why): whether reading r starts a rollover now."""
    if not r or not r.get("active"):
        return False, "no active account in the reading"
    a = r["accounts"].get(r["active"]) or {}
    if a.get("used") is None:
        return False, "no share for the active account %s%s" % (
            r["active"], " (%s)" % BAD[a["bad"]] if a.get("bad") in BAD else "")
    if t - (a.get("fetched") or 0) > stale_secs():
        return False, "the reading of %s is %ds old (stale past %ds)" % (r["active"], t - (a.get("fetched") or 0),
                                                                         stale_secs())
    last = float(st.get("lastSwapAt") or 0)
    if last and (a.get("fetched") or 0) <= last:
        return False, "the reading is from before the last swap"
    if last and t - last < dwell_secs():
        return False, "last swap %ds ago, inside the %ds dwell" % (t - last, dwell_secs())
    if a["used"] < at:
        return False, "%s at %g%%, under %g%%" % (r["active"], a["used"], at)
    return True, "%s at %g%% (threshold %g%%)" % (r["active"], a["used"], at)


def pick(r, at, stuck=(), last=None):
    """(target or None, why)."""
    if not r:
        return None, "no reading"
    t = float(r.get("at") or now())
    cands = [(n, a) for n, a in r["accounts"].items()
             if n != r.get("active") and n not in stuck and not unusable(a, t) and a["used"] < at and (a.get("left") or 0) >= MIN_LEFT]
    if not cands:
        skipped = _skipped(r, stuck)
        return None, "no other account has headroom (under %g%% with %d%%+ of its week left)%s" % (
            at, MIN_LEFT, "; " + skipped if skipped else "")
    last = last or {}
    def soonest(na):
        return (na[1].get("resets") or float("inf"), -(na[1].get("left") or 0), na[0])

    cands.sort(key=lambda na: (last.get(na[0], 0),) + soonest(na))
    n, a = cands[0]
    passed = min(cands, key=soonest)[0]
    if passed != n:
        return n, "%s: %g%% used, picked over %s, whose token did not refresh" % (n, a["used"], passed)
    return n, "%s: %g%% used, its week resets soonest of %d with headroom" % (n, a["used"], len(cands))


def claude_lanes(facts):
    out = []
    for f in facts or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        if f.get("status") != "live" or not f.get("paneAlive") or (f.get("cli") or "claude") != "claude":
            continue
        out.append(f)
    return out


def group_of(f):
    n, role = f["name"], f.get("role") or ""
    if n == "DECIDE" or role == "decide":
        return "DECIDE"
    if n == "ROUTE" or role == "route":
        return "ROUTE"
    if role in DESK_ROLES:
        return "desks"
    return "busy workers" if f.get("turnOpen") else "idle workers"


def order(facts):
    """[(name, group)] in rollover order."""
    rows = [(f["name"], group_of(f)) for f in claude_lanes(facts)]
    return sorted(rows, key=lambda ng: (GROUPS.index(ng[1]), ng[0]))


def preconditions():
    """[(name, ok, why)]; a False ok stops the rollover."""
    out = [("macsub", bool(macsub_bin()), macsub_bin() or "not installed (FLEET_MACSUB or macsub on PATH)")]
    m = account_dialog_mode()
    out.append(("account_dialog", m != "off", "account_dialog = %s%s" % (
        m, "" if m != "off" else ": the lanes would stop at Claude's account dialog after the swap; set copy, "
                                 "continue or fresh")))
    return out


def plan(facts, at=None, usage_file=None, t=None):
    """The dry run as a dict. Swaps, presses and writes nothing (but the reading cache)."""
    t = now() if t is None else t
    mode, conf_at = settings()
    at = conf_at if at is None else at
    st = load_state()
    r, why = reading(t, usage_file)
    go, twhy = trigger(r, at, st, t) if r else (False, why)
    stuck = stuck_refresh()
    target, pwhy = pick(r, at, stuck, failed_refresh(t))
    pre = preconditions()
    warn = []
    if macsub_bin() and macsub_watch_on():
        warn.append("macsub's own watcher is on (macsub watch status): it can swap at its own point, often before "
                    "%g%%; turn it off (macsub watch stop) to let the fleet roll over in order" % at)
    acct = (r or {}).get("accounts", {})
    return {"mode": mode, "at": at, "phase": st.get("phase", "idle"), "active": (r or {}).get("active"),
            "accounts": {n: {k: a.get(k) for k in ("used", "weekly", "session", "left", "bad")} for n, a in acct.items()},
            "noSwap": no_swap(r, at, stuck) if r else "no swap: %s" % why,
            "trigger": go, "why": twhy, "target": target, "targetWhy": pwhy,
            "preconditions": [{"name": n, "ok": ok, "why": w} for n, ok, w in pre],
            "warnings": warn, "lanes": [{"name": n, "group": g} for n, g in order(facts)],
            "drainSecs": drain_secs(), "moveSecs": move_secs(), "dwellSecs": dwell_secs()}


def plan_lines(p):
    out = ["account_rollover = %s, at %g%%, phase %s" % (p["mode"], p["at"], p["phase"])]
    for n, a in sorted(p["accounts"].items()):
        out.append("  account %s%s: %s%% used (weekly %s, session %s)%s" % (
            n, " (active)" if n == p["active"] else "", _fmt(a.get("used")), _fmt(a.get("weekly")), _fmt(a.get("session")),
            ", " + BAD[a["bad"]] if a.get("bad") in BAD else ""))
    if p["noSwap"]:
        out.append(p["noSwap"])
    out.append("trigger: %s (%s)" % ("yes" if p["trigger"] else "no", p["why"]))
    out.append("target: %s (%s)" % (p["target"] or "none", p["targetWhy"]))
    for c in p["preconditions"]:
        out.append("%s %s: %s" % ("ok  " if c["ok"] else "FAIL", c["name"], c["why"]))
    for w in p["warnings"]:
        out.append("WARN " + w)
    out.append("plan: drain up to %ds (no open turn), swap, then move in order (bound %ds):" % (p["drainSecs"],
                                                                                              p["moveSecs"]))
    for i, ln in enumerate(p["lanes"], 1):
        out.append("  %2d. %-24s %s" % (i, ln["name"], ln["group"]))
    if not p["lanes"]:
        out.append("  (no live Claude lane or desk)")
    return out


def _fmt(v):
    return "-" if v is None else "%g" % v


# ---- the step --------------------------------------------------------------------------------------------------

def _fleet(args, timeout=60):
    """The exit code of `fleet ARGS`; 124 when it is still running after `timeout`. It is then left to finish: `fleet auth
    ask` logs its ask first and may then wait for AUTH to be reopened, so killing it would cut that and file it again."""
    seam = os.environ.get("FLEET_ROLLOVER_FLEET")
    argv = ([seam] if seam else [os.path.join(os.path.dirname(HERE), "bin", "fleet")]) + list(args)
    try:
        env = dict(os.environ, FLEET_AUTH_AUTO="1") if args[:2] == ["auth", "ask"] else None  # never refused (#1237)
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, env=env)
    except OSError:
        return 127
    try:
        return p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124


def _tell(text, tell):
    tell("ROUTE", "ACCOUNT-ROLLOVER " + text)


def _once(st, key, text, tell, emit):
    """Tell ROUTE `text` once per episode under `key`."""
    told = st.setdefault("told", [])
    if key in told:
        return
    told.append(key)
    emit("ROLLOVER " + text)
    _tell(text, tell)
    _mesh_log(text)


def _episode(r):
    a = r["accounts"].get(r["active"]) or {}
    return "%s@%d" % (r["active"], int(a.get("resets") or 0))


def holds(name, t=None):
    """True while the rollover holds Claude's account dialog for lane `name` (the account-dialog watcher skips it)."""
    st = load_state()
    if st.get("phase") != "moving":
        return False
    t = now() if t is None else t
    if t - float(st.get("swappedAt") or 0) > move_secs():
        return False
    return name in dict(st.get("order") or []) and name not in (st.get("done") or {})


def step(facts, emit, tell, t=None, handle=None):
    """One step of the machine. facts: lane facts (tick's); emit(line); tell(to, text) sends a mesh message.
    handle(name, mode): fleet_account_dialog.handle by default."""
    t = now() if t is None else t
    mode, at = settings()
    st = load_state()
    phase = st.get("phase", "idle")
    if mode != "on" and phase in ("drain", "moving"):  # changed during a rollover: neither mode swaps or presses
        st.update(phase="idle", order=[], done={})
        save_state(st)
        emit("ROLLOVER %s: holds lifted" % mode)
        return
    if mode == "off":
        return
    if phase in ("idle", "done"):
        r, why = reading(t)
        if not r:
            return
        ask_expired(r, t, emit, mode == "on")
        go, why = trigger(r, at, st, t)
        stuck = stuck_refresh()
        if not go:
            line = no_swap(r, at, stuck)
            if line.startswith("not a swap target"):
                line = ""  # a usable spare is left: nothing to say
            if line != st.get("said", ""):
                st["said"] = line
                save_state(st)
                if line:
                    emit("ROLLOVER " + line)
                    _mesh_log(line)
            return
        ep = _episode(r)
        if st.get("episode") != ep:
            st = {"lastSwapAt": st.get("lastSwapAt"), "episode": ep, "told": []}
        target, pwhy = pick(r, at, stuck, failed_refresh(t))
        if not target:
            line = no_swap(r, at, stuck)
            if "noroom" in st.get("told", []) and line and line != st.get("said"):
                emit("ROLLOVER " + line)  # told already, but the reason has changed
            st["said"] = line
            _once(st, "noroom", "%s; %s. Nothing swapped." % (why, pwhy), tell, emit)
            save_state(st)
            return
        bad = [w for n, ok, w in preconditions() if not ok]
        if bad:
            _once(st, "pre", "%s, target %s, but not started: %s" % (why, target, "; ".join(bad)), tell, emit)
            save_state(st)
            return
        if mode == "dry-run":
            lanes = ", ".join("%s (%s)" % ng for ng in order(facts)) or "none"
            if "dry" not in st.get("told", []):
                _append("lanes.jsonl", {"at": t, "episode": ep, "dryRun": True, "target": target,
                                        "order": order(facts)})
            _once(st, "dry", "dry-run: %s; would swap to %s, then move in order: %s" % (why, target, lanes), tell, emit)
            save_state(st)
            return
        st.update(phase="drain", target=target, source=r["active"], drainAt=t, why=why)
        save_state(st)
        emit("ROLLOVER drain: %s, target %s" % (why, target))
        _mesh_log("drain: %s, target %s" % (why, target))
        phase = "drain"
    if phase == "drain":
        busy = [f["name"] for f in claude_lanes(facts) if f.get("turnOpen")]
        r, _ = reading(t, fresh=True)  # not the cache: a swap by someone else during the drain must show
        if r:
            ask_expired(r, t, emit, mode == "on")
        mine = (r or {}).get("accounts", {}).get((r or {}).get("active")) or {}
        used = mine.get("used") or 0
        moved = (r or {}).get("active")
        if moved and moved != st.get("source"):
            if moved == st.get("target"):  # someone else (macsub's watcher, a person) swapped to it: just move
                _swap(st, facts, "login already on %s" % moved, busy, emit, tell, t, already=True)
            else:
                st.update(phase="idle")
                _once(st, "elsewhere", "the login moved to %s during the drain (not by the fleet); no swap, nothing "
                      "moved" % moved, tell, emit)
                save_state(st)
            return
        late = t - float(st.get("drainAt") or t) >= drain_secs()
        blind = unusable(mine, t) if moved else "no reading"
        goal = (r or {}).get("accounts", {}).get(st.get("target"))
        gone = unusable(goal, t) if goal is not None else "macsub no longer lists it"
        if goal is not None and not gone and (goal["used"] >= at or (goal.get("left") or 0) < MIN_LEFT):
            gone = "it is at %g%% used" % goal["used"]
        if blind:  # no swap without the active account's numbers; they may be back on the next run
            if not late:
                emit("ROLLOVER drain: waiting on the active account's numbers (%s)" % blind)
                return
            gone = "no numbers for the active account: %s" % blind
        elif (goal is not None and goal.get("bad") == "unread" and not late and used < HARD
              and not pick(r, at, stuck_refresh() | {st.get("target")})[0]):  # no other spare to go to
            emit("ROLLOVER drain: waiting on %s (%s)" % (st.get("target"), gone))
            return
        if gone:
            st.update(phase="idle")
            _once(st, "gone", "not swapping to %s (%s); nothing swapped" % (st.get("target"), gone), tell, emit)
            save_state(st)
            return
        if busy and not late and used < HARD:
            emit("ROLLOVER drain: waiting on %d open turn(s): %s" % (len(busy), " ".join(sorted(busy))))
            return
        why = "no open turn" if not busy else ("drain bound reached" if late else "share at %g%%" % used)
        _swap(st, facts, why, busy, emit, tell, t)
        return
    if phase == "moving":
        _move(st, facts, emit, tell, t, handle)


def _swap(st, facts, why, busy, emit, tell, t, already=False):
    target = st["target"]
    rc, _ = (0, "") if already else _macsub(["refresh", target])
    if rc != 0:
        what = "Claude account %s (fleet account rollover target): macsub refresh failed (rc=%d); its login needs " \
               "renewing before the fleet can move to it" % (target, rc)
        if ask_signin(target, "refresh", what, t):
            asked = "asked AUTH"
        else:
            asked = "AUTH was asked before" if target in failed_refresh(t) else "AUTH could not be asked"
        st.update(phase="idle")
        _once(st, "refresh", "swap to %s not done: its token did not refresh (rc=%d); %s" % (target, rc, asked), tell,
              emit)
        save_state(st)
        return
    if not already:
        worked([target])
    rc, _ = (0, "") if already else _macsub(["swap", target], timeout=SWAP_TIMEOUT, env={"CDP_BASE": CLOSED_PORT})
    r, _ = reading(t, fresh=not already)
    if rc not in (0, 2) or not r or r.get("active") != target:
        st.update(phase="idle")
        _once(st, "swap", "macsub swap %s failed (rc=%d, active now %s); nothing moved" % (
            target, rc, (r or {}).get("active")), tell, emit)
        save_state(st)
        return
    st.update(phase="moving", swappedAt=t, lastSwapAt=t, order=order(facts), done={}, swapWhy=why,
              cutTurns=sorted(busy))
    save_state(st)
    line = "swapped %s -> %s (%s%s)" % (st.get("source"), target, why,
                                       "; caught in a turn: " + " ".join(sorted(busy)) if busy else "")
    emit("ROLLOVER " + line)
    _mesh_log(line)
    _append("lanes.jsonl", {"at": t, "episode": st.get("episode"), "swap": True, "from": st.get("source"),
                            "to": target, "why": why, "cutTurns": sorted(busy)})


def _moved(sid):
    try:
        import fleet_session_owner as owner
        own, now_ids = owner.session_owner_ids(sid), owner.signed_in_ids()
        return bool(own and now_ids and own == now_ids)
    except Exception:  # noqa: BLE001
        return False


def _move(st, facts, emit, tell, t, handle):
    import fleet_account_dialog
    if handle is None:
        handle = fleet_account_dialog.handle
    by = {f["name"]: f for f in claude_lanes(facts)}
    done = st.setdefault("done", {})
    if t - float(st.get("swappedAt") or t) > move_secs():
        left = [n for n, _ in st.get("order") or [] if n not in done]
        for n in left:
            done[n] = "released at the move bound"
            _append("lanes.jsonl", {"at": t, "episode": st.get("episode"), "lane": n, "result": done[n]})
        _finish(st, emit, tell, "move bound reached; released: %s" % (" ".join(left) or "none"))
        return
    mode = account_dialog_mode()
    rows = st.get("order") or []
    alone = set()  # issue #1124: a lane whose background command runs is asked again next time, and nobody waits for it
    for g in GROUPS:
        members = [n for n, gg in rows if gg == g and n not in done]
        for n in members:
            f = by.get(n)
            if f is None:
                res = "gone (not a live Claude lane now)"
            elif f.get("turnOpen"):
                continue  # at its next idle point
            else:
                try:
                    res = handle(n, mode)
                except Exception as e:  # noqa: BLE001
                    res = "error: %s" % e
                if res.startswith(fleet_account_dialog.COMMAND_RUNS):
                    alone.add(n)
                if res.startswith("busy"):
                    continue
                if res == "none":
                    res = "moved" if _moved(f.get("session_id")) else "released: moves on its next turn"
            done[n] = res
            _append("lanes.jsonl", {"at": t, "episode": st.get("episode"), "lane": n, "group": g, "result": res})
            emit("ROLLOVER %s (%s): %s" % (n, g, res))
        if any(gg == g and n not in done and n not in alone for n, gg in rows):
            save_state(st)
            return  # this group waits on a lane's idle point; the next group starts after it
    if alone:
        save_state(st)
        return
    _finish(st, emit, tell, "every lane through")


def _finish(st, emit, tell, why):
    done = st.get("done") or {}
    summary = "; ".join("%s %s" % (n, done.get(n, "?")) for n, _ in st.get("order") or []) or "no lanes"
    st.update(phase="done", finishedAt=now())
    save_state(st)
    text = "rolled over %s -> %s, %s: %s" % (st.get("source"), st.get("target"), why, summary)
    emit("ROLLOVER " + text)
    _tell(text, tell)
    _mesh_log(text)


# ---- CLI -------------------------------------------------------------------------------------------------------

def tick_facts():
    """Lane facts: FLEET_ROLLOVER_FACTS (a JSON file, tests), else `fleet-lifecycle tick --json --no-hooks`."""
    seam = os.environ.get("FLEET_ROLLOVER_FACTS")
    if seam:
        return _read_json(seam, [])
    try:
        p = subprocess.run([os.path.join(os.path.dirname(HERE), "bin", "fleet-lifecycle"), "tick", "--json",
                            "--no-hooks"], env=dict(os.environ, FLEET_TICK_NO_UNREAD="1"), stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True, timeout=120)
        fs = json.loads(p.stdout) if p.returncode == 0 else []
    except (subprocess.TimeoutExpired, OSError, ValueError):
        fs = []
    return fs if isinstance(fs, list) else []


def last_no_swap(at):
    """The status line, from what the last reads left: it runs no macsub."""
    failed = _read_json(os.path.join(_state_dir(), "read.json"), {})
    if failed.get("why"):
        return "no swap: %s" % failed["why"]
    r = _read_json(os.path.join(_state_dir(), "usage.json"), {})
    return no_swap(r, at, stuck_refresh()) if r.get("accounts") else ""


def _mesh_tell(to, text):
    import fleet_tick_hooks
    fleet_tick_hooks._send(FROM, to, text)


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet account-rollover")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    p = sub.add_parser("plan")
    p.add_argument("--at", type=float)
    p.add_argument("--usage-file")
    p.add_argument("--json", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        out = plan(tick_facts(), a.at, a.usage_file)
        print(json.dumps(out, indent=1) if a.json else "\n".join(plan_lines(out)))
        return 0
    if a.cmd == "run":
        import fleet_tick_hooks
        lock = fleet_tick_hooks._lock()  # never beside a tick's step: the older state would win
        if lock is None:
            print("ROLLOVER a tick is running the step now; nothing done")
            return 0
        with lock:
            step(tick_facts(), print, _mesh_tell)
        return 0
    if a.cmd in ("status", None):
        mode, at = settings()
        st = load_state()
        doc = {"mode": mode, "at": at, "phase": st.get("phase", "idle"), "source": st.get("source"),
               "target": st.get("target"), "swappedAt": st.get("swappedAt"), "lastSwapAt": st.get("lastSwapAt"),
               "holding": [n for n, _ in st.get("order") or [] if holds(n)], "done": st.get("done") or {}}
        doc["noSwap"] = last_no_swap(at) if mode != "off" else ""
        if getattr(a, "json", False):
            print(json.dumps(doc, indent=1))
        else:
            print("account_rollover = %s, at %g%%, phase %s" % (mode, at, doc["phase"]))
            if doc["target"]:
                print("last: %s -> %s" % (doc["source"], doc["target"]))
            if doc["noSwap"]:
                print(doc["noSwap"])
            if doc["holding"]:
                print("holding the account dialog for: %s" % " ".join(doc["holding"]))
            for n, res in sorted(doc["done"].items()):
                print("  %s: %s" % (n, res))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
