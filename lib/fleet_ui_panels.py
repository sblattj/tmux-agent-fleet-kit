#!/usr/bin/env python3
"""The main screen's data (docs/ui/api-v1.md "Panels", refs #989): token totals, drafts, recent decisions,
relay messages and the desks. All of it is read only but the snooze of a draft.

  burn(ctx)                     GET /api/v1/burn               fleet burn --json
  outbox(ctx)                   GET /api/v1/outbox             fleet outbox ll --json --read-only
  decisions_recent(ctx, limit)  GET /api/v1/decisions/recent   fleet decisions recent --json
  relay_messages(ctx, limit)    GET /api/v1/relay/messages     fleet relay messages --json
  desks(ctx)                    GET /api/v1/desks              fleet desk-view --json
  draft_text(ctx, mid)          GET /api/v1/outbox/<id>/text   fleet outbox text <id> --json
  snooze_draft(ctx, mid, when)  POST /api/v1/outbox/<id>/snooze  fleet outbox snooze <id> [when] --json (#1054)

Each source runs its CLI verb's own module in a child process, so there is one parser, a long read (burn takes many
seconds of CPU) never holds the hub's interpreter, and a read that hangs is killed at its timeout. One read per source
at a time, in a background thread, started only by a request: a closed client costs nothing. A request answers from the
cache; only one with nothing recent to show waits, at most WAIT seconds, on its own handler thread. No source can hold
or fail another: each has its own entry, child, timeout and error. Python 3.9+ stdlib only.
"""
import atexit
import datetime
import json
import os
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

STUBS = ()
LIMIT_MAX = 200  # the rows read once and cached; a smaller limit is a slice of them
WAIT = 1.0
OVERDUE = 3  # data older than this many refresh times is stale
KINDS = ("in", "cacheWrite", "cacheRead", "out")


class Source(object):
    """argv: the verb's module and arguments. ttl: refresh when older. timeout: the read is killed. wait: how long a
    request with nothing recent to show may wait for the read."""

    def __init__(self, verb, argv, ttl, timeout, wait=None):
        self.verb, self.argv, self.ttl, self.timeout = verb, argv, ttl, timeout
        self.wait = WAIT if wait is None else wait


SOURCES = {
    "burn": Source("fleet burn", ["fleet_burn.py", "--json"], 180, 180, wait=0),
    "outbox": Source("fleet outbox ll", ["fleet_outbox.py", "ll", "--json", "--read-only"], 10, 20),
    "decisions": Source("fleet decisions recent",
                        ["fleet_decisions.py", "recent", "--json", "--limit", str(LIMIT_MAX)], 10, 20),
    "relay": Source("fleet relay messages",
                    ["fleet_relay_agent.py", "messages", "--json", "--limit", str(LIMIT_MAX)], 10, 20),
    "desks": Source("fleet desk-view", ["fleet_desk_view.py", "--json"], 10, 20),
}


class SourceError(Exception):
    pass


class Refused(SourceError):
    """The verb ran and said no."""


class Entry(object):
    """What is known of one source. All fields are guarded by _lock."""

    def __init__(self):
        self.data = self.at = self.read = self.error = self.tried = None  # read and tried are time.monotonic()
        self.running = None  # an Event while a read runs, set when it ends


_lock = threading.Lock()
_entries = {}  # (state dir, source name) -> Entry
_children = set()
_closing = False


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # its own session: whatever the verb started goes too
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


@atexit.register
def _close():
    """The hub is going: leave no read behind."""
    global _closing
    with _lock:
        _closing = True
        procs = list(_children)
    for proc in procs:
        _kill(proc)


def _why(text):
    """The last line a failed verb wrote, short, with the home directory as ~."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    line = lines[-1] if lines else ""
    home = os.path.expanduser("~")
    if len(home) > 1:
        line = line.replace(home, "~")
    return line[:200]


def run(src, state):
    """The verb's JSON. SourceError says in one sentence why there is none."""
    env = dict(os.environ, FLEET_STATE=state)
    with _lock:
        if _closing:
            raise SourceError("the hub is closing")
        try:
            proc = subprocess.Popen([sys.executable, os.path.join(HERE, src.argv[0])] + src.argv[1:], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True)
        except OSError as e:
            raise SourceError("%s did not start: %s" % (src.verb, e.strerror or type(e).__name__))
        _children.add(proc)
    try:
        out, err = proc.communicate(timeout=src.timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        proc.communicate()
        raise SourceError("%s took over %g s and was stopped" % (src.verb, src.timeout))
    finally:
        with _lock:
            _children.discard(proc)
    if proc.returncode:
        raise (Refused if proc.returncode > 0 else SourceError)("%s failed (exit %d): %s" % (
            src.verb, proc.returncode, _why(err.decode("utf-8", "replace")) or "no reason given"))
    try:
        return json.loads(out.decode("utf-8"))
    except ValueError:
        raise SourceError("%s printed no JSON" % src.verb)


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refresh(src, shape, state, entry):
    at, began = _now_iso(), time.monotonic()  # the age counts from the start of the read, never from its end
    data = error = None
    try:
        data = shape(run(src, state))
    except SourceError as e:
        error = str(e)
    except Exception as e:  # whatever else a source does, its panel says so and the next try still comes
        error = "%s gave data this hub can't read (%s)" % (src.verb, type(e).__name__)
    with _lock:
        if error is None:
            entry.data, entry.at, entry.read = data, at, began
        entry.error, entry.tried = error, time.monotonic()
        done, entry.running = entry.running, None
    done.set()


def _get(ctx, name, shape):
    """(data or None, the fields every answer has). Raises ApiError 503 when the read failed and there is no data."""
    import fleet_ui_api
    src = SOURCES[name]
    with _lock:
        entry = _entries.setdefault((ctx.state, name), Entry())
        now = time.monotonic()
        due = entry.read is None or now - entry.read >= src.ttl
        resting = entry.error is not None and now - entry.tried < src.ttl  # a failing source is not hammered
        if due and not resting and entry.running is None:
            entry.running = threading.Event()
            threading.Thread(target=_refresh, args=(src, shape, ctx.state, entry), daemon=True).start()
        overdue = entry.read is None or now - entry.read >= OVERDUE * src.ttl
        running = entry.running if overdue else None
    if running is not None and src.wait:
        running.wait(src.wait)
    with _lock:
        data, at, read, error, busy = entry.data, entry.at, entry.read, entry.error, entry.running is not None
    if read is None:
        if error is not None:
            raise fleet_ui_api.ApiError(503, "source_failed", error)
        return None, {"at": None, "ageSec": None, "loading": busy, "stale": False, "error": None}
    age = max(0, time.monotonic() - read)
    return data, {"at": at, "ageSec": int(age), "loading": False, "error": error,
                  "stale": error is not None or age >= OVERDUE * src.ttl}


def _answer(fields, **body):
    """(200, body). rev leaves ageSec out, so the same data gives a 304; the client counts the age from `at`."""
    import fleet_ui_api
    body.update({k: v for k, v in fields.items() if k != "ageSec"})
    body["rev"] = fleet_ui_api.rev_of(body)
    body["ageSec"] = fields["ageSec"]
    return 200, body


def _total(t):
    """One window's tokens plus their sum, or None (unknown) when the verb did not give all four numbers."""
    if not isinstance(t, dict) or any(type(t.get(k)) is not int for k in KINDS):
        return None
    out = {k: t[k] for k in KINDS}
    out["total"] = sum(out.values())
    return out


def _burn_shape(d):
    return {k: _total(d["totals"].get(k)) for k in ("h1", "h24", "d3", "d7")}


DRAFT_FIELDS = ("id", "number", "topic", "line", "rec", "state", "chat", "app", "age", "flags")


def _outbox_shape(rows):
    """The drafts that wait, and how many are snoozed (#1054): those are only counted, unless one may already be posted."""
    away = [bool(r.get("snoozedUntil")) and not r.get("held") for r in rows]
    return {"drafts": [{k: r.get(k) for k in DRAFT_FIELDS} for r, gone in zip(rows, away) if not gone],
            "snoozed": sum(away)}


def _rows(rows):
    if not isinstance(rows, list):
        raise ValueError("not a list")
    return rows


def burn(ctx):
    data, fields = _get(ctx, "burn", _burn_shape)
    return _answer(fields, **(data or dict.fromkeys(("h1", "h24", "d3", "d7"))))


def outbox(ctx):
    data, fields = _get(ctx, "outbox", _outbox_shape)
    return _answer(fields, **(data or {"drafts": None, "snoozed": 0}))


def _limit(limit, default):
    return max(1, min(LIMIT_MAX, limit if type(limit) is int else default))


def decisions_recent(ctx, limit=20):
    data, fields = _get(ctx, "decisions", _rows)
    if data is not None:  # a damaged answer with no date sorts last and is never left out (issue #1191)
        n = _limit(limit, 20)
        data = data[:n] + [r for r in data[n:] if r.get("damaged") and not r.get("at")]
    return _answer(fields, decisions=data)


def relay_messages(ctx, limit=50):
    data, fields = _get(ctx, "relay", lambda d: _rows(d["messages"]))
    return _answer(fields, messages=None if data is None else data[:_limit(limit, 50)])


def desks(ctx):
    """Every standing desk, healthy or not, in the verb's own order: the ones that should be up and are not come first."""
    data, fields = _get(ctx, "desks", _rows)
    return _answer(fields, desks=data)


def snooze_draft(ctx, mid, when=None):
    """Put one draft away until `when` (default one day). It approves nothing, sends nothing and voids an unused approval."""
    import fleet_ui_api
    argv = ["fleet_outbox.py", "snooze", "--json", "--", mid] + (when or "").split()
    try:
        done = run(Source("fleet outbox snooze", argv, 0, 60), ctx.state)
        return 200, {k: done[k] for k in ("ok", "id", "snoozedUntil")}
    except Refused as e:
        raise fleet_ui_api.ApiError(409, "refused", str(e))
    except SourceError as e:
        raise fleet_ui_api.ApiError(503, "source_failed", str(e))
    except (KeyError, TypeError):
        raise fleet_ui_api.ApiError(503, "source_failed", "fleet outbox snooze gave data this hub can't read")
    finally:
        with _lock:
            _entries.pop((ctx.state, "outbox"), None)  # the next read of the list is a new one, also after a timeout


TEXT_FIELDS = ("id", "state", "text", "maskedCount", "number", "way", "cardWhy", "withheld")


def draft_text(ctx, mid):
    """One draft in full, read anew each time and never kept here. The verb decides who may read it; when it says no,
    `withheld` has the reason and every other field but id is null. It shows no card and sends nothing."""
    import fleet_ui_api
    try:
        row = run(Source("fleet outbox text", ["fleet_outbox.py", "text", "--json", "--", mid], 0, 20), ctx.state)
        body = {k: row[k] for k in TEXT_FIELDS}
    except SourceError as e:
        raise fleet_ui_api.ApiError(503, "source_failed", str(e))
    except (KeyError, TypeError):
        raise fleet_ui_api.ApiError(503, "source_failed", "fleet outbox text gave data this hub can't read")
    body["rev"] = fleet_ui_api.rev_of(body)
    return 200, body
