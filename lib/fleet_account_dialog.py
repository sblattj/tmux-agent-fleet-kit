#!/usr/bin/env python3
"""fleet account-dialog (issue #374): get a Claude lane past 'This session belongs to another account', with no human.

After a Claude login change, a running or resumed Claude session stops at that dialog. This answers it, only when the
account the session was started under AND the account signed in now are both in the owner's own macsub vault.

  fleet account-dialog status                           the setting, the watcher and the failed tries per lane
  fleet account-dialog answer (NAME|--all) [--mode M]   one lane, or --all live Claude lanes (desks first, for macsub's
                                                        account swap), once (AUTH or the human); --mode works
                                                        with the setting off
  fleet account-dialog check [NAME|--all]               dry run: what the dialog offers, whether the accounts are allowed
                                                        and what each mode would do; presses nothing, writes nothing
  fleet account-dialog ensure                           start the watcher unless it runs or the setting is off
  fleet account-dialog run [--once] [--poll S]          the watcher

Copy is the default between two personal gmail accounts and is never picked otherwise: whatever the setting (fresh, copy
or continue), a session started under one vaulted personal gmail account with another one signed in gets Copy; copy on
any other pair does fresh instead. A --mode continue or --mode fresh typed by hand is kept as asked (pick()).

Setting: roles.toml, top level, `account_dialog`:
  off       (kit default) nothing is pressed; the dialog is AUTH's, as before
  fresh     Exit Claude Code, then a fresh start from a new handoff (`fleet handoff`, `fleet reopen --fresh`); a goal lane
            gets its /goal again, a desk goes back to its own place; between two personal gmail accounts, Copy
  copy      Claude's 'Copy to <account> and continue' between two personal gmail accounts (else as fresh): never sets
            'don't ask again', forks the conversation into a new Claude session id under the signed-in account, and
            updates the lane's roster row to follow the new session id (so fleet tick, goal re-arm, park and reopen
            follow the copied session); where Copy is not offered, as fresh
  continue  Claude's own 'Continue, and don't ask again for A -> B' where the dialog offers it (same session id; Claude
            saves the approval and shares the session's history with the signed-in account), else as fresh; between
            two personal gmail accounts, Copy
Exit ends the session's background commands, so one that still runs (a Monitor doesn't count) holds the lane at the
dialog, up to the account rollover's move bound (issue #1124); past it the new session's first message names the command.

Vault: ${MACSUB_HOME:-~/.macsub}/accounts/*.json; only oauthAccount.accountUuid and organizationUuid are read (plus
whether emailAddress is a personal gmail address, kept as a yes or no), compared with the last session-owner row of
the transcript and with the signed-in account in Claude's config. No vault, no owner row or an account outside the
vault: no key is sent and AUTH gets one ask.

What drives it: the watcher, a plain process (no model) in the tmux session `<fleet session>-bg`, reads every live
Claude lane's pane each POLL seconds, desks first. `fleet launch`, `fleet desks up` and `fleet tick` start it when it is
not running. It stops by itself once the setting has been off for OFF_FOR seconds (a file being rewritten is empty for a
moment, issue #403); a roles.toml that fails its check is not off (it waits for the file to be fixed, pressing nothing),
and its window starts it again when it dies. The launch proof of a resume also presses Continue or Copy itself.
A login that moves in the MIDDLE of a turn shows no dialog: Claude ends the turn with "nothing was sent" and asks only once a
message comes. The watcher knows that state by the transcript's last row (fleet_stopped), checks the accounts the same way,
sends one message per stop, then answers the dialog that opens. Nothing is typed over unsent text.
A key goes out only after the same dialog was read again, under the pane's typing lock, never while a person types
there. MAX_FAILS failed tries on a session in its pane, then one ask to AUTH and no more keys there until it gets past it.
State: $FLEET_STATE/account-dialog/{tries.json, run.lock, run.pid}; each answer is one line in the mesh log.
Python 3.9+ stdlib only.
"""
import argparse
import contextlib
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_goal_owner  # noqa: E402
import fleet_rows  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_roster  # noqa: E402
import fleet_session_owner as owner  # noqa: E402
import fleet_stopped as stopped  # noqa: E402
import fleet_agy_quota as agy_quota  # noqa: E402
import fleet_codex_limit as codex_limit  # noqa: E402
import fleet_limit_resume as limit  # noqa: E402
import fleet_resume_dialog as resume_dialog  # noqa: E402
import fleet_table  # noqa: E402
import fleet_cred_env as cred_env  # noqa: E402
from fleet_tmux_layout import plain_layout  # noqa: E402

FROM = "account-dialog"
POLL = 10
MAX_FAILS = 3
OFF_FOR = 5  # seconds the setting must read off, with no other reading in between, before the watcher ends (issue #403)
WOKE = 30  # seconds the one message to a stopped session has to show an effect; FLEET_ACCOUNT_DIALOG_WOKE overrides
ANSWER_WINDOW = mesh._env_float("FLEET_ACCOUNT_DIALOG_WINDOW", 25)  # seconds one try at answering a dialog has; tests shorten it: FLEET_ACCOUNT_DIALOG_WINDOW (issue #611)
COPY_WAIT = 10  # seconds Copy has to register its new session id in sessions/<pid>.json; FLEET_ACCOUNT_DIALOG_COPY_WAIT overrides
MODES = ("fresh", "copy", "continue")
DESK_ORDER = ("AUTH", "ROUTE", "DECIDE") + tuple(d for d in fleet_roles.DESKS if d not in ("AUTH", "ROUTE", "DECIDE"))
# what the watcher's tmux window must see of the starter's environment (the tmux server's own may be older)
PASS_ENV = ("HOME", "PATH", "FLEET_TMUX_SOCKET", "FLEET_TMUX_SESSION", "FLEET_ROLES_FILE", "FLEET_CONFIG_DIR",
            "XDG_CONFIG_HOME", "MACSUB_HOME", "FLEET_CLAUDE_HOME", "FLEET_CLAUDE_JSON", "CLAUDE_CONFIG_DIR",
            "FLEET_CLAUDE_BIN", "FLEET_BIN", "FLEET_ROUTE", "FLEET_DECIDE", "FLEET_PROOF_TIMEOUT",
            "FLEET_ACCOUNT_DIALOG_POLL", "FLEET_ACCOUNT_DIALOG_WOKE", "FLEET_ACCOUNT_DIALOG_COPY_WAIT",
            "FLEET_ACCOUNT_DIALOG_WINDOW", "FLEET_ROLLOVER_MOVE",
            "FLEET_GH_BIN") + limit.PASS_ENV


def mode():
    """off, fresh, copy or continue (an invalid roles.toml is off: fleet_roles falls back to the kit default)."""
    return fleet_roles.resolve("account_dialog")[0] or "off"


# ---------------------------------------------------------------- whose accounts

GMAIL = ("gmail.com", "googlemail.com")  # personal Google addresses: a pair of these is where Copy is the default
NOT_GMAIL = "Copy is only for two personal gmail accounts"


def _personal_gmail(acct):
    """True when an oauthAccount's emailAddress is a personal gmail address. Only this boolean leaves here."""
    e = acct.get("emailAddress") if isinstance(acct, dict) else None
    return isinstance(e, str) and "@" in e and e.rpartition("@")[2].strip().lower() in GMAIL


def _vaulted():
    """{(accountUuid, organizationUuid): personal gmail?} of the owner's macsub accounts; empty without macsub."""
    home = os.environ.get("MACSUB_HOME") or os.path.join(os.path.expanduser("~"), ".macsub")
    out = {}
    for p in glob.glob(os.path.join(glob.escape(home), "accounts", "*.json")):
        try:
            with open(p) as f:
                acct = (json.load(f) or {}).get("oauthAccount")
            ids = owner.ids_of(acct)
        except (OSError, ValueError, AttributeError):
            continue
        if ids:
            out[ids] = out.get(ids, False) or _personal_gmail(acct)
    return out


def vault():
    """{(accountUuid, organizationUuid)} of the owner's macsub accounts; empty without macsub. Nothing else is kept."""
    return set(_vaulted())


def gmail_pair(sid):
    """True when the account session sid was started under and the signed-in one are both vaulted personal gmail
    accounts: then Copy is the kit's answer whatever the mode. No address is kept or printed."""
    v = _vaulted()
    started, now = owner.session_owner_ids(sid), owner.signed_in_ids()
    if not started or not now or started not in v or now not in v:
        return False
    return v[started] and v[now]


def pick(how, sid, explicit=False):
    """What the kit presses for mode `how` on session sid: Copy is the default between two personal gmail accounts, and
    never otherwise. So any mode from the setting picks copy for a gmail pair; copy (from the setting or --mode) on any
    other pair does fresh instead; an explicit --mode continue or --mode fresh is kept as asked."""
    if how not in MODES:
        return how
    if gmail_pair(sid):
        return how if explicit and how != "copy" else "copy"
    return "fresh" if how == "copy" else how


def refusal(sid, started=False):
    """None when the session's account and the signed-in one are both vaulted, else why not (no ids, no names).
    started: owner.session_owner_ids(sid), from a caller that has read it."""
    v = vault()
    if not v:
        return "no macsub vault to check the accounts against"
    started, now = owner.session_owner_ids(sid) if started is False else started, owner.signed_in_ids()
    if not started:
        return "the session's transcript does not say which account started it"
    if not now:
        return "no readable signed-in Claude account"
    if started not in v:
        return "the session was started under an account that is not in the macsub vault"
    if now not in v:
        return "the signed-in account is not in the macsub vault"
    return None


def handles(sid, started=False):
    """True when the setting is on and session sid's accounts are both vaulted: fleet tick has nothing to warn about."""
    return mode() in MODES and refusal(sid, started) is None


# ---------------------------------------------------------------- the keys

def _look(pane):
    """(dialog or None, why no key may be sent or None)."""
    got = mesh._read_screen(pane)
    if got is None or got[0] is None:
        return None, "could not read pane %s" % pane
    d = mesh.account_dialog_parse(got[0])
    if got[3]:
        return d, "the pane is in copy mode"
    if mesh.human_active(pane):
        return d, "someone is typing in the pane"
    return d, None


def _shows(pane):
    """The dialog is in the pane, whole or cut off (a small pane)."""
    got = mesh._read_screen(pane)
    return bool(got and got[0] is not None and mesh.account_dialog(got[0]))


ROOM = (100, 30)


@contextlib.contextmanager
def _room(pane):
    """Grow a small pane while its dialog is answered, then put the window's layout back. In a desk's pane the dialog can
    wrap or lose its title, and then it can't be read. Not a zoom: that would move the keyboard focus to this pane."""
    got = mesh._tmux_out("display-message", "-p", "-t", pane, "#{pane_width} #{pane_height} #{window_width} "
                         "#{window_height} #{window_panes} #{window_zoomed_flag} #{window_id} #{window_layout}")
    f = (got or "").split()
    grow = False
    if len(f) == 8 and int(f[4]) > 1 and f[5] == "0":
        w, h, ww, wh = (int(x) for x in f[:4])
        grow = w < min(ROOM[0], ww) or h < min(ROOM[1], wh)
    if not grow:
        yield
        return
    # the mark the wake box sets too: what puts a desk window's split back leaves it alone meanwhile (#1233)
    mesh._run(mesh._tmux_argv("set-option", "-w", "-t", f[6], "@fleet-wake-room", "1"))
    mesh._run(mesh._tmux_argv("resize-pane", "-t", pane, "-x", str(max(w, ROOM[0])), "-y", str(max(h, ROOM[1]))))
    try:
        end = time.time() + 2
        while time.time() < end and not _look(pane)[0]:  # Claude draws it again for the new size
            time.sleep(0.1)
        yield
    finally:
        if _pane_there(pane):  # an exited lane's pane is gone, and the saved layout with it
            mesh._run(mesh._tmux_argv("select-layout", "-t", f[6], plain_layout(f[7])))
        mesh._run(mesh._tmux_argv("set-option", "-wu", "-t", f[6], "@fleet-wake-room"))


def _key(pane, key):
    return mesh._run(mesh._tmux_argv("send-keys", "-t", pane, key))[0]


def _changed(pane, was, secs):
    """Poll until the dialog differs from `was`, at most secs. The last one read."""
    end = time.time() + secs
    while True:
        d, _ = _look(pane)
        if d != was or time.time() > end:
            return d
        time.sleep(0.1)


CHANGED = "the dialog changed"
SLOW = "the dialog did not take the keys in time"


def _pick(pane, kind, option, end, gate=None):
    """Put the cursor on `option` of screen `kind`, read it there twice, then (gate() still None) press Enter.
    None when Enter went out and the screen changed, else why not."""
    while time.time() < end:
        d, busy = _look(pane)
        if busy:
            return busy
        if not d or d["kind"] != kind or option not in d["options"]:
            return CHANGED
        if d["cursor"] is None:
            time.sleep(0.1)
            continue
        if d["cursor"] != option:
            down = d["options"].index(option) > d["options"].index(d["cursor"])
            _key(pane, "Down" if down else "Up")
            _changed(pane, d, 1.0)
            continue
        time.sleep(0.15)
        why = gate() if gate else None
        if why:
            return "refused: " + why
        again, busy = _look(pane)  # the last read before Enter
        if busy:
            return busy
        if again != d:
            continue
        _key(pane, "Enter")
        if _changed(pane, d, 1.5) != d:
            return None
        # Claude ignores keys on the confirm for its first half second: read it again and press again
    return SLOW


def _pane_there(pane):
    out = mesh._tmux_out("list-panes", "-a", "-F", "#{pane_id}")
    if out is None:  # no answer is proof only when the server itself is gone (this was its last pane)
        ok, why = mesh._run(mesh._tmux_argv("list-panes", "-a"))
        return not (not ok and ("no server running" in why or "error connecting" in why))
    return pane in out.split()


def press(pane, sid, want):
    """Answer the dialog in `pane` with want = "continue", "copy" or "exit". One of: "continued", "copied", "exited",
    "gone" (no dialog), "not-offered" (option absent), "busy: ..." (try later), "refused: ..." (accounts), "failed: ..."."""
    def gate():  # read again right before each Enter: a swap can land in between
        return refusal(sid) or (NOT_GMAIL if want == "copy" and not gmail_pair(sid) else None)
    with mesh._PaneLock(pane) as got:
        if not got:
            return "busy: another sender is typing into %s" % pane
        why = gate()
        if why:
            return "refused: " + why
        why = _look(pane)[1]
        if why:
            return "busy: " + why
        with _room(pane):
            return _answer(pane, want, gate)


def _answer(pane, want, gate):
    end, confirmed, last = time.time() + ANSWER_WINDOW, False, SLOW
    while time.time() < end:
        d, busy = _look(pane)
        if not d:
            if not _pane_there(pane):
                return "failed: the pane closed at the dialog"
            time.sleep(0.5)  # not a redraw between two screens
            if _look(pane)[0]:
                continue
            if _shows(pane):
                last = "the dialog does not fit its pane"
                continue
            return ("copied" if want == "copy" else "continued") if confirmed else "gone"
        if busy:
            return "busy: " + busy
        if d["kind"] == "main":
            if want not in d["options"]:
                return "not-offered"
            r = _pick(pane, "main", want, end, gate)
            if want == "exit" and r is None:
                while time.time() < end + 10:
                    if not _pane_there(pane):
                        return "exited"
                    time.sleep(0.2)
                return "failed: Exit was picked but the pane is still there"
        elif (d["kind"] == "confirm-continue" and want == "continue") or (
                d["kind"] == "confirm-copy" and want == "copy"):
            r = _pick(pane, d["kind"], "yes", end, gate)
            confirmed = confirmed or r is None
        else:  # a confirm for the other option, one whose title is not known, or any confirm when the answer is Exit
            r = _pick(pane, d["kind"], "back", end)
        if r and r.startswith("refused"):
            return r
        if r and r != CHANGED:
            last = r
    return "failed: " + last


# ---------------------------------------------------------------- Copy, then follow the new session id

def _processes():
    """`ps` output, one "pid ppid" row per process; "" when it can't be run."""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,ppid="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, timeout=15, universal_newlines=True)
        return ps.stdout if ps.returncode == 0 else ""
    except (subprocess.TimeoutExpired, OSError):
        return ""


def _pane_claude_session(entry, pane, shared=False):
    """(claude_pid, session_id) of the live Claude process running inside `pane` (including under a --no-proof wrapper
    shell), or (None, None). Only the pane's own Claude counts: a Claude with another Claude above it in the pane's tree
    is one the lane started (a headless `claude -p` from its Bash tool registers sessions/<pid>.json too, with a newer
    updatedAt, no transcript and an sdk-* entrypoint), and so is any sdk-* entrypoint (issue #877).
    shared: inside scan(), take the pane's pid from the pass's list of panes and one process list for every lane
    (issue #1210). Only to see whether there is something to do: what writes the roster asks again without it."""
    roots = set()
    look = getattr(_PASS, "look", None) if shared else None
    listed = look.snap.get(pane) if look is not None and look.snap else None
    if listed is not None and listed.pid:
        roots.add(listed.pid)
    else:
        pout = mesh._tmux_out("display-message", "-p", "-t", pane, "#{pane_pid}") if pane else None
        if pout and pout.strip().isdigit():
            roots.add(int(pout.strip()))
    if entry.get("pid"):
        try:
            roots.add(int(entry["pid"]))
        except (ValueError, TypeError):
            pass
    if not roots:
        return None, None
    tree = set(roots)
    if look is None:
        out = _processes()
    else:
        if not look.procs:  # none yet, or ps failed
            look.procs = _processes()
        out = look.procs
    parent = {}
    if out:
        children = {}
        for ln in out.splitlines():
            parts = ln.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                children.setdefault(int(parts[1]), []).append(int(parts[0]))
                parent[int(parts[0])] = int(parts[1])
        q = list(tree)
        while q:
            cur = q.pop()
            for ch in children.get(cur, ()):
                if ch not in tree:
                    tree.add(ch)
                    q.append(ch)
    sdir = os.path.join(mesh._claude_home(), "sessions")
    found = {}
    for p in sorted(tree):
        try:
            os.kill(p, 0)
        except PermissionError:
            pass
        except OSError:
            continue
        try:
            with open(os.path.join(sdir, "%d.json" % p)) as f:
                sess = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(sess, dict) or sess.get("pid", p) != p:
            continue
        now = sess.get("sessionId")
        if not isinstance(now, str) or not now:
            continue
        ts = sess.get("updatedAt") or sess.get("sessionSince") or 0
        found[p] = (ts if isinstance(ts, (int, float)) else 0, now, str(sess.get("entrypoint") or ""))

    def under_claude(p):
        seen, cur = set(), parent.get(p)
        while cur is not None and cur in tree and cur not in seen:
            if cur in found:
                return True
            seen.add(cur)
            cur = parent.get(cur)
        return False
    best = (-1, None, None)
    for p, (key, now, entry) in sorted(found.items()):
        if entry.startswith("sdk") or under_claude(p):
            continue
        if key >= best[0]:
            best = (key, p, now)
    return best[1], best[2]


def _rearm_if_unblocked(name):
    """When `name` holds a goal-wait marker and an unread message already unblocks it (for example an answer delivered
    while `account_dialog` was off), trigger `maybe_rearm` against the updated roster row without moving its cursor."""
    marker = mesh.read_goal_wait(name)
    if not marker:
        return
    entry = mesh.load_roster().get(name)
    if not isinstance(entry, dict):
        return
    unread = mesh.read_inbox(name, all_msgs=True)[mesh.read_cursor(name):]
    for m in unread:
        if isinstance(m, dict) and mesh.rearm_reason(m.get("from"), m.get("text"), marker):
            mesh.maybe_rearm(m.get("from"), name, m.get("text"), entry)
            return


def _adopt_copied_session(name, pane, roster_sid, old_sid, new_sid, cpid):
    """Point `name`'s roster row (and launch.json when present) at `new_sid` after Claude's Copy."""
    adopted = [False]

    def apply(r):
        row = r.get(name)
        if not isinstance(row, dict) or row.get("pane") != pane:
            return r
        if row.get("session_id") not in (roster_sid, old_sid, new_sid):
            return r
        upd = dict(row, session_id=new_sid)
        if cpid:
            upd["pid"] = cpid
        res_cmd = upd.get("resume")
        if isinstance(res_cmd, str):
            for prev in (roster_sid, old_sid):
                if prev and prev in res_cmd:
                    res_cmd = res_cmd.replace(prev, new_sid)
            upd["resume"] = res_cmd
        if not upd.get("laneId") and not upd.get("legacyLaneSession") and roster_sid and roster_sid != new_sid:
            upd["legacyLaneSession"] = roster_sid
        r[name] = upd
        adopted[0] = True
        return r

    fleet_roster.update(apply, mesh.state_dir())
    if not adopted[0]:
        return False
    lp = os.path.join(mesh.state_dir(), "launch", mesh._check_name(name) + ".launch.json")
    try:
        if os.path.isfile(lp):
            with open(lp) as f:
                ld = json.load(f)
            if isinstance(ld, dict) and ld.get("sessionId") in (roster_sid, old_sid):
                ld["sessionId"] = new_sid
                mesh._atomic_write(lp, json.dumps(ld, indent=2) + "\n", private=True)  # it holds --env values (#1024)
    except (OSError, ValueError):
        pass
    _rearm_if_unblocked(name)
    return True


def _follow_copy(name, entry, pane, old_sid):
    """Wait for Claude in `pane` to register its copied session id (`!= old_sid`) and move the roster row to it."""
    roster_sid = entry.get("session_id")
    secs = mesh._env_float("FLEET_ACCOUNT_DIALOG_COPY_WAIT", COPY_WAIT)
    end = time.time() + secs
    cpid, new_sid = None, None
    while time.time() < end:
        cpid, cand = _pane_claude_session(entry, pane)
        if cand and cand != old_sid:
            new_sid = cand
            break
        time.sleep(0.1)
    if not new_sid:
        return "failed: Copy was confirmed, but Claude did not register a new session id within %gs" % secs
    tend = min(end, time.time() + 2.0)
    while time.time() < tend and not mesh._claude_transcript(new_sid):
        time.sleep(0.05)
    if not _adopt_copied_session(name, pane, roster_sid, old_sid, new_sid, cpid):
        return "failed: Copy created session %s, but %s's roster row moved meanwhile" % (new_sid, name)
    return "copied (%s -> %s)" % (roster_sid or old_sid, new_sid)


# ---------------------------------------------------------------- Exit, then a fresh start

def _fleet_run(*args, timeout=300, **env):
    fleet = os.environ.get("FLEET_BIN") or os.path.join(os.path.dirname(HERE), "bin", "fleet")
    e = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "FLEET_NAME")}
    e.update(env, FLEET_STATE=mesh.state_dir())
    try:
        p = subprocess.run([fleet] + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=e,
                           stdin=subprocess.DEVNULL, timeout=timeout, universal_newlines=True)
    except (subprocess.TimeoutExpired, OSError) as x:
        return False, str(x)[:200]
    lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    fail = [ln for ln in lines if ln.startswith("FAIL")]
    return p.returncode == 0, ((fail or lines or ["exit %d" % p.returncode])[-1])[:300]


def handoff_path(name):
    return os.path.join(mesh.state_dir(), "handoff", mesh._check_name(name) + ".md")


def goal_path(name):
    """The /goal line of a fresh start; bin/fleet takes a launch from this very path as a relaunch."""
    return os.path.join(mesh.state_dir(), "handoff", mesh._check_name(name) + ".goal.txt")


def wants_goal(name, entry):
    """A fresh start carries a worker's goal. A standing desk never holds one (issue #1125)."""
    return (entry.get("role") or "worker") == "worker" and not fleet_goal_owner.holds_no_goal(name, entry)


def goal_condition(name, entry, sid):
    """The /goal line a fresh start of this lane needs, or None when it has no active goal. Raises when the goal is
    active but its goal file can't be found: exiting then would lose the goal."""
    state, cond, _ = mesh.transcript_goal(sid)
    if state != "active":
        return None
    m = re.search(r"Work the living goal file (/\S+\.json)\. Read it", cond or "")
    g = m.group(1) if m else entry.get("goalFile")
    if not g or not os.path.isfile(g):
        raise RuntimeError("its goal is active but the goal file was not found")
    with open(g) as f:
        rep = (json.load(f) or {}).get("reportTo") or ""
    line = mesh.rearm_condition({"goal": os.path.abspath(g), "reportTo": rep}, cond)
    more = " Your predecessor's handoff is %s: read it first." % handoff_path(name)
    try:
        line = mesh.with_check_first(line)
    except RuntimeError:  # no room: the fresh-start note in its inbox says it too
        pass
    return line + more if len(line) + len(more) <= 4000 else line


def _relay_homes():
    """[(its `fleet relay` option, its folder)] of every relay this fleet is on (issue #888)."""
    d = mesh.state_dir()
    more = sorted(glob.glob(os.path.join(glob.escape(d), "relays", "*", "relay.json")))
    return [(["--relay", "default"] if more else [], d)] + [
        (["--relay", os.path.basename(os.path.dirname(p))], os.path.dirname(p)) for p in more]


def _relay_parent(name, home):
    """True when that relay's agent runs as a side run of this lane: it ends with the lane's pane (issue #361)."""
    d = mesh.state_dir()
    try:
        with open(os.path.join(home, "relay", "agent", "side.json")) as f:
            side = json.load(f).get("id")
        row = {}
        with open(os.path.join(d, "sides.jsonl")) as f:
            for ln in f:
                r = json.loads(ln) if ln.strip() else {}
                if side and r.get("id") == side:
                    row.update(r)
        return row.get("parent") == name and row.get("status") == "running"
    except (OSError, ValueError, AttributeError):
        return False


def _commands(entry, sid):
    """The names of the session's background commands that still run, from its transcript, on one line. A Monitor is none: it is
    started again on purpose. "" also when that can't be told, so a transcript nobody can read holds no lane."""
    try:
        import fleet_bg_tasks
        import fleet_pause
        since = max(entry.get("at") or "", entry.get("resumedAt") or "")
        tasks = fleet_pause.tasks_of({"session_id": sid, "launchedAt": fleet_bg_tasks.epoch(since)})
        return "; ".join(dict.fromkeys(fleet_bg_tasks.plain(t) for t in tasks if t["tool"] != "Monitor"))
    except Exception:  # noqa: BLE001
        return ""


# what holds a lane alone: the account rollover goes on with the others meanwhile
COMMAND_RUNS = "busy: a background command still runs"


def _dialog_gone(pane):
    """Two readable screens without the dialog: a failed read, a blank or a half-drawn screen proves nothing."""
    for again in (False, True):
        if again:
            time.sleep(0.5)
        got = mesh._read_screen(pane)
        if not got or not (got[0] or "").strip() or mesh.account_dialog(got[0]):
            return False
    return True


def _command_over(name, sid, pane):
    """The dialog is gone or nothing runs now: the next command gets its own full wait."""
    row = _row(name, sid, pane)
    if row.pop("commandSince", None):
        _save_try(name, row if any(v for k, v in row.items() if k not in ("sid", "pane")) else None)


def _command_holds(name, entry, sid, pane):
    """issue #1124: Exit ends the session's background commands, so one that runs holds the lane as an open turn does, but
    never past the rollover's move bound: a lane at its usage limit must still move. "busy: ..." while it holds."""
    runs = _commands(entry, sid)
    if not runs:
        _command_over(name, sid, pane)
        return None
    import fleet_account_rollover
    row = _row(name, sid, pane)
    if not row.get("commandSince"):
        row["commandSince"] = time.time()
        _save_try(name, row)
        mesh.log("account-dialog %s: waits for a background command before Exit: %s" % (name, runs))
    if time.time() - row["commandSince"] >= fleet_account_rollover.move_secs():
        return None
    return COMMAND_RUNS + ", which Exit would end: %s" % runs


def fresh(name, entry, sid, pane):
    """Write the handoff (and the goal line), pick Exit, reopen fresh. Nothing is pressed unless both are on disk."""
    why = refusal(sid)
    if why:
        return "refused: " + why
    hp = handoff_path(name)
    try:
        cond = goal_condition(name, entry, sid) if wants_goal(name, entry) else None
        if os.path.exists(hp):
            shutil.copy2(hp, hp[:-3] + ".prev.md")
        t0 = time.time()
        # issue #792: the new session runs under another Claude account, so its handoff quotes nothing of the old one
        ok, out = _fleet_run("handoff", name, "--pointers", timeout=120)
        if not ok or not os.path.isfile(hp) or not os.path.getsize(hp) or os.path.getmtime(hp) < t0 - 2:
            return "failed: no new handoff, so nothing was pressed (%s)" % out
        args = ["reopen", name, "--fresh"]
        if cond:
            mesh._atomic_write(goal_path(name), cond + "\n")
            args.append("--with-goal")
    except Exception as e:
        return "failed: %s, so nothing was pressed" % e
    relays = [pick for pick, home in _relay_homes() if _relay_parent(name, home)]
    runs = _commands(entry, sid)
    res = press(pane, sid, "exit")
    if res != "exited":
        return res
    for left in (1, 0):  # the ended Claude may hold the lane's name for a moment
        ok, out = _fleet_run(*args, FLEET_REOPEN_NO_SPEND_GUARD="1")
        new = (mesh.load_roster().get(name) or {}).get("pane")
        if ok or not left or (new and new != pane and _pane_there(new)):
            break
        time.sleep(3)
    for pick in relays:
        rok, rout = _fleet_run("relay", "start", "--parent", name, *pick, timeout=60)
        mesh.log("account-dialog %s: relay agent start: %s" % (name, "ok" if rok else rout))
    if not ok:
        return "stopped: Exit was picked and the handoff is %s, but the fresh start failed (%s)%s" % (
            hp, out, ". Exit ended a background command that still ran: %s" % runs if runs else "")
    try:
        mesh.deliver(FROM, name, "You are a fresh start of %s: the Claude login changed and the old session was closed. "
                     "Your predecessor's handoff is %s. Read it and your unread inbox, then go on. %s%s"
                     % (name, hp, mesh.CHECK_FIRST, " A background command still ran there and was ended with it: %s. "
                        "Look at what it left before you start it again." % runs if runs else ""))
    except Exception as e:
        mesh.log("account-dialog %s: the fresh-start note was not sent: %s" % (name, e))
    return "fresh: new session from %s%s" % (hp, ", goal set again" if cond else "")


# ---------------------------------------------------------------- one lane, with its failed tries

def _dir():
    d = os.path.join(mesh.state_dir(), "account-dialog")
    os.makedirs(d, exist_ok=True)
    return d


def load_tries():
    try:
        with open(os.path.join(_dir(), "tries.json")) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_try(name, row):
    d = load_tries()
    if row is None and name not in d:
        return
    d.pop(name, None)
    if row is not None:
        d[name] = row
    mesh._atomic_write(os.path.join(_dir(), "tries.json"), json.dumps(d, indent=2, sort_keys=True) + "\n")


def gave_up(name, sid, pane):
    """The tries are per session and pane: a reopen onto the dialog again is a new case."""
    r = load_tries().get(name) or {}
    return r.get("sid") == sid and r.get("pane") == pane and bool(r.get("gaveUp"))


def _hand_over(name, res):
    """One ask: to AUTH; to ROUTE when the lane is AUTH, when AUTH can't be asked, or when the lane is simply down."""
    if res.startswith("stopped"):
        todo = "Look at it (fleet ls); if it is down: fleet reopen %s --fresh" % name
    elif name == "AUTH":
        todo = "AUTH itself is stopped there: answer it in the pane (fleet attach AUTH)"
    else:
        ok, out = _fleet_run("auth", "ask", "--what", "%s: Claude account dialog, the kit did not get past it" % name,
                             "--why", res, timeout=60, FLEET_NAME=name)
        if ok:
            return
        todo = "AUTH could not be asked (%s): hand it over with fleet auth ask" % out
    to = mesh.orch_name()
    if name == to:
        to = os.environ.get("FLEET_DECIDE") or "DECIDE"
    mesh.deliver(FROM, to, "ACCOUNT-DIALOG %s: %s. %s" % (name, res, todo))


def entry_of(name):
    """(entry, sid, pane) of a live Claude tmux lane in its own pane (issue #388), or None. sid is what its process
    runs now."""
    e = mesh.roster_row(name)
    if (not isinstance(e, dict) or (e.get("cli") or "claude") != "claude" or e.get("transport") == "acp"
            or e.get("status", "live") != "live" or not e.get("pane") or not e.get("session_id")
            or mesh.not_own_pane(name, e)):
        return None
    return e, mesh.swapped_session(e) or e["session_id"], e["pane"]


_PASS = threading.local()  # .look: the running scan()'s list of panes, in the thread that scans


def first_look(name, find=None):
    """find(name) (entry_of) for a step that only asks whether there is something to do. Inside scan() every lane is
    looked up in the pass's one list of panes; what a step then does to a pane starts with still_so()."""
    look = getattr(_PASS, "look", None)
    if look is None:
        return (find or entry_of)(name)
    with mesh.pane_owner().sharing(look):
        return (find or entry_of)(name)


BATCH = 64  # panes per tmux call: a command line much longer than this is one tmux refuses


def _screens(panes):
    """{pane: its screen} of those one tmux call per BATCH panes could read (issue #1210). A pane that is gone ends the
    chain of commands there: it and the ones after it are left out, and are read one by one."""
    out = {}
    mark = "fleet-screen-%s" % os.urandom(8).hex()  # nothing on a screen can spell it
    for first in range(0, len(panes), BATCH):
        part, argv = panes[first:first + BATCH], []
        for i, pane in enumerate(part):
            argv += [";", "display-message", "-p", "%s-%d-from" % (mark, i), ";", "capture-pane", "-p", "-e", "-t",
                     pane, ";", "display-message", "-p", "%s-%d-to" % (mark, i)]
        try:
            text = fleet_rows.run(mesh._tmux_argv(*argv[1:]), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=15).stdout or ""
        except (subprocess.TimeoutExpired, OSError):
            continue
        for i, pane in enumerate(part):
            _, started, rest = text.partition("%s-%d-from\n" % (mark, i))
            screen, ended, _ = rest.partition("%s-%d-to\n" % (mark, i))
            if started and ended:
                out[pane] = screen
    return out


def _glimpse(pane):
    """The pane's screen as the running pass read it, every lane's in one call, or None: read it alone."""
    look = getattr(_PASS, "look", None)
    if look is None:
        return None
    if look.screens is None:
        look.screens = _screens([p for p in look.panes if look.snap and p in look.snap])
    return look.screens.get(pane)


def shows_now(pane, parse, fresh):
    """fresh(pane), whether the pane shows a dialog, at a pass's price: its "no" stands until the next pass, and a "yes"
    of parse() on the pass's screen is read again before anything acts on it."""
    screen = _glimpse(pane)
    if screen is not None and not parse(screen):
        return False
    return fresh(pane)


def _seen(pane):
    """_pane_there(pane), from the pass's list of panes when there is one."""
    look = getattr(_PASS, "look", None)
    return pane in look.snap if look is not None and look.snap else _pane_there(pane)


def still_so(name, got, find=None):
    """The lane read again right before a step acts on it (issue #388): the new (entry, sid, pane), or None when it is
    not in the pane or the session `got` named any more. Outside scan() `got` was read just now."""
    stopped.forget(got[1])  # and whatever reads its transcript from here on searches for it again (issue #1210)
    if getattr(_PASS, "look", None) is None:
        return got
    now = (find or entry_of)(name)
    return now if now and now[1:] == got[1:] else None


def _row(name, sid, pane):
    r = load_tries().get(name) or {}
    return r if r.get("sid") == sid and r.get("pane") == pane else {"sid": sid, "pane": pane, "fails": 0}


def _refused_turn(sid):
    """The id of the "nothing was sent" stop the session sits at now, or None. Not while it works on a message already."""
    r = stopped.stop(sid, stopped.LOGIN)
    return stopped.row_id(r) if r and mesh.claude_session_status(sid) in (None, "idle", "waiting", "shell") else None


def _message(name):
    return ("[fleet] The Claude login changed in the middle of your turn and stopped it: go on with your work. %s Then read "
            "peer_inbox." % stopped.check_first(name))


def _nudge(name, entry, sid, pane, stop):
    """One message to a session that sits at stop `stop`. "dialog" when the account dialog is open now, "went on" when the
    session goes on without one, "busy: ..." when nothing was sent, else why it did not work."""
    why = refusal(sid)
    if why:
        return "refused: " + why
    if mesh.no_type(entry) and mode() not in MODES:
        return "busy: its pane never gets typed keys and its hook waits only with the setting on; send it a message"
    secs, row = mesh._env_float("FLEET_ACCOUNT_DIALOG_WOKE", WOKE), _row(name, sid, pane)
    if row.get("woke") != stop:
        if row.get("wakes", 0) >= MAX_FAILS:
            return "unmoved: its turn was refused again after %d messages" % MAX_FAILS
        before = dict(row)
        row.update(woke=stop, wokeAt=time.time(), wakes=row.get("wakes", 0) + 1)
        _save_try(name, row)  # first: a watcher that dies here must not send a second one
        ok, why = stopped.wake(FROM, name, entry, sid, pane, stopped.LOGIN, stop, _message(name))
        if ok is None:
            before.setdefault("busySince", time.time())
            stuck = not before.get("told") and time.time() - before["busySince"] >= 4 * secs
            if stuck:
                before["told"] = True
            _save_try(name, before)
            if stuck:
                _hand_over(name, "its turn was stopped by the login change and its pane can't take a message (%s); it goes "
                           "on by itself once the input box is empty" % why)
            return "busy: " + why
        row.pop("busySince", None)
        row.pop("told", None)
        _save_try(name, row)
        if not ok:
            return "unmoved: the one message did not go out right (%s)" % why
        if why.startswith("skipped"):
            return "went on"
        mesh.log("account-dialog %s: sent one message, its turn was stopped by the login change (%s)" % (name, why))
    while True:
        if _shows(pane):
            return "dialog"
        got = stopped.since(sid, stop, stopped.LOGIN)
        if got != "pending":
            return "went on" if got == "ok" else "busy: its turn was refused again"
        if time.time() - row["wokeAt"] > secs:
            return "unmoved: one message changed nothing" if stopped.stop(sid, stopped.LOGIN) else "went on"
        time.sleep(0.3)


def _no_adopt(name, sid, pane, now_sid, why):
    """The pane runs another session than the roster's, with no dialog on screen and no stopped turn, and the kit may
    not adopt it. That is no AUTH ask: there is no dialog for AUTH to answer, and the lane goes on working (fleet tick's
    session-changed line shows the mismatch). Logged once per case, then "none" (issue #877: it used to ask AUTH, clear
    the try because no dialog was up, and ask again every other round)."""
    row = _row(name, sid, pane)
    seen = [now_sid, why]
    if row.get("noAdopt") != seen:
        row["noAdopt"] = seen
        _save_try(name, row)
        mesh.log("account-dialog %s: not adopting session %s, no dialog on screen and no ask: %s" % (name, now_sid, why))
    return "none"


def handle(name, how, only_continue=False, explicit=False):
    """Get lane `name` past the dialog by mode `how` (as pick() reads it for the session's two accounts; explicit: a
    --mode the caller typed); a lane whose turn was refused gets its one message first. The result string; "none" when
    there is nothing to do."""
    got = first_look(name)
    if not got:
        return "none"
    e, sid, pane = got
    asked = how
    stop = None
    already = None
    if not shows_now(pane, mesh.account_dialog, _shows):
        if _row(name, sid, pane).get("commandSince") and _dialog_gone(pane) and still_so(name, got):
            _command_over(name, sid, pane)
        stop = None if only_continue or not _seen(pane) else _refused_turn(sid)
        if not stop:
            if _seen(pane):  # adopting a fork that exists presses no Copy
                cpid, now_sid = _pane_claude_session(e, pane, shared=True)
                # pick() reads transcripts and the vault: asked only once there is a fork (issue #1210)
                if now_sid and now_sid != e["session_id"] and (asked == "copy" or pick(asked, sid, explicit) == "copy"):
                    if getattr(_PASS, "look", None) is not None:  # the roster is written from a screen and a list read now
                        if _shows(pane):
                            return "none"  # a dialog opened after the look: the next pass answers it
                        cpid, now_sid = _pane_claude_session(e, pane)
                        if not now_sid or now_sid == e["session_id"]:
                            return "none"
                    if not still_so(name, got):  # last: the process list can take a while
                        return "none"
                    if not mesh._claude_transcript(now_sid):
                        return "none"  # nothing to adopt yet (or a headless child): the next round looks again (#877)
                    # a roster id with no transcript is no session to keep (a wrong adopt, #877): it moves back to the
                    # pane's own one, which is checked as always
                    had = mesh._claude_transcript(e["session_id"])
                    why = (refusal(e["session_id"]) if had else None) or refusal(now_sid)
                    if why:
                        return _no_adopt(name, sid, pane, now_sid, why)
                    if _adopt_copied_session(name, pane, e["session_id"], e["session_id"], now_sid, cpid):
                        already = "copied (%s -> %s)" % (e["session_id"], now_sid)
            if not already:
                return "none"
    if not already:
        got = still_so(name, got)
        if not got:
            return "none"
        e = got[0]
        if stop and getattr(_PASS, "look", None) is not None:  # a message follows reads made now, not the look's
            if _shows(pane):
                stop = None  # a dialog opened after the look: it is answered, and nothing is sent
            elif _refused_turn(sid) != stop:
                return "none"
    if mesh.lane_parking(name):
        return "busy: the lane is being parked"
    if not already:
        how = pick(asked, sid, explicit)
    if already:
        res = already
    else:
        res = _nudge(name, e, sid, pane, stop) if stop else "dialog"
        if res == "dialog":
            if how == "continue":
                res = press(pane, sid, "continue")
            elif how == "copy":
                res = press(pane, sid, "copy")
                if res == "copied":
                    res = _follow_copy(name, e, pane, sid)
            else:
                res = "not-offered"
            if res == "not-offered" and not only_continue:
                # a typed --mode goes on at once, and so does one with the setting off: no watcher would look again
                hold = None if explicit or mode() not in MODES else _command_holds(name, e, sid, pane)
                res = hold or fresh(name, e, sid, pane)
    if res.startswith(("busy", "gone", "not-offered")):
        return res
    mesh.log("account-dialog %s: %s" % (name, res))
    row = _row(name, sid, pane)
    if res.startswith(("continued", "copied", "fresh", "went on")):
        if res.startswith("continued"):
            _rearm_if_unblocked(name)
        # the count of messages ends only once the model answered: a session refused again and again must end at AUTH
        row.update(fails=0, gaveUp=False)
        _save_try(name, row if row.get("woke") and not res.startswith(("fresh", "copied")) else None)
        return res
    told = row.get("gaveUp")
    row.update(fails=row["fails"] + 1, last=res, at=mesh.now())
    # trying again won't change those (and after a confirmed Copy the dialog is already gone);
    # "unmoved" is only about the message: a dialog that opens later is still answered
    row["gaveUp"] = "unmoved" if res.startswith("unmoved") else (
        res.startswith(("refused", "stopped", "failed: Copy ")) or row["fails"] >= MAX_FAILS)
    _save_try(name, row)
    if row["gaveUp"] and not told:
        _hand_over(name, res)
    return res


def pending(name):
    """True while the watcher may still get lane `name` past the dialog (fleet_mesh's goal re-arm then keeps waiting)."""
    got = entry_of(name)
    return bool(got) and mode() in MODES and not gave_up(name, got[1], got[2]) and not ensure().startswith("WARN")


# ---------------------------------------------------------------- the watcher

def _rollover_holds(name):
    try:
        import fleet_account_rollover
        return fleet_account_rollover.holds(name)
    except Exception:  # noqa: BLE001  fails open: the watcher answers as before
        return False


def _watch_lane(name):
    """The account dialog's step for one lane: "none" when there is nothing to do, else what happened."""
    got = first_look(name)
    if not got:
        return "none"
    _, sid, pane = got
    if _rollover_holds(name):
        return "none"  # issue #862: the account rollover takes this lane in its own order
    row = _row(name, sid, pane)
    if row.get("woke") and stopped.since(sid, row["woke"], stopped.LOGIN) == "ok" and not _shows(pane) \
            and still_so(name, got):
        _save_try(name, None)  # it went on: the next refused turn is a new case
    if gave_up(name, sid, pane):
        if shows_now(pane, mesh.account_dialog, _shows):
            if row["gaveUp"] != "unmoved":
                return "none"
        else:
            # someone got it past: a later dialog is a new one
            if not _shows(pane) and not _look(pane)[1] and still_so(name, got) and not stopped.stop(sid, stopped.LOGIN):
                _save_try(name, None)
            return "none"
    how = mode()  # read again per lane: off by now, or a file read in the middle of a rewrite, presses nothing (issue #403)
    return handle(name, how) if how in MODES else "none"


# What the watcher looks for: (label, on() -> bool, lane(name) -> "none" or what it did). Another kind of stopped lane is
# one more row: the watcher runs while any row is on, and per lane the first row that does something ends the round.
# RIDERS (issue #784, Claude's resume-size dialog) act while the watcher runs but never start or keep it by themselves,
# so a fleet with every WATCHES row off still runs no watcher; a typed wake and the launch proof answer that dialog.
RIDERS = [(resume_dialog.FROM, resume_dialog.on, resume_dialog.step)]
WATCHES = [(FROM, lambda: mode() in MODES, _watch_lane),
           (limit.FROM, limit.on, limit.step),  # issue #378
           (agy_quota.FROM, limit.on, agy_quota.step),  # issue #662: an agy lane stopped on its quota
           (codex_limit.FROM, limit.on, codex_limit.step)]  # issue #662: a codex lane stopped on its usage limit


def watches_on():
    on = [w for w in WATCHES if w[1]()]
    return ([r for r in RIDERS if r[1]()] + on) if on else []


def _paused():
    """No key in a paused or sleeping fleet. A restore keeps the pause until every lane is back, and a lane it starts may
    open the dialog, so while it runs the watcher still helps."""
    import fleet_pause
    d = fleet_pause.read()
    return d is not None and d.get("phase") not in ("restoring", "waking")


def scan(on):
    if _paused():
        return []
    # Skip inactive rows before each handler reparses the roster (#865).
    # Handlers still check the current entry before acting on a live lane.
    live = {n: e for n, e in mesh.load_roster().items()
            if isinstance(e, dict) and e.get("status", "live") == "live"}
    names = set(live)
    order = [d for d in DESK_ORDER if d in names] + sorted(n for n in names if n not in DESK_ORDER)
    out = []
    _PASS.look = look = mesh.pane_owner().Look()
    # what the pass keeps for its looking part (issue #1210): the panes to read, their screens, the process list
    look.panes = sorted({e["pane"] for e in live.values()
                         if (e.get("cli") or "claude") == "claude" and re.fullmatch(r"%[0-9]+", str(e.get("pane")))})
    look.screens = look.procs = None
    try:
        for n in order:
            for label, _, lane in on:
                try:
                    res = lane(n)
                except Exception as e:  # one lane's bad row must not stop the others
                    res = "error: %s" % e
                    mesh.log("%s %s: %s" % (label, n, res))
                if res != "none":
                    out.append((n, "%s: %s" % (label, res)))
                    look.snap = look.screens = look.procs = None  # it did something, which can take a while: read again
                    break
    finally:
        _PASS.look = None
    return out


def live_claude_lanes():
    """Every live Claude tmux lane in its own pane, AUTH/ROUTE/DECIDE and other desks first, then sorted workers."""
    names = [n for n in mesh.load_roster() if entry_of(n)]
    return [d for d in DESK_ORDER if d in names] + sorted(n for n in names if n not in DESK_ORDER)


def answer_all(how, explicit=False):
    """Run handle(name, how) over every live Claude lane, desks first. Returns [(name, ok, res)] for lanes acted on."""
    out = []
    for n in live_claude_lanes():
        try:
            res = handle(n, how, explicit=explicit)
            if res.startswith("busy: another sender"):
                time.sleep(0.5)
                res = handle(n, how, explicit=explicit)
        except Exception as e:
            res = "error: %s" % e
            mesh.log("account-dialog %s: %s" % (n, res))
        if res == "none":
            continue
        out.append((n, res.startswith(("continued", "copied", "fresh", "went on")), res))
    return out


def _stamp_files():
    return (__file__, mesh.__file__, stopped.__file__, limit.__file__, resume_dialog.__file__, fleet_table.__file__,
            fleet_roster.__file__, fleet_roster.fleet_roster_lock.__file__)


def _stamp():
    out = []
    for f in _stamp_files():
        try:
            out.append(os.stat(f).st_mtime)
        except OSError:
            if f != fleet_roster.fleet_roster_lock.__file__:
                return None
            out.append(None)  # issue #1114: a kit up to v1.0.49 doesn't have it, so going back must start that kit's code
    return out


def run(once=False, poll=None):
    lk = open(os.path.join(_dir(), "run.lock"), "a+")
    try:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("account-dialog: another watcher already runs")
        return 0
    mesh._atomic_write(os.path.join(_dir(), "run.pid"), "%d\n" % os.getpid())
    poll = poll or mesh._env_float("FLEET_ACCOUNT_DIALOG_POLL", POLL)
    born, off, last = _stamp(), None, None
    while True:
        on = watches_on()
        tabled = fleet_table.pending()
        if on or tabled or (not once and fleet_roles.load(warn=False)[2]):  # a file that fails its check is not "off"
            off = None
        else:
            off = time.monotonic() if off is None else off
            if once or time.monotonic() - off >= OFF_FOR:
                print("account-dialog: the setting is off; the watcher ends")
                return 0
        if tabled:
            fleet_table.sweep(tabled)
        for n, res in scan(on):
            print("%s %s: %s" % (mesh.now(), n, res))
            sys.stdout.flush()
        if once:
            return 0
        time.sleep(poll if off is None else min(poll, 0.5))
        now = _stamp()
        # fleet update changed the kit: run the new code. A file that is gone must be gone on two looks: an update may be
        # half way through replacing it
        if now and now != born and (None not in now or now == last):
            lk.close()
            # issue #923: and drop a static credential an older kit's start left in the env
            os.execve(sys.executable, [sys.executable, os.path.abspath(__file__), "run", "--poll", str(poll)],
                      cred_env.clean(os.environ))
        last = now


def running():
    with open(os.path.join(_dir(), "run.lock"), "a+") as lk:
        try:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def bg_session():
    return (os.environ.get("FLEET_TMUX_SESSION") or "fleet") + "-bg"


def watcher_command():
    """The watcher window's command: a loop that starts `run` again until it ends with 0 (the setting is off). Issue
    #923: the tmux server's env reaches the loop, so `env -u` drops a static credential (fleet_cred_env) there too."""
    env = ["FLEET_STATE=%s" % shlex.quote(mesh.state_dir())]
    env += ["%s=%s" % (k, shlex.quote(os.environ[k])) for k in PASS_ENV if os.environ.get(k)]
    one = "env -u FLEET_ROLE -u FLEET_NAME %s %s %s %s run" % (
        " ".join(cred_env.unset_args()), " ".join(env), shlex.quote(sys.executable),
        shlex.quote(os.path.abspath(__file__)))
    return "sh -c %s" % shlex.quote("until %s; do sleep 2; done" % one)


def holder():
    """The pid that holds run.lock now (from run.pid), or None."""
    if not running():
        return None
    try:
        with open(os.path.join(_dir(), "run.pid")) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
    except PermissionError:
        return pid
    except (OSError, ValueError):
        return None
    return pid


def ensure():
    if not watches_on() and not fleet_table.pending():
        return "account-dialog: off"
    if running():
        return "account-dialog: already running"
    bg = bg_session()
    cmd = watcher_command()
    if mesh._run(mesh._tmux_argv("has-session", "-t", "=" + bg))[0]:
        argv = ("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=%s:" % bg, "-n", FROM, cmd)
    else:
        argv = ("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", bg, "-n", FROM, cmd)
    out, err = mesh.tmux_new_pane(*argv)
    if not (out or "").strip():
        return "WARN account-dialog: the watcher did not start in tmux session %s: %s" % (bg, err or "no pane")
    return "account-dialog: started in tmux session %s (pane %s)" % (bg, out.strip())


def check(name):
    """Dry run for one lane: lines to print, and True when `answer` would be allowed to press something now."""
    e = mesh.load_roster().get(name)
    if not isinstance(e, dict) or not e.get("session_id"):
        return ["no session in the roster"], False
    got = entry_of(name)
    sid = got[1] if got else e["session_id"]
    d, busy = _look(got[2]) if got else (None, "not a live Claude tmux lane")
    part = bool(got) and not d and _shows(got[2])
    stop = bool(got) and not d and not part and bool(_refused_turn(sid))
    why = refusal(sid)
    same = owner.session_owner_ids(sid) == owner.signed_in_ids()
    out = ["session %s" % sid,
           "dialog %s" % ("%s, offers %s, cursor on %s" % (d["kind"], " ".join(d["options"]), d["cursor"]) if d else
                          "cut off by a small pane; answer would grow the pane first" if part else
                          "stopped: the turn was refused, the dialog opens on the next message; answer would send one"
                          if stop else "none"),
           "keys %s" % ("held: " + busy if busy else "free"),
           "accounts %s" % (why or ("allowed; the session's is the signed-in one, so a resume shows no dialog" if same
                                    else "allowed, two different ones")),
           "copy %s" % ("the default: both accounts are personal gmail" if gmail_pair(sid) else
                        "not used: the accounts are not two personal gmail ones")]
    try:
        cond = goal_condition(name, e, sid) if wants_goal(name, e) else None
        goal = "would be set again" if cond else "none active"
    except Exception as x:
        goal = "fresh would press nothing: %s" % x
    out.append("goal %s" % goal)
    return out, bool(d or part or stop) and not busy and not why


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet account-dialog", description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd")
    r = sp.add_parser("run")
    r.add_argument("--once", action="store_true")
    r.add_argument("--poll", type=float)
    e = sp.add_parser("ensure")
    e.add_argument("--max", type=int, default=0, help="end after this many seconds (the mesh servers' check)")
    sp.add_parser("status")
    a = sp.add_parser("answer")
    a.add_argument("name", nargs="?")
    a.add_argument("--all", action="store_true", dest="all_lanes",
                   help="every live Claude lane, desks first (for an account swap)")
    a.add_argument("--mode", choices=MODES)
    c = sp.add_parser("check")
    c.add_argument("name", nargs="?")
    c.add_argument("--all", action="store_true", dest="all_lanes",
                   help="every live Claude lane, desks first")
    p = sp.add_parser("proof", help="bin/fleet's resume proof: Continue or Copy (Copy between two personal gmail "
                       "accounts, also under fresh); exit 0 when the lane is past the dialog")
    p.add_argument("name")
    t = sp.add_parser("takes", help="exit 0 while the watcher may still get lane NAME past the dialog, 1 when it is AUTH's")
    t.add_argument("name")
    o = ap.parse_args(argv)
    if o.cmd == "run":
        return run(o.once, o.poll)
    if o.cmd == "ensure":
        signal.alarm(o.max)
        print(ensure())
        return 0
    if o.cmd == "status":
        print("setting %s\nwatcher %s\nvaulted accounts %d" % (mode(), "running" if running() else "not running",
                                                              len(vault())))
        for n, row in sorted(load_tries().items()):
            if not row.get("last"):
                continue
            print("%s: %d failed, %slast %s: %s" % (n, row.get("fails", 0), "handed over, " if row.get("gaveUp") else "",
                                                    row.get("at"), row.get("last")))
        return 0
    if o.cmd == "check":
        if bool(o.name) == bool(o.all_lanes):
            print("FAIL account-dialog check: pass a lane NAME or --all (not both)")
            return 2
        if o.all_lanes:
            any_ready = False
            for n in live_claude_lanes():
                lines, ready = check(n)
                any_ready = any_ready or ready
                print("\n".join(["== %s ==" % n] + lines + [
                    "answer would %s" % ("press keys now" if ready else "press nothing now")]))
            return 0 if any_ready else 1
        lines, ready = check(o.name)
        print("\n".join(lines + ["answer would %s" % ("press keys now" if ready else "press nothing now")]))
        return 0 if ready else 1
    if o.cmd == "answer":
        if bool(o.name) == bool(o.all_lanes):
            print("FAIL account-dialog answer: pass a lane NAME or --all (not both)")
            return 2
        how = o.mode or mode()
        target = "--all" if o.all_lanes else o.name
        if how not in MODES:
            print("FAIL account-dialog %s: the setting is off; pass --mode copy, --mode continue or --mode fresh"
                  % target)
            return 2
        if o.all_lanes:
            rows = answer_all(how, explicit=bool(o.mode))
            if not rows:
                print("OK account-dialog --all: no live Claude lane needed an answer")
                return 0
            fails = 0
            for n, ok, res in rows:
                if not ok:
                    fails += 1
                print("%s account-dialog %s: %s" % ("OK" if ok else "FAIL", n, res))
                sys.stdout.flush()
            return 1 if fails else 0
        res = handle(o.name, how, explicit=bool(o.mode))
        ok = res.startswith(("continued", "copied", "fresh", "went on"))
        print("%s account-dialog %s: %s" % ("OK" if ok else "FAIL", o.name,
                                            "no account dialog in its pane" if res == "none" else res))
        return 0 if ok else 1
    if o.cmd == "proof":
        res, end = "not-offered", time.time() + 30
        while True:
            how = mode()
            if how not in MODES:  # fresh too: between two personal gmail accounts pick() makes it copy
                break
            res = handle(o.name, how, only_continue=True)
            if not res.startswith("busy") or time.time() > end:  # busy: the watcher may be at the same pane
                break
            time.sleep(0.5)
        print(res)
        return 0 if res.startswith(("continued", "copied", "gone", "none")) else 1
    if o.cmd == "takes":
        return 0 if pending(o.name) else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    # the imported module, not this script's own copy: the steps in other modules import it, and what a pass keeps for
    # its looking part (_PASS) must be one thing for all of them
    import fleet_account_dialog
    sys.exit(fleet_account_dialog.main(sys.argv[1:]))
