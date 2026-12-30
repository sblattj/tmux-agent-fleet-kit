#!/usr/bin/env python3
"""A Claude session whose turn ended on one of Claude's own API errors: which one, and one message that starts the next turn
(issues #374 and #378). Shared by the watcher's kinds of stopped lanes; each decides when to wake and what to say.

  stop(sid)       the error row the session sits at now, from the transcript's last main-chain row. The screen never decides
                  that, so quoted text can't, and any later message or answer ends the state.
  since(...)      what came after a stop: the model answered, the same error again, or nothing yet
  wake(...)       one message: typed into an empty, quiet input box; for a desk whose pane never gets typed keys (DECIDE) an
                  inbox line plus a signal file that its StopFailure hook waits for
  hook NAME       that hook (asyncRewake: exit 2 starts a turn with the text). It waits only for its own signal, so an
                  unread inbox line can't start turns into the same error.
Python 3.9+ stdlib only.
"""
import contextlib
import io
import json
import marshal
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402

TAIL = 1 << 20
HOOK_MAX = 8 * 86400  # seconds the hook waits: longer than a weekly limit; its timeout in roles/decide.claude.json is above it
LOGIN = "stored_login_refused"  # the login changed in the middle of the turn
LIMIT = "usage_limit_reached"
# apiError -> (roles.toml key, the values that turn its wake on): the hook waits for nothing else
SETTINGS = {LOGIN: ("account_dialog", ("fresh", "copy", "continue")), LIMIT: ("limit_resume", ("on",))}


def rows(sid):
    """The parsed rows in the transcript's last TAIL bytes."""
    p = mesh._claude_transcript(sid)
    try:
        size = os.path.getsize(p) if p else 0
    except OSError:
        size = 0
    return mesh._rows_since(sid, max(0, size - TAIL)) if size else []  # a cut first row does not parse and is dropped


def main_row(r):
    """"error" (Claude's own), "reply" (the model), "user", or None for a row that says nothing about the main conversation."""
    if r.get("type") not in ("user", "assistant") or r.get("isSidechain") or r.get("isMeta"):
        return None
    if r["type"] == "assistant":
        m = r.get("message")
        return "error" if r.get("isApiErrorMessage") or (isinstance(m, dict) and m.get("model") == "<synthetic>") else "reply"
    text = (mesh._user_text(r) or "").lstrip()
    if text.startswith(("<local-command", "<command-")) and not mesh._goal_set_row(r):
        return None
    return "user"


def row_id(r):
    return r.get("uuid") or r.get("timestamp")


def api_error(r):
    return r.get("apiError") if main_row(r) == "error" and r.get("isApiErrorMessage") else None


CHUNK = 1 << 16  # how much of a transcript's end is read before more of it (up to TAIL) is
_LAST = {}  # transcript path -> mesh._Kept of its last main row: an unchanged transcript is not read again


def _end_rows(path, size):
    """The parsed rows of the transcript's last TAIL bytes, newest first, read from the end a chunk at a time."""
    floor, end, more, part = max(0, size - TAIL), size, CHUNK, b""
    with open(path, "rb") as f:
        while end > floor:
            start = max(floor, end - more)
            f.seek(start)
            lines = (f.read(end - start) + part).split(b"\n")
            part = lines.pop(0) if start > floor else b""  # the chunk's first row may begin before it
            for ln in reversed(lines):
                try:
                    r = json.loads(ln.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(r, dict):
                    yield r
            end, more = start, more * 2


FIND_EVERY = 60  # seconds: how long a found transcript's path is used before the project folders are searched again
_AT = {}  # (Claude's home, session id) -> (its transcript, when found), so a pass does not search every project folder


def _transcript(sid):
    if not isinstance(sid, str):
        return None
    key = mesh._claude_home(), sid
    got = _AT.get(key)
    if got and time.monotonic() - got[1] < FIND_EVERY and os.path.exists(got[0]):
        return got[0]
    p = mesh._claude_transcript(sid)
    if p:
        _AT[key] = p, time.monotonic()
    return p


def forget(sid):
    """Search for the session's transcript again at the next read: what is about to act never reads by a kept path."""
    if isinstance(sid, str):  # a damaged roster row can hold anything, and nothing was kept for it
        _AT.pop((mesh._claude_home(), sid), None)


def last_main(sid):
    """The last row of the main conversation in the transcript's last TAIL bytes, or None (issue #1210)."""
    p = _transcript(sid)
    if not p:
        return None
    kept = _LAST.get(p)
    got = kept.get(p) if kept else None
    if got:
        return marshal.loads(got[0][0][1]) if got[0] else None
    try:
        with open(p, "rb") as f:
            before, began = os.fstat(f.fileno()), time.time_ns()
        found = next((r for r in _end_rows(p, before.st_size) if main_row(r)), None)
        after = os.stat(p)
    except OSError:
        return None
    _LAST.setdefault(p, mesh._Kept()).put(p, before, after, began, [("", found)] if found else [])
    return found


def stop(sid, error, rs=None):
    """The transcript row of `error` (an apiError value) the session sits at now, or None."""
    if rs is None:
        r = last_main(sid)
    else:
        r = next((r for r in reversed(rs) if main_row(r)), None)
    return r if r and api_error(r) == error else None


def since(sid, row, error, rs=None):
    """What came after the stop with id `row`: "ok" (the model answered), "again" (the same error) or "pending"."""
    seen = False
    for r in rows(sid) if rs is None else rs:
        if not seen:
            seen = row_id(r) == row
        elif main_row(r) == "reply":
            return "ok"
        elif api_error(r) == error:
            return "again"
    return "pending" if seen else "ok"  # the row is far behind the tail: the session went on


def check_first(name):
    """mesh.CHECK_FIRST; the desk that others ask has nobody but the human to ask."""
    return mesh.CHECK_FIRST.replace("ask DECIDE", "ask the human") if name == mesh.desk_name() else mesh.CHECK_FIRST


# ---------------------------------------------------------------- the wake

def signal_path(name):
    return os.path.join(mesh.state_dir(), "wake", "%s.stopped-go" % mesh._check_name(name))


def wake(frm, name, entry, sid, pane, error, row, text):
    """Send `text` once, while the session still sits at the stop with id `row`. (True, how), (False, why), or
    (None, why) when nothing went out because the pane can't take it now. "skipped" in `how`: it had gone on already."""
    if mesh.no_type(entry):
        os.makedirs(os.path.dirname(signal_path(name)), exist_ok=True)
        mesh.deliver(frm, name, text)
        mesh._atomic_write(signal_path(name), json.dumps({"row": row, "text": text}) + "\n")  # last: the hook marks the line as rung
        return True, "inbox line and doorbell"

    def still():
        forget(sid)  # about to type: never by a kept path
        r = stop(sid, error)
        return bool(r) and row_id(r) == row
    why = mesh.not_own_pane(name, dict(entry, pane=pane))  # issue #388
    if why:
        return False, why
    ok, why = mesh.type_wake(pane, text, "claude", still)
    if ok is None and "in flight" in why:  # it was pasted: another try could be a second message
        return False, why
    return ok, why


def _take_signal(name, sid):
    """The text, once per signal: it must name the stop the session sits at now (not the one read when the hook started:
    that can be the one before), and it is removed, so the next stop's hook can't use it again."""
    try:
        with open(signal_path(name)) as f:
            d = json.load(f)
        forget(sid)  # about to hand a message over: never by a kept path
        if not any(r and row_id(r) == d["row"] for r in (stop(sid, e) for e in SETTINGS)):
            return None
        os.unlink(signal_path(name))
        return d["text"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _waits_for(sid):
    return any(stop(sid, e) for e, (key, vals) in SETTINGS.items() if fleet_roles.resolve(key)[0] in vals)


def hook(name, payload):
    """(exit code, stderr). Another failure, or the settings off: 0 at once, before it takes the doorbell over from the
    waiter that may still run."""
    sid = payload.get("session_id") if isinstance(payload, dict) else None
    if not name or not sid or not any(fleet_roles.resolve(k)[0] in v for k, v in SETTINGS.values()):
        return 0, ""
    end = time.time() + 5
    while not _waits_for(sid):  # the error row may be written a moment after the hook starts
        if time.time() > end:
            return 0, ""
        time.sleep(0.2)
    me = os.getpid()
    os.makedirs(os.path.dirname(signal_path(name)), exist_ok=True)
    mesh._atomic_write(mesh._rewake_pid_path(name), "%d\n" % me)
    start, poll = time.time(), mesh._env_float("FLEET_REWAKE_POLL", 2)
    while time.time() - start < mesh._env_float("FLEET_STOPPED_HOOK_MAX", HOOK_MAX):
        if mesh._rewake_owner(name) != me:
            return 0, ""
        text = _take_signal(name, sid)
        if text:
            mesh.mark_woken(name)
            mesh.log("stopped %s: the doorbell started a turn (no keys typed)" % name)
            return 2, text
        time.sleep(poll)
    return 0, ""


def main(argv):
    if argv[:1] != ["hook"]:
        print("usage: fleet_stopped.py hook NAME   (the watcher is: fleet account-dialog run)")
        return 2
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
            return 0
        with contextlib.redirect_stderr(io.StringIO()):  # mesh.log prints there, and stderr is the message
            code, text = hook(argv[1] if len(argv) > 1 else os.environ.get("FLEET_NAME", ""), payload)
    except Exception as e:  # a broken doorbell must not start turns
        mesh.log("stopped hook error: %s" % e)
        return 0
    if text:
        sys.stderr.write(text + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
