"""The AUTH sign-in view (#858): what AUTH is doing right now, the number to match in big digits, and a live picture of
the tab AUTH drives, for a pane (bin/fleet-signin-view) and for the info pane's takeover (#856). Python stdlib only.

Text first, so every viewer gets it: the header (sign-in id, site or what, the clock), who asked and why, the step
ladder, the number to match drawn with fleet_auth.big, and a one-line count of today's auth log. Every line comes from
rows the auth log already has (requested, started with flow session or password, tab, number-shown, ended) and from
slot.json: nothing here invents a step the log does not show.

The picture is the tab AUTH linked with `fleet auth tab TARGET_ID` (a `tab` row, `tab` on slot.json), or a cdp-toolkit
lease whose label starts with auth-<sign-in id> (auth-a275-...). Nothing else: no front tab, no URL guess, so the view
can never stream one of the human's other pages. No link means text only. Watcher reads that one page over its own
websocket (never the browser's): Page.startScreencast with every frame acked, kept at most `fps` times a second (1 by
default, 2 at most); a tab that paints nothing for FALLBACK_SECS (a hidden tab may not) is read with
Page.captureScreenshot at the same rate instead. It sends no input, never fronts, opens or closes a tab, and keeps the
newest PNG in memory only: chafa reads it on stdin, so no frame is ever written to disk.

How the picture is drawn follows `fleet show`'s rule (bin/fleet-show --probe): kitty graphics when every viewer can
show them (Ghostty on the Mac), colored block art when any viewer is on mosh or a non-kitty terminal (phones), text
only when chafa is missing.

API for the info pane (#856):
  takeover(now=None)            the state dict while AUTH holds a sign-in, else None. Reads slot.json and the auth log
                                only, no CDP: cheap enough for every tick. A slot older than FLEET_AUTH_SLOT_SECS
                                counts as free, so a crashed sign-in never pins the takeover.
  lines(state, width, rows, color=False, frame=None, gfx="text", picture=True)
                                the screen: at most `rows` lines, each at most `width` visible columns (picture lines
                                carry chafa's escapes). frame is PNG bytes (Watcher.frame()).
  keys(token, state)            "l": the sign-in's own auth log rows as one status line; "p": picture on/off. A status
                                str, or None for a key it does not take.
  Watcher(cdp_base=None)        .follow(state) starts or retargets the stream for the state's tab (None stops it),
                                .frame() the newest PNG or None, .note why there is no picture, .stop().
  gfx_mode()                    (mode, why) from fleet show --probe.
  is_signin_active(), signin_state(), render() are the same three under the names the issue uses.
"""
import base64
import datetime
import json
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FPS_DEFAULT = 1.0
FPS_MAX = 2.0
FALLBACK_SECS = 3.0
MAX_W, MAX_H = 1000, 700  # the frame size asked of the browser; chafa scales it to the pane
_A = None


def _auth():
    """lib/fleet_auth.py, loaded once: its paths, slot and log readers, slot_secs and big()."""
    global _A
    if _A is None:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import fleet_auth
        _A = fleet_auth
    return _A


def _now(now=None):
    """now as an aware UTC datetime: None is the clock, epoch seconds (int or float) and a naive datetime (read as UTC)
    are accepted too, so a caller's clock never turns every age into inf and the sign-in into None."""
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    if isinstance(now, datetime.datetime) and now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now


def _age(at, now=None):
    try:
        return (_now(now) - _auth().parse_time(at)).total_seconds()
    except (ValueError, TypeError, AttributeError):
        return float("inf")


def _ago(at, now=None):
    a = _age(at, now)
    if a == float("inf"):
        return "?"
    a = max(0, int(a))
    return "%ds ago" % a if a < 60 else "%dm ago" % (a // 60) if a < 3600 else "%dh ago" % (a // 3600)


def _hhmm(at):
    try:
        return _auth().parse_time(at).strftime("%H:%M")
    except (ValueError, TypeError, AttributeError):
        return "?"


# ---------------------------------------------------------------- state

def lease_tab(rid):
    """A cdp-toolkit lease labelled auth-<rid> (auth-a275, auth-a275-hrp), its target id, else ''."""
    d = os.environ.get("CDP_ARTIFACT_DIR", "/tmp/cdp-toolkit")
    pre = "auth-%s" % str(rid).lower()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return ""
    for fn in names:
        m = re.match(r"^lease-(?:chrome@[A-Za-z0-9_]+|chrome|firefox)-(.+)\.json$", fn)
        if not m:
            continue
        try:
            with open(os.path.join(d, fn)) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        label = str(rec.get("label") or "").lower()
        if label == pre or label.startswith(pre + "-"):
            return str(rec.get("targetId") or m.group(1))
    return ""


def today_summary(rows, now=None):
    """(sign-ins started today, anomalies or fails among them, the time of the last clean end today or '')."""
    A = _auth()
    day = _now(now).date()

    def today(r):
        try:
            return A.parse_time(r.get("at")).date() == day
        except (ValueError, TypeError):
            return False
    started = [r.get("id") for r in rows if r.get("event") == "started" and today(r)]
    v = A.verdicts(rows)
    bad = sum(1 for k in started if v.get(k) in ("anomaly", "fail", "wrong-account"))
    clean = [r.get("at") for r in rows if r.get("event") == "ended" and r.get("result") == "ok" and today(r)]
    return len(started), bad, (_hhmm(clean[-1]) if clean else "")


def takeover(now=None):
    """The sign-in AUTH holds right now as a dict, else None (no slot, a slot past FLEET_AUTH_SLOT_SECS, or its
    sign-in already ended). File reads only."""
    A = _auth()
    slot = A.read_slot()
    if not slot or not slot.get("id"):
        return None
    if _age(slot.get("at"), now) > A.slot_secs():
        return None
    rid = slot["id"]
    rows = A.read_log()
    mine = [r for r in rows if r.get("id") == rid]
    started = [r for r in mine if r.get("event") == "started"]
    if not started or any(r.get("event") == "ended" for r in mine):
        return None
    st = started[-1]
    ask = None
    if st.get("ask"):
        ask = next((r for r in rows if r.get("id") == st["ask"] and r.get("event") == "requested"), None)
    nums = [r for r in mine if r.get("event") == "number-shown"]
    tabs = [r for r in mine if r.get("event") == "tab"]
    tab = slot.get("tab") or (tabs[-1].get("target") if tabs else "") or lease_tab(rid)
    n, bad, clean = today_summary(rows, now)
    return {
        "id": rid, "at": st.get("at"), "what": st.get("what") or "", "site": st.get("site") or "",
        "for": st.get("for") or "", "by": st.get("by") or "", "flow": st.get("flow") or "password",
        "ask": st.get("ask") or "", "askAt": (ask or {}).get("at") or "", "askWhat": (ask or {}).get("what") or "",
        "askWhy": (ask or {}).get("why") or "",
        "match": nums[-1].get("match") if nums else None, "matchAt": nums[-1].get("at") if nums else "",
        "tab": tab, "tabFrom": "slot" if slot.get("tab") else "log" if tabs else "lease" if tab else "",
        "ended": False, "today": {"signins": n, "anomalies": bad, "lastClean": clean},
    }


def is_signin_active(now=None):
    return takeover(now) is not None


signin_state = takeover


# ---------------------------------------------------------------- text

ESC = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b[_P\]].*?(?:\x1b\\|\x07)", re.S)


KITTY_C = re.compile(r"\x1b_G[^;\x1b]*?\bc=(\d+)")


def width_of(text):
    if "\x1b_G" in text:  # a kitty picture line: its indent plus the cells chafa placed (c=)
        m = KITTY_C.search(text)
        return 2 + int(m.group(1)) if m else 0
    t = ESC.sub("", text)
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1 for c in t)


def cut(text, width):
    """Plain text cut to width visible columns, '>' marking a cut."""
    if width_of(text) <= width:
        return text
    out, w = "", 0
    for c in text:
        cw = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if w + cw > width - 1:
            break
        out += c
        w += cw
    return out + ">"


BOLD, DIM, RESET = "\x1b[1m", "\x1b[2m", "\x1b[0m"
GOLD = "\x1b[38;2;232;200;122m"  # the mockup's number color; tmux maps it to the nearest of 256 for a non-RGB client
ARROW = "\x1b[38;2;230;160;60m"
HEAD = "\x1b[1;38;2;230;230;230;48;2;40;46;58m"


def ladder(state, now=None):
    """[(mark, step, detail)]: mark 'x' done, '>' current, ' ' not yet. Only steps the log shows."""
    out = []
    if state.get("ask"):
        out.append(("x", "asked by %s" % (state.get("for") or "?"), "%s, %s" % (state["ask"], _ago(state.get("askAt"), now))))
    out.append(("x", "heads-up to DECIDE", "sent before the sign-in started"))
    how = "your signed-in browser" if state.get("flow") == "session" else "fresh sign-in"
    if state.get("match"):
        out.append(("x", how, "started %s" % _ago(state.get("at"), now)))
        out.append((">", "number to match", "waiting on your phone (shown %s)" % _ago(state.get("matchAt"), now)))
    else:
        out.append((">", how, "started %s" % _ago(state.get("at"), now)))
    out.append((" ", "back to the lane", state.get("for") or ""))
    return out


def big_lines(match, width):
    """The number as fleet_auth.big's 5-row banner in block glyphs, or spaced digits when the banner is wider."""
    banner = _auth().big(match).replace("#", "\u2588").split("\n")
    if max(width_of(x) for x in banner) + 2 <= width:
        return ["  " + x for x in banner]
    return ["  " + " ".join(match)]


def _picture_lines(frame, cols, rows, mode):
    """chafa's drawing of frame (PNG bytes on stdin) in cols x rows, as lines; [] if chafa fails or is missing."""
    if not frame or mode not in ("kitty", "symbols") or cols < 4 or rows < 2:
        return []
    chafa = os.environ.get("FLEET_CHAFA_BIN") or "chafa"
    args = [chafa, "--polite", "on", "--size", "%dx%d" % (cols, rows)]
    if mode == "kitty":
        args[1:1] = ["-f", "kitty", "--passthrough", "tmux" if os.environ.get("TMUX") else "none"]
    else:
        args[1:1] = ["-f", "symbols", "-c", os.environ.get("FLEET_SHOW_COLORS") or "full", "--passthrough", "none"]
    env = dict(os.environ, PATH=os.path.join(HERE, "fleet-show-shim") + os.pathsep + os.environ.get("PATH", ""))
    real = _which("tmux")
    if real:
        env["FLEET_SHOW_REAL_TMUX"] = real  # the shim drops every tmux set, so chafa can't turn passthrough on
    try:
        p = subprocess.run(args + ["-"], input=frame, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                           timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if p.returncode != 0:
        return []
    out = p.stdout.decode("utf-8", "replace").rstrip("\n")
    if mode != "kitty":
        return ["  " + x if x else x for x in out.split("\n")[:rows]]
    return _kitty_block(out, rows)


KITTY = {"id": None, "tmux": False, "drawn": False}  # the image this process last drew, deleted before the next


def _kitty_delete():
    """The escape that deletes the image last drawn: by its id inside tmux (other panes keep theirs), else all of this
    window's placements (a direct Ghostty or kitty window runs only this view). '' when none is up."""
    if not KITTY["drawn"]:
        return ""
    KITTY["drawn"] = False
    if KITTY["tmux"]:
        if not KITTY["id"]:
            return ""
        return "\x1bPtmux;\x1b\x1b_Ga=d,d=I,i=%s,q=2\x1b\x1b\\\x1b\\" % KITTY["id"]
    return "\x1b_Ga=d,d=A,q=2\x1b\\"


def _kitty_block(out, rows):
    """chafa's kitty output as exactly n lines, n the rows it placed: n-1 blank lines, then one line that saves the
    cursor, climbs to the top row, deletes the previous image, draws, and restores, so the screen moves on by n rows.
    The lines before it are blank so a writer that clears each line before writing it never wipes the picture."""
    m = re.search(r"\x1b_G[^;\x1b]*?\br=(\d+)", out)
    n = max(1, min(rows, int(m.group(1)) if m else rows))
    i = re.search(r"\x1b_G[^;\x1b]*?\bi=(\d+)", out)
    gone = _kitty_delete()
    KITTY.update(id=i.group(1) if i else None, tmux="\x1bPtmux;" in out, drawn=True)
    up = "\x1b[%dA" % (n - 1) if n > 1 else ""
    return [""] * (n - 1) + ["\x1b7" + up + "\r  " + gone + out + "\x1b8"]


def clear_picture():
    """The escape that takes the last picture off the screen (write it when the view stops or loses its picture)."""
    return _kitty_delete()


def _which(name):
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, name)
        if d and os.path.isfile(p) and os.access(p, os.X_OK) and "fleet-show-shim" not in d:
            return p
    return ""


def lines(state, width, rows, color=False, frame=None, gfx="text", picture=True, now=None, note=""):
    """The takeover screen for state (takeover()'s dict): at most rows lines, each at most width visible columns."""
    width, rows = max(10, int(width)), max(1, int(rows))
    b = (lambda s, c: c + s + RESET) if color else (lambda s, c: s)
    clock = _now(now).strftime("%H:%M")
    title = "SIGN-IN %s  %s" % (state.get("id", ""), state.get("site") or state.get("what") or "")
    head = cut(title, width - len(clock) - 1)
    head = head + " " * max(1, width - width_of(head) - len(clock)) + clock
    out = [b(head, HEAD)]
    who = "asked by %s" % (state.get("for") or "?")
    if state.get("ask"):
        who += " (%s%s)" % (state["ask"], (": " + state["askWhat"]) if state.get("askWhat") else "")
    out += ["", cut(who, width)]
    if state.get("site") and state.get("what"):
        out.append(cut(state["what"], width))
    out.append("")
    lad = ladder(state, now)
    col = min(max(width_of(s) for _, s, _ in lad) + 4, max(12, width // 2))
    for mark, step, detail in lad:
        txt = cut("%s %s" % (mark, step), col - 1)
        txt = txt + " " * (col - width_of(txt))
        line = cut(txt + detail, width)
        if color and mark == ">":
            line = ARROW + ">" + RESET + BOLD + line[1:] + RESET
        elif color and mark == "x":
            line = DIM + line + RESET
        out.append(line)
    if state.get("match"):
        out += ["", cut("NUMBER TO MATCH on your phone", width)]
        out += [b(cut(x, width), GOLD) for x in big_lines(state["match"], width)]
        out.append(cut("a push nobody announced is logged as an anomaly", width))
    t = state.get("today") or {}
    foot = cut("AUTH log today: %d sign-in%s, %d anomal%s%s" % (
        t.get("signins", 0), "" if t.get("signins", 0) == 1 else "s", t.get("anomalies", 0),
        "y" if t.get("anomalies", 0) == 1 else "ies", (", last clean %s" % t["lastClean"]) if t.get("lastClean") else ""),
        width)
    room = rows - len(out) - 2  # a blank line and the footer
    if picture and room >= 3:
        cap = "the sign-in tab, live" if frame else "the sign-in tab: %s" % (note or _no_picture(state, gfx))
        pic = _picture_lines(frame, width - 2, room - 2, gfx) if frame else []
        out += ["", b(cut(cap, width), DIM)] + pic
    out = out[:max(0, rows - 2)] + ["", foot] if rows >= 3 else out[:rows]
    return out[:rows]


def _no_picture(state, gfx):
    if gfx == "text":
        return "text only here"
    if not state.get("tab"):
        return "no tab linked (AUTH: fleet auth tab TARGET_ID)"
    return "waiting for a frame"


render = lines


def keys(token, state):
    """'l': the sign-in's own rows, one status line. 'p': toggles PICTURE['on']. None for any other key."""
    if token == "p":
        PICTURE["on"] = not PICTURE["on"]
        return "picture %s" % ("on" if PICTURE["on"] else "off")
    if token == "l":
        if not state:
            return "no sign-in running"
        rid = state.get("id")
        rows = [r for r in _auth().read_log() if r.get("id") in (rid, state.get("ask"))]
        return "; ".join("%s %s %s" % (_hhmm(r.get("at")), r.get("id"), r.get("event")) for r in rows[-6:]) or rid
    return None


PICTURE = {"on": True}


def gfx_mode():
    """(mode, why) as `fleet show --probe` decides it for this pane; ('text', why) if it can't run."""
    try:
        p = subprocess.run(["bash", os.path.join(ROOT, "bin", "fleet-show"), "--probe"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=10)
        mode, _, why = p.stdout.decode().strip().partition(" ")
        if mode == "iterm":  # #857: an inline image tmux doesn't keep, so this redrawing view draws blocks instead
            mode = "symbols" if shutil.which(os.environ.get("FLEET_CHAFA_BIN") or "chafa") else "text"
        if mode in ("kitty", "symbols", "text"):
            return mode, why
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "text", "fleet show --probe failed"


# ---------------------------------------------------------------- the picture: one page's own websocket

def cdp_base():
    """The browser AUTH drives: FLEET_SIGNIN_CDP, else the kit's one browser (fleet_browse.cdp_url)."""
    u = os.environ.get("FLEET_SIGNIN_CDP")
    if u:
        return u.rstrip("/")
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_browse
    return fleet_browse.cdp_url()


def page_ws(base, target):
    """The page's own websocket URL for exactly this target id, or None (gone, or not a page)."""
    try:
        with urllib.request.urlopen(base + "/json/list", timeout=2) as r:
            lst = json.loads(r.read().decode() or "[]")
    except (OSError, ValueError):
        return None
    for t in lst if isinstance(lst, list) else []:
        if isinstance(t, dict) and t.get("id") == target and t.get("type") == "page":
            return t.get("webSocketDebuggerUrl")
    return None


class _WS:
    """Just enough RFC 6455 for CDP, with a poll so one thread can both wait for frames and keep a schedule."""

    def __init__(self, url, timeout=5.0):
        u = urllib.parse.urlsplit(url)
        self.s = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                        % (u.path + ("?" + u.query if u.query else ""), u.netloc, key)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = self.s.recv(1)
            if not c:
                raise OSError("websocket closed during handshake")
            head += c
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("websocket refused")
        self.n = 0

    def _recv(self, n):
        b = b""
        while len(b) < n:
            c = self.s.recv(n - len(b))
            if not c:
                raise OSError("websocket closed")
            b += c
        return b

    def send(self, method, params=None):
        self.n += 1
        data = json.dumps({"id": self.n, "method": method, "params": params or {}}).encode()
        n = len(data)
        hdr = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
                               if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
        mask = os.urandom(4)
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        return self.n

    def poll(self, secs):
        """The next message, or None if none starts within secs."""
        r, _, _ = select.select([self.s], [], [], max(0.0, secs))
        if not r:
            return None
        msg = b""
        while True:
            b0, b1 = self._recv(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv(8))[0]
            m = self._recv(4) if b1 & 0x80 else None
            payload = self._recv(n)
            if m:
                payload = bytes(b ^ m[i % 4] for i, b in enumerate(payload))
            op = b0 & 0x0F
            if op == 8:
                raise OSError("websocket closed by the browser")
            if op in (9, 10):
                continue
            msg += payload
            if b0 & 0x80:
                return json.loads(msg.decode("utf-8", "replace"))

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


SHOT_SECS = 5.0


class Stream:
    """One tab's frames: screencast (every frame acked, at most fps kept), else captureScreenshot at fps."""

    def __init__(self, base, target, fps=FPS_DEFAULT, fallback_secs=FALLBACK_SECS, screencast=True):
        self.base, self.target, self.screencast = base, target, screencast
        self.fps = min(FPS_MAX, max(0.2, float(fps)))
        self.fallback_secs = fallback_secs
        self.lock = threading.Lock()
        self.png, self.seq, self.at = None, 0, 0.0
        self.seen = 0  # screencast frames the browser sent (each one acked)
        self.kept = 0  # frames kept (the rate cap)
        self.shots = 0  # of those, captureScreenshot fallbacks
        self.unanswered = 0  # screenshots the browser never answered (given up after SHOT_SECS)
        self.source = ""  # screencast | screenshot
        self.error = ""
        self.done = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def frame(self):
        with self.lock:
            return self.png

    def _keep(self, data, source):
        now = time.monotonic()
        if self.at and now - self.at < 1.0 / self.fps:
            return
        try:
            png = base64.b64decode(data)
        except (ValueError, TypeError):
            return
        with self.lock:
            self.png, self.seq, self.at, self.source = png, self.seq + 1, now, source
            self.kept += 1
            self.shots += source == "screenshot"

    def _run(self):
        ws = None
        try:
            url = page_ws(self.base, self.target)
            if not url:
                self.error = "tab %s is not open in %s" % (self.target, self.base)
                return
            ws = _WS(url)
            if self.screencast:
                ws.send("Page.startScreencast", {"format": "png", "maxWidth": MAX_W, "maxHeight": MAX_H,
                                                 "everyNthFrame": 1})
            t0, last_shot, shot_id = time.monotonic(), 0.0, None
            # a tab the browser stopped painting may also never answer captureScreenshot: give up on that request
            # after SHOT_SECS, count it, and ask again, so one lost reply can't end the fallback for good
            while not self.done.is_set():
                m = ws.poll(0.1)
                now = time.monotonic()
                if m is not None:
                    if m.get("method") == "Page.screencastFrame":
                        p = m.get("params") or {}
                        ws.send("Page.screencastFrameAck", {"sessionId": p.get("sessionId")})
                        self.seen += 1
                        self._keep(p.get("data"), "screencast")
                    elif shot_id is not None and m.get("id") == shot_id:
                        shot_id = None
                        if "result" in m:
                            self._keep((m.get("result") or {}).get("data"), "screenshot")
                    elif m.get("method") in ("Inspector.detached", "Inspector.targetCrashed"):
                        self.error = "the tab went away"
                        return
                # a tab that paints nothing (hidden) gets a screenshot at the same rate instead
                if shot_id is not None and now - last_shot > SHOT_SECS:
                    shot_id = None
                    self.unanswered += 1
                quiet = now - (self.at or t0)
                if shot_id is None and quiet >= self.fallback_secs and now - last_shot >= 1.0 / self.fps:
                    last_shot = now
                    shot_id = ws.send("Page.captureScreenshot", {"format": "png"})
            try:
                if self.screencast:
                    ws.send("Page.stopScreencast")
            except OSError:
                pass
        except (OSError, ValueError) as ex:
            self.error = str(ex) or type(ex).__name__
        finally:
            if ws:
                ws.close()

    def stop(self):
        self.done.set()
        self.t.join(timeout=3)


class Watcher:
    """Follows the takeover state's tab: one Stream at a time, none when the state has no tab."""

    def __init__(self, base=None, fps=FPS_DEFAULT, fallback_secs=FALLBACK_SECS):
        self._base = base
        self.fps, self.fallback_secs = fps, fallback_secs
        self.stream = None
        self.note = ""

    def follow(self, state):
        target = (state or {}).get("tab") or ""
        if self.stream and self.stream.target == target and not self.stream.error:
            return self.stream
        if self.stream and self.stream.error and self.stream.target == target:
            self.note = self.stream.error
            return None
        self.stop()
        if not target:
            self.note = "no tab linked" if state else ""
            return None
        if self._base is None:
            self._base = cdp_base()
        self.stream = Stream(self._base, target, self.fps, self.fallback_secs)
        self.note = ""
        return self.stream

    def frame(self):
        if not self.stream:
            return None
        if self.stream.error:
            self.note = self.stream.error
        png = self.stream.frame()
        if png is None and self.stream.unanswered:
            self.note = "the tab sends no frames and answers no screenshot"
        return png

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream = None
