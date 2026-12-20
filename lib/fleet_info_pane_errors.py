"""What the info pane does with an error (issue #991): say it, log it, and keep the last good screen.

  describe(e)   the error in a few words: its type, and the key when the key is written in the kit's own code
                (KeyError 'name_w'). A key that came from the data is never shown: it can be anything.
  log(where, e) the traceback as frames (file, line, function) to $FLEET_STATE/info-pane-errors.log: no message, no
                values, no paths, since any of those can hold call text. At most LOG_MAX bytes, plus one older file
                (.1). The same failure again is one short line an hour.
  Parts         one read's guard: a row or a section that fails gives its default, and the model names it (m["errors"]).
  Keeper        the watch loops' model: a failed read or draw leaves the last good screen up, with one line that says
                since when it is stale and what failed; the next good read clears it.
"""
import errno
import os
import re
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

LOG = "info-pane-errors.log"
LOG_MAX = 256 * 1024
FRAMES = 40  # the innermost ones, per exception
CAUSES = 5
REPEAT_AFTER = 3600
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,39}")
SGR = re.compile(r"\x1b\[[0-9;]*m")

_lock = threading.Lock()  # the read runs on a thread of its own
_seen = {}  # a failure's signature -> [when it was last logged, how often since]


# ---------------------------------------------------------------- words

def _codes(e):
    tb = e.__traceback__
    while tb is not None:
        yield tb.tb_frame.f_code
        tb = tb.tb_next


def _constants(code):
    found = list(code.co_consts)
    while found:
        c = found.pop()
        if isinstance(c, str):
            yield c
        elif isinstance(c, (tuple, frozenset)):
            found += c


def describe(e):
    kind = type(e).__name__
    if isinstance(e, KeyError):
        key = e.args[0] if len(e.args) == 1 else None
        if isinstance(key, str) and NAME.fullmatch(key) and any(key in _constants(c) for c in _codes(e)):
            return "%s '%s'" % (kind, key)
        return "%s (a key from the data)" % kind
    if isinstance(e, (AttributeError, NameError)):
        name = getattr(e, "name", None)
        if isinstance(name, str) and any(name in c.co_names for c in _codes(e)):
            return "%s '%s'" % (kind, name)
    if isinstance(e, OSError) and e.errno in errno.errorcode:
        return "%s %s" % (kind, errno.errorcode[e.errno])
    return kind


# ---------------------------------------------------------------- the log

def frames(e):
    out, tb = [], e.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        out.append("  %s:%d %s" % (os.path.basename(code.co_filename), tb.tb_lineno, code.co_name))
        tb = tb.tb_next
    cut = len(out) - FRAMES
    return (["  (%d outer frames left out)" % cut] if cut > 0 else []) + out[-FRAMES:]


def _version():
    try:
        with open(os.path.join(os.path.dirname(HERE), "VERSION")) as f:
            return f.read(40).strip()
    except (OSError, ValueError):
        return "?"


def forget_repeats():
    with _lock:
        _seen.clear()


def log(where, e):
    """Never raises: a log that can't be written must not be one more failed read. where: a fixed word of the kit's,
    never a lane's name."""
    try:
        _log(where, e)
    except Exception:
        pass


def _log(where, e):
    import fleet_mesh as mesh
    lines, seen = ["%s: %s" % (where, describe(e))] + frames(e), {id(e)}
    cause = e.__cause__ or e.__context__
    for _ in range(CAUSES):
        if cause is None or id(cause) in seen:
            break
        seen.add(id(cause))
        lines += ["caused by %s" % describe(cause)] + frames(cause)
        cause = cause.__cause__ or cause.__context__
    sig, now = "\n".join(lines), time.time()
    with _lock:
        last = _seen.get(sig)
        if last and 0 <= now - last[0] < REPEAT_AFTER:
            last[1] += 1
            return
        if last:
            lines = [lines[0] + " (again, %d times since the last line)" % (last[1] + 1)]
        if len(_seen) > 200:
            _seen.clear()
        _seen[sig] = [now, 0]
        head = "%s v%s pid %d " % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), _version(), os.getpid())
        data = (head + "\n".join(lines) + "\n").encode("utf-8", "replace")[:LOG_MAX]
        path = os.path.join(mesh.state_dir(), LOG)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.fstat(fd).st_size + len(data) > LOG_MAX:
                os.replace(path, path + ".1")
                os.close(fd)
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            os.write(fd, data)
        finally:
            os.close(fd)


# ---------------------------------------------------------------- one row, one section

class Parts:
    """errors: [{"part", "error"}], what the model carries. part may name a lane; the log gets only its kind."""

    def __init__(self, errors=None):
        self.errors = [] if errors is None else errors

    def note(self, part, e, kind=None):
        said = describe(e)
        log("read, " + (kind or part), e)
        row = {"part": part, "error": said}
        if row not in self.errors:
            self.errors.append(row)
        return said

    def run(self, part, fn, default=None):
        try:
            return fn()
        except Exception as e:
            self.note(part, e)
            return default


def drawn(part, fn, instead):
    """fn(), or instead(the error's words) when that part of the frame can't be drawn."""
    try:
        return fn()
    except Exception as e:
        log("draw, " + part, e)
        return instead(describe(e))


def parts_text(errors):
    """The one line that names the parts of a read that failed; None when none did."""
    if not errors:
        return None
    more = " (+%d more)" % (len(errors) - 1) if len(errors) > 1 else ""
    return "part failed: %s: %s%s" % (errors[0]["part"], errors[0]["error"], more)


# ---------------------------------------------------------------- the last good screen

def age_text(secs):
    secs = max(0, int(secs))
    return "%ds" % secs if secs < 60 else "%dm" % (secs // 60) if secs < 7200 else "%dh" % (secs // 3600)


def stale_text(at, now, what, how=None):
    """"stale since 22:06: KeyError 'name_w' (12m old, read failed)": the error's key fits a 40-column pane."""
    day = lambda t: time.strftime("%Y%m%d", time.localtime(t))  # noqa: E731
    clock = time.strftime("%H:%M" if day(at) == day(now) else "%a %H:%M", time.localtime(at))
    return "stale since %s: %s (%s old%s)" % (clock, what, age_text(now - at), ", " + how if how else "")


class Keeper:
    """The model a watch loop draws. A read that failed keeps the model before it; one whose model can't be drawn goes
    back to the last one that could. Every screen that is not from the last read says so."""

    def __init__(self, name, secs, take=None):
        self.name, self.secs, self.take = name, secs, take
        self.got = self.model = self.at = None  # the last good read, its model, when that read began
        self.good = None  # (got, at) of the last model that drew
        self.frame = None  # (the last drawn lines, at)
        self.failed = None  # (what failed, the error's words) since that read
        self.job_at = None  # when the running read began

    @property
    def tried(self):
        """A read has ended, good or not."""
        return self.model is not None or self.failed is not None

    @property
    def slow_after(self):
        return 3 * self.secs + 10

    def started(self):
        self.job_at = time.time()
        return self.job_at

    def slow(self):
        return self.job_at is not None and self.model is not None and time.time() - self.job_at >= self.slow_after

    def landed(self, box):
        """box: {"got": the read's result} or {"err": what it raised}."""
        at, self.job_at = self.job_at or time.time(), None
        e = box.get("err")
        if e is None:
            try:
                self.model = self.take(box["got"]) if self.take else box["got"]
                self.got, self.at, self.failed = box["got"], at, None
                return
            except Exception as err:
                e = err
                self.retake()
        self.fail("read", e)

    def retake(self):
        """The ui's own state back to the model shown."""
        if self.got is not None:
            try:
                self.model = self.take(self.got) if self.take else self.got
            except Exception as e:
                log("read, take", e)

    def fail(self, what, e):
        self.failed = (what + " failed", describe(e))
        log(what, e)

    def notes(self, rows, broken=None):
        """The lines under the frame: the parts that failed, then why it is stale."""
        out = []
        if isinstance(self.model, dict) and broken is None:
            out += [t for t in [parts_text(self.model.get("errors"))] if t]
        now = time.time()
        if broken:
            out.append(stale_text(self.frame[1], now, broken, "draw failed"))
        elif self.failed:
            out.append(stale_text(self.at, now, self.failed[1], self.failed[0]))
        elif self.slow():
            out.append(stale_text(self.at, now, "still reading", "a read runs for %s" % age_text(now - self.job_at)))
        return out[-max(1, rows - 1):]

    def screen(self, draw, rows, fit, top=lambda: []):
        """The frame in rows lines. draw(model, rows) gives the lines of the screen, fit(text) cuts one, top() gives the
        lines above an error when there is no screen yet. Never raises for a model or a draw."""
        while self.model is not None:
            notes = self.notes(rows)
            try:
                lines = draw(self.model, rows - len(notes))
            except Exception as e:
                if self.good is not None and self.good[0] is not self.got:  # a model that never drew: the one before
                    self.got, self.at = self.good
                    self.retake()
                    self.fail("draw", e)
                    continue
                log("draw", e)
                if self.frame is None:  # nothing was ever drawn
                    self.failed = ("draw failed", describe(e))
                    break
                notes = self.notes(rows, describe(e))
                kept = [fit(SGR.sub("", ln)) for ln in self.frame[0]]
                return kept[:rows - len(notes)] + [fit(t) for t in notes]
            self.good, self.frame = (self.got, self.at), (lines, self.at)
            return lines + [fit(t) for t in notes]
        what, words = self.failed or ("read failed", "no data")
        said = "%s: %s (%s), retrying in %gs" % (self.name, what, words, self.secs)
        return drawn("top", top, lambda _: []) + [fit(said)]
