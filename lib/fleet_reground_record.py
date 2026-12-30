"""The note that `fleet reground` ran in a lane, and the check decision_open makes on it (issue #1195).

  fleet_reground_record.py run [ARGS...]    what `fleet reground ARGS` runs: the report, its output and exit code. Then, in a
                                            lane and only when ARGS asked for the whole report and it exited 0, it writes
                                            $FLEET_STATE/reground/<lane>.json: {"at", "topic"}.

fleet_reground.py itself stays read-only. INBOX, AUTH and OUTBOX need a note of their own from the last 60 minutes to open a
call with a recommended option; roles.toml `reground_check` = "on" (kit default) | "off".
"""
import datetime as dt
import json
import os
import sys
import tempfile
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ROLES = ("inbox", "auth", "outbox")
MAX_AGE = 3600  # seconds


def here():
    """(lane, role) of the lane this process runs in, as far as known: its environment, or for a desk that
    `fleet desks adopt` registered, whose shell has no FLEET_NAME, that desk's row (issue #824)."""
    lane = (os.environ.get("FLEET_NAME") or "").strip()
    if lane:
        return lane, os.environ.get("FLEET_ROLE") or ""
    try:
        import fleet_desk_adopt
        return fleet_desk_adopt.identity() or ("", "")
    except Exception:  # the lookup never stops a report or a call
        return "", ""


def path(state, lane):
    """The lane's note. Any character that could leave the folder is escaped."""
    return os.path.join(state, "reground", quote(lane, safe="") + ".json")


def whole_report(args):
    """(True, topic) when these `fleet reground` arguments ask for the report; `sources`, `check-quote` and help don't."""
    args = [a for a in args if a != "--json"]
    if not args:
        return True, None
    if len(args) == 2 and args[0] == "--topic":
        return True, args[1]
    return False, None


def write(state, lane, topic, now=None):
    p = path(state, lane)
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    at = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".note-")  # mode 600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"at": at, "topic": topic}, f)
        os.replace(tmp, p)
    except BaseException:
        os.unlink(tmp)
        raise


def fresh(state, lane, now=None):
    """True when this lane's note is less than MAX_AGE old. One that is missing, unreadable or from the future is not."""
    try:
        with open(path(state, lane), encoding="utf-8") as f:
            at = json.load(f)["at"]
        t = dt.datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False
    return 0 <= ((now or dt.datetime.now(dt.timezone.utc)) - t).total_seconds() < MAX_AGE


def note(argv):
    """Write this lane's note when ARGV asked for the whole report. Never fails."""
    whole, topic = whole_report(argv)
    lane = here()[0] if whole else ""
    if lane:
        try:
            write(os.environ["FLEET_STATE"], lane, topic)
        except (OSError, KeyError, UnicodeError) as e:
            sys.stderr.write("fleet reground: could not note that it ran (%s), so a call with a rec may be refused\n"
                             % type(e).__name__)


def main(argv):
    if argv[:1] != ["run"]:
        sys.stderr.write("usage: fleet_reground_record.py run [ARGS...]\n")
        return 2
    import fleet_reground
    rc = fleet_reground.main(argv[1:])
    if rc == 0:
        try:
            if sys.stdout:  # None when the caller closed it
                sys.stdout.flush()
        except OSError:  # nobody got the whole report; Python's own exit reports the broken pipe, as before
            return rc
        note(argv[1:])
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
