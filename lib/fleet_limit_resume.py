"""Issue #378: a Claude lane or desk that stopped on a usage limit goes on by itself once an account works again.

Setting: roles.toml, top level, `limit_resume = "on"` (kit default "off": nothing is read, nothing is pressed).
It is one row of the account-dialog watcher (fleet_account_dialog.WATCHES), so there is no second process. Per lane:

  stopped     the transcript's last main-chain row is Claude's own usage-limit error (stop_row). The screen never decides
              that, so quoted text can't, and a lane that stopped for another reason is never touched.
  works again the limit's reset time (plus GRACE) has passed, or another account is signed in with no known block. The API
              is never probed. A limit with no reset time counts as blocked for RETRY seconds.
  the dialog  'What do you want to do?' gets one key only: Escape, after the same dialog with its `Esc to cancel` row was
              read twice. No option is ever picked. Text it hid comes back and is never submitted.
  the wake    one line that says to check the real state first (mesh.CHECK_FIRST). A paused goal goes on with it. A lane whose
              ended goal has a message to re-arm it gets its /goal with the same text. DECIDE's pane never gets typed keys: it
              gets an inbox line and its StopFailure hook (fleet_stopped.py) starts the turn.
  stagger     one lane at a time: the next one only after the last one answered (or used up its tries), GAP s apart.
  giving up   MAX_TRIES tries on one stop, or a pane that can't take a wake for STUCK s: one LIMIT-RESUME line to ROUTE.

After a login change Claude's account dialog comes next. That is `account_dialog`'s; with that off, or an account outside
the vault, the lane is left alone and ROUTE is told once.
State: $FLEET_STATE/limit-resume/state.json (accounts as short hashes); each action is one line in the mesh log.
Python 3.9+ stdlib only.
"""
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_session_owner as owner  # noqa: E402
import fleet_stopped as stopped  # noqa: E402

FROM = "limit-resume"
MAX_TRIES = 3
ENV = {"GRACE": 90, "GAP": 15, "REPLY": 120, "STUCK": 120, "RETRY": 1800}  # seconds; FLEET_LIMIT_<name> overrides
PASS_ENV = tuple("FLEET_LIMIT_" + k for k in sorted(ENV))


def secs(k):
    return mesh._env_float("FLEET_LIMIT_" + k, ENV[k])


def on():
    return fleet_roles.resolve("limit_resume")[0] == "on"


def message(name):
    return ("[fleet] The usage limit that stopped you is over: go on with your work. %s Then read peer_inbox."
            % stopped.check_first(name))


# ---------------------------------------------------------------- the transcript

def stop_row(sid, rows=None):
    """The usage-limit stop the session sits at, or None: {"row", "type", "until" (epoch or None), "at", "acct"}."""
    if rows is None:
        if not stopped.stop(sid, stopped.LIMIT):  # the cheap look: no stop, no rows to read (issue #1210)
            return None
        rows = stopped.rows(sid)
    r = stopped.stop(sid, stopped.LIMIT, rows)
    if not r:
        return None
    last = next(i for i, x in enumerate(rows) if x is r)
    q = r.get("quotaLimits") if isinstance(r.get("quotaLimits"), dict) else {}
    until = q.get("resetsAt")
    who = next((o for o in (owner.ids_of(x) for x in reversed(rows[:last]) if x.get("type") == "session-owner") if o), None)
    if not who and not any(x.get("type") == "session-owner" for x in rows[last:]):
        who = owner.session_owner_ids(sid)
    return {"row": stopped.row_id(r), "type": q.get("rateLimitType"),
            "until": float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else None,
            "at": mesh._iso_epoch(r.get("timestamp")) or time.time(), "acct": acct_key(who)}


def outcome(sid, row):
    return stopped.since(sid, row, stopped.LIMIT)


# ---------------------------------------------------------------- state

def acct_key(ids):
    return hashlib.sha256("/".join(ids).encode()).hexdigest()[:12] if ids else None


def _path():
    d = os.path.join(mesh.state_dir(), FROM)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "state.json")


def load():
    try:
        with open(_path()) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    for k in ("lanes", "blocks"):
        if not isinstance(d.get(k), dict):
            d[k] = {}
    return d


def save(d):
    mesh._atomic_write(_path(), json.dumps(d, indent=2, sort_keys=True) + "\n")


def note_block(d, stop):
    """Remember until when the account of `stop` is blocked. One entry per account and limit type."""
    if not stop["acct"]:
        return
    until = stop["until"] if stop["until"] is not None else stop["at"] + secs("RETRY")
    d["blocks"].setdefault(stop["acct"], {})[stop["type"] or "any"] = until


def blocked(d, acct, stop, at):
    """True while `acct` (None: no OAuth login, or unknown) has a block that counts for a lane that stopped at `stop`.
    A limit on one model only (a type such as seven_day_opus) counts for lanes that stopped on that same limit."""
    blocks = dict(d["blocks"].get(acct) or {})
    if acct in (None, stop["acct"]) or not stop["acct"]:
        blocks[stop["type"] or "any"] = stop["until"] if stop["until"] is not None else stop["at"] + secs("RETRY")
    return any(at < until + secs("GRACE") for kind, until in blocks.items()
               if not kind.startswith("seven_day_") or kind == stop["type"])


# ---------------------------------------------------------------- the dialog

TITLE = "What do you want to do?"
STAY = "Stop and wait for limit to reset"


def dialog(screen):
    """Claude's usage-limit dialog on a captured screen, or None: {"esc": bool}. Whole rows only: the title, then the
    'Stop and wait' option. Another dialog has the same title, so the option row is what names it. A prompt row below
    that is no numbered option means a quoted copy above the lane's own input box."""
    lines = screen.split("\n")
    rows = mesh._dialog_rows(lines)
    top = max([i for i, r in enumerate(rows) if r == TITLE] or [-1])
    if top < 0 or STAY not in rows[top + 1:]:
        return None
    for ln in lines[top + 1:]:
        t = mesh._plain(mesh.screen_cells(ln)).strip().lstrip("│").strip()
        if t[:1] in mesh.PROMPT_GLYPHS and t and not t[1:].strip()[:1].isdigit():
            return None
    return {"esc": any(mesh.esc_footer(r) for r in rows[top + 1:])}


def _look(pane):
    """(dialog or None, why no key may go out or None, screen tuple)."""
    s = mesh._read_screen(pane)
    if s is None or s[0] is None:
        return None, "could not read the pane", None
    why = "the pane is in copy mode" if s[3] else "someone is typing in the pane" if mesh.human_active(pane) else None
    return dialog(s[0]), why, s


def close_dialog(pane, still):
    """One Escape into the limit dialog. "closed", "none" (no dialog), "busy: ..." or "failed: ...". """
    with mesh._PaneLock(pane) as got:
        if not got:
            return "busy: another sender is typing into the pane"
        d, why, _ = _look(pane)
        if not d:
            return "none"
        if not why:
            time.sleep(0.3)
            again, why, _ = _look(pane)
            if again != d:
                return "busy: the dialog changed"
        if why:
            return "busy: " + why
        if not d["esc"]:
            return "unsafe: the limit dialog offers no Esc"
        if not still():
            return "busy: the session went on"
        mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Escape"))
        end = time.time() + 3
        while time.time() < end:
            time.sleep(0.2)
            d, _, s = _look(pane)
            if s and not d:
                time.sleep(0.3)  # not a redraw in between
                if not _look(pane)[0]:
                    return "closed"
        return "failed: the limit dialog did not close on Esc"


# ---------------------------------------------------------------- one lane

def _tell(name, st, why):
    if st.get("told"):
        return
    st["told"] = why
    to = mesh.orch_name()
    if name == to:
        to = mesh.desk_name()
    mesh.log("%s %s: left alone, told %s: %s" % (FROM, name, to, why))
    mesh.deliver(FROM, to, "LIMIT-RESUME %s: it stopped on the usage limit and the kit did not get it going: %s. Look at "
                 "its pane (fleet attach %s)." % (name, why, name))


def _my_turn(d, name, at):
    """False while another lane's wake is still open, or the last wake is under GAP s old."""
    w = d.get("last")
    if not isinstance(w, dict):
        return True
    if w.get("name") != name:
        got = outcome(w["sid"], w["row"])
        if got == "pending" and at - w["first"] < secs("REPLY") * MAX_TRIES:
            return False
        if got == "again":  # its new block must count before the next lane is looked at
            s = stop_row(w["sid"])
            if s:
                note_block(d, s)
    return at - w["at"] >= secs("GAP")


def _rearm_due(name):
    """True when an unread message would re-arm the lane's ended goal (GOAL WAIT, issue #259)."""
    marker = mesh.read_goal_wait(name)
    return bool(marker) and any(mesh.rearm_reason(r.get("from"), r.get("text"), marker) for r in mesh.unread_asks(name))


def wake(name, entry, sid, pane, stop):
    """(True | False | None = the pane can't take it now, detail)."""
    if not mesh.no_type(entry) and _rearm_due(name):
        res = mesh.goal_rearm(name, wait=10, alert=False)
        if res.startswith(("re-armed", "skipped: another re-arm")):
            return True, res
        now = stop_row(sid)
        if not now or now["row"] != stop["row"]:
            return True, res
        mesh.log("%s %s: the goal was not re-armed (%s); sending the plain line" % (FROM, name, res))
    return stopped.wake(FROM, name, entry, sid, pane, stopped.LIMIT, stop["row"], message(name))


def step(name):
    """The watcher's step for one lane: "none" when there is nothing to do now, else what happened."""
    import fleet_account_dialog as ad  # lazy: it imports this module
    if mesh.paused():  # issue #1053: nothing is typed; the watcher looks again after the resume
        return "none"
    got = ad.first_look(name)
    if not got:
        return "none"
    entry, sid, pane = got
    stop = stop_row(sid)
    d = load()
    st = d["lanes"].get(name)
    if not stop:
        if st and outcome(sid, st["row"]) == "ok" and ad.still_so(name, got):
            del d["lanes"][name]
            save(d)
        return "none"
    if not ad._seen(pane):  # parked or stopped: its transcript still ends at the limit
        return "none"
    if mesh.lane_parking(name) or mesh.claude_session_status(sid) not in ("idle", "waiting", "shell"):
        return "none"
    at = time.time()
    now_ids = owner.signed_in_ids()
    acct = acct_key(now_ids)
    before = json.dumps(d, sort_keys=True)
    note_block(d, stop)
    new = not st or st.get("sid") != sid or st.get("row") != stop["row"] or st.get("acct") != acct
    if (new or json.dumps(d, sort_keys=True) != before) and not ad.still_so(name, got):
        return "none"
    if new:
        again = bool(st) and st.get("sid") == sid and st.get("row") != stop["row"] and st.get("tries") \
            and outcome(sid, st["row"]) == "again"
        st = {"sid": sid, "row": stop["row"], "acct": acct, "tries": 0, "hits": (st.get("hits", 0) + 1) if again else 0}
    d["lanes"][name] = st
    res = _step(name, entry, sid, pane, stop, d, st, acct, now_ids, at, ad)
    if json.dumps(d, sort_keys=True) != before:
        save(d)
    return res


def _step(name, entry, sid, pane, stop, d, st, acct, now_ids, at, ad):
    if st.get("gaveUp") or blocked(d, acct, stop, at):
        return "none"
    got = ad.still_so(name, (entry, sid, pane))
    if not got:
        return "none"
    entry = got[0]
    if st["hits"] >= MAX_TRIES or st["tries"] >= MAX_TRIES:
        if at - st.get("at", 0) < secs("REPLY"):
            return "none"
        st["gaveUp"] = True
        _tell(name, st, st.get("last") or "it stopped on the limit again after %d wakes" % MAX_TRIES)
        return "gave up"
    if ad._look(pane)[0]:  # the account dialog is on top: its own step, or AUTH
        return "none"
    ids = owner.session_owner_ids(sid)
    if now_ids and ids and ids != now_ids:
        why = "the account dialog comes next and account_dialog is off" if ad.mode() not in ad.MODES else ad.refusal(sid)
        if why:
            _tell(name, st, "the Claude login changed, " + why)
            return "none"
    if st["tries"] and at - st["at"] < (secs("GAP") if ids != st.get("ids") and st.get("ids") else secs("REPLY")):
        return "none"
    if not _my_turn(d, name, at):
        return "none"

    def still():
        s = stop_row(sid)
        return bool(s) and s["row"] == stop["row"]

    res = close_dialog(pane, still)
    if res.startswith("unsafe"):
        st["gaveUp"] = True
        _tell(name, st, res[8:])
        return res
    if res.startswith("failed"):
        st.update(tries=st["tries"] + 1, at=at, last=res[8:])
        mesh.log("%s %s: %s" % (FROM, name, res))
        return res
    if res == "closed":
        mesh.log("%s %s: closed the limit dialog (Esc)" % (FROM, name))
    ok, why = (None, res[6:]) if res.startswith("busy") else wake(name, entry, sid, pane, stop)
    if ok is None:  # unsent text, a person typing, another dialog: never typed over, tried again next round
        st.setdefault("busySince", at)
        if at - st["busySince"] >= secs("STUCK"):
            _tell(name, st, "its pane can't take a line (%s); it goes on by itself once the input box is empty" % why)
        return "none"
    st.pop("busySince", None)
    if ok and why.startswith("skipped"):
        return "none"
    now = time.time()
    last = d.get("last") if isinstance(d.get("last"), dict) else {}
    first = last["first"] if last.get("name") == name and last.get("row") == stop["row"] else now
    d["last"] = {"name": name, "sid": sid, "row": stop["row"], "at": now, "first": first}
    st.update(tries=MAX_TRIES if mesh.no_type(entry) else st["tries"] + 1, at=now, ids=ids,
              last="it did not go on after the wake" if ok else "the wake failed: %s" % why)
    out = "woke (%s)" % why if ok else "failed: %s" % why
    mesh.log("%s %s: %s" % (FROM, name, out))
    return out
