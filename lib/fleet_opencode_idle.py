"""Is an OpenCode desk idle enough for fleet desks restart? (issue #477)

Two reads, and both must say idle. The lane's own server reports a running turn, a permission prompt and a question; the
screen can't be trusted with that, since the input box looks the same during a turn and a child session's turn shows
nothing. Only the screen shows unsent text, a menu and shell mode. Both fail closed, and neither returns any text from the
screen or from a reply. Screens: test/fixtures/opencode_screens.json (real OpenCode 1.18.18 and 1.19.0)."""
import http.client
import io
import json
import socket
import time
from urllib.parse import quote

BAR, CORNER, EDGE = "┃", "╹", "▀"  # the input box: a bar on the left, then a corner and a half-block rule
MAX_REPLY = 8 * 1024 * 1024  # bytes of one reply, headers included
NO_ANSWER, UNEXPECTED = "the OpenCode server did not answer", "unexpected answer from the OpenCode server"
NOT_OURS = "the OpenCode server does not show this desk's session"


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


def _get(port, path, end, directory=None, missing=None):
    """The JSON at path, by the deadline end (time.monotonic), or ServerError. It talks to 127.0.0.1 over its own socket, so
    proxy settings don't apply and a redirect is only another status that is not 200. missing: the reason for a 404."""
    if directory is not None:
        path += "?directory=" + quote(directory, safe="")
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=_left(end)) as sock:
            sock.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
                          % (path, int(port))).encode("ascii"))
            with http.client.HTTPResponse(_Wire(sock, end), method="GET") as r:
                r.begin()
                status, body = r.status, r.read() if r.status == 200 else b""
    except socket.timeout:
        raise ServerError("the OpenCode server did not answer in time") from None
    except (OSError, ValueError, OverflowError, http.client.HTTPException):
        raise ServerError(NO_ANSWER) from None
    if status == 401:
        raise ServerError("the OpenCode server needs a password")
    if status == 404 and missing:
        raise ServerError(missing)
    if status != 200:
        raise ServerError("the OpenCode server answered with HTTP status %d" % status)
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ServerError(UNEXPECTED) from None


def _directories(port, sid, end):
    """Every directory to ask about: None (the server's own), the session's, and those of its child sessions at any depth.
    /session/status, /permission and /question each answer for one directory only, and a desk resumed with another --dir
    keeps its session's old one. The session's own record also proves that this server knows the desk's session."""
    if not port:
        raise ServerError("no OpenCode server port in the roster")
    if not sid or not isinstance(sid, str):
        raise ServerError("no OpenCode session in the roster")
    top = _get(port, "/session/" + quote(sid, safe=""), end, missing=NOT_OURS)
    if not isinstance(top, dict) or top.get("id") != sid:
        raise ServerError(NOT_OURS)
    dirs, seen, todo = [None], set(), [top]
    while todo:
        s = todo.pop()
        if not isinstance(s, dict) or not all(isinstance(s.get(k), str) and s[k] for k in ("id", "directory")):
            raise ServerError(UNEXPECTED)
        if s["id"] in seen:
            continue
        seen.add(s["id"])
        if s["directory"] not in dirs:
            dirs.append(s["directory"])
        children = _get(port, "/session/%s/children" % quote(s["id"], safe=""), end)
        if not isinstance(children, list):
            raise ServerError(UNEXPECTED)
        todo.extend(children)
    return dirs


def _running(port, dirs, end):
    out = {}
    for d in dirs:
        status = _get(port, "/session/status", end, d)  # only the sessions that are not idle
        if not isinstance(status, dict):
            raise ServerError(UNEXPECTED)
        out.update((k, v) for k, v in status.items() if not isinstance(v, dict) or v.get("type") != "idle")
    return out


def running_sessions(port, sid, timeout=5):
    """{session id: the server's state for it} of every session that is not idle in the server's own directory, in session
    sid's, and in those of its child sessions. {} means all idle; anything unknown is a ServerError, never {}.
    timeout: seconds for all the reads together."""
    end = time.monotonic() + timeout
    return _running(port, _directories(port, sid, end), end)


def server_reason(port, sid, timeout=5):
    """Why the lane's server says it is not idle, or None. Every session in those directories counts, not only the desk's
    own: a subagent runs in a child session, and the human can have opened another one in the pane."""
    end = time.monotonic() + timeout
    try:
        dirs = _directories(port, sid, end)
        for path, why in (("/permission", "an OpenCode permission prompt is open"), ("/question", "an OpenCode question is open")):
            for d in dirs:
                asked = _get(port, path, end, d)
                if not isinstance(asked, list):
                    return UNEXPECTED
                if asked:
                    return why
        return "an OpenCode turn is running" if _running(port, dirs, end) else None
    except ServerError as e:
        return str(e)


def _columns(cells):
    """screen_cells of one row as one string per terminal column (a wide character fills two)."""
    out = []
    for ch, _, width in cells:
        if width:
            out.extend([ch] + [""] * (width - 1))
    return out


def box_reason(rows, cx, cy):
    """Why the screen is not OpenCode's empty input box with the cursor in it, or None. rows: screen_cells of each row.
    The empty box is exactly four rows over its rule: blank, the input row, blank, the agent row. OpenCode colours typed
    text and placeholder alike, so any character in the input row counts as text, and a fifth row is a draft or a menu."""
    other = "not OpenCode's empty input box (a dialog, a menu or another screen)"
    rows = [_columns(r) for r in rows]
    if not 0 <= cy < len(rows):
        return "cursor outside the captured screen"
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
    if box[cy - top]:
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
