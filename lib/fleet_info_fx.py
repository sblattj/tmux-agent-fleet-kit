"""The info pane's two short effects (issue #683, decision Q989): the red alert and the send animation.

alert   every refusal of keys a person didn't type, or of a caller that is not the info pane (a row in
        outbox/info-pane-alerts.jsonl, lib/fleet_info_pane_send.py alert()), puts a red banner over the pane's top
        line (the row under the `focusbar` row when that piece is on, issue #717) and paints its bottom line red for
        ALERT_SECS. It names a fixed reason, never the draft's text. With the
        `motion` piece on, the banner blinks for its first ALERT_BLINK seconds; with it off it holds still.
send    a send N the human typed in view 3 that recorded its approval fills the whole pane with a short generic
        ASCII envelope for SEND_SECS: it flies left to right with the `motion` piece on, and stands still in the
        middle with it off. It shows no draft text, recipient or id, then the view comes back.

Both are drawn in the pane's own frame (no tmux call). With no color (NO_COLOR, TERM=dumb, not a terminal) they are
plain text with no escapes: the banner starts and ends with "!!". The `motion` piece is the reduced-motion switch:
roles.toml `info_pieces_off = ["motion"]` (or $FLEET_INFO_PIECES_OFF) turns every movement into one still frame.
"""
import unicodedata

SEND_SECS = 1.2
ALERT_SECS = 6.0
ALERT_BLINK = 1.2
TICK = 0.1  # the pane's redraw step while something moves

RED = "\x1b[1;97;41m"   # bold bright white on red: the banner
HOT = "\x1b[1;91m"      # bold bright red on the terminal's own background: the banner's blink-off half
GREEN = "\x1b[1;92m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"

ENVELOPE = (
    ".---------.",
    "|\\       /|",
    "| '.___.' |",
    "'---------'",
)
TRAIL = "- - - "


def _w(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1
               for c in text)


def _fit(text, width):
    out, used = "", 0
    for c in text:
        cw = 2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1
        if used + cw > width:
            break
        out, used = out + c, used + cw
    return out


def active(fx, now):
    """True while the effect still shows."""
    if not isinstance(fx, dict):
        return False
    secs = SEND_SECS if fx.get("kind") == "send" else ALERT_SECS
    return 0 <= now - fx.get("t0", now) < secs


def moving(fx, now, motion):
    """True while the effect changes from one tick to the next (the pane then redraws each TICK)."""
    if not motion or not active(fx, now):
        return False
    t = now - fx.get("t0", now)
    return t < (SEND_SECS if fx.get("kind") == "send" else ALERT_BLINK)


def send_frame(width, rows, t, color=False, motion=True):
    """The whole pane, `rows` lines of at most `width` columns, `t` seconds into the send animation."""
    art_w = max(_w(x) for x in ENVELOPE)
    room = max(0, width - art_w - 1)
    if motion:
        x = int(room * min(1.0, max(0.0, t / SEND_SECS)))
    else:
        x = room // 2
    top = max(0, (rows - len(ENVELOPE) - 2) // 2)
    label = "send" if motion and t < SEND_SECS * 0.75 else "approved: OUTBOX sends it once"
    out = [""] * rows
    for i, part in enumerate(ENVELOPE):
        if top + i >= rows:
            break
        trail = (TRAIL * (x // len(TRAIL) + 1))[:x] if motion and i in (1, 2) else " " * x
        plain = _fit(trail + part, width)
        if color:
            cut = min(len(trail), len(plain))
            plain = DIM + plain[:cut] + RESET + GREEN + plain[cut:] + RESET
        out[top + i] = plain
    at = top + len(ENVELOPE) + 1
    if at < rows:
        pad = max(0, (width - _w(label)) // 2)
        text = _fit(" " * pad + label, width)
        out[at] = (GREEN + text + RESET) if color else text
    return out


def banner_text(fx):
    told = "DECIDE was told" if fx.get("told") else "DECIDE not reached"
    return "!! REFUSED: %s; nothing was approved, %s !!" % (fx.get("reason") or "keys no person typed", told)


def overlay(lines, fx, width, rows, now, color=False, motion=True, top=0):
    """The frame with the effect on it: the send animation replaces it; the alert recolors line `top` (1 under the
    focusbar row, issue #717 Q1012, so the bar is never painted over) and the bottom line. Always `rows` lines (the
    frame's own count when shorter is padded)."""
    lines = list(lines)[:rows] + [""] * max(0, rows - len(lines))
    if not active(fx, now):
        return lines
    t = now - fx["t0"]
    if fx.get("kind") == "send":
        return send_frame(width, rows, t, color, motion)
    text = _fit(banner_text(fx), width)
    top = top if top < rows else 0
    if color:
        blink_off = motion and t < ALERT_BLINK and int(t / 0.3) % 2 == 1
        pad = text + " " * max(0, width - _w(text))
        lines[top] = (HOT if blink_off else RED) + pad + RESET
        if rows > 1 + top:
            import re
            bottom = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", lines[-1])
            lines[-1] = RED + _fit(bottom, width) + " " * max(0, width - _w(_fit(bottom, width))) + RESET
    else:
        lines[top] = text
    return lines
