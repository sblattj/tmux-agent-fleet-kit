"""Issue #353: fleet tick's heads-up for Claude's 'This session belongs to another account' dialog.

Claude Code writes `{"type": "session-owner", "accountUuid": ...}` rows into a session's transcript; on resume it
compares the last one with the signed-in account (`oauthAccount.accountUuid` in Claude's config file) and, when they
differ, opens its account dialog before the prompt. So tick can say ahead of time which parked or stopped Claude lanes
would stop on it when reopened, and ROUTE can hand them to AUTH first.

It also names a live Claude lane whose process now runs another session id than the roster's (AUTH answered the dialog
with 'Copy to <account> and continue', which starts a new session): the kit does not follow the new id.

Read-only and fail-open: an unreadable config, transcript or sessions file gives no line, never an error.
"""
import json
import os
import time

TAIL = 8 * 1024 * 1024  # owner rows recur through a transcript: the last 8 MB always hold the latest one


def _claude_home():
    return os.environ.get("FLEET_CLAUDE_HOME") or os.path.join(os.path.expanduser("~"), ".claude")


def _config_path():
    """Claude's config file: FLEET_CLAUDE_JSON; else CLAUDE_CONFIG_DIR/.claude.json; else, with FLEET_CLAUDE_HOME set to
    another dir than ~/.claude (a test or a moved home), only FLEET_CLAUDE_HOME/.claude.json, never the real one; else
    ~/.claude.json. bin/fleet-lifecycle and the lanes' own environment set FLEET_CLAUDE_HOME to plain ~/.claude, and
    Claude keeps its login beside that dir, not in it: a ~/.claude/.claude.json there is an old leftover."""
    if os.environ.get("FLEET_CLAUDE_JSON"):
        return os.environ["FLEET_CLAUDE_JSON"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json")
    home = os.path.expanduser("~")
    moved = os.environ.get("FLEET_CLAUDE_HOME")
    if moved and os.path.realpath(moved) != os.path.realpath(os.path.join(home, ".claude")):
        return os.path.join(moved, ".claude.json")
    return os.path.join(home, ".claude.json")


def ids_of(d):
    """(accountUuid, organizationUuid), lower case, of an oauthAccount or a session-owner row; None unless both are
    there (issue #374: one login can be in two organizations, so the account id alone is not enough)."""
    ids = tuple(d.get(k) for k in ("accountUuid", "organizationUuid")) if isinstance(d, dict) else ()
    return tuple(i.lower() for i in ids) if ids and all(isinstance(i, str) and i for i in ids) else None


def _signed_in():
    try:
        with open(_config_path()) as f:
            acct = json.load(f).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return {}
    return acct if isinstance(acct, dict) else {}


def signed_in_ids():
    return ids_of(_signed_in())


def signed_in_account():
    """The signed-in Claude account id, or None (no OAuth login: an API key, or an unreadable config)."""
    acct = _signed_in().get("accountUuid")
    return acct if isinstance(acct, str) and acct else None


def _transcript(sid):
    if not sid or not isinstance(sid, str):  # a damaged roster row's id names no transcript (#479)
        return None
    import glob
    fs = glob.glob(os.path.join(_claude_home(), "projects", "*", sid + ".jsonl"))
    return fs[0] if fs else None


def session_owner(sid):
    """The accountUuid of the transcript's last session-owner row, or None."""
    return (_owner_row(sid) or {}).get("accountUuid")


NEAR = 256 * 1024  # an owner row this near the end is the last one, and the rest of TAIL is not read
_OWNERS = {}  # transcript path -> (its stat, ids): an unchanged transcript is not read again (issue #1210)


def session_owner_ids(sid):
    p = _transcript(sid) if sid else None
    if not p:
        return None
    try:
        st = os.stat(p)
        key = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        kept = _OWNERS.get(p)
        if kept and kept[0] == key:
            return kept[1]
        with open(p, "rb") as f:
            f.seek(max(0, st.st_size - NEAR))
            near = f.read().split(b"\n")
    except OSError:
        return None
    for ln in reversed(near[1:] if st.st_size > NEAR else near):
        if b'"session-owner"' in ln:
            try:
                row = json.loads(ln)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "session-owner" and isinstance(row.get("accountUuid"), str):
                ids = ids_of(row)
                break
    else:
        ids = ids_of(_owner_row(sid))
    # as fleet_mesh._Kept: two writes inside one clock step can leave the same stat, so a file just written is read again
    if time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns) > 2 * 10 ** 9:
        _OWNERS[p] = key, ids
    return ids


def _owner_row(sid):
    p = _transcript(sid) if sid else None
    return owner_row_in(p) if p else None


def owner_row_in(p):
    """The last session-owner row of the transcript P, or None."""
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TAIL))
            data = f.read()
    except OSError:
        return None
    last = None
    for ln in data.split(b"\n"):
        if b'"session-owner"' not in ln:
            continue
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("type") == "session-owner" and isinstance(row.get("accountUuid"), str):
            last = row
    return last


SHOW = 5  # names shown on the summary line


def tick_lines(roster, swapped=None, pending=None, handled=None, owner_row=None):
    """WARN lines for fleet tick. swapped: fleet_mesh.swapped_session (entry -> new sid or None) for live lanes.
    pending: name -> True when the lane is likely to be reopened on its own soon (a goal-wait marker or unread mail);
    those get a line each, the other parked lanes under another account share one summary line (after a login change
    that is most of the roster, and one line each would bury the rest of tick).
    handled: session id -> True when the kit gets that session past the dialog itself (issue #374): no line.
    owner_row: (name, session id) -> the transcript's last session-owner row, from a caller that kept it (#1204)."""
    out, quiet = [], []
    acct = None
    for name in sorted(roster):
        e = roster[name]
        if not isinstance(e, dict) or (e.get("cli") or "claude") != "claude" or not e.get("session_id"):
            continue
        if e.get("status", "live") == "live":
            now = swapped(e) if swapped else None
            if now:
                out.append("WARN session changed %s: its Claude now runs session %s, the roster has %s (Claude's "
                           "'Copy to <account> and continue' starts a new session); the kit does not follow it, so a "
                           "goal re-arm can't see the lane idle and a reopen would resume the old session"
                           % (name, now, e["session_id"]))
            continue
        if acct is None:
            acct = signed_in_account() or ""
        if not acct:
            continue
        owner = (owner_row(name, e["session_id"]) or {}).get("accountUuid") if owner_row else session_owner(e["session_id"])
        if not owner or owner.lower() == acct.lower():
            continue
        if handled and handled(e["session_id"]):
            continue
        try:
            due = bool(pending and pending(name))
        except Exception:
            due = False
        if due:
            out.append("WARN account %s: its session was started under another Claude account than the one signed in "
                       "now, and a message or goal re-arm would reopen it onto Claude's account dialog. Hand it to "
                       "AUTH first: fleet auth ask --what \"%s: Claude session under another account\"" % (name, name))
        else:
            quiet.append(name)
    if quiet:
        out.append("WARN account: %d parked Claude lane(s) were started under another Claude account; a reopen stops "
                   "on Claude's account dialog (hand it to AUTH first): %s%s"
                   % (len(quiet), ", ".join(quiet[:SHOW]), " (+%d more)" % (len(quiet) - SHOW) if len(quiet) > SHOW
                      else ""))
    return out
