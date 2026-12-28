"""Is an OpenCode desk idle enough for fleet desks restart? (issue #477)

Two reads, and both must say idle. The lane's own server reports a running turn, a permission prompt and a question; the
screen can't be trusted with that, since the input box looks the same during a turn and a child session's turn shows
nothing. Only the screen shows unsent text, a menu and shell mode. Both fail closed, and neither returns any text from the
screen or from a reply. Screens: test/fixtures/opencode_screens.json (real OpenCode 1.18.18 and 1.19.0)."""
import http.client
import io
import json
import os
import re
import socket
import time
import urllib.error
import uuid
from urllib.parse import quote

BAR, CORNER, EDGE = "┃", "╹", "▀"  # the input box: a bar on the left, then a corner and a half-block rule
MAX_REPLY = 8 * 1024 * 1024  # bytes of one reply, headers included
NO_ANSWER, UNEXPECTED = "the OpenCode server did not answer", "unexpected answer from the OpenCode server"
NOT_OURS = "the OpenCode server does not show this desk's session"
NO_LOG = "can't tell which directories the OpenCode server has loaded (its log is missing, incomplete or above level INFO)"
BLOCK = MAX_LINE = 1024 * 1024  # bytes of the log read at once, and kept of a line that is not whole yet
SETTLE = 1.2  # seconds; OpenCode writes its log in batches, one a second
_SGR = re.compile("\x1b\\[([0-9;:]*)m|\x1b\\[[0-9;:?]*[A-Za-z]")


class ServerError(Exception):
    """The server's state is unknown. The text is a fixed reason, never part of a reply."""


class _Wire(io.RawIOBase):
    """A socket as http.client reads it, with one deadline and one size limit for the whole reply. (A socket timeout alone
    starts again at every byte, so a slow server would hold the caller, and its layout lock, for as long as it likes.)"""
    def __init__(self, sock, end):
        super().__init__()
        self.sock, self.end, self.room = sock, end, MAX_REPLY

    def readable(self):
        return True

    def makefile(self, *_):
        return io.BufferedReader(self)

    def readinto(self, buf):
        self.sock.settimeout(_left(self.end))
        n = self.sock.recv_into(buf)
        self.room -= n
        if self.room < 0:
            raise ServerError("the OpenCode server's answer is too large")
        return n


def _left(end):
    left = end - time.monotonic()
    if left <= 0:
        raise ServerError("the OpenCode server did not answer in time")
    return left


def _ask(port, path, end, directory=None, missing=None, body=None, absent=None, method=None, connected=None):
    """The JSON at path, by the deadline end (time.monotonic), or ServerError. It talks to 127.0.0.1 over its own socket, so
    proxy settings don't apply and a redirect is only another status that is not 200. missing: the reason for a 404.
    body: POST this as JSON instead of a GET (method: another one, PATCH). absent: the answer for a route this version doesn't have (a 404, or its web page).
    connected: called once the connection stands, right before anything is sent; without that call nothing went out."""
    data = b"" if body is None else json.dumps(body).encode("ascii")
    method = method or ("GET" if body is None else "POST")
    try:
        if directory is not None:
            path += "?directory=" + quote(directory, safe="")
        with socket.create_connection(("127.0.0.1", int(port)), timeout=_left(end)) as sock:
            if connected:
                connected()
            sock.sendall(("%s %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAccept: application/json\r\nConnection: close\r\n%s\r\n"
                          % (method, path, int(port),
                             "Content-Type: application/json\r\nContent-Length: %d\r\n" % len(data) if data else "")).encode("ascii") + data)
            with http.client.HTTPResponse(_Wire(sock, end), method=method) as r:
                r.begin()
                status, reply = r.status, r.read() if r.status == 200 else b""
                page = r.status == 200 and (r.getheader("Content-Type") or "").lower().startswith("text/html")
    except socket.timeout:
        raise ServerError("the OpenCode server did not answer in time") from None
    except (OSError, ValueError, OverflowError, http.client.HTTPException):
        raise ServerError(NO_ANSWER) from None
    if status == 401:
        raise ServerError("the OpenCode server needs a password")
    if absent is not None and (status == 404 or page):
        return absent
    if status == 404 and missing:
        raise ServerError(missing)
    if status != 200:
        raise ServerError("the OpenCode server answered with HTTP status %d" % status)
    try:
        return json.loads(reply.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ServerError(UNEXPECTED) from None


def _logs():
    """Where this server's log can be. OpenCode has one file for all its processes; the marker in _loaded proves the file."""
    homes = [os.environ.get("XDG_DATA_HOME"), os.path.join(os.path.expanduser("~"), ".local", "share")]
    return [os.path.join(h, "opencode", "log", "opencode.log") for h in dict.fromkeys(homes) if h]


def _lines(path, start, end, text, must=False):
    """The log's whole lines with text in them, from byte start on. It searches blocks, not lines, since the log has no size
    limit and several checks can read it at once. Of a line longer than MAX_LINE only its start and its last block are kept.
    must: a log that can't be read, or not to its end, is unknown, not empty."""
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            rest = b""  # the last line so far, not whole yet
            while True:
                block = fh.read(BLOCK)
                if not block:
                    return
                if time.monotonic() > end:
                    raise ServerError("the OpenCode server's log is too long to read in time")
                block = rest[:MAX_LINE] + block
                whole = block.rfind(b"\n") + 1
                rest, at = block[whole:], block.find(text, 0, whole)
                while at >= 0:
                    stop = block.index(b"\n", at) + 1
                    yield block[block.rfind(b"\n", 0, at) + 1:stop]
                    at = block.find(text, stop, whole)
    except OSError:
        if must:
            raise ServerError(NO_LOG) from None


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _loaded(port, end):
    """Every directory this server process has loaded since it started. /session/status, /permission and /question answer for
    one directory only, and no route lists them. The session list can't stand in for it: a shell command doesn't touch its
    session's time, and a session that is deleted or moved while it runs goes on in a directory the list no longer has.
    OpenCode logs each directory as it loads it, before anything can run there. A marker sent through the server shows which
    log, and which run in it, is this process; without the marker, or without the start of the run, nothing is known."""
    own = _ask(port, "/path", end)
    if not isinstance(own, dict) or not isinstance(own.get("directory"), str):
        raise ServerError(UNEXPECTED)
    mark, logs = "fleet-idle-check-" + uuid.uuid4().hex, [(p, _size(p)) for p in _logs()]
    try:
        sent = _ask(port, "/log", end, missing=NO_LOG, body={"service": "fleet", "level": "info", "message": mark})
    except ServerError as e:
        raise ServerError(NO_LOG if str(e) == UNEXPECTED else str(e)) from None  # a version without the route can send a web page
    if sent is not True:
        raise ServerError(NO_LOG)
    sent, want, found = time.monotonic(), re.compile(rb"timestamp=\S+ level=\S+ run=(\w+) message=%s\s" % mark.encode()), None
    while not found:
        found = next(((p, m.group(1)) for p, start in logs for m in map(want.match, _lines(p, start, end, mark.encode())) if m), None)
        if not found:
            if time.monotonic() > end:
                raise ServerError(NO_LOG)
            time.sleep(0.05)
    time.sleep(max(0, sent + SETTLE - time.monotonic()))  # one process can have two log writers, each with its own batch
    event = re.compile(rb'timestamp=(\S+) level=\S+ run=%s message="(creating|reloading|disposing) instance" directory=(.+)' % found[1])
    first = {}  # directory: its earliest event; by time, since the two writers can swap lines
    for m in map(event.match, _lines(found[0], 0, end, b' instance" directory=', must=True)):
        if m:
            try:
                d = m.group(3).decode("utf-8")  # a JSON string when it has a space, =, " or \\, else bare
                d = d if re.match(r'[^\s="\\]+$', d) else json.loads(d)
            except ValueError:
                raise ServerError(NO_LOG) from None
            at = (m.group(1), m.group(2) != b"creating")
            first[d] = min(at, first.get(d, at))
    # a directory starts with "creating": if one doesn't, or the server's own is missing, the start of this run is gone from the log
    if own["directory"] not in first or any(late for _, late in first.values()):
        raise ServerError(NO_LOG)
    return list(first)


def _directories(port, sid, end):
    """The directories to ask about, once the server has shown that it knows the desk's session."""
    if not port:
        raise ServerError("no OpenCode server port in the roster")
    if not sid or not isinstance(sid, str):
        raise ServerError("no OpenCode session in the roster")
    try:
        path = "/session/" + quote(sid, safe="")
    except UnicodeEncodeError:
        raise ServerError(NOT_OURS) from None
    desk = _ask(port, path, end, missing=NOT_OURS)
    if not isinstance(desk, dict) or desk.get("id") != sid:
        raise ServerError(NOT_OURS)
    return _loaded(port, end)


def _running(port, dirs, end):
    # /session/status doesn't show a turn started through the v2 API; this route does, for the whole server
    v2 = _ask(port, "/api/session/active", end, absent={"data": {}})
    states = [_ask(port, "/session/status", end, d) for d in dirs] + [v2.get("data") if isinstance(v2, dict) else None]
    if not all(isinstance(s, dict) for s in states):
        raise ServerError(UNEXPECTED)
    return {k: v for s in states for k, v in s.items() if not isinstance(v, dict) or v.get("type") != "idle"}


def running_sessions(port, sid, timeout=5):
    """{session id: the server's state for it} of every session that is not idle, in every directory this server process has
    loaded. {} means all idle; anything unknown is a ServerError, never {}. A session that runs on another server over the
    same store is not in it. sid: the lane's session, which the server must know. timeout: seconds for all the reads
    together; a check takes about SETTLE seconds, since the server's log is written once a second."""
    end = time.monotonic() + timeout
    return _running(port, _directories(port, sid, end), end)


def server_reason(port, sid, timeout=5):
    """Why the lane's server says it is not idle, or None. Every session it runs counts, not only the desk's own: a subagent
    runs in a child session, and the human can have opened another one in the pane, from any directory."""
    end = time.monotonic() + timeout
    try:
        dirs = _directories(port, sid, end)
        for path, why in (("/permission", "an OpenCode permission prompt is open"), ("/question", "an OpenCode question is open")):
            for d in dirs:
                asked = _ask(port, path, end, d)
                if not isinstance(asked, list):
                    return UNEXPECTED
                if asked:
                    return why
        return "an OpenCode turn is running" if _running(port, dirs, end) else None
    except ServerError as e:
        return str(e)


def server_reason_v2(name, port, sid, timeout=5):
    """server_reason for an OpenCode v2 lane (issue #801): its /api, with the password in the lane's service.json
    (lib/fleet_opencode.py). /session/active lists every session of the server whose agent runs, a child's or one the
    human opened included, and a session waiting on a permission or a question stays in it (live 2.4.5). The desk's own
    session names the reason: a permission prompt, a question (a form), a prompt waiting in its inbox. Fails closed: any
    error or an answer of another shape is a reason, never idle."""
    import fleet_opencode as api
    end = time.monotonic() + timeout

    def data(path, kind, gone=None):
        try:
            doc = api.api(name, port, "GET", path, timeout=_left(end))
        except api.OpenCodeError:
            raise ServerError("no OpenCode server on record for this desk") from None
        except socket.timeout:
            raise ServerError("the OpenCode server did not answer in time") from None
        except urllib.error.HTTPError as e:
            if e.code == 404 and gone:  # live 2.4.5: a session it doesn't have
                raise ServerError(gone) from None
            raise ServerError("the OpenCode server needs a password" if e.code == 401 else
                              "the OpenCode server answered with HTTP status %d" % e.code) from None
        except (OSError, http.client.HTTPException):
            raise ServerError(NO_ANSWER) from None
        except ValueError:  # an HTML page (a v1 path, or no v2 at all) is not JSON
            raise ServerError(UNEXPECTED) from None
        got = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(got, kind):
            raise ServerError(UNEXPECTED)
        return got

    try:
        if not sid:
            return NOT_OURS
        own = "/session/" + quote(str(sid), safe="")
        if data(own, dict, NOT_OURS).get("id") != sid:
            return NOT_OURS
        for path, why in (("/permission", "an OpenCode permission prompt is open"), ("/form", "an OpenCode question is open"),
                          ("/inbox", "a prompt waits in the OpenCode session's inbox")):
            if data(own + path, list):
                return why
        return "an OpenCode turn is running" if data("/session/active", dict) else None
    except ServerError as e:
        return str(e)


def _columns(cells):
    """screen_cells of one row as one string per terminal column (a wide character fills two)."""
    out = []
    for ch, _, width in cells:
        if width:
            out.extend([ch] + [""] * (width - 1))
    return out


def _ink(line, cells):
    """The text colour of each terminal column of one `capture-pane -e` row, as its SGR numbers ("" is the default)."""
    out, ink, i, at = [], "", 0, iter(cells)
    while i < len(line):
        m = _SGR.match(line, i)
        if m:
            codes = re.split("[;:]", m.group(1) or "0") if m.group(1) is not None else []
            while codes:
                c = codes.pop(0)
                if c in ("38", "48", "58"):
                    n = {"2": 4, "5": 2}.get(codes[0] if codes else "", 0)
                    if c == "38":
                        ink = ";".join([c] + codes[:n])
                    del codes[:n]
                elif c in ("", "0", "39"):
                    ink = ""
                elif re.match("(3|9)[0-7]$", c):
                    ink = c
            i = m.end()
            continue
        out.extend([ink] * next(at, (0, 0, 1))[2])
        i += 1
    return out


def box_reason(rows, cx, cy, lines):
    """Why the screen is not OpenCode's empty input box with the cursor in it, or None. lines: the captured rows; rows:
    screen_cells of each. Typed spaces differ from an empty row only in their text colour.
    The empty box is exactly four rows over its rule: blank, the input row, blank, the agent row. OpenCode colours typed
    text and placeholder alike, so any character in the input row counts as text, and a fifth row is a draft or a menu."""
    other = "not OpenCode's empty input box (a dialog, a menu or another screen)"
    if not 0 <= cy < len(rows):
        return "cursor outside the captured screen"
    ink = _ink(lines[cy], rows[cy])
    rows = [_columns(r) for r in rows]
    col = next((i for i, c in enumerate(rows[cy]) if c.strip()), None)
    if col is None or rows[cy][col] != BAR:
        return other

    def at(r):
        return rows[r][col] if 0 <= r < len(rows) and col < len(rows[r]) else ""
    top, rule = cy, cy
    while at(top - 1) == BAR:
        top -= 1
    while at(rule) == BAR:
        rule += 1
    end = col + 1
    while at(rule) == CORNER and end < len(rows[rule]) and rows[rule][end] == EDGE:
        end += 1
    if end == col + 1:
        return other
    box = ["".join(rows[r][col + 1:end]).strip() for r in range(top, rule)]  # the rule's width leaves out a side panel
    if box[cy - top] or len(set(ink[col + 1:end])) > 1:
        return "text in the OpenCode input"
    if len(box) != 4 or cy - top != 1 or cx != col + 3 or box[0] or box[2]:
        return "more than an empty row in the OpenCode input (unsent text or a menu)"
    if " · " not in box[3]:  # "<agent> · <model>"; shell mode shows "Shell"
        return "no agent row under the OpenCode input (shell mode or another screen)"
    foot = [(r[col:end] + [" "] * (end - col))[:end - col] for r in rows[rule + 1:]]
    if not foot or not "".join(foot[0]).strip():
        return "the row under the OpenCode input is cut off"  # it is where a running turn shows
    if "esc" in "".join(foot[0]).split() or _wrapped("interrupt", foot):
        return "an OpenCode turn is running"
    return None


def _wrapped(word, rows):
    """Is word in the rows, whole or wrapped inside a column narrower than itself? A narrow pane wraps "esc interrupt" in its
    own column, and the next column's text can touch it ("interrupagents" over "t")."""
    if any(word in "".join(r) for r in rows):
        return True
    return any(word in "".join("".join(r[c:c + w]).strip() for r in rows)
               for w in range(1, len(word)) for c in range(len(rows[0])))
