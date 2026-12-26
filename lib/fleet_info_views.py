"""The info pane's frame, structure A (issue #659, the human's pick in Q975): one full-height pane.

  header1    INFO, fleet out for 1h and 24h, WEEK left per account, the clock
  header2    badges: open calls (and how many STALE), open outbox drafts, waits, desks busy
  viewbar    1 lanes  2 calls  3 outbox  4 desks  5 usage, the current one in brackets
  list       the current view's rows, scrolled to keep the selection in sight
  detail     the bottom third: the selected row in full
  status     what enter (or a key) did, or a prompt
  keyhint    the keys
  focusbar   the top row, above header1: a FOCUSED bar while the pane has focus, blank otherwise (#717)
  effects    (Q989) a red banner over the top line (under the focusbar row, #717) for each refused key or caller (lib/fleet_info_fx.py), and a
             short ASCII send animation over the whole pane after a typed send N is approved; `motion` off holds
             both still

Keys 1-5 or tab switch views; each view keeps its own selection and scroll. j/k and the arrows move, PgUp/PgDn a
page, g/G the ends, enter runs the row's action (lanes and desks: fleet attach), s the lanes' sort, ? the legend, r swaps ROUTE in, q
asks quit? y/n. The calls view takes its own keys: a letter answers the selected call through the pick flow of
`fleet decisions lc --tui` (lib/fleet_lc_tui.py, y/n first for a call that posts). Read-only apart from what a key
runs. Tokens only, never money. Every piece above, and each view's rows and detail, has its own switch
(lib/fleet_info_pieces.py FRAME; roles.toml info_pieces_off).

A view is a provider object with:
  name                        the tab label
  items(m)                    the selectable row keys, top to bottom
  list_lines(m, width, sel)   the list part, one str per line (line.item names its row)
  detail_lines(m, sel, width) the detail part
  enter(m, sel)               an argv to run, or None
The lanes and desks views draw the burn pane's own rows (lib/fleet_burn_pane.py), the calls view the lc TUI's,
outbox and usage are drawn here. UI() is what fleet_burn_pane.watch_keys runs.
"""
import os
import re
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_info_pane_errors as errors  # noqa: E402
import fleet_info_pieces as pieces  # noqa: E402

VIEW_KEYS = ("1", "2", "3", "4", "5")
VIEW_NAMES = ("lanes", "calls", "outbox", "desks", "usage")
HEADER = 2
FOOTER = 1


def fit(text, width):
    return text if len(text) <= width else text[:max(0, width - 1)] + ">"


def k(n):
    return pieces.k(n)


# ---------------------------------------------------------------- header

def header_lines(h, width, on=None):
    """h: {"h1Out", "h24Out", "week": {acct: leftPercent|None}, "clock", "calls", "stale", "outbox", "waits",
    "desksBusy", "desks"}. Line 1 is piece header1, line 2 header2; a piece switched off draws no line."""
    on = pieces.enabled() if on is None else on
    out = []
    if "header1" in on:
        week = "  ".join("%s stale" % a if v == "stale" else "%s %s left" % (a, "?" if v is None else "%d%%" % round(v))
                         for a, v in (h.get("week") or {}).items())  # issue #686: a pre-reset reading is no share left
        one = "INFO  fleet 1h %s out  24h %s out" % (k(h.get("h1Out")), k(h.get("h24Out")))
        if week:
            one += "  WEEK " + week
        if h.get("clock"):
            one = fit(one, max(0, width - len(h["clock"]) - 1))
            one += " " * max(1, width - len(one) - len(h["clock"])) + h["clock"]
        out.append(fit(one, width))
    if "header2" in on:
        badge = lambda n: "?" if n is None else str(n)  # noqa: E731
        calls = badge(h.get("calls")) + (" (%s STALE)" % h["stale"] if h.get("stale") else "")
        out.append(fit("calls %s  outbox %s  waits %s  desks %s/%s busy" % (
            calls, badge(h.get("outbox")), badge(h.get("waits")), badge(h.get("desksBusy")), badge(h.get("desks"))),
            width))
    return out


FOCUS_BAR = "\x1b[1;38;5;16;48;5;226m"  # issue #717: 256-color black on yellow, so a bold black is never drawn grey
RESET = "\x1b[0m"


def focus_bar(width, st, color=False):
    """Piece focusbar (issue #717): the pane's top row. While the pane has focus (st["focus"] is True: a focus event,
    else tmux's #{pane_active} poll) a full-width FOCUSED bar, black on yellow in color, a row of = around the word in
    plain text; otherwise blank. The row is always there, so gaining or losing focus moves no other line."""
    if st.get("focus") is not True:
        return ""
    word = " FOCUSED "
    if width <= len(word):
        return FOCUS_BAR + word[:width] + RESET if color else word[:width]
    left = (width - len(word)) // 2
    if color:
        return FOCUS_BAR + " " * left + word + " " * (width - left - len(word)) + RESET
    return "=" * left + word + "=" * (width - left - len(word))


def view_bar(width, view, views):
    """Piece viewbar: the views by number, the current one in brackets; narrow panes keep only its name."""
    tabs = " ".join(("[%s %s]" if v.name == view else "%s %s") % (key, v.name) for key, v in zip(VIEW_KEYS, views))
    # issue #689: the current view's sort (view 1), on this fixed line so it never scrolls away
    cur = next((v for v in views if v.name == view), None)
    sort = getattr(cur, "sort_label", None)
    sort = ("  sort: " + sort()) if sort else ""
    tabs += sort + "  ? keys"
    if len(tabs) > width:
        tabs = " ".join("[%s %s]" % (key, v.name) if v.name == view else key for key, v in zip(VIEW_KEYS, views))
        tabs += sort if len(tabs + sort) <= width else ""
    return fit(tabs, width)


# ---------------------------------------------------------------- state and keys

def new_state(views):
    return {"view": views[0].name, "sel": {v.name: None for v in views}, "top": {v.name: 0 for v in views},
            "auto": {v.name: None for v in views},
            "quit": False, "run": None, "status": "", "legend": False, "ltop": 0, "prompt": None, "focus": None,
            "focusEvents": False, "page": 10, "calls": None}


def view_of(views, name):
    for v in views:
        if v.name == name:
            return v
    return views[0]


# the burn pane's key names (lib/fleet_burn_pane.py TOKENS) to the frame's
SYNONYM = {"top": "home", "bottom": "end", "jump": "enter", "j": "down", "k": "up", "g": "home", "G": "end",
           "?": "legend", "q": "quit", "ctrl-c": "quit", " ": "pgdn", "b": "pgup", "esc": "close",
           "backspace": "close", "r": "route"}


def act_of(token):
    return SYNONYM.get(token, token)


def apply(token, st, m, views, run=None):
    """One key on the frame's state; returns "exit" when the pane should end. 1-5 or tab switch view, j/k and the
    arrows move the selection in the current view (each view keeps its own), PgUp/PgDn a page, g/G the ends, enter
    asks for the row's action (st["run"]; with run, it runs and the status line says how it went), ? the legend, r
    swaps ROUTE in (the burn pane's key), q and Ctrl-C ask quit? y/n. A view with own_keys (calls) takes every other
    key itself: its letters answer through the calls renderer's pick flow."""
    act = act_of(token)
    if act in ("focus-in", "focus-out"):
        st["focus"], st["focusEvents"] = act == "focus-in", True
        return None
    if st.get("prompt") == "quit":
        st["prompt"] = None
        if token in ("y", "Y"):
            st["quit"] = True
            return "exit"
        st["status"] = "kept running"
        return None
    v = view_of(views, st["view"])
    own = getattr(v, "own_keys", False)
    busy = own and v.prompting(st)  # the calls view waits on y/n or a letter: every key is its
    if not busy and token in VIEW_KEYS:
        if int(token) <= len(views):
            st["view"], st["legend"] = views[int(token) - 1].name, False
        return None
    if not busy and act == "tab":
        names = [x.name for x in views]
        st["view"] = names[(names.index(st["view"]) + 1) % len(names)] if st["view"] in names else names[0]
        st["legend"] = False
        return None
    if not busy and token == "s" and hasattr(v, "toggle_sort"):  # issue #689: view 1's sort key
        st["status"] = v.toggle_sort()
        return None
    if own:
        return v.key(token, st, m, run)
    return plain_key(token, st, m, v, run)


def plain_key(token, st, m, v, run=None):
    """The frame's own keys on view v: the selection, the legend, enter, r and quit. A view with own_keys hands the
    keys it doesn't take back here."""
    act = act_of(token)
    st["status"] = ""
    its = v.items(m)
    sel = st["sel"].get(v.name)
    i = its.index(sel) if sel in its else -1
    if act == "quit":
        st["prompt"] = "quit"
    elif act == "legend":
        st["legend"], st["ltop"] = not st["legend"], 0
    elif act == "close":
        st["legend"] = False
    elif st["legend"]:
        step = {"down": 1, "up": -1, "pgdn": st["page"], "pgup": -st["page"], "home": -10 ** 9,
                "end": 10 ** 9}.get(act)
        if step:
            st["ltop"] = max(0, st["ltop"] + step)
    elif act in ("down", "up", "pgdn", "pgup", "home", "end") and its:
        page = max(1, st["page"] // 2)
        at = {"down": i + 1, "up": max(0, i - 1) if i >= 0 else 0, "pgdn": i + page, "pgup": i - page, "home": 0,
              "end": len(its) - 1}[act]
        st["sel"][v.name] = its[max(0, min(len(its) - 1, at))]
        # issue #886: a row picked by hand is kept in sight; home is the list's top again, whatever lane is there
        st.setdefault("auto", {})[v.name] = its[0] if act == "home" else None
    elif act == "enter" and sel in its:
        st["run"] = v.enter(m, sel)
        if st["run"] and run:
            st["status"] = run(st["run"][1:] if st["run"][0] == "fleet" else st["run"])
        else:
            st["status"] = ("enter: " + " ".join(st["run"])) if st["run"] else "enter: nothing to run for %s" % sel
    elif act == "route" and run:
        st["status"] = run(["desks", "layout", "swap-route"])
    return None


LEGEND = [("1-5, tab", "switch view: lanes, calls, outbox, desks, usage"), ("j k, arrows", "move the selection"),
          ("PgUp PgDn", "a page"), ("g G, home end", "first or last row"),
          ("s", "lanes view: sort by last activity (newest first) or by most out tokens so far"),
          ("enter", "lanes and desks: fleet attach; calls: what a letter would run"),
          ("a-z", "calls view: answer the selected call (y/n first for one that posts)"),
          ("Z", "calls and outbox views: snooze the selected call or draft for a day"),
          ("enter, :", "outbox view: show the draft's card; then :send N, :sent N, :confirm sent N, :not sent N"),
          ("r", "swap ROUTE in here; tmux prefix R swaps the info pane back"),
          ("?", "this legend (j/k scroll it, Esc closes it)"), ("q", "quit (asks y/n)")]


def legend_lines(width, g=None):
    out = ["  %-14s %s" % kv for kv in LEGEND]
    if g is not None:  # the lanes view's own legend: bars, states, waits, basis, units
        import fleet_burn_pane as bp
        out += [""] + [ln for ln in bp.legend_lines(width, g)[1:] if not str(ln).startswith("KEYS")]
    return out


# ---------------------------------------------------------------- frame

def split(rows, top=HEADER + 1, bottom=FOOTER + 1):
    """(list rows, detail rows) for a pane this tall: the detail is the bottom third of what the header lines, view
    bar, status and key lines leave, after one rule line between list and detail."""
    body = max(2, rows - top - bottom - 1)
    detail = max(1, body // 3)
    return body - detail, detail


def header_of(m):
    """The header's numbers from the pane's data; ? (None) for any it lacks."""
    f = m.get("fleet") or {}
    week = {n: "stale" if (w or {}).get("stale") else (w or {}).get("leftPercent")
            for n, w in (f.get("weekly") or {}).items()}
    pinned, waits = m.get("pinned"), (m.get("parked") or {}).get("waits")
    desks = m.get("desks")
    calls, stale = (None, None)
    if m.get("callsView") is not None:
        cs = [c for gr in m["callsView"]["groups"] for c in gr["calls"]]
        calls, stale = len(cs), sum(1 for c in cs if c.get("stale"))
    clock = None
    if m.get("at"):
        try:
            from fleet_probe import to_epoch
            clock = time.strftime("%H:%M", time.localtime(to_epoch(m["at"])))
        except Exception:
            clock = None
    return {"h1Out": (f.get("h1") or {}).get("out"), "h24Out": (f.get("h24") or {}).get("out"), "week": week,
            "clock": clock, "calls": calls, "stale": stale,
            "outbox": len(m["outbox"]) if isinstance(m.get("outbox"), list) else None,
            "waits": len(pinned or []) + len(waits or []) if pinned is not None else None,
            "desksBusy": sum(1 for d in desks if d.get("state") == "work") if desks is not None else None,
            "desks": len(desks) if desks is not None else None}


def _width(text):
    try:
        import fleet_lane_view as lv
        return sum(map(lv.columns, text))
    except Exception:
        return len(text)


def _fit(text, width, g=None):
    """Cut to width visible columns: the burn pane's fit (wide characters count two) when glyphs are known."""
    if g is not None:
        import fleet_burn_pane as bp
        return bp.fit(text, width, g)
    return fit(text, width)


#: a markdown link or an <url>: one word for wrap(), kept whole where it fits (issue #708)
LINK = re.compile(r"\[[^\]\n]*\]\([^)\s]*\)|<[a-z][a-z0-9+.-]*:[^>\s]*>")
#: a line's lead, repeated as the indent of its wrapped rows: its spaces, then a list mark if it has one
LEAD = re.compile(r"\s*(?:(?:[-*+>]|\d+[.)])\s+)?")


def wrap(text, width):
    """One line as rows of at most width display columns (wide characters count two): broken at spaces, a link
    kept whole where it fits, a word wider than a row broken by columns. Wrapped rows take the line's indent (and
    its list mark's width), up to half the row. Tabs become spaces first, so the count is the screen's (#708)."""
    text = text.expandtabs(8).rstrip()
    if width < 1 or _width(text) <= width:
        return [text]
    lead = LEAD.match(text).group(0)
    if _width(lead) > width // 2:  # a lead wider than half a row is dropped, not repeated
        text, lead = text.lstrip(), ""
    indent = " " * _width(lead)
    words, rest, at = [], text[len(lead):], 0
    for mt in list(LINK.finditer(rest)) + [None]:
        words += [w for w in re.split(r"( +)", rest[at:mt.start() if mt else len(rest)]) if w]
        if mt:
            words.append(mt.group(0))
            at = mt.end()
    glued = []  # a link and the text touching it ("(see [x](u))." ) are one word: a row breaks only at a space
    for w in words:
        if glued and not w.isspace() and not glued[-1].isspace():
            glued[-1] += w
        else:
            glued.append(w)
    words = glued
    rows, cur = [], lead
    room = lambda: width - _width(cur)  # noqa: E731
    for word in words:
        if word.isspace():
            if cur.strip():
                cur += word
            continue
        if _width(word) <= room():
            cur += word
            continue
        if cur.strip() and _width(word) <= width - _width(indent):
            rows.append(cur.rstrip())
            cur = indent + word
            continue
        if " " in word and LINK.search(word):  # a link wider than a row: break it at its own spaces
            parts = re.split(r"( +)", word)
        else:
            parts = [word]
        for part in parts:
            if part.isspace():
                if cur.strip():
                    cur += part
                continue
            if _width(part) > room() and cur.strip() and _width(part) <= width - _width(indent):
                rows.append(cur.rstrip())
                cur = indent + part
                continue
            for ch in part:  # wider than a row: by columns
                if _width(ch) > room() and cur.strip():
                    rows.append(cur.rstrip())
                    cur = indent
                cur += ch
    rows.append(cur.rstrip())
    return rows


def screen(m, width, rows, st, views, header=None, on=None, g=None, color=False):
    """The frame, `rows` lines: header lines, the view bar, the current view's list (scrolled to keep its selection
    in sight), a rule, the selected row's detail (the bottom third), the status line and the key line. Every line is
    cut to width on plain text first, then painted, so color never widens a line."""
    on = pieces.enabled() if on is None else on
    v = view_of(views, st["view"])
    head = header_lines(header if header is not None else header_of(m), width, on)
    if "viewbar" in on:
        head.append(view_bar(width, v.name, views))
    foot = []
    if "status" in on:
        foot.append(v.footer(width, st) if getattr(v, "own_keys", False) else
                    ("quit? y/n" if st.get("prompt") == "quit" else st.get("status") or ""))
    if "keyhint" in on:
        hint = v.keyhint_of(st) if hasattr(v, "keyhint_of") else getattr(v, "keyhint", None)
        hint = hint or "1-5 views  j/k select  enter %s  ? keys  q quit" % (
            "attach" if v.name in ("lanes", "desks") else "answer" if v.name == "calls" else "-")
        if st.get("mode") == "dev":  # issue #856: d goes back to the simple mode (D in the calls view)
            hint += "  D simple" if v.name == "calls" else "  d simple"  # a d there answers the call
        foot.append(hint)  # issue #717: focus shows in the focusbar row, so only that row differs
    bar = [focus_bar(width, st, color)] if "focusbar" in on else []  # issue #717: the reserved top row
    list_rows, detail_rows = split(rows, len(bar) + len(head), len(foot))
    sel = v.selected(st) if hasattr(v, "selected") else st["sel"].get(v.name)
    auto = not getattr(v, "own_keys", False) and hasattr(v, "auto_select")
    if auto:
        import fleet_burn_pane as bp
        own = st.setdefault("auto", {})  # view -> the row the frame selected by itself (issue #886)
        st["sel"][v.name], own[v.name] = bp.keep_selected(sel, own.get(v.name), v.items(m))
        sel = st["sel"][v.name]
    legend = st.get("legend") or (getattr(v, "own_keys", False) and v.legend_on(st))
    if legend:
        body = v.legend(width) if hasattr(v, "legend") else legend_lines(width, g)
        st["page"] = max(1, list_rows + detail_rows)
        ltop = max(0, min(st.get("ltop", 0), len(body) - list_rows - detail_rows - 1))
        shown = body[ltop:ltop + list_rows + detail_rows + 1]
        shown += [""] * (list_rows + detail_rows + 1 - len(shown))
        out = bar + [_fit(x, width, g) for x in head] + [_fit(str(x), width, g) for x in shown] + [
            _fit(x, width, g) for x in foot]
        return out[:rows]
    st["page"] = max(1, list_rows)
    body = v.list_lines(m, width, sel)
    # keep the selected line in sight: scroll so the line naming sel stays inside the list part
    top = st["top"].get(v.name, 0)
    if auto:
        top, st["sel"][v.name], own[v.name] = bp.scroll_to(body, list_rows, top, sel, own[v.name])
        if st["sel"][v.name] != sel:  # nobody picked it and it left the top: the first row is selected now
            sel = st["sel"][v.name]
            body = v.list_lines(m, width, sel)
    else:
        at = [i for i, ln in enumerate(body) if sel and getattr(ln, "item", None) == sel]
        if at:
            if at[0] < top:
                top = at[0]
            if at[-1] >= top + list_rows:
                top = at[-1] - list_rows + 1
        top = max(0, min(top, max(0, len(body) - list_rows)))
    st["top"][v.name] = top
    shown = body[top:top + list_rows]
    shown += [""] * (list_rows - len(shown))
    detail = errors.drawn("the detail", lambda: list(v.detail_lines(m, sel, width)),
                          lambda said: ["  detail: ? " + said])[:detail_rows]
    detail += [""] * (detail_rows - len(detail))
    pos = " %d-%d/%d " % (top + 1, top + min(list_rows, len(body)), len(body)) if len(body) > list_rows else ""
    name = ("-- %s " % str(sel).split(":", 1)[-1]) if sel else ""  # the burn pane's rule: the selected row's name
    rule = _fit(name, width, g)
    rule = rule + "-" * max(0, width - _width(rule) - len(pos)) + pos
    painted = bar + [_fit(x, width, g) for x in head]
    for ln in shown:
        painted.append(paint_line(v, ln, width, g, color, sel and getattr(ln, "item", None) == sel, st))
    painted.append(rule[:width])
    painted += [paint_line(v, ln, width, g, color, False, st) for ln in detail]
    painted += [_fit(x, width, g) for x in foot]
    return painted[:rows]


def paint_line(v, ln, width, g, color, selected, st):
    """One list or detail line, cut then painted: burn pane lines with its painter, calls lines with the calls
    renderer's, others plain; the selected row reversed (the burn pane's cursor colors when in color)."""
    text = _fit(str(ln), width, g)
    if hasattr(v, "paint"):  # issue #991: a line whose color fails is the same line, plain
        return errors.drawn("a line's color", lambda: v.paint(ln, text, width, g, color, selected, st), lambda _: text)
    if selected and not color:  # plain text: the cursor is the "> " mark, never an escape
        return "> " + text[2:] if text.startswith("  ") else text
    if selected:
        return "\x1b[7m" + text + " " * max(0, width - _width(text)) + "\x1b[0m"
    return text


class Row(str):
    """A list line that names the item it shows, so the frame can keep it in sight."""
    def __new__(cls, text, item=None):
        s = str.__new__(cls, text)
        s.item = item
        return s


class PlainView:
    """What every provider has unless it says otherwise."""
    keyhint = None

    def footer(self, width, st):
        return st.get("status") or ""

    def enter(self, m, sel):
        return None


# ---------------------------------------------------------------- outbox view

def outbox_rows(now=None):
    """Open outbox drafts (every state but sent and dropped), newest first, or None when the ledger can't be read.
    Each: id, state, channel (the app), target (the chat), topic, from, age, the draft's first lines and its state
    trail from the outbox log. Read-only."""
    now = time.time() if now is None else now
    try:
        import fleet_outbox as ob
        d = ob.load_ledger()
    except Exception:
        return None
    trail = {}
    try:
        for row in ob.read_jsonl(ob.LOG):
            if isinstance(row, dict) and row.get("id"):
                trail.setdefault(row["id"], []).append("%s %s" % (str(row.get("at") or "?")[11:16], row.get("event")))
    except Exception:
        pass
    rows, found = [], statuses()
    for mid, msg in (d or {}).items():
        if not isinstance(msg, dict) or msg.get("state") == "dropped":
            continue
        if msg.get("state") == "sent":  # issue #683: a send of the last day stays, dimmed, so the human sees it went
            try:
                from fleet_probe import to_epoch
                if not msg.get("sentAt") or not 0 <= now - to_epoch(msg["sentAt"]) < SENT_SHOWN:
                    continue
            except Exception:
                continue
        text = []
        try:
            with open(ob.body_path(mid)) as f:
                text = [ln.rstrip("\n") for ln in f][:6]
        except (OSError, ValueError):
            pass
        at = msg.get("updatedAt") or msg.get("at")
        try:
            from fleet_probe import to_epoch
            age = int(now - to_epoch(at)) if at and to_epoch(at) else None
        except Exception:
            age = None
        rows.append({"id": mid, "state": msg.get("state") or "?", "channel": msg.get("app") or "?",
                     "target": msg.get("chat") or "?", "topic": msg.get("topic") or "",
                     "from": msg.get("from") or msg.get("source") or "", "at": at, "age": age, "text": text,
                     "trail": trail.get(mid, [])[-4:], "status": (found.get(mid) or {}).get("state"),
                     "number": (found.get(mid) or {}).get("number"), "label": (found.get(mid) or {}).get("label"),
                     "unread": any((found.get(mid) or {}).get(k) for k in ("unread", "stale")) or None,
                     "held": None if msg.get("state") not in ob.OPEN else
                     ob.desk.held_line(found[mid]) if (found.get(mid) or {}).get("held") else
                     ob.desk.blocked_line(found[mid]) if (found.get(mid) or {}).get("blocked") and (
                         found[mid]["blocked"]["asks"] or not found[mid].get("snoozedUntil")) else None,
                     "copies": ob.posted_copies(msg), "where": ob.where(msg),
                     "snoozedUntil": (found.get(mid) or {}).get("snoozedUntil")})
    rows.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
    return rows


def snoozed_line(rows):
    """Issue #1054: the outbox view's count of snoozed drafts, with the first one back, or None."""
    if not rows:
        return None
    try:
        from fleet_probe import to_epoch
        back = time.strftime("%a %H:%M", time.localtime(min(to_epoch(r["snoozedUntil"]) for r in rows)))
    except Exception:
        back = "?"
    return "  %d snoozed, the next one back %s" % (len(rows), back)


def age_text(secs):
    if not isinstance(secs, (int, float)):
        return "?"
    return "%dm" % (secs // 60) if secs < 3600 else "%dh" % (secs // 3600) if secs < 86400 else "%dd" % (secs // 86400)


#: issue #683: one marker per draft state, so the list reads the same with no color (NO_COLOR), and its palette class
#: (lib/fleet_burn_pane.py PALETTE). Keys are the states `fleet outbox status --json` gives, plus staged.
STATE_MARK = {"waiting": ("READY", "work"), "staged": ("STAGED", "acc"), "approved": ("APPROVED", "used"),
              "sending": ("SENDING", "used"), "sent": ("SENT", "dim"), "copy": ("COPY", "wait"),
              "unclear": ("UNCLEAR", "hot"), "unreadable": ("FAILED", "hot"), "expired": ("EXPIRED", "rest"),
              "old approval, not used": ("EXPIRED", "rest"), "not verified": ("DRAFT", "idle"),
              "texts waiting to be combined": ("MERGE", "idle")}
CHANNEL_STYLE = {"teams": "used", "slack": "new", "outlook": "rest", "email": "rest", "mail": "rest",
                 "imessage": "work", "sms": "work"}
SENT_SHOWN = 24 * 3600  # sent drafts stay in the list this long, dimmed
SEND_WORDS = re.compile(r"send\s+([1-9][0-9]*(?:[b-z](?:[1-9][0-9]*)?)?)", re.I)  # a card label (#950): 3 or 3b


def mark_of(r):
    """(marker, palette class) of one outbox row."""
    state = r.get("status") or ""
    if r.get("copies"):  # it is there more than once: the human deletes the extra ones, so never a dimmed SENT
        return "SENT x%d" % r["copies"], "hot"
    if r.get("held") and state not in ("sending", "unclear"):
        return "HOLD", "idle"
    if state == "waiting" and r.get("unread"):  # issue #1047: its card can't be approved
        return "NEW CARD", "idle"
    if r.get("state") == "staged" and state in ("waiting", "expired", "old approval, not used"):
        state = "staged"
    return STATE_MARK.get(state, ((state or r.get("state") or "?").upper()[:8], "idle"))


def statuses():
    """{id: the draft's entry in `fleet outbox status --json`}, read in process (lib/fleet_decide_send.py status())."""
    try:
        import fleet_outbox as ob
        entries, _ = ob.desk.status()
    except Exception:
        return {}
    return {e["id"]: e for e in entries if isinstance(e, dict) and e.get("id")}


def pane_tmux(*args):
    """tmux on the info pane's own server, from its $TMUX; the output, or None."""
    import subprocess
    import fleet_burn_pane as bp
    import fleet_rows
    argv = bp.own_tmux(*args)
    if not argv:
        return None
    try:
        p = fleet_rows.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


# How fleet_decide_send's card says that the draft's own text may already be posted.
HELD_CARD = ("OUTBOX started a hand press", "A hand press was read back", "This text may already be posted")


class OutboxView(PlainView):
    """Pieces outboxrows (id, channel, target, state with its marker, card number, age) and outboxdetail (draft text,
    state trail, what send does). Issue #683: enter shows the draft's whole card (the one `fleet outbox preview ID
    --card` prints, with its version); `:` opens a prompt for the human's own words for that one card: send N,
    sent N, confirm sent N or not sent N. They run the same commands DECIDE runs, with --from-info-pane, and those
    commands check themselves that the human typed them here (lib/fleet_info_pane_send.py)."""
    name = "outbox"
    own_keys = True
    keyhint = "1-5 views  j/k select  enter card  : send N  Z snooze 1d  ? keys  q quit"

    def __init__(self, runner=None, tmux=None, notify=None):
        self.runner = runner  # (args) -> (rc, stdout, stderr); default fleet_lc_tui.run_fleet
        self.tmux = tmux or pane_tmux
        self.notify = notify  # (text, key) -> told; default: lib/fleet_info_pane_send.py notify_decide in a thread

    # ---- state
    def sub(self, st):
        if st.get("ob") is None:
            st["ob"] = {"prompt": None, "mark": None, "card": None, "msg": "", "keysIdle": None, "lastMark": "unset",
                        "sampledAt": None, "refused": None, "wrap": True, "rows": [], "width": None}
        return st["ob"]

    def prompting(self, st):
        """A prompt is open, or a refused one still takes the rest of its line (issue #696)."""
        sub = self.sub(st)
        return sub["prompt"] is not None or sub.get("refused") is not None

    def legend_on(self, st):
        return bool(st.get("legend"))

    def legend(self, width):
        return legend_lines(width) + ["  %-14s %s" % ("w", "outbox card: wrap long lines to the pane (the default) or "
                                                            "cut them at its edge")]

    def keyhint_of(self, st):
        sub = self.sub(st)
        if sub["card"]:  # under 80 columns with FOCUSED in front; the detail line says esc closes the card
            return "1-5 views  j/k scroll  w %s  : send N  ? keys  q quit" % (
                "cut lines" if sub.get("wrap", True) else "wrap lines")
        return self.keyhint

    def card_rows(self, sub, width):
        """[(source line index, text)] the card shows at this pane width: wrapped (the default) or one row per line,
        the frame then cutting it (#708). The frame's scroll and its a-b/n counter count these rows."""
        out = []
        for i, ln in enumerate(sub["card"]["lines"]):
            if sub.get("wrap", True):
                out += [(i, "  " + r) for r in wrap(ln, max(1, width - 2))]
            else:
                out.append((i, "  " + ln))
        return out

    def selected(self, st):
        self._st = self.sub(st)  # what list_lines and detail_lines draw: the card, when one is open
        return None if self._st["card"] else st["sel"].get(self.name)

    def items(self, m):
        return [r["id"] for r in m.get("outbox") or []]

    # ---- what it draws
    def list_lines(self, m, width, sel):
        sub = getattr(self, "_st", {})
        if sub.get("card"):
            rows = self.card_rows(sub, width)
            sub["rows"], sub["width"] = [i for i, _ in rows], width
            return [Row(text) for _, text in rows]
        if "outboxrows" not in m.get("on", pieces.ALL):
            return ["  (outbox rows switched off: info_pieces_off)"]
        rows = m.get("outbox")
        if rows is None:
            return ["  outbox: ? (ledger not readable)"]
        if not rows:
            return ["  no open drafts"] + [x for x in [snoozed_line(m.get("outboxSnoozed"))] if x]
        out = []
        for r in rows:
            mark, style = mark_of(r)
            number = "#%s" % (r.get("label") or r["number"]) if type(r.get("number")) is int else ""
            text = "%s %-20s %-8s %-18s %-9s %4s %-8s %s" % (">" if r["id"] == sel else " ", r["id"][:20],
                                                            r["channel"][:8], r["target"][:18], r["state"][:9],
                                                            age_text(r["age"]), mark, number)
            row = Row(text, r["id"])
            row.spans = [(23, 31, CHANNEL_STYLE.get(r["channel"].lower(), "acc")), (66, 66 + len(mark), style)]
            row.dim = mark == "SENT"
            out.append(row)
        return out + [Row(x) for x in [snoozed_line(m.get("outboxSnoozed"))] if x]

    def detail_lines(self, m, sel, width):
        sub = getattr(self, "_st", {})
        if sub.get("card"):
            c = sub["card"]
            if c["way"] == "copy":
                return ["  copy it by hand, then :sent %s here; esc closes the card" % c["number"]]
            if c["way"] == "hold":  # issue #1047: approve refuses this card
                return ["  it can't be sent yet: esc closes the card, enter shows a new one"]
            if c["way"] == "held":  # issue #1041: only the human's answer ends it
                return ["  it may already be posted: answer the question on the card here; esc closes the card"]
            return ["  :send %s sends this exact version once (OUTBOX sends it); esc closes the card" % c["number"],
                    "  j/k scroll the card, w %s" % ("cuts long lines at the edge" if sub.get("wrap", True) else
                                                     "wraps long lines")]
        if "outboxdetail" not in m.get("on", pieces.ALL):
            return []
        r = next((x for x in m.get("outbox") or [] if x["id"] == sel), None)
        if not r:
            return ["  j/k picks a draft; its detail shows here"]
        mark, _ = mark_of(r)
        out = ["  %s  %s to %s, %s (%s)" % (r["id"], r["channel"], r["target"], r["state"], mark)]
        out += ["  | " + ln for ln in r["text"]] or ["  | ? (no draft text kept)"]
        if r["trail"]:
            out.append("  trail  " + ", ".join(r["trail"]))
        if r.get("copies"):
            return out + ["  it went out %d times: delete the extra copies in the %s" % (r["copies"], r["where"])]
        if mark == "HOLD":
            return out + ["  " + r["held"]]
        out.append("  send: enter shows its card; the human's send N here or in DECIDE sends it, once")
        return out

    def paint(self, ln, text, width, g, color, selected, st):
        if selected and not color:
            return "> " + text[2:] if text.startswith("  ") else text
        if not color:
            return text
        import fleet_burn_pane as bp
        if selected:
            return "\x1b[7m" + text + " " * max(0, width - _width(text)) + "\x1b[0m"
        spans = [(a, min(b, len(text)), c) for a, b, c in getattr(ln, "spans", ()) if a < len(text)] \
            if text == str(ln)[:len(text)] else []
        if getattr(ln, "dim", False):
            return bp.SGR["dim"] + text + bp.RESET
        out, at = "", 0
        for a, b, c in sorted(spans):
            out += text[at:a] + bp.SGR[c] + text[a:b] + bp.RESET
            at = b
        return out + text[at:]

    def footer(self, width, st):
        sub = self.sub(st)
        if st.get("prompt") == "quit":
            return "quit? y/n"
        if sub["prompt"] is not None:
            return ":" + sub["prompt"] + "_"
        return sub["msg"] or st.get("status") or ""

    # ---- keys
    def idle(self, st, input_waiting):
        """Read the pane's key mark (ips.mark_state: the key counter, the tamper mark, the prefix keys) while no key
        waits (issue #683): the mark a prompt opened later starts from. A tmux command that puts keys in moves the
        counter before the keys can be read, so a read with keys waiting is dropped."""
        sub = self.sub(st)
        if sub["prompt"] is not None:
            return
        now = time.monotonic()
        if sub["sampledAt"] is not None and 0 <= now - sub["sampledAt"] < 0.9:  # a 0.1s redraw tick: no tmux call
            return
        sub["sampledAt"] = now
        import fleet_info_pane_send as ips
        value, cause, why = ips.mark_state(self.tmux, "{pane}")
        # None (a hook that can inject keys, the kit's own options set, a failed read): no mark, so : can't open a
        # prompt
        if value is None or not input_waiting():
            sub["keysIdle"] = value
        # Q989: the red alert for what the pane itself sees while nobody types a send: the mark lost (a foreign hook
        # that can type, the kit's hooks gone, its key options set) or the key counter moved (keys a tmux command
        # put in). Once per change, never per tick.
        last, last_cause = sub["lastMark"], sub.get("lastCause")
        if value is None and cause == "read" and not sub.get("readRetry"):
            # issue #811: a tmux read failed or timed out. The mark is dropped above; the last good one stays, so the
            # next sample re-reads and still sees a counter that moved meanwhile. A second failure in a row alerts.
            sub["readRetry"] = True
            return
        sub["readRetry"] = False
        sub["lastMark"], sub["lastCause"] = value, cause
        code = None
        if value is None and (last is not None or (last_cause == "read" and cause in ("hooks", "tamper"))):
            # a real problem found after a 'read' alert still alerts
            code = cause or "hooks"
        elif value is not None and last not in (None, "unset") and value.split("|")[0] != last.split("|")[0]:
            code, why = "keys", None
        if code:
            self.raise_alert(code, (sub.get("card") or {}).get("id"), why)

    def raise_alert(self, code, draft=None, why=None):
        """One alert row (the pane's banner) and its DECIDE line, sent off the key loop."""
        import threading
        import fleet_outbox as ob
        import fleet_info_pane_send as ips

        def notify(text, key):
            threading.Thread(target=ips.notify_decide, args=(text, key), daemon=True).start()
            return True
        return ips.alert(ips.alerts_path(ob.ODIR), code, draft, "pane", notify=self.notify or notify, why=why)

    def key(self, token, st, m, run):
        sub = self.sub(st)
        self._st = sub
        act = act_of(token)
        if sub["prompt"] is not None:
            if token == "enter":
                words, sub["prompt"] = sub["prompt"], None
                sub["msg"] = self.submit(words.strip(), sub, m)
                if sub.pop("sent", False):  # Q989: the approval is recorded, so the pane plays the send animation
                    st["fx"] = {"kind": "send", "t0": time.monotonic()}
            elif token == "esc" or token == "ctrl-c":
                sub["prompt"], sub["msg"] = None, "nothing typed, nothing recorded"
            elif token == "backspace":
                sub["prompt"] = sub["prompt"][:-1]
            elif len(token) == 1 and len(sub["prompt"]) < 40:
                sub["prompt"] += token
            return None
        if sub.get("refused") is not None and token != ":":
            # issue #696: the line a refused : started is the refusal's too, up to its Enter or Esc. None of its keys
            # is a frame key: a digit in ":send 4" would switch views and its Enter would act on the row.
            if token == "enter":
                # the reason first: the footer is cut to the pane's width
                sub["msg"] = ("nothing was approved: %s (no clean key mark when : was typed); type : again in a "
                              "second, or reopen the info pane" % sub["refused"])
                sub["refused"] = None
            elif token in ("esc", "ctrl-c"):
                sub["refused"], sub["msg"] = None, "nothing typed, nothing recorded"
            return None
        if token == ":":
            if sub["keysIdle"] is None:
                import fleet_info_pane_send as ips
                why = ips.no_mark_why(self.tmux, "{pane}") or "a tmux hook that can type, or the kit's key options " \
                                                                 "were set"
                sub["refused"] = why
                sub["msg"] = "no clean key mark yet (%s); type : again in a second, or reopen the info pane" % why
            else:
                sub["prompt"], sub["mark"], sub["msg"], sub["refused"] = "", sub["keysIdle"], "", None
            return None
        if sub["card"]:
            if token == "w":  # wrap or cut, keeping the top row's source line at the top (#708)
                top = st["top"].get(self.name, 0)
                rows = sub.get("rows") or []
                src = rows[min(top, len(rows) - 1)] if rows else 0
                sub["wrap"] = not sub.get("wrap", True)
                now = [i for i, _ in self.card_rows(sub, sub.get("width") or 80)]
                st["top"][self.name] = now.index(src) if src in now else 0
                sub["msg"] = "card: long lines %s" % ("wrapped" if sub["wrap"] else "cut at the edge")
                return None
            if act == "close":
                sub["card"], sub["msg"] = None, ""
                return None
            if act in ("down", "up", "pgdn", "pgup", "home", "end"):
                step = {"down": 1, "up": -1, "pgdn": st["page"], "pgup": -st["page"], "home": -10 ** 9,
                        "end": 10 ** 9}[act]
                st["top"][self.name] = max(0, st["top"].get(self.name, 0) + step)
                return None
        if act == "enter" and not sub["card"] and not st.get("legend"):
            sel = st["sel"].get(self.name)
            if sel in self.items(m):
                sub["msg"] = self.open_card(sel, sub, st)
            return None
        if token == "Z" and not st.get("legend"):  # issue #1054: one day, the calls view's own key; it approves nothing
            sel = (sub["card"] or {}).get("id") or st["sel"].get(self.name)
            sub["msg"] = self.snooze(sel) if sub["card"] or sel in self.items(m) else "select a draft: Z snoozes it for a day"
            sub["card"] = None
            return None
        sub["msg"] = ""
        return plain_key(token, st, m, self, run)

    # ---- the commands
    def fleet(self, args):
        if self.runner:
            return self.runner(args)
        import fleet_lc_tui as lt
        return lt.run_fleet(args, 30)

    def snooze(self, mid):
        rc, out, err = self.fleet(["outbox", "snooze", mid])
        return _last(out) if rc == 0 else "%s not snoozed: %s" % (mid, _last(err) or "exit %d" % rc)

    def open_card(self, mid, sub, st):
        rc, out, err = self.fleet(["outbox", "preview", mid, "--card", "--from-info-pane"])
        lines = out.rstrip("\n").splitlines()
        last = re.fullmatch(r"Send card: ([1-9][0-9]*(?:[b-z](?:[1-9][0-9]*)?)?) (\S+) ([0-9a-f]+)", lines[-1]) if lines else None
        if rc != 0 or not last or last[2] != mid:
            sub["card"] = None
            return "card: " + (_last(err) or _last(out) or "exit %d" % rc)
        first = lines[0] if lines else ""
        sub["card"] = {"id": mid, "number": last[1], "version": last[3], "lines": lines,
                       "way": "copy" if "copy" in first.lower() or "unclear" in first.lower() else
                       "hold" if any(ln.startswith("It can't be sent yet;") for ln in lines) else
                       "held" if any(ln.startswith(HELD_CARD) for ln in lines) else "send"}
        st["top"][self.name] = 0
        return "card %s: %s" % (last[1], mid)

    def turn(self, words, sub):
        import fleet_outbox as ob
        import fleet_info_pane_send as ips
        return ips.write_turn(ob.DECIDE_TURNS, words, os.environ.get("TMUX_PANE") or "", sub["mark"])

    def submit(self, words, sub, m):
        """One Enter on the prompt: the words for one card, never a batch."""
        send = SEND_WORDS.fullmatch(words)
        card = sub["card"]
        if send:
            number = send[1].lower()
            if not card or card["number"] != number:
                return "send %s: open that draft's card first (enter on its row), then type send with its number" \
                    % number
            words = "send %s" % number
            tid = self.turn(words, sub)
            rc, out, err = self.fleet(["outbox", "approve", card["id"], "--version", card["version"], "--words", words,
                                       "--turn", tid, "--from-info-pane"])
            if rc == 0:
                sub["card"], sub["sent"] = None, True
                return "approved draft %s (%s): OUTBOX sends this version once" % (number, card["id"])
            if rc == 4:
                again = self.open_card(card["id"], sub, {"top": {}})
                return "the draft changed; nothing was approved. Its new card is shown (%s)" % again
            return "nothing was approved: " + (_last(err) or _last(out) or "exit %d" % rc)
        import fleet_outbox as ob
        try:
            route = ob.desk.sent_route(words, ob.STATE, lambda: False)
        except ValueError as e:
            return str(e)
        if route is None:
            return "type send N, sent N, confirm sent N or not sent N for the card shown"
        if card and route.get("id") != card["id"]:
            return "%s is for %s, not the card shown; open its card first" % (route["words"], route["id"])
        run = route.get("run") or []
        if run[2:3] == ["mark-sent"]:
            args = run[1:] + ["--from-info-pane"]
        elif run[2:3] == ["mark-unsent"]:
            args = ["outbox", "mark-unsent", route["id"], "--reason", "%s, the human said in the info pane"
                    % route["words"], "--from-info-pane"]
        elif run:
            return "%s: answer this one in DECIDE (an unclear send)" % route["words"]
        else:
            return route.get("note") or "nothing to record"
        tid = self.turn(route["words"], sub)
        rc, out, err = self.fleet(args + ["--turn", tid])
        text = _last(out) if rc in (0, 3) else _last(err) or _last(out) or "exit %d" % rc
        return "%s: %s" % (route["words"], text)


def _last(text):
    """The last line of a command's output, without the prefixes the pane's own message already says."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    last = lines[-1].strip() if lines else ""
    return re.sub(r"^(FAIL |ERROR )?(\w[\w-]*: )?(refused from the info pane: )?", "", last)


# ---------------------------------------------------------------- lanes and desks views (the burn pane's rows)

# burn pane line kind -> the info pane piece it draws (lib/fleet_burn_pane.py _render)
LANE_KIND = {"wait-head": "pinned", "wait-row": "pinned", "wait-more": "pinned", "head": "lanerow",
             "rule": "lanerow", "lane": "lanerow", "more": "lanerow", "detail": "doing", "park": "parked",
             "park-wait": "parked", "park-old": "parked"}
USAGE_KIND = {"double": "usagefleet", "fleet": "usagefleet", "dim": "usagefleet", "rest": "usagefleet",
              "fits": "usagefleet", "week": "usageweek", "reset": "usageweek"}


def sections(m, width, g):
    """The burn pane's frame cut into (lanes, desks, foot): the title and bar legend go (the header replaces them)."""
    import fleet_burn_pane as bp
    full = bp._render(m, width, g)
    foot_at = next((i for i, ln in enumerate(full) if getattr(ln, "kind", "") == "double"), len(full))
    desk_at = next((i for i, ln in enumerate(full) if getattr(ln, "kind", "") == "desk"), None)
    desk_at = foot_at if desk_at is None else desk_at - 2  # the desks' head and rule
    return full[2:desk_at], full[desk_at:foot_at], full[foot_at:]


class BurnView(PlainView):
    """A view over the burn pane's lines; they keep the burn pane's colors and cursor."""
    auto_select = True

    def __init__(self, g):
        self.g = g

    def paint(self, ln, text, width, g, color, selected, st):
        import fleet_burn_pane as bp
        line = bp.tag(getattr(ln, "kind", "plain"), text, getattr(ln, "data", None), getattr(ln, "item", None))
        if selected:
            if color:
                padded = bp.tag(line.kind, text + " " * max(0, width - bp.width_of(text)), line.data, line.item)
                return bp.paint(padded, g, bg=bp.SEL_BG[st.get("focus") is not False])
            return "\x1b[7m" + text + " " * max(0, width - bp.width_of(text)) + bp.RESET
        return bp.paint(line, g) if color else text

    def items(self, m):
        seen = []
        for ln in self.list_lines(m, 200, None):
            it = getattr(ln, "item", None)
            if it and it not in seen:
                seen.append(it)
        return seen

    def enter(self, m, sel):
        return ["fleet", "attach", sel.split(":", 1)[1]] if sel else None


#: issue #689: view 1's two orders for the ranked lane rows: (key, the sort line's words)
SORTS = (("activity", "last activity, newest first"), ("tokens", "most out tokens so far"))


def sorted_lanes(rows, sort):
    """The ranked rows in view 1's order. activity: lastAt newest first; tokens: out tokens so far, most first (then
    24h out). An unknown value (None) sorts last, never as 0; the name breaks ties."""
    if sort == "tokens":
        return sorted(rows, key=lambda r: (r.get("soFarOut") is None, -(r.get("soFarOut") or 0),
                                           -(r.get("h24Out") or 0), r["name"]))
    newest = sorted(rows, key=lambda r: r["name"])
    newest.sort(key=lambda r: str(r.get("lastAt") or ""), reverse=True)  # ISO times sort as text
    return [r for r in newest if r.get("lastAt")] + [r for r in newest if not r.get("lastAt")]


class LanesView(BurnView):
    """Pieces pinned, lanerow, doing, parked (the list) and goal, waits, burn plus the session pieces (the selected
    lane's detail). Issue #689: a lane that waits on someone shows once, under WAITING ON SOMEONE (its burn figures
    are in its detail), not again in the ranked rows; s switches the ranked rows' order (SORTS), and the view bar
    names it. The sort lives on the view, so a rebuilt model keeps it. Issue #898, #932: roles.toml info_lane_order
    (m["laneOrder"]) working-first, the default, puts WAITING ON SOMEONE below the ranked rows, still above the parked
    ones; only waiting-first keeps it on top."""
    name = "lanes"
    keyhint = "1-5 views  j/k select  enter attach  s sort  ? keys  q quit"

    def __init__(self, g, session=None):
        super().__init__(g)
        self.session = session  # name -> [(label, text)] for the selected lane, read on demand (UI.session_texts)
        self.sort = SORTS[0][0]

    def toggle_sort(self):
        keys = [key for key, _ in SORTS]
        self.sort = keys[(keys.index(self.sort) + 1) % len(keys)]
        return "sort: " + dict(SORTS)[self.sort]

    def sort_label(self):
        return dict(SORTS)[self.sort]

    def shown(self, m):
        """m with view 1's ranked rows: no lane that is pinned, in the current sort. The model itself is untouched
        (the fleet sums, --json and the selected row's detail still read every lane)."""
        pinned = {p["name"] for p in m.get("pinned") or () if not p.get("parked")}
        return dict(m, lanes=sorted_lanes([r for r in m["lanes"] if r["name"] not in pinned], self.sort))

    def list_lines(self, m, width, sel):
        if "lanes" not in m:
            return [Row("  lanes: ? (not read yet)")]
        on = m.get("on", pieces.ALL)
        lanes, _, _ = sections(self.shown(m), width, self.g)
        if m.get("laneOrder") != "waiting-first":  # issue #932: working-first is the default
            part = {"wait-head": 1, "wait-row": 1, "wait-more": 1, "park": 2, "park-old": 2, "park-wait": 2}
            lanes = sorted(lanes, key=lambda ln: part.get(getattr(ln, "kind", ""), 0))  # stable: each part keeps its order
        out = [ln for ln in lanes if LANE_KIND.get(getattr(ln, "kind", ""), "lanerow") in on]
        files = relay_lines(m, width)
        if files:  # Q1272: above the parked lines; no item, so the selection never lands on it
            import fleet_burn_pane as bp
            kind = {"head": "head", "more": "dim", "done": "dim", "failed": "file-bad", "stalled": "file-wait"}
            block = [bp.tag(kind.get(st, "plain"), fit(t, width)) for t, st in files] + [bp.tag("plain", "")]
            at = next((i for i, ln in enumerate(out) if getattr(ln, "kind", "") in ("park", "park-wait", "park-old")),
                      len(out))
            out = out[:at] + block + out[at:]
        for top in (desk_down_line(m), m.get("pausedLine"), m.get("wakeLine")):  # issue #1053: the pause above everything else
            if top:  # issue #995: on top, no item, so the selection never lands on it
                import fleet_burn_pane as bp
                out = [bp.tag("file-bad", fit(top, width))] + out
        return out or [Row("  no lanes (or lane rows switched off: info_pieces_off)")]

    def detail_lines(self, m, sel, width):
        import fleet_burn_pane as bp
        on = m.get("on", pieces.ALL)
        if not sel or "lanes" not in m:
            return ["  j/k picks a lane; its detail shows here"]
        out = [ln for ln in bp.detail_lines(m, sel, width, self.g)
               if ((getattr(ln, "data", None) or {}).get("piece") or "goal") in on]
        if self.session and sel.split(":", 1)[0] in ("lane", "pin"):
            texts = self.session(m, sel.split(":", 1)[1])
            if texts:
                out.append(bp.tag("dk", fit("  status line pieces", width), {"piece": "goal"}))
                out += [bp.tag("dk", fit("  %-9s %s" % (label, text), width)) for label, text in texts]
        return out


class DesksView(BurnView):
    """Pieces deskrows (the list) and deskdetail (the selected desk: the burn pane's detail, its unread inbox and its
    park policy)."""
    name = "desks"

    def list_lines(self, m, width, sel):
        if "desks" not in m:
            return [Row("  desks: ? (not read yet)")]
        if "deskrows" not in m.get("on", pieces.ALL):
            return [Row("  (desk rows switched off: info_pieces_off)")]
        _, desks, _ = sections(m, width, self.g)
        return desks or [Row("  no desk used tokens in 24h")]

    def detail_lines(self, m, sel, width):
        import fleet_burn_pane as bp
        if "deskdetail" not in m.get("on", pieces.ALL):
            return []
        if not sel:
            return ["  j/k picks a desk; its detail shows here"]
        name = sel.split(":", 1)[1]
        out = list(bp.detail_lines(m, sel, width, self.g))
        extra = (m.get("deskFacts") or {}).get(name) or {}
        out.insert(1, bp.tag("dk", fit("  inbox   %s unread   park %s" % (
            "?" if extra.get("unread") is None else extra["unread"], extra.get("park") or "?"), width)))
        out.append(bp.tag("dk", fit("  enter: fleet attach %s" % name, width)))
        return out


def desk_facts(desks):
    """name -> {"unread", "park"} for each desk row: its unread fleet inbox and when it is parked when idle (ROUTE and
    DECIDE never; the rest roles.toml idle_park). Read-only."""
    out = {}
    try:
        import fleet_mesh as mesh
    except Exception:
        mesh = None
    try:
        import fleet_roles
    except Exception:
        fleet_roles = None
    for d in desks or []:
        name = d.get("name")
        unread = park = None
        try:
            unread = mesh.unread_count(name) if mesh else None
        except Exception:
            unread = None
        if name in ("ROUTE", "DECIDE"):
            park = "never"
        elif fleet_roles:
            try:
                v = fleet_roles.resolve("idle_park", role=str(name).lower())[0]
                park = "never" if v in (None, "off") else "after %s idle" % v
            except Exception:
                park = None
        out[name] = {"unread": unread, "park": park}
    return out


# ---------------------------------------------------------------- calls view (lib/fleet_lc_tui.py's renderer)

class CallsView(PlainView):
    """Pieces callrows and calldetail, drawn by the calls renderer of `fleet decisions lc --tui` (lib/fleet_lc_tui.py:
    one renderer for both). Its keys are its own: j/k, a letter answers the selected call through the same pick flow
    (y/n first for a call that posts outside the fleet), : any letter, space takes the rec."""
    name = "calls"
    own_keys = True
    keyhint = "1-5 views  j/k select  a-z answer  Z snooze 1d  ? keys  q quit"

    def sub(self, st):
        import fleet_lc_tui as lt
        if st.get("calls") is None:
            st["calls"] = lt.new_state()
        return st["calls"]

    def prompting(self, st):
        return bool(self.sub(st).get("prompt"))

    def legend_on(self, st):
        return bool(self.sub(st).get("legend"))

    def legend(self, width):
        import fleet_lc_tui as lt
        return [str(x) for x in lt.legend_lines(width)]

    def selected(self, st):
        return self.sub(st).get("sel")

    def model(self, m):
        return m.get("callsView")

    def items(self, m):
        import fleet_lc_tui as lt
        cm = self.model(m)
        return lt.items(cm) if cm else []

    def list_lines(self, m, width, sel):
        import fleet_lc_tui as lt
        if "callrows" not in m.get("on", pieces.ALL):
            return [Row("  (call rows switched off: info_pieces_off)")]
        cm = self.model(m)
        if cm is None:
            return [Row("  calls: ? (fleet decisions lc: %s)" % (m.get("callsError") or "not read yet"))]
        if not cm["groups"]:
            return [Row("  no open calls")]
        return lt.list_lines(cm, width)

    def detail_lines(self, m, sel, width):
        import fleet_lc_tui as lt
        cm = self.model(m)
        if "calldetail" not in m.get("on", pieces.ALL) or cm is None:
            return []
        return lt.detail_lines(cm, sel, width)

    def paint(self, ln, text, width, g, color, selected, st):
        import fleet_lc_tui as lt
        line = lt.Line(text, getattr(ln, "style", None), getattr(ln, "item", None),
                       getattr(ln, "spans", ()) if text == str(ln) else ())
        return lt.paint(line, width, selected, st.get("focus"), color)

    def footer(self, width, st):
        import fleet_lc_tui as lt
        sub = self.sub(st)
        sub["focus"] = st.get("focus")
        if st.get("prompt") == "quit":
            return "quit? y/n"
        if sub.get("prompt") or sub.get("msg") or sub.get("legend"):
            return str(lt.footer(width, sub))
        return st.get("status") or ""

    def key(self, token, st, m, run):
        """The calls renderer's own key handler on its state; the cursor is mirrored for the frame."""
        import fleet_lc_tui as lt
        sub = self.sub(st)
        cm = self.model(m)
        if cm is not None and sub.get("sel") not in lt.items(cm):
            its = lt.items(cm)
            sub["sel"] = its[0] if its else None
        if cm is not None and sub.get("sel"):
            kind, c, _ = lt.find(cm, sub["sel"])
            if kind == "c":
                sub.setdefault("shown", {})[str(c["id"])] = c  # the version on screen is the one a pick answers
        sub["page"] = st.get("page", 10)
        if act_of(token) == "quit" and not sub.get("prompt"):
            st["prompt"] = "quit"
            return None
        out = lt.apply(token, sub, cm, run=run or (lambda args: (1, "", "answers need the pane's tty loop")))
        st["sel"]["calls"] = sub.get("sel")
        if sub.pop("reload", False):
            st["reload"] = True  # a pick changed the store: read the calls again now
        return out

    def drawn(self, st, m):
        """The frame is on the screen: count the call the human moved to (issue #1052)."""
        import fleet_lc_tui as lt
        cm = self.model(m)
        if cm is None or not {"callrows", "calldetail"} & set(m.get("on", pieces.ALL)):
            self.sub(st)["moved"] = None
        lt.count_moved(self.sub(st), cm)


def calls_model():
    """(the calls renderer's model, None) or (None, why): `fleet decisions lc --json` read through lib/fleet_lc_tui.py."""
    try:
        import fleet_lc_tui as lt
        return lt.model_of(lt.read_calls()), None
    except Exception as e:
        return None, str(e) or type(e).__name__


# ---------------------------------------------------------------- usage view

class UsageView(PlainView):
    """Pieces usagefleet (FLEET totals, cache reads, rest of goals, fits), usageweek (WEEK bars and resets),
    usagetop (the top burners by 24h; the selected one's last 12 hours below) and the fleet-wide status line pieces
    (quota, account, accounts)."""
    name = "usage"
    auto_select = True

    def __init__(self, g=None):
        self.g = g

    def rows(self, m, width):
        on = m.get("on", pieces.ALL)
        out = []
        if "fleet" in m and self.g is not None:
            _, _, foot = sections(m, width, self.g)
            out += [ln for ln in foot if USAGE_KIND.get(getattr(ln, "kind", ""), "usagefleet") in on
                    and getattr(ln, "kind", "") != "double"]
        if "usagetop" in on and "lanes" in m:
            top = sorted([r for r in m["lanes"] + (m.get("parked") or {}).get("lanes", [])
                          if isinstance(r.get("h24Out"), (int, float)) and r["h24Out"] > 0],
                         key=lambda r: (-r["h24Out"], r["name"]))[:5]
            if top:
                out.append(Row("TOP 24h"))
                out += [Row("  %-24s %6s out  1h %s" % (r["name"][:24], k(r["h24Out"]), k(r.get("h1Out"))),
                            "top:" + r["name"]) for r in top]
        for label, text in m.get("usage") or []:
            out.append(Row("%s %-9s %s" % (" ", label, text), label))
        if "usagesubs" in on and m.get("subs") is not None:  # issue #686: every subscription the box depends on
            import fleet_usage_subs as subs
            out.append(Row("SUBSCRIPTIONS  limit, used, left, reset, reading age"))
            out += [Row(subs.line(r), r["id"]) for r in m["subs"]] or [Row("  ? (no roster and no roles.toml [cli])")]
        return out

    def items(self, m):
        return [ln.item for ln in self.rows(m, 200) if getattr(ln, "item", None)]

    def list_lines(self, m, width, sel):
        out = self.rows(m, width)
        if not out:
            return ["  no usage pieces on (roles.toml info_pieces_off)"]
        if self.g is None:  # no painter: mark the selection in the text
            out = [Row((">" + ln[1:]) if getattr(ln, "item", None) == sel and ln.startswith(" ") else ln,
                       getattr(ln, "item", None)) for ln in out]
        return out

    def paint(self, ln, text, width, g, color, selected, st):
        if g is not None and getattr(ln, "kind", None):
            return BurnView.paint(self, ln, text, width, g, color, selected, st)
        if selected and g is not None:
            return "\x1b[7m" + text + " " * max(0, width - _width(text)) + "\x1b[0m"
        return text

    def detail_lines(self, m, sel, width):
        if not sel:
            return ["  j/k picks a row; what it shows and where it is read from shows here"]
        if sel.startswith("top:"):
            import fleet_burn_pane as bp
            name = sel[4:]
            r = next((x for x in m.get("lanes", []) + (m.get("parked") or {}).get("lanes", [])
                      if x["name"] == name), None)
            hours = (r or {}).get("outByHour")
            last = hours[-12:] if hours else None
            g = self.g or bp.ASCII
            s = bp.spark(last, g)
            return ["  %s, out per hour, last 12h" % name,
                    "  " + (s + "  " + bp.peak_text(last, m["at"]) if s else "?  (no transcript to read)")]
        if sel.startswith("sub:"):
            import fleet_usage_subs as subs
            r = next((x for x in m.get("subs") or [] if x["id"] == sel), None)
            return subs.detail(r, width) if r else ["  %s: gone since the last read" % sel]
        what = {v[1]: v[2] for v in pieces.PIECES.values()}
        return ["  %s: %s" % (sel, what.get(sel, "?"))]


def usage_model(now, weekly=None, on=None, ach_rows=None):
    on = pieces.enabled() if on is None else on
    fp = pieces.fleet_pieces(now, weekly, on, ach_rows)
    return pieces.fleet_texts(fp, on)


# ---------------------------------------------------------------- the pane

class UI:
    """What lib/fleet_burn_pane.py watch_keys draws with (issue #659): build, new_state, apply, screen."""

    def __init__(self, g=None):
        import fleet_burn_pane as bp
        self.bp = bp
        self.g = g or bp.glyphs()
        self.roster, self.cache, self.now = {}, {}, None
        self.views = [LanesView(self.g, self.session_texts), CallsView(), OutboxView(), DesksView(self.g),
                      UsageView(self.g)]
        self.alerts_at = None  # byte offset read so far in outbox/info-pane-alerts.jsonl (Q989)
        self.on = None  # the switched-on pieces of the last build

    def build(self, now):
        return self.take(self.read(now))

    def read(self, now):
        """The data read (issue #761): watch_keys runs it on a worker thread, so it touches no state of this UI."""
        m = self.bp.build(now)
        info(m, now)
        try:
            import fleet_mesh as mesh
            roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
        except Exception:
            roster = {}
        return m, roster, now

    def take(self, got):
        """A finished read becomes the model, on the key loop, with the state screen() reads."""
        m, self.roster, self.now = got
        self.on, self.cache = m.get("on"), {}
        self.m = m
        return m

    def session_texts(self, m, name):
        """The status line pieces for one lane, read when it is selected and kept until the next build (git and a
        transcript tail: not every frame)."""
        on = m.get("on", pieces.ALL)
        if not any(pieces.PIECES.get(p, ("",))[0] == "session" for p in on):
            return []
        if name not in self.cache:
            row = next((r for r in m.get("lanes", []) + (m.get("parked") or {}).get("lanes", [])
                        if r["name"] == name), {})
            try:
                lp = pieces.lane_pieces(name, self.roster.get(name, {}), self.now or time.time(),
                                        row.get("kinds"), None)
                self.cache[name] = pieces.lane_texts(lp, on)
            except Exception as e:
                self.cache[name] = [("pieces", "? (%s)" % type(e).__name__)]
        return self.cache[name]

    def new_state(self):
        """Issue #856: the pane opens on the simple mode's one-glance view unless the oneglance piece is off."""
        st = new_state(self.views)
        st["mode"] = "simple" if "oneglance" in (self.on if self.on is not None else pieces.enabled()) else "dev"
        st["tokens"] = None
        return st

    def start(self):
        """Issue #683: put the kit's key-injection hooks on this pane's tmux server (lib/fleet_info_pane_send.py)."""
        import fleet_info_pane_send as ips
        self.poll_alerts(None)  # alerts from before this pane opened don't show
        return ips.install_hooks(pane_tmux)

    def motion(self, st=None):
        """The reduced-motion switch: the `motion` piece, as the last build read the switches."""
        return "motion" in (self.on if self.on is not None else pieces.ALL)

    def idle_every(self, st):
        """How often the pane wakes: each TICK while an effect moves (Q989), else each second, to read the alert rows
        and, in the outbox view, its key counter."""
        import fleet_info_fx as fx
        return fx.TICK if fx.moving(st.get("fx"), time.monotonic(), self.motion(st)) else 1.0

    def poll_alerts(self, st):
        """New rows of outbox/info-pane-alerts.jsonl since the last read: the newest one becomes the red banner."""
        import fleet_outbox as ob
        import fleet_info_pane_send as ips
        path = ips.alerts_path(ob.ODIR)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if self.alerts_at is None or st is None or size < self.alerts_at:
            self.alerts_at = size
            return False
        if size == self.alerts_at:
            return False
        rows = ips.read_alerts(path, self.alerts_at)
        self.alerts_at = size
        if not rows:
            return False
        last = rows[-1]
        st["fx"] = {"kind": "alert", "t0": time.monotonic(), "code": last.get("code"),
                    "reason": ips.ALERT_REASONS.get(last.get("code"), ips.ALERT_REASONS["keys"]),
                    "told": any(r.get("told") for r in rows) or bool(last.get("told"))}
        return True

    def idle(self, st, input_waiting):
        """Returns True when the frame must be drawn again (an effect started, moves or ended)."""
        import fleet_info_fx as fx
        v = view_of(self.views, st["view"])
        if hasattr(v, "idle"):
            v.idle(st, input_waiting)
        moved = False
        if st.get("mode") == "simple" and isinstance(getattr(self, "m", None), dict) and "glance" in self.m:
            try:  # issue #856: a sign-in starting or ending takes the pane over within a second, not a build
                import fleet_info_glance as gl
                s = gl.signin_state(time.time())
                if s != self.m["glance"].get("signin"):
                    self.m["glance"]["signin"], moved = s, True
            except Exception:
                pass
        try:
            new = self.poll_alerts(st)
        except Exception:
            new = False
        now, effect = time.monotonic(), st.get("fx")
        if effect and not fx.active(effect, now):
            st.pop("fx", None)
            return True
        return new or moved or fx.moving(effect, now, self.motion(st))

    def apply(self, token, st, m):
        import fleet_info_glance as gl
        if st.get("mode") == "simple":  # issue #856
            out = gl.key(token, st, m, self)
            if st.get("mode") == "dev":
                st["legend"] = False
                st["sel"]["lanes"] = st["auto"]["lanes"] = None  # issue #886: the lane list opens at its top
            return out
        if st.get("mode") == "dev" and gl.dev_back(token, st, self.views):
            st["mode"], st["legend"], st["status"] = "simple", False, ""
            return None
        out = apply(token, st, m, self.views, run=self.run)
        if st.pop("reload", False) and m is not None:
            m["callsView"], m["callsError"] = calls_model()
        return out

    def drawn(self, st, m):
        """watch_keys calls it once a frame of m is written and flushed."""
        if st.get("calls") is None or not isinstance(m, dict):
            return
        v = view_of(self.views, st["view"])
        if st.get("mode") != "simple" and not st.get("legend") and hasattr(v, "drawn"):
            v.drawn(st, m)
        else:
            st["calls"]["moved"] = None

    def run(self, args):
        if args[:2] == ["decisions", "pick"]:
            import fleet_lc_tui as lt
            return lt.run_fleet(lt.with_frontend(args, "info-pane"))  # issue #741: the log names the info pane
        return self.bp.run_fleet(args)

    def bar(self, width, st, color=False):
        """The focusbar row alone (issue #717), as a list: what watch_keys draws above a failed read."""
        on = self.on if self.on is not None else pieces.enabled()
        return [focus_bar(width, st, color)] if "focusbar" in on else []

    def screen(self, m, width, rows, g, st, color=False):
        if st.get("mode") == "simple":  # issue #856: the one-glance view, tokens by your yes, the sign-in watch
            import fleet_info_glance as gl
            on = m.get("on") or pieces.enabled()
            top = [focus_bar(width, st, color)] if "focusbar" in on else []
            lines = gl.screen(m, width, rows, st, g or self.g, color, top)
        else:
            lines = screen(m, width, rows, st, self.views, on=m.get("on"), g=g or self.g, color=color)
        effect = st.get("fx")
        if not effect:
            return lines
        import fleet_info_fx as fx
        on = m.get("on") or pieces.enabled()
        return fx.overlay(lines, effect, width, rows, time.monotonic(), color, "motion" in on,
                          top=1 if "focusbar" in on else 0)  # issue #717 Q1012: the alert sits under the bar


def usage_subs(now, m, roster=None):
    """View 5's subscription rows (lib/fleet_usage_subs.py); None when the roster can't be read."""
    import fleet_usage_subs as subs
    if roster is None:
        try:
            import fleet_mesh as mesh
            roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
        except Exception:
            return None
    try:
        return subs.rows(now, m, roster)
    except Exception as e:
        return [{"id": "sub:error", "name": "?", "limit": "?", "used": None, "left": "?", "reset": "?", "age": None,
                 "users": [], "source": None, "stale": False, "reader": False, "why": "? (%s)" % type(e).__name__}]


def relay_files(now):
    """Q1272: the relay's file transfers (lib/fleet_relay_progress.py)."""
    import fleet_relay_progress as rp
    return rp.transfers(now)


def relay_lines(m, width, narrow=False):
    """The RELAY FILES section as (text, state) pairs: a head line, one per transfer, a "+N more" line; nothing when
    there is no transfer (or the relayfiles piece is off)."""
    rows = m.get("relayFiles") or []
    if not rows or "relayfiles" not in m.get("on", pieces.ALL):
        return []
    import fleet_relay_progress as rp
    live = sum(1 for r in rows if r["state"] not in ("done", "failed"))
    return [("RELAY FILES (%d moving)" % live if live else "RELAY FILES", "head")] + [
        ("  " + t, s) for t, s in rp.lines(rows, narrow)]


DESK_EVERY = 120  # seconds one read of the desks serves: it runs fleet desks status, about 1 CPU second each
_desks_read = {}


def desks_down(now):
    """Issue #995: the desks fleet desk-view calls unhealthy, as {name, state, reason}; None when they can't be read."""
    import fleet_lane_view as lanes
    root = Path(lanes.panes.state_dir())
    got = _desks_read.get(str(root))
    if got and 0 <= now - got[0] < DESK_EVERY:
        return got[1]
    try:
        import fleet_desk_view as desk_view
        roster = lanes.read_object(root / "roster.json")
        down = [{key: row[key] for key in ("name", "state", "reason")}
                for row in desk_view.records(roster, root).values() if row["healthy"] is False]
    except FileNotFoundError:
        down = []  # no roster yet: no fleet here
    except (Exception, SystemExit):  # desk-view exits when fleet desks status fails
        down = None
    _desks_read[str(root)] = (now, down)
    return down


def paused_line():
    """Issue #1053: the PAUSED line of a paused fleet (lib/fleet_pause.py), else None. Never switched off."""
    import fleet_pause
    return fleet_pause.line() if fleet_pause.on() else None


def wake_line():
    """Issue #1077: the timed wake of the sleeping fleet failed. Never switched off."""
    import fleet_pause
    return fleet_pause.wake_line()


def desk_down_line(m):
    """The DESKS DOWN line, "" while no desk is down: the reason when it is one desk, every name when more. One line,
    so a short pane keeps its lanes and totals."""
    rows = m.get("desksDown", [])
    if rows == [] or "deskdown" not in m.get("on", pieces.ALL):
        return ""
    if rows is None:
        return "DESKS ?  fleet desk-view could not read them"
    if len(rows) == 1:
        r = rows[0]
        return "DESK DOWN  %s %s: %s" % (r["name"], r["state"], (r["reason"] or "?").replace("\n", " "))
    return "DESKS DOWN  %s (why: fleet desk-view)" % ", ".join("%s %s" % (r["name"], r["state"]) for r in rows)


def info(m, now):
    """Add the info pane's own data to the burn pane's model, in place: the switches, open outbox drafts, the open
    calls, the fleet-wide status line pieces, the desks' inbox and park facts. A piece switched off is not read. One
    that fails is named in m["errors"], and the rest still reads (issue #991)."""
    on, parts = pieces.enabled(), errors.Parts(m.setdefault("errors", []))
    m["on"] = on
    m["pausedLine"] = parts.run("pause", paused_line, "PAUSED ?  fleet pause status could not be read")
    m["wakeLine"] = parts.run("timed wake", wake_line)
    m["laneOrder"] = parts.run("lane order", pieces.lane_order)
    m["outbox"] = parts.run("outbox", lambda: outbox_rows(now)) if {"outboxrows", "outboxdetail"} & set(on) else []
    m["outboxSnoozed"] = [r for r in m["outbox"] or [] if r.get("snoozedUntil") and not r.get("held")]  # issue #1054: only counted
    m["outbox"] = m["outbox"] and [r for r in m["outbox"] if r.get("held") or not r.get("snoozedUntil")]
    m["callsView"], m["callsError"] = calls_model() if {"callrows", "calldetail", "header2"} & set(on) else (
        None, "switched off")
    # issue #686: one weekly reader. ach is read once; its 7d row and the kit's own reading merge here, so the WEEK
    # row, header line 1, the quota line and the subscription rows all draw the same reading.
    ach_rows = m["achQuota"] if isinstance(m.get("achQuota"), list) else (
        parts.run("ach quota", lambda: pieces.ach_quota() or [], []) if {
            "quota", "usageweek", "header1", "usagesubs"} & set(on) else [])
    if isinstance((m.get("fleet") or {}).get("weekly"), dict):
        import fleet_usage_subs as subs
        m["fleet"]["weekly"] = parts.run("weekly limits", lambda: subs.merge_weekly(
            now, m["fleet"]["weekly"], ach_rows), m["fleet"]["weekly"])
    weekly = (m.get("fleet") or {}).get("weekly")
    m["usage"] = parts.run("usage", lambda: usage_model(now, weekly, on, ach_rows), [("usage", "? (not read)")])
    m["subs"] = usage_subs(now, m) if "usagesubs" in on else None
    m["deskFacts"] = parts.run("desk facts", lambda: desk_facts(m.get("desks")), {}) if (
        "deskdetail" in on) else {}
    m["relayFiles"] = parts.run("relay files", lambda: relay_files(now), []) if "relayfiles" in on else []
    m["desksDown"] = parts.run("desks down", lambda: desks_down(now), None) if "deskdown" in on else []
    if "oneglance" in on:  # issue #856: the simple mode's own data (needs-you, done today, yes links, cost, sign-in)
        import fleet_info_glance as gl
        try:
            gl.collect(m, now)
        except Exception as e:
            m["glance"] = {"error": parts.note("simple view", e)}
    return m
