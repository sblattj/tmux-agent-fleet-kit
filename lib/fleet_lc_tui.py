"""`fleet decisions lc --tui` (issue #655): the open calls grouped by subject, with a cursor, a detail block and letter
answers, as a standing pane (deskA, top of the right column above DECIDE).

  DECISIONS  12 open  3 groups  2 STALE                       23:47
  FOCUSED  j/k move  a-z answer  : any letter  ? keys  q quit
  g1  acme/widget#12  3 calls  1 STALE  by widget-pr12
     987  31h STALE   Keep the old config key as an alias...        [a]
    1491   1h due 30m Reply to the reviewer thread on retry... posts [a]
    batch 2 cheap: g1r = 987a 1496a
  ── Q987 ─────────────────────────────────────────────── 1-9/12
  <the selected call: id, age, STALE, by, version, the full question, every option with its downside>
  <or the selected group: its title, askers, calls and its batch line>
  a-z answers the selected call  ? keys

Data: the `fleet decisions lc --json` object (its groups[] and per-call options, pickVersion, asker, posts, cheap,
dueAt), built in process by fleet_calls_table.lc_json() from lc_calls() and lc_groups(), read every --interval seconds (default 2); the frame redraws when that JSON changes, on a key and on a resize (SIGWINCH,
size read from the tty each frame, so a narrow pane fits). A failed read shows a retry line and never ends the pane.

Answers go through the pick path unchanged: a letter on a selected call runs
`fleet decisions pick <id> --version <the pickVersion drawn> <letter>`, so its role gate, its version check and its
stale and moved-subject refusals all hold; a refusal's text shows in full in the footer. A letter that is also a
move key (j k g G q J K) is typed after `:`; Space takes the rec; J/K scroll a long detail. A call that posts outside the fleet asks y/n first.

Keys match the burn pane (#652): j/k and the arrows move, PgUp/PgDn page, g/G and Home/End jump, ? the legend,
q and Ctrl-C ask quit? y/n. The key line reads FOCUSED while the pane has focus. The tty mode comes back on every exit.
FLEET_LC_TUI_FLEET points it at another fleet binary for both the read and the pick (tests).
"""
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import textwrap
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_call_shown  # noqa: E402
from fleet_decide_queue import clip, columns, plain  # noqa: E402

RESET = "\x1b[0m"
STYLE = {"title": "\x1b[1m", "group": "\x1b[1;36m", "stale": "\x1b[31m", "posts": "\x1b[33m", "rec": "\x1b[32m",
         "dim": "\x1b[2m", "keys": "\x1b[1;37;42m", "prompt": "\x1b[1;33m", "sep": "\x1b[2m", "head": "\x1b[1m",
         "label": "\x1b[1;36m"}
RULE = {True: "─", False: "-"}

# One table drives the key handler and the legend: (action, keys as typed, what it does).
KEYS = [("down", "j  Down", "cursor down a row (in the legend: a line)"),
        ("up", "k  Up", "cursor up a row"),
        ("pgdn", "PgDn", "down a page"),
        ("pgup", "PgUp", "up a page"),
        ("top", "g  Home", "the first row"),
        ("bottom", "G  End", "the last row"),
        ("dpgdn", "J", "scroll a long detail down"),
        ("dpgup", "K", "scroll a long detail up"),
        ("answer", "a-z", "answer the selected call with that option (not j k g G q J K Z: type : first)"),
        ("rec", "Space", "answer the selected call with its rec"),
        ("snooze", "Z", "snooze the selected call for a day (fleet decisions snooze; type : Z for an option Z)"),
        ("colon", ":", "then a letter: answer with any option, j k g G q J K Z included"),
        ("legend", "?", "this legend; ? or Esc closes it"),
        ("quit", "q  Ctrl-C", "asks quit? y/n; only y ends the pane")]
MOVE_LETTERS = set("jkgGqJKZ")
TOKENS = {"j": "down", "down": "down", "k": "up", "up": "up", "pgdn": "pgdn", "pgup": "pgup", "g": "top",
          "home": "top", "G": "bottom", "end": "bottom", "?": "legend", "q": "quit", "ctrl-c": "quit", "esc": "close",
          "backspace": "close", ":": "colon", "J": "dpgdn", "K": "dpgup", " ": "rec", "Z": "snooze",
          "enter": "enter", "focus-in": "focus-in", "focus-out": "focus-out"}
CSI = {"A": "up", "B": "down", "5~": "pgup", "6~": "pgdn", "H": "home", "1~": "home", "7~": "home", "F": "end",
       "4~": "end", "8~": "end", "I": "focus-in", "O": "focus-out"}
SS3 = {"A": "up", "B": "down", "H": "home", "F": "end"}


def parse_keys(buf):
    """(tokens, rest) from the bytes a cbreak tty gave, as the burn pane reads them (#652): a CSI or SS3 sequence is
    one token, an unknown one is swallowed whole; rest is an unfinished sequence to wait on."""
    out, i = [], 0
    while i < len(buf):
        c = buf[i]
        if c == 0x1b:
            if i + 1 >= len(buf):
                return out, buf[i:]
            if buf[i + 1] == ord("["):
                j = i + 2
                while j < len(buf) and not 0x40 <= buf[j] <= 0x7e:
                    j += 1
                if j >= len(buf):
                    return out, buf[i:]
                out.append(CSI.get(buf[i + 2:j + 1].decode("latin-1"), "unknown"))
                i = j + 1
                continue
            if buf[i + 1] == ord("O"):
                if i + 2 >= len(buf):
                    return out, buf[i:]
                out.append(SS3.get(chr(buf[i + 2]), "unknown"))
                i += 3
                continue
            out.append("esc")
            i += 1
            continue
        if c in (0x0d, 0x0a):
            out.append("enter")
        elif c == 0x03:
            out.append("ctrl-c")
        elif c in (0x7f, 0x08):
            out.append("backspace")
        elif 0x20 <= c < 0x7f:
            out.append(chr(c))
        else:
            out.append("unknown")
        i += 1
    return out, b""


# ---------------------------------------------------------------- data

def fleet_bin():
    return os.environ.get("FLEET_LC_TUI_FLEET") or os.path.join(os.path.dirname(HERE), "bin", "fleet")


PICK_TIMEOUT = 600  # a pick re-reads its subject and relays; killing it after the commit would lose the relay


def with_frontend(args, frontend):
    """A `decisions pick` argv with `--frontend NAME` after the call id (issue #741), unless it names one already."""
    if args[:2] != ["decisions", "pick"] or "--frontend" in args or len(args) < 3:
        return list(args)
    return args[:3] + ["--frontend", frontend] + args[3:]


def run_fleet(args, timeout=None):
    """(returncode, stdout, stderr) of fleet with no tty (its output must not draw over the pane), bounded. A pick
    names this pane as its frontend (lc-tui) unless the caller (the info pane) named its own."""
    args = with_frontend(args, "lc-tui")
    timeout = timeout or (PICK_TIMEOUT if args[1:2] == ["pick"] else 20)
    try:
        p = subprocess.run([fleet_bin()] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, "", "fleet %s: %s" % (args[0] if args else "", type(e).__name__)
    return p.returncode, p.stdout or "", p.stderr or ""


def read_calls():
    """The lc --json text, or raise with the reason (the pane shows it and retries). Read in process from
    fleet_calls_table.lc_json() (lc_calls() and lc_groups()), the same object `lc --json` prints; with
    FLEET_LC_TUI_FLEET set (tests) it runs that binary's `decisions lc --json` instead."""
    if not os.environ.get("FLEET_LC_TUI_FLEET"):
        import fleet_calls_table
        return json.dumps(fleet_calls_table.lc_json(), sort_keys=True)
    rc, out, err = run_fleet(["decisions", "lc", "--json"])
    if rc != 0:
        last = [ln for ln in (err or out).splitlines() if ln.strip()]
        raise RuntimeError(last[-1] if last else "exit %d" % rc)
    return out


def model_of(text):
    """The groups to draw, in order: [{n, id, title, askers, calls, batch, batchExpands}]. Without groups[] (an older
    lc --json) every call is its own group, so the pane still works before the data part lands."""
    data = json.loads(text)
    calls = [c for c in data.get("calls") or [] if isinstance(c, dict) and c.get("id")]
    by_id = {str(c["id"]): c for c in calls}
    groups = data.get("groups")
    if not isinstance(groups, list):
        groups = [{"id": c.get("group") or "solo:%s" % c["id"], "title": c.get("groupTitle") or str(c["id"]),
                   "askers": c.get("askers") or ([c["asker"]] if c.get("asker") else []), "calls": [c]}
                  for c in calls]
    out = []
    for n, g in enumerate(groups, 1):
        if not isinstance(g, dict):
            continue
        members = []
        for c in g.get("calls") or []:
            c = c if isinstance(c, dict) else by_id.get(str(c))
            if c and c.get("id"):
                members.append(dict(by_id.get(str(c["id"]), {}), **c))
        out.append({"n": n, "id": str(g.get("id") or "g%d" % n), "title": plain(g.get("title")) or "?",
                    "askers": [plain(a) for a in g.get("askers") or [] if a], "calls": members,
                    "batch": g.get("batch") or None, "batchExpands": g.get("batchExpands") or None})
    return {"groups": out, "closedOnDesk": data.get("closedOnDesk") or [], "warnings": data.get("warnings") or []}


def items(m):
    """The rows the cursor visits, top to bottom: each group header, then its calls. Keyed by id, never by index, so
    a redraw that adds or closes a call keeps the cursor on what the human was looking at."""
    out = []
    for g in m["groups"]:
        out.append("g:" + g["id"])
        out += ["c:" + str(c["id"]) for c in g["calls"]]
    return out


def find(m, sel):
    kind, key = sel.split(":", 1)
    for g in m["groups"]:
        if kind == "g" and g["id"] == key:
            return "g", g, g
        for c in g["calls"]:
            if kind == "c" and str(c["id"]) == key:
                return "c", c, g
    return None, None, None


def all_calls(m):
    return [c for g in m["groups"] for c in g["calls"]]


# ---------------------------------------------------------------- drawing

class Line(str):
    """A frame line that knows its style and which cursor item it draws."""
    def __new__(cls, text, style=None, item=None, spans=()):
        s = str.__new__(cls, text)
        s.style, s.item, s.spans = style, item, spans
        return s


def fit(text, width):
    return clip(text, max(1, width))


def pad(text, width):
    text = fit(text, width)
    return text + " " * max(0, width - columns(text))


def wrap(text, width, indent="", sub=None):
    sub = indent if sub is None else sub
    return textwrap.wrap(plain(text), width=max(len(sub) + 4, width), initial_indent=indent,
                         subsequent_indent=sub, break_long_words=True, break_on_hyphens=False) or [indent.rstrip()]


def short_id(cid):
    return str(cid)


def age_text(c):
    text = c.get("age") or "?"
    if c.get("stale"):
        text += " STALE"
    elif c.get("dueIn"):
        text += " due " + c["dueIn"]
    elif c.get("dueAt"):
        left = due_in(c["dueAt"])
        if left:
            text += " due " + left
    return text


def due_in(iso):
    """`30m` until an ISO time; None when it is past, unknown or an hour or more off."""
    import datetime
    try:
        at = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=datetime.timezone.utc)
    secs = (at - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    if secs <= 0 or secs >= 3600:  # due soon only: a 24h TTL's "due 23h" would be noise on every row
        return None
    return "%dm" % max(1, secs // 60)


def rec_of(c):
    rec = c.get("rec")
    if rec:
        return rec
    return next((o.get("letter") for o in c.get("options") or [] if o.get("rec")), None)


LABEL_ROOM = 60  # issue #1052: columns a list keeps for the call; with less, the label gets its own line above it


def label_width(calls, width):
    """The label column of the list, or 0 when the labels go on their own lines."""
    size = max([columns(plain(fleet_call_shown.short(c))) for c in calls] or [0])
    return size if width - size >= LABEL_ROOM else 0


def label_line(c, width):
    """The label's own line above a call, for a pane too narrow for the column."""
    name = plain(fleet_call_shown.short(c))
    return [Line(fit("  " + name, width), "label", "c:" + str(c["id"]))] if name else []


def call_line(c, id_w, age_w, width, label_w=0):
    """`  1491  BACK   1h due 30m Reply to the reviewer thread...  posts [a]`: id, label, age, STALE or due, the rec
    letter and the posts / unchecked marks always stay whole; the question gets the rest."""
    lead = "  " + short_id(c["id"]).rjust(id_w) + "  "
    name = plain(fleet_call_shown.short(c)) if label_w else ""
    head = lead + (pad(name, label_w) + "  " if label_w else "") + age_text(c).ljust(age_w) + " "
    rec = rec_of(c)
    tail = "[%s]" % rec if rec else ("[--]" if c.get("options") else "[??]")
    marks = []
    if c.get("unchecked"):
        n = c["unchecked"]
        marks.append("%s unchecked" % (n if isinstance(n, int) else 1))
    if c.get("urgent"):
        marks.append("URGENT")
    if c.get("posts"):
        marks.append("posts")
    tail = " ".join(marks + [tail])
    room = width - columns(head) - columns(tail) - 1
    question = plain(c.get("question")) or "(no question)"
    body = (pad(question, room) + " ") if room >= 4 else ""
    spans = [(len(lead), len(lead) + len(name), "label")] if name else []
    if c.get("stale"):
        at = head.rfind("STALE")
        spans.append((at, at + 5, "stale"))
    text = head + body + tail
    if c.get("posts"):
        at = text.rfind("posts")
        spans.append((at, at + 5, "posts"))
    if rec:
        spans.append((len(text) - len(rec) - 2, len(text), "rec"))
    return Line(fit(text, width), item="c:" + str(c["id"]), spans=spans)


def group_head(g, width):
    stale_n = sum(1 for c in g["calls"] if c.get("stale"))
    parts = ["g%d" % g["n"], g["title"], "%d call%s" % (len(g["calls"]), "" if len(g["calls"]) == 1 else "s")]
    if stale_n:
        parts.append("%d STALE" % stale_n)
    if g["askers"]:
        parts.append("by " + ", ".join(g["askers"]))
    return Line(fit("  ".join(parts), width), "group", "g:" + g["id"])


def need_reading(c):
    """Why a call is not in its group's batch, as the design page words it; `cheap` when it is."""
    if c.get("stale"):
        return "STALE"
    if not (c.get("options") or []):
        return "no options"
    if not rec_of(c):
        return "no rec"
    if c.get("posts"):
        return "rec posts outside"
    if c.get("unchecked"):
        return "unchecked claims"
    return "cheap" if c.get("cheap") else "needs reading"


def batch_text(g):
    if not g.get("batch"):
        return None
    expands = g.get("batchExpands") or ""
    if isinstance(expands, list):
        expands = " ".join(str(x) for x in expands)
    n = len(str(expands).split()) if expands else 0
    return "batch %d cheap: %s = %s" % (n, g["batch"], expands)


def list_lines(m, width):
    calls = all_calls(m)
    id_w = max([columns(short_id(c["id"])) for c in calls] or [1])
    age_w = max([columns(age_text(c)) for c in calls] or [1])
    label_w = label_width(calls, width)
    out = []
    for g in m["groups"]:
        out.append(group_head(g, width))
        for c in g["calls"]:
            out += ([] if label_w else label_line(c, width)) + [call_line(c, id_w, age_w, width, label_w)]
        b = batch_text(g)
        if b:
            out.append(Line(fit("    " + b, width), "dim"))
    return out


def option_text(o, rec=None):
    text = plain(o.get("text"))
    is_rec = o.get("rec") or (rec is not None and o.get("letter") == rec)
    return text + (" (rec)" if is_rec and "(rec" not in text.lower() else "")


def detail_lines(m, sel, width):
    """The selected call as ll prints it (its label and line, id, age, STALE, by, the version, the full question, every option with its
    downside), or the selected group (title, askers, calls, its batch line)."""
    if not sel:
        return [Line(fit("  no open calls", width), "dim")]
    kind, x, g = find(m, sel)
    if kind is None:
        return []
    out = []
    if kind == "g":
        out += [Line(ln) for ln in wrap("g%d  %s" % (g["n"], g["title"]), width, "  ", "    ")]
        out += [Line(ln) for ln in wrap("group " + g["id"], width, "  ", "    ")]
        if g["askers"]:
            out += [Line(ln) for ln in wrap("by " + ", ".join(g["askers"]), width, "  ", "    ")]
        ids = " ".join(short_id(c["id"]) for c in g["calls"])
        out += [Line(ln) for ln in wrap("%d call%s: %s" % (len(g["calls"]), "" if len(g["calls"]) == 1 else "s",
                                                           ids), width, "  ", "    ")]
        for c in g["calls"]:
            why = need_reading(c)
            out += [Line(ln, "dim" if why == "cheap" else None) for ln in
                    wrap("%s  %s%s  (%s)" % (c["id"], fleet_call_shown.lead(c), plain(c.get("question")), why), width,
                         "    ", "      ")]
        b = batch_text(g)
        out += [Line(ln, "rec" if b else "dim") for ln in
                wrap(b or "no batch line: fewer than 2 cheap calls (a posting call is never in one)", width, "  ",
                     "    ")]
        if b:
            out += [Line(ln, "dim") for ln in wrap("type %s in DECIDE to answer them all" % g["batch"], width, "  ",
                                                   "    ")]
        return out
    c = x
    if fleet_call_shown.full(c):  # issue #1052: why you see this call, before the call
        out += [Line(ln, "label") for ln in wrap(fleet_call_shown.full(c), width, "  ", "    ")]
    head = [str(c["id"]), age_text(c)]
    rec = rec_of(c)
    head.append(("rec " + rec) if rec else "no rec")
    if c.get("asker"):
        head.append("by " + plain(c["asker"]))
    if c.get("posts"):
        head.append("posts outside the fleet")
    if c.get("cheap"):
        head.append("cheap")
    out += [Line(ln, "head") for ln in wrap("  ".join(head), width, "  ", "    ")]
    if c.get("pickVersion"):
        out += [Line(ln, "dim") for ln in wrap("Version: " + str(c["pickVersion"]), width, "  ", "    ")]
    out += [Line(ln) for ln in wrap(c.get("question") or "(no question)", width, "  ", "  ")]
    opts = c.get("options") or []
    if not opts:
        out += [Line(ln, "dim") for ln in wrap("(no options: answer it in DECIDE in your own words)", width, "  ")]
    for o in opts:
        lead = "  %s: " % plain(o.get("letter"))
        out += [Line(ln, "rec" if o.get("rec") or o.get("letter") == rec else None)
                for ln in wrap(option_text(o, rec), width, lead, " " * len(lead))]
        down = o.get("downside") or o.get("tradeoff")
        if down:
            out += [Line(ln, "dim") for ln in wrap("downside: " + str(down), width, "       ", "         ")]
    return out


def legend_lines(width):
    out = [Line(fit("LEGEND  (? or Esc closes it; j/k scroll)", width), "head")]

    def item(text):
        out.extend(Line(ln) for ln in wrap(text, width, "  ", "    "))
    out.append(Line(fit("ROWS", width), "head"))
    item("gN  a group: the PR, issue or lane its calls are about, how many, how many STALE, who asked")
    item("id  label  age  STALE (past its TTL) or due 30m (its TTL runs out soon)  the question  marks  [rec]")
    item("label  NEW, SEEN BEFORE, BACK...: whether you saw this call before; the detail says when and what you said."
         " A narrow pane has it on the line above the call. Moving to a call counts as seeing it")
    item("[a] the rec letter   [--] no rec   [??] no options: answer it in DECIDE in your own words")
    item("posts  answering acts outside the fleet (a review, a reply, a send): asks y/n first")
    item("N unchecked  claims in the call nobody checked yet")
    item("batch N cheap: g1r = ...  the calls that need no reading; g1r answers each with its rec, g1a all with a."
         " A posting call is never in a batch. Type the batch in DECIDE")
    out.append(Line(fit("DETAIL  the lower half: the selected row", width), "head"))
    item("a call: the full question, every option with its downside, the version an answer is checked against")
    item("a group: its askers, its calls and its batch line")
    out.append(Line(fit("ANSWERS", width), "head"))
    item("the answer goes through fleet decisions pick with the version drawn, so a call that changed, went STALE"
         " or whose PR moved is refused and the refusal shows below")
    out.append(Line(fit("KEYS", width), "head"))
    for _, keys, what in KEYS:
        item("%-10s %s" % (keys, what))
    item("other keys do nothing; FOCUSED in the key line means your keys come here")
    return out


def keys_line(width, st):
    focused = st.get("focus") is True
    text = ("FOCUSED  " if focused else "") + "j/k move  a-z answer  : any letter  ? keys  q quit"
    return Line(pad(text, width) if focused else fit(text, width), "keys" if focused else "dim")


def footer(width, st):
    if st["prompt"] == "quit":
        return Line(fit("quit? y/n", width), "prompt")
    if st["prompt"] == "colon":
        return Line(fit(":  type the option letter (Esc cancels)", width), "prompt")
    if st["prompt"] and st["prompt"].startswith("confirm:"):
        return Line(fit(st["confirmText"], width), "prompt")
    if st["msg"]:
        return Line(fit(st["msg"], width), "prompt")  # one line; screen() wraps a long one above it
    if st["legend"]:
        return Line(fit("? or Esc: back to the calls", width), "dim")
    return Line(fit("a-z answers the selected call  ? keys", width), "dim")


def title_line(m, width, failed):
    calls = all_calls(m) if m else []
    stale_n = sum(1 for c in calls if c.get("stale"))
    text = "DECISIONS  %d open  %d group%s" % (len(calls), len(m["groups"]) if m else 0,
                                                "" if m and len(m["groups"]) == 1 else "s")
    if stale_n:
        text += "  %d STALE" % stale_n
    stamp = time.strftime("%H:%M")
    if failed:
        text += "  read failed, retrying"
    return Line(pad(text, max(1, width - 6)) + stamp.rjust(min(6, width)), "title")


def new_state():
    return {"sel": None, "top": 0, "legend": False, "ltop": 0, "prompt": None, "msg": None, "focus": None,
            "focusEvents": False, "page": 10, "pending": None, "confirmText": "", "dtop": 0, "dpage": 4, "shown": {},
            "moved": None}


def screen(m, width, rows, st, failed=None, glyph=True):
    """The frame, `rows` lines at most: the title and the key line on top, the list scrolled to keep the cursor in
    sight, a rule with the selected id and the position, the detail, then the footer."""
    width = max(1, width)
    top = [title_line(m, width, failed), keys_line(width, st)]
    if m is None:
        why = "fleet decisions lc: read failed (%s), retrying" % (failed or "no data")
        return top + [Line(ln) for ln in wrap(why, width)][:max(0, rows - 3)] + [footer(width, st)]
    body = max(1, rows - 3)
    if st["legend"]:
        text = legend_lines(width)
        st["page"] = body
        st["ltop"] = max(0, min(st["ltop"], len(text) - body))
        view = text[st["ltop"]:st["ltop"] + body]
        return (top + view + [footer(width, st)])[:rows]
    rows_ = items(m)
    if st["sel"] not in rows_:
        st["sel"] = rows_[0] if rows_ else None
    lst = list_lines(m, width)
    if not lst:
        lst = [Line(fit("No open calls.", width), "dim")]
    det = detail_lines(m, st["sel"], width) if body >= 8 else []
    d = min(len(det), max(0, (body - 1) // 2)) if det else 0
    st["dpage"] = max(1, d)
    st["dtop"] = max(0, min(st.get("dtop", 0), len(det) - d))
    dview = det[st["dtop"]:st["dtop"] + d]
    n = body - d - (1 if d else 0)
    st["page"] = max(1, n)
    at = [i for i, ln in enumerate(lst) if getattr(ln, "item", None) == st["sel"]]
    if at:
        if at[0] < st["top"]:
            st["top"] = at[0]
        if at[-1] >= st["top"] + n:
            st["top"] = at[-1] - n + 1
    st["top"] = max(0, min(st["top"], len(lst) - n))
    view = lst[st["top"]:st["top"] + n]
    pos = " rows %d-%d of %d " % (st["top"] + 1, st["top"] + len(view), len(lst)) if len(lst) > n else " "
    dpos = (" detail %d-%d of %d, J/K " % (st["dtop"] + 1, st["dtop"] + len(dview), len(det))
            if d and len(det) > d else "")
    name = ""
    if st["sel"]:
        kind, x, g = find(m, st["sel"])
        name = " %s " % (("g%d" % g["n"]) if kind == "g" else str(x["id"])) if kind else ""
    rule = RULE[glyph]
    for head in (rule * 2 + name + pos.lstrip(), rule * 2 + name, rule * 2 + " "):
        if columns(head) + columns(dpos) <= width:
            break
    sep = fit(head, width)
    sep = Line(fit(sep + rule * max(0, width - columns(sep) - columns(dpos)) + dpos, width), "sep")
    lines = top + view + ([sep] + dview if d else []) + [footer(width, st)]
    if st["msg"] and not st["prompt"] and columns(st["msg"]) > width:
        msg = [Line(ln, "prompt") for ln in wrap(st["msg"], width, "", "  ")][:max(1, rows // 3)]
        keep = max(len(top), rows - len(msg))
        lines = lines[:min(len(lines) - 1, keep)] + msg
    if not d and len(lst) > n:
        lines[-1] = Line(fit(pos.strip() + "  " + str(lines[-1]), width), lines[-1].style)
    st["shown"] = {str(c["id"]): dict(c) for c in all_calls(m)}  # what the human saw: an answer uses this copy
    return lines[:rows]


def paint(ln, width, sel, focused, color):
    """One line for the tty: the cursor row reversed (bright when focused), styles and spans in color when on."""
    text = str(ln)
    if sel:
        body = text + " " * max(0, width - columns(text))
        if color and focused is False:
            return "\x1b[48;5;236m" + body + RESET
        return "\x1b[7m" + body + RESET
    if not color:
        return text
    if ln.spans:
        out, last = "", 0
        for a, b, style in sorted(ln.spans):
            if a < last or a < 0:
                continue
            out += text[last:a] + STYLE[style] + text[a:b] + RESET
            last = b
        return out + text[last:]
    if ln.style in STYLE:
        return STYLE[ln.style] + text + RESET
    return text


# ---------------------------------------------------------------- keys

def answer_args(c, letter):
    """The pick command for this call and letter, with the version from the frame the human saw."""
    return ["decisions", "pick", str(c["id"]), "--version", str(c.get("pickVersion") or "?"), letter]


def pick_message(c, letter, rc, out, err):
    """The footer line after a pick: the call and what happened, or the refusal text the pick path printed."""
    if rc == 0:
        opt = next((o for o in c.get("options") or [] if o.get("letter") == letter), {})
        warns = [ln.strip() for ln in (err or "").splitlines() if ln.startswith("WARN")]
        return "%s answered %s: %s" % (c["id"], letter, plain(opt.get("text")) or "done") + "".join(
            "  " + w for w in warns)
    lines = [ln.strip() for ln in (err or out).splitlines() if ln.strip()]
    first = next((ln for ln in lines if ln.startswith(("FAIL", "refused", "closed", "already answered", "ERROR",
                                                       "error"))), lines[0] if lines else "exit %d" % rc)
    return "%s not answered: %s" % (c["id"], first)


def start_answer(st, m, letter, run):
    """A letter on the selected call: no such option says so; a posting call asks y/n; else it picks now."""
    kind, c, _ = find(m, st["sel"]) if st["sel"] else (None, None, None)
    if kind == "c":
        c = st.get("shown", {}).get(str(c["id"]), c)
    if kind != "c":
        st["msg"] = "select a call to answer it (j/k); a group's batch line is typed in DECIDE"
        return
    letters = [o.get("letter") for o in c.get("options") or []]
    if letter not in letters:
        st["msg"] = "%s has no option %s (%s)" % (c["id"], letter, " ".join(x for x in letters if x) or
                                                  "no options: answer it in DECIDE")
        return
    if not c.get("pickVersion"):
        st["msg"] = "%s has no version to answer against: answer it in DECIDE" % c["id"]
        return
    if c.get("posts"):
        opt = next(o for o in c["options"] if o.get("letter") == letter)
        st["prompt"], st["pending"] = "confirm:" + letter, (dict(c), letter)
        st["confirmText"] = "%s %s posts outside the fleet: %s  y/n" % (c["id"], letter, plain(opt.get("text")))
        return
    do_pick(st, dict(c), letter, run)


def do_pick(st, c, letter, run):
    rc, out, err = run(answer_args(c, letter))
    st["msg"] = pick_message(c, letter, rc, out, err)
    st["reload"] = True


def apply(token, st, m, run=run_fleet):
    """One key token on the pane's state; returns "exit" when the pane should end."""
    act = TOKENS.get(token)
    if act in ("focus-in", "focus-out"):
        st["focus"], st["focusEvents"] = act == "focus-in", True
        return None
    prompt = st["prompt"]
    if prompt == "quit":
        st["prompt"] = None
        if token in ("y", "Y"):
            return "exit"
        st["msg"] = "kept running"
        return None
    if prompt == "colon":
        st["prompt"] = None
        if len(token) == 1 and token.isalpha() and m:
            start_answer(st, m, token, run)
        else:
            st["msg"] = "no answer"
        return None
    if prompt and prompt.startswith("confirm:"):
        st["prompt"] = None
        pending, st["pending"] = st["pending"], None
        if token in ("y", "Y") and pending:
            do_pick(st, pending[0], pending[1], run)
        else:
            st["msg"] = "%s not answered" % (pending[0]["id"] if pending else "")
        return None
    st["msg"] = None
    rows = items(m) if m else []
    if act == "quit":
        st["prompt"] = "quit"
    elif act == "legend":
        st["legend"], st["ltop"] = not st["legend"], 0
    elif act == "close":
        st["legend"] = False
    elif st["legend"]:
        step = {"down": 1, "up": -1, "pgdn": st["page"], "pgup": -st["page"], "top": -10 ** 9,
                "bottom": 10 ** 9}.get(act)
        if step:
            st["ltop"] = max(0, st["ltop"] + step)
    elif act in ("down", "up", "pgdn", "pgup", "top", "bottom") and rows:
        at = rows.index(st["sel"]) if st["sel"] in rows else 0
        page = max(1, st["page"] // 2)
        at = {"down": at + 1, "up": at - 1, "pgdn": at + page, "pgup": at - page, "top": 0,
              "bottom": len(rows) - 1}[act]
        sel = rows[max(0, min(len(rows) - 1, at))]
        if sel != st["sel"]:
            st["moved"] = sel
        st["sel"], st["dtop"] = sel, 0
    elif act in ("dpgdn", "dpgup"):
        st["dtop"] = max(0, st["dtop"] + (st["dpage"] if act == "dpgdn" else -st["dpage"]))
    elif act == "rec" and m:
        kind, c, _ = find(m, st["sel"]) if st["sel"] else (None, None, None)
        if kind == "c" and rec_of(c):
            start_answer(st, m, rec_of(c), run)
        else:
            st["msg"] = "no rec to take here" if kind == "c" else "select a call: space takes its rec"
    elif act == "enter" and m:
        kind, x, g = find(m, st["sel"]) if st["sel"] else (None, None, None)
        if kind == "g":
            b = batch_text(g)
            st["msg"] = ("type %s in DECIDE: %s" % (g["batch"], b)) if b else "g%d has no batch line" % g["n"]
        elif kind == "c":
            st["moved"] = st["sel"]
            st["msg"] = "a letter answers: fleet " + " ".join(answer_args(x, rec_of(x) or "<letter>"))
    elif act == "snooze" and m:  # issue #859: one day, through the same CLI verb DECIDE's snooze runs
        kind, c, _ = find(m, st["sel"]) if st["sel"] else (None, None, None)
        if kind == "c":
            rc, out, err = run(["decisions", "snooze", str(c["id"])])
            st["msg"] = (out.strip().splitlines() or ["%s snoozed" % c["id"]])[-1] if rc == 0 else \
                "%s not snoozed: %s" % (c["id"], (err.strip().splitlines() or ["exit %d" % rc])[-1])
            st["reload"] = True
        else:
            st["msg"] = "select a call: Z snoozes it for a day"
    elif act == "colon":
        st["prompt"] = "colon"
    elif len(token) == 1 and token.isalpha() and token not in MOVE_LETTERS and m:
        start_answer(st, m, token, run)
    return None


def count_moved(st, m):
    """Issue #1052: call it after a frame is on the screen. Counts the call the human's own key moved to or opened,
    once; a call the pane selected by itself, a poll and a redraw count nothing."""
    moved, st["moved"] = st.get("moved"), None
    if not moved or not m or st["legend"] or moved != st["sel"]:
        return
    kind, c, _ = find(m, moved)
    if kind == "c":
        fleet_call_shown.count_moved(c)


# ---------------------------------------------------------------- the pane

def pane_size():
    """(columns, lines) of the tty stdout writes to, read now (an inherited $COLUMNS goes stale on a resize)."""
    try:
        size = os.get_terminal_size(sys.__stdout__.fileno())
        if size.columns > 0:
            return size.columns, size.lines
    except (OSError, ValueError, AttributeError):
        pass
    size = shutil.get_terminal_size(fallback=(80, 30))
    return size.columns, size.lines


def use_color(stream):
    if "NO_COLOR" in os.environ and os.environ["NO_COLOR"] != "":
        return False
    return stream.isatty() and os.environ.get("TERM", "dumb") != "dumb"


def glyphs_ok(stream):
    try:
        "─…".encode(stream.encoding or "utf-8")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def own_tmux(*args):
    sock, pane = (os.environ.get("TMUX") or "").split(",")[0], os.environ.get("TMUX_PANE") or ""
    if not sock or not pane.startswith("%"):
        return None
    return ["tmux", "-u", "-S", sock] + [pane if a == "{pane}" else a for a in args]


def tmux_run(argv):
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None


def tmux_focus():
    argv = own_tmux("display-message", "-p", "-t", "{pane}", "#{pane_active} #{window_active} #{session_attached}")
    p = tmux_run(argv) if argv else None
    if p is None or p.returncode != 0:
        return None
    f = p.stdout.split()
    return len(f) == 3 and f[0] == "1" and f[1] == "1" and f[2] not in ("", "0")


def set_title():
    argv = own_tmux("select-pane", "-t", "{pane}", "-T", "DECISIONS")
    if argv:
        tmux_run(argv)


def key_mode(fd):
    """No line buffering, no echo, no signal from Ctrl-C, Ctrl-backslash or Ctrl-Z (they arrive as bytes), no Ctrl-S
    freeze. Output processing stays on, so a frame's \\n still returns the carriage."""
    import termios
    new = termios.tcgetattr(fd)
    new[0] &= ~(termios.IXON | termios.ICRNL)
    new[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    new[6] = list(new[6])
    new[6][termios.VMIN], new[6][termios.VTIME] = 1, 0
    return new


def once(width_arg, out):
    """No tty: one frame at the given width, then exit (a pipe, a test, a log)."""
    columns_, rows = pane_size()
    width = width_arg or columns_
    try:
        m, failed = model_of(read_calls()), None
    except Exception as e:  # noqa: BLE001 - the reason is shown, not raised
        m, failed = None, "%s: %s" % (type(e).__name__, e)
    st = new_state()
    for ln in screen(m, width, max(rows, 200), st, failed, glyphs_ok(out)):
        out.write(str(ln) + "\n")
    return 0 if m is not None else 1


def run(interval, width_arg):
    out = sys.stdout
    try:
        fd = sys.stdin.fileno()
        tty = os.isatty(fd) and out.isatty()
    except (AttributeError, ValueError, OSError):
        fd, tty = None, False
    if not tty:
        return once(width_arg, out)
    import termios
    saved = termios.tcgetattr(fd)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def winch(*_):
        try:
            os.write(wake_w, b"w")
        except OSError:
            pass

    def stop(*_):
        raise SystemExit(0)
    old = {}
    for sig, fn in ((signal.SIGTERM, stop), (signal.SIGHUP, stop), (getattr(signal, "SIGWINCH", None), winch)):
        if sig is not None:
            old[sig] = signal.signal(sig, fn)
    color, glyph = use_color(out), glyphs_ok(out)
    st, m, failed, text = new_state(), None, None, None
    due, focus_due, dirty, buf = 0.0, 0.0, True, b""
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, key_mode(fd))
        out.write("\x1b[?1049h\x1b[?25l\x1b[?1004h\x1b[H\x1b[J")
        out.flush()
        set_title()
        while True:
            now = time.monotonic()
            if now >= due or st.pop("reload", False):
                try:
                    new = read_calls()
                    if new != text:
                        m, text, dirty = model_of(new), new, True
                    if failed:
                        failed, dirty = None, True
                except Exception as e:  # noqa: BLE001 - one bad read must not end the pane
                    failed, dirty = "%s: %s" % (type(e).__name__, e), True
                    if text is None:
                        m = None
                due = time.monotonic() + interval
            if not st["focusEvents"] and now >= focus_due:
                f = tmux_focus()
                if f is not None and f != st["focus"]:
                    st["focus"], dirty = f, True
                focus_due = now + 1.0
            if dirty:
                columns_, rows = pane_size()
                width = width_arg or max(1, columns_)
                try:
                    lines = screen(m, width, max(1, rows), st, failed, glyph)
                    body = "".join(paint(ln, width, bool(st["sel"]) and getattr(ln, "item", None) == st["sel"] and
                                         not st["legend"], st["focus"], color) + "\x1b[K\n" for ln in lines[:-1])
                    if lines:
                        body += paint(lines[-1], width, False, st["focus"], color) + "\x1b[K"
                except Exception as e:  # noqa: BLE001 - one bad row must not end the standing pane
                    st["moved"] = None  # nothing of it was drawn
                    body = fit("fleet decisions lc: draw failed (%s: %s), retrying" % (type(e).__name__, e),
                               width) + "\x1b[K"
                out.write("\x1b[H" + body + "\x1b[J")
                out.flush()
                dirty = False
                count_moved(st, m)
            wait = max(0.0, min(due, focus_due if not st["focusEvents"] else due) - time.monotonic())
            ready, _, _ = select.select([fd, wake_r], [], [], wait)
            if wake_r in ready:
                try:
                    while os.read(wake_r, 4096):
                        pass
                except OSError:
                    pass
                dirty = True
            if fd in ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    return 0
                tokens, buf = parse_keys(buf + chunk)
                if buf:  # an unfinished escape: give it a moment, then read the rest
                    if select.select([fd], [], [], 0.05)[0]:
                        more, buf = parse_keys(buf + os.read(fd, 4096))
                        tokens += more
                    if buf == b"\x1b":
                        tokens.append("esc")
                        buf = b""
                for tok in tokens:
                    if apply(tok, st, m) == "exit":
                        return 0
                dirty = True
    finally:
        try:
            out.write("\x1b[?1004l\x1b[?25h\x1b[?1049l")
            out.flush()
        except (OSError, ValueError):
            pass
        # TCSAFLUSH drops keys typed into the pane and not read yet, so they never reach the shell; with them still
        # queued, turning ICANON back on makes the BSD kernel set PENDIN and the restored mode differs from saved.
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)
        for sig, fn in old.items():
            signal.signal(sig, fn)
        os.close(wake_r)
        os.close(wake_w)


def main(args):
    """lc --tui [--width N] [--interval SECS]"""
    width, interval, i = None, 2.0, 0
    while i < len(args):
        if args[i] == "--width" and i + 1 < len(args):
            width = int(args[i + 1])
            i += 2
        elif args[i] == "--interval" and i + 1 < len(args):
            interval = max(0.2, float(args[i + 1]))
            i += 2
        else:
            raise ValueError("lc --tui: unknown or empty flag %s; usage: lc --tui [--width N] [--interval SECS]" % args[i])
    try:
        return run(interval, width)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
