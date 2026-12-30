#!/usr/bin/env python3
"""screen, input, keys and tell (docs/ui/api-v1.md, refs #124). Owner: build lane api-input.

  screen(ctx, name, lines)          GET  /api/v1/lanes/<name>/screen   capture-pane -e -J plus the size and cursor
  type_input(ctx, name, text, submit, images) POST /api/v1/lanes/<name>/input  typed into the pane as the human
  type_answer(ctx, name, line)      an answer to a call, for fleet_ui_calls and fleet_ui_hold; no route of its own
  keys(ctx, name, keys)             POST /api/v1/lanes/<name>/keys     raw-terminal keystrokes from an allowlist
  tell(ctx, lane, text)             POST /api/v1/tell                  a mesh message from the human to ROUTE

/input is the human's own input, so FLEET_NO_TYPE_ROLES does not apply. DECIDE's pane takes only an answer to a call,
unless `fleet ui decide-typing` is on (fleet_ui_decide_typing.py): _Gate asks before anything is typed, and _tmux types
only into a pane the gate has opened. /input never types over the human's keys: it takes the pane lock, refuses a pane whose input box is not empty, and presses
Enter only once the box reads back exactly the text. A Claude or Codex pane gets the text in small checked pieces and a
failed send takes them out again (fleet_claude_box.py, issues #998, #1001). Python 3.9+ stdlib only. Lanes come from ctx's roster."""
import base64
import binascii
import hashlib
import json
import os
import threading
import time

import fleet_claude_box
import fleet_images
import fleet_names
import fleet_pane_owner
import fleet_rows
import fleet_ui_decide_typing as decide_typing
import fleet_ui_words
from fleet_ui_api import ApiError

STUBS = ()

KEY_NAMES = ("Enter", "Escape", "Tab", "BSpace", "Up", "Down", "Left", "Right", "PageUp", "PageDown", "Home", "End",
             "C-c", "C-d", "C-l", "C-u", "C-r", "Space")
MAX_LITERAL = 512
MAX_TEXT = 32 * 1024
LOCK_WAIT = 2.0  # seconds /input and /keys wait for another writer's pane lock before answering 409 busy
READBACK_SEC = 2.0  # seconds to wait for the box to read back the typed text
TRIES = 3  # attempts when the box ends up holding a fragment of our own text (keys eaten)
_buf_n = [0]
_buf_lock = threading.Lock()
_open = threading.local()  # .pane: the pane this thread's gate has opened; .typed: something was typed into it


# ---------------------------------------------------------------- lanes and panes

def _roster(ctx):
    try:
        with open(ctx.path("roster.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entry(ctx, name):
    """The roster entry for name: 404 no_lane when there is none, 422 not_live unless it is live, 404 no_pane when
    it has no pane id."""
    e = _roster(ctx).get(name)
    if not isinstance(e, dict):
        raise ApiError(404, "no_lane", "no lane named %s in the roster" % name)
    if e.get("status") != "live":
        raise ApiError(422, "not_live", "%s is %s, not live" % (name, e.get("status") or "not live"))
    if not e.get("pane"):
        raise ApiError(404, "no_pane", "%s has no tmux pane in the roster" % name)
    return e


def _tmux(ctx, *args):
    """(ok, stdout) for one tmux call (no shell, 15 s timeout). It types only into the pane that _Gate has opened."""
    import subprocess
    if {"send-keys", "paste-buffer"} & set(args[:1]) and args[args.index("-t") + 1] != getattr(_open, "pane", None):
        raise RuntimeError("typing into a pane that was not checked")
    if args[:1] in (("send-keys",), ("paste-buffer",)):
        _open.typed = True
    try:
        p = fleet_rows.run(ctx.mesh._tmux_argv(*args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)
    return p.returncode == 0, (p.stdout if p.returncode == 0 else (p.stderr or p.stdout or "").strip()[:200])


def _pane_info(ctx, pane):
    """(cols, rows, cursor_x, cursor_y) of pane, or None when tmux has no such pane."""
    ok, out = _tmux(ctx, "display-message", "-p", "-t", pane,
                    "#{pane_id}\t#{pane_width}\t#{pane_height}\t#{cursor_x}\t#{cursor_y}")
    if not ok:
        return None
    parts = out.strip("\n").split("\t")
    try:
        if parts[0] != pane:
            return None
        return int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
    except (IndexError, ValueError):
        return None


def _check_owner(ctx, name, pane, typing):
    """Issue #388: 404 no_pane when the recorded pane is something else's now. Typing needs proof that it is name's."""
    st = fleet_pane_owner.state(name, pane, fleet_pane_owner.snapshot(), state_path=ctx.state)
    if st == fleet_pane_owner.OTHER:
        raise ApiError(404, "no_pane", "pane %s of %s is gone (that id is another pane's now)" % (pane, name))
    if typing and st == fleet_pane_owner.UNKNOWN:
        raise ApiError(404, "no_pane", "can't tell that pane %s is still %s's; nothing typed" % (pane, name))


def _live_pane(ctx, name):
    e = _entry(ctx, name)
    pane = e["pane"]
    _check_owner(ctx, name, pane, True)
    if _pane_info(ctx, pane) is None:
        raise ApiError(404, "no_pane", "pane %s of %s is gone" % (pane, name))
    return e, pane


class _Gate(object):
    """Whether this request may type into its pane (fleet_ui_decide_typing.py). check() raises ApiError when it may not.
    `with gate:`, under the pane's lock, asks again, notes what is typed into DECIDE, and opens the pane for _tmux."""

    def __init__(self, ctx, name, pane, how, text, submit, answer=False):
        self.ctx, self.name, self.pane = ctx, name, pane
        self.how, self.text, self.submit, self.answer = how, text, submit, answer
        self.decides, self.mark = False, None

    def check(self):
        if self.answer:  # type_answer has read the line
            return
        self.decides = decide_typing.is_decides(self.ctx, self.name, self.pane)
        if not self.decides:
            return
        if not decide_typing.is_on(self.ctx.state):
            raise ApiError(403, "decide_typing_off", decide_typing.off(self.ctx, self.name))
        if self.how == "keys" or not self.submit:
            raise ApiError(403, "decide_terminal_only", "This page sends DECIDE whole messages, not single keys or text "
                           "without Enter, so nothing was typed. Use the message box, or DECIDE's own terminal.")
        if fleet_ui_words.shell_line(self.text):
            raise ApiError(403, "decide_terminal_only", "This page can't type a line that starts with ! into DECIDE, so "
                           "nothing was typed. " + decide_typing.TERMINAL)
        if fleet_ui_words.send_words(self.text):
            raise ApiError(403, "decide_terminal_only", "This page can't type send with a number into DECIDE, so nothing "
                           "was typed. " + decide_typing.TERMINAL)
        if fleet_ui_words.send_alone(self.text):  # the next message could hold the number
            raise ApiError(403, "decide_terminal_only", "This page can't type the word send by itself into DECIDE, so "
                           "nothing was typed. " + decide_typing.TERMINAL)
        if fleet_ui_words.odd(self.text.replace("\n", "")):
            raise ApiError(403, "decide_terminal_only", "Your words hold a character this page can't type into DECIDE, so "
                           "nothing was typed. " + decide_typing.TERMINAL)

    def still(self):
        """check() as a yes or no, for the moment before Enter."""
        try:
            self.check()
        except ApiError as e:
            self.why = e
            return False
        return True

    def stopped(self, left):
        """The error to raise after still() said no. left: some of the text may still stand in the box."""
        e = self.why
        e.left = False
        if left:
            e = ApiError(e.status, e.code, "Typing into %s was stopped before Enter. Part of your text may still be in its "
                         "input box; clear it there." % self.name)
            e.left = True
        return e

    def __enter__(self):
        self.check()
        if self.decides or self.answer:
            try:
                self.mark = decide_typing.record(self.ctx.state, self.pane, "answer" if self.answer else self.how, self.text,
                                                 self.submit)
            except OSError as e:
                if self.answer:  # an answer goes in all the same
                    self.ctx.mesh.log("ui input %s: %s" % (self.name, e))
                else:
                    raise ApiError(500, "not_recorded", "What this page types into DECIDE could not be written down (%s), "
                                   "so nothing was typed." % (e.strerror or e))
        _open.pane, _open.typed = self.pane, False
        return self

    def __exit__(self, kind, exc, tb):
        typed, _open.pane = _open.typed, None
        left = bool(kind and typed and (exc.left or exc.code in ("tmux_failed", "unsure") if isinstance(exc, ApiError) else True))
        if self.mark or left and self.answer:
            try:
                decide_typing.done(self.ctx.state, self.mark or "answer", left)
            except OSError as e:  # the record then still says that typing goes on, so the desk asks again
                self.ctx.mesh.log("ui input %s: %s" % (self.name, e))


def _now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- GET /screen

def screen(ctx, name, lines):
    """(200, {"lane", "pane", "rev", "cols", "rows", "cursor", "text", "at"}) per api-v1.md "Raw terminal". rev covers
    the screen, size and cursor (not `at`), so an unchanged screen answers 304."""
    e = _entry(ctx, name)
    pane = e["pane"]
    _check_owner(ctx, name, pane, False)
    lines = max(1, min(2000, int(lines or 200)))
    ok, text = _tmux(ctx, "capture-pane", "-p", "-e", "-J", "-t", pane, "-S", "-%d" % lines)
    info = _pane_info(ctx, pane) if ok else None
    if info is None:
        raise ApiError(404, "no_pane", "pane %s of %s is gone" % (pane, name))
    if text.endswith("\n"):
        text = text[:-1]
    cols, rows, cx, cy = info
    body = {"lane": name, "pane": pane, "cols": cols, "rows": rows, "cursor": {"x": cx, "y": cy}, "text": text}
    body["rev"] = hashlib.sha1(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    body["at"] = _now()
    return 200, body


# ---------------------------------------------------------------- POST /input

def _buffer_name():
    with _buf_lock:
        _buf_n[0] += 1
        return "fleet-ui-%d-%d" % (os.getpid(), _buf_n[0])


def _send_text(ctx, pane, text, paste):
    """A bracketed paste (Claude and Codex panes) or send-keys -l (every other CLI). (ok, detail)."""
    if paste:
        buf = _buffer_name()
        ok, out = _tmux(ctx, "set-buffer", "-b", buf, "--", ctx.mesh.tmux_literal(text))
        if not ok:
            return False, out
        ok, out = _tmux(ctx, "paste-buffer", "-p", "-d", "-b", buf, "-t", pane)
        return ok, ("ok" if ok else out)
    ok, out = _tmux(ctx, "send-keys", "-t", pane, "-l", "--", ctx.mesh.tmux_literal(text))
    return ok, ("ok" if ok else out)


def _readback(ctx, pane, want):
    """What the box reads once it equals want (squashed), or the last thing it read when READBACK_SEC runs out."""
    m = ctx.mesh
    end = time.time() + READBACK_SEC
    while True:
        got, _, _ = m._box(pane, want)
        if got is not None and m._squash(got) == want:
            return got
        if time.time() > end:
            return got
        time.sleep(0.05)


def _maybe_left(why, left=True):
    """A 409 busy for text that was not sent. `left`: some of it may still stand in the box, where an Enter sends it."""
    e = ApiError(409, "busy", why)
    e.left = left
    return e


def _type_pieces(ctx, name, pane, text, submit, cli, blobs, gate):
    """type_input for a Claude or Codex pane, under its lock: the text in small checked pieces (#998, #1001), after the
    pictures (#1018), whose files go away again when the message surely was not sent."""
    busy, why = ctx.mesh.pane_busy(pane, guard=False)  # the human's own keys: no sign-in guard (#691)
    if busy:
        raise ApiError(409, "busy", "%s's input box is not empty or not ready (%s). Nothing was typed." % (name, why))
    info = _pane_info(ctx, pane)
    if info is None:
        raise ApiError(404, "no_pane", "pane %s of %s is gone" % (pane, name))
    paths = _store(ctx, blobs)
    gone = False
    try:
        fleet_claude_box.send(lambda *a: _tmux(ctx, *a), ctx.mesh, pane, name, text, submit, info[:2],
                              lambda part: _send_text(ctx, pane, part, True), vim=cli == "claude", still=gate.still,
                              pictures=[fleet_images.typed(p) for p in paths])
        gone = True
    except fleet_claude_box.MaybeSent as e:
        gone = True
        raise ApiError(409, "unsure", str(e))
    except fleet_claude_box.Skipped as e:
        raise gate.stopped(e.left)
    except fleet_claude_box.NotSent as e:
        raise _maybe_left(str(e), e.left)
    finally:
        if not gone:
            fleet_images.drop(paths)
    return 200, {"ok": True, "detail": "typed"}


def _blobs(images):
    """The bytes of each picture in a request body, [{"data": base64}], or ApiError 400."""
    if images is None:
        return []
    if not isinstance(images, list) or not all(isinstance(i, dict) and isinstance(i.get("data"), str) for i in images):
        raise ApiError(400, "bad_body", 'images must be a list of {"data": "<base64>"}')
    try:
        out = [base64.b64decode(i["data"].encode("ascii"), validate=True) for i in images]
    except (binascii.Error, ValueError):
        raise ApiError(400, "bad_body", "images: data must be base64")
    try:
        fleet_images.check(out)
    except fleet_images.Refused as e:
        raise ApiError(400, e.code, str(e))
    return out


def _store(ctx, blobs):
    try:
        return fleet_images.store(ctx.state, blobs) if blobs else []
    except OSError as e:
        raise ApiError(500, "not_stored", "The picture could not be saved (%s)." % (e.strerror or e))


def type_input(ctx, name, text, submit, images=None):
    """(200, {"ok": True, "detail": "typed"}) or ApiError 409 busy / 404 no_lane|no_pane / 422 not_live / 400 empty,
    per api-v1.md "Input"; 403 decide_typing_off for DECIDE's pane while `fleet ui decide-typing` is off."""
    return _type(ctx, name, text, submit, images)


def type_answer(ctx, name, line):
    """type_input for an answer to a call, into the decide desk `name`. The line must be an answer and nothing else
    (fleet_ui_words.why_not), or it is a 400 not_an_answer."""
    why = fleet_ui_words.why_not(line)
    if why:
        raise ApiError(400, "not_an_answer", why)
    return _type(ctx, name, line, True, answer=True)


def _type(ctx, name, text, submit, images=None, answer=False):
    blobs, text = _blobs(images), text or ""
    if not text.strip() and not blobs:
        raise ApiError(400, "empty", "nothing to type")
    if len(text) > MAX_TEXT:
        raise ApiError(400, "too_long", "text over %d characters" % MAX_TEXT)
    e, pane = _live_pane(ctx, name)
    gate = _Gate(ctx, name, pane, "input", text, submit, answer)
    gate.check()
    if blobs and e.get("cli") not in ("claude", "codex"):
        raise ApiError(422, "no_images", "%s takes no pictures from this box. In a terminal, "
                       "fleet send %s --image FILE works." % (name, name))
    m = ctx.mesh
    want = m._squash(text)
    with m._PaneLock(pane, wait=LOCK_WAIT) as got_lock:
        if not got_lock:
            raise ApiError(409, "busy", "Something else is typing into %s's input box right now. Try again in a moment." % name)
        with gate:
            if e.get("cli") in ("claude", "codex"):
                return _type_pieces(ctx, name, pane, text, submit, e["cli"], blobs, gate)
            for attempt in range(1, TRIES + 1):
                busy, why = m.pane_busy(pane, guard=False)  # the human's own keys: no sign-in guard (#691)
                if busy:
                    raise ApiError(409, "busy", "%s's input box is not empty or not ready (%s). Nothing was typed." % (name, why))
                ok, detail = _send_text(ctx, pane, text, False)
                if not ok:
                    raise ApiError(502, "tmux_failed", "could not type into %s: %s" % (pane, detail))
                got = _readback(ctx, pane, want)
                if got is not None and m._squash(got) == want:
                    if submit:
                        if not gate.still():
                            raise gate.stopped(not m._clear_ours(pane, want))
                        ok, detail = _tmux(ctx, "send-keys", "-t", pane, "Enter")
                        if not ok:
                            raise ApiError(502, "tmux_failed", "typed, but Enter failed: %s" % detail)
                    return 200, {"ok": True, "detail": "typed"}
                if got is None or (m._squash(got) and not m._ours(got, want)):
                    # the box holds something we did not type: a human key landed at the same moment. Leave it be.
                    raise _maybe_left("typed, but %s's input then read %r, not the text alone; Enter not sent"
                                      % (name, (got or "")[:80]))
                m.log("ui input %s: attempt %d left %r in the input (keys eaten); clearing it" % (pane, attempt, got))
                if not m._clear_ours(pane, want):
                    raise _maybe_left("typed, but %s's input read %r and could not be cleared; Enter not sent"
                                      % (name, (got or "")[:80]))
            raise ApiError(409, "busy", "%s's input ate part of the text %d times; input cleared, nothing sent" % (name, TRIES))


# ---------------------------------------------------------------- POST /keys

def _check_keys(keys):
    """The keys as [("key", name) | ("literal", text)], or ApiError 400 bad_key. Checks every item before any sends."""
    if not isinstance(keys, list) or not keys:
        raise ApiError(400, "bad_key", "keys must be a non-empty list")
    if len(keys) > 256:
        raise ApiError(400, "bad_key", "at most 256 keys per request")
    out = []
    for k in keys:
        if isinstance(k, str) and k in KEY_NAMES:
            out.append(("key", k))
        elif isinstance(k, dict) and set(k) == {"literal"} and isinstance(k["literal"], str) \
                and 0 < len(k["literal"]) <= MAX_LITERAL:
            out.append(("literal", k["literal"]))
        else:
            raise ApiError(400, "bad_key", "not an allowed key: %s (allowed: %s, or {\"literal\": <1..%d chars>})"
                           % (json.dumps(k)[:80], " ".join(KEY_NAMES), MAX_LITERAL))
    return out


def keys(ctx, name, keys):
    """(200, {"ok": True}) or ApiError 400 bad_key, per api-v1.md "POST .../keys". No box check: raw keys, as typed."""
    items = _check_keys(keys)
    _, pane = _live_pane(ctx, name)
    gate = _Gate(ctx, name, pane, "keys", "".join(v if kind == "literal" else "<%s>" % v for kind, v in items),
                 ("key", "Enter") in items)
    gate.check()
    with ctx.mesh._PaneLock(pane, wait=LOCK_WAIT) as got_lock:
        if not got_lock:
            raise ApiError(409, "busy", "Something else is typing into %s's input box right now. Try again in a moment." % name)
        with gate:
            i = 0
            while i < len(items):
                kind, val = items[i]
                if kind == "literal":
                    ok, detail = _tmux(ctx, "send-keys", "-t", pane, "-l", "--", ctx.mesh.tmux_literal(val))
                    i += 1
                else:
                    run = []
                    while i < len(items) and items[i][0] == "key":
                        run.append(items[i][1])
                        i += 1
                    ok, detail = _tmux(ctx, "send-keys", "-t", pane, *run)
                if not ok:
                    raise ApiError(502, "tmux_failed", "send-keys to %s failed: %s" % (pane, detail))
    return 200, {"ok": True}


# ---------------------------------------------------------------- POST /tell

def route_name(ctx):
    """The ROUTE desk: the roster entry with role route, live first, then the newest `at`; else $FLEET_ROUTE/ROUTE."""
    best = None
    for n, e in _roster(ctx).items():
        if not isinstance(e, dict) or e.get("role") != "route":
            continue
        key = (e.get("status") == "live", e.get("at") or "")
        if best is None or key > best[0]:
            best = (key, e.get("name") or n)
    return best[1] if best else ctx.mesh.orch_name()


def tell(ctx, lane, text):
    """(200, {"ok": True, "detail"}): a mesh message from the human to ROUTE, per api-v1.md "Tell ROUTE"."""
    if text is None or not text.strip():
        raise ApiError(400, "empty", "nothing to tell")
    if len(text) > MAX_TEXT:
        raise ApiError(400, "too_long", "text over %d characters" % MAX_TEXT)
    if lane is not None and not fleet_names.is_lane_name(lane):  # #737: the launcher's rule
        raise ApiError(400, "bad_body", "lane must be a lane name or null")
    if os.path.realpath(ctx.state) != os.path.realpath(ctx.mesh.state_dir()):
        # fleet_mesh.deliver writes to $FLEET_STATE; never let a ctx on one state dir write another's inbox
        raise ApiError(500, "state_mismatch", "the request's state dir is not fleet_mesh's ($FLEET_STATE)")
    tag = "[ui, about %s]" % lane if lane else "[ui]"
    detail = ctx.mesh.deliver("human", route_name(ctx), "%s %s" % (tag, text.strip()))
    return 200, {"ok": True, "detail": detail}
