"""`fleet decisions ll` (issue #141): every open call in one table, so the human can answer several in one line.

One row per open decisions.jsonl call, oldest first:
  id | age | asker | question | options | rec | tradeoff
- asker: the lane that asked, then the call's source tag on its own line ("from probe", "from listen"; Q385).
- age: how long ago it was asked, STALE past its TTL, the TTL, and the last refresh (issue #140).
- options: the asker's letters, `(rec)` where the rec sits; rec: its letter, or `no rec`.
- tradeoff: each option's downside on the option's own line; `downside: not given` when the asker gave none.
The table fits the width (--width, else $COLUMNS, else the terminal): cells wrap, no line is longer.
`--json` prints {"calls": [...], "closedOnDesk": [...]} with the same fields, for scripts and the desk.
A call whose store row is open but the desk goal file closed (a doctor "ghost") is left out and named in the footer.
"""
import json
import os
import re
import shutil
import sys
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402
import fleet_stale as stale  # noqa: E402

NOT_GIVEN = "downside: not given"
HEAD = ("id", "age", "asker", "question", "options", "rec", "tradeoff")
SEP = " | "
QUESTION_LINES = 5  # a long question is cut at this or the row height, with "..."


def open_rows():
    """The open decisions.jsonl rows, oldest first (by at, then file order). A later row for the same id wins."""
    latest, order = {}, []
    for r in mesh.decisions():
        cid = r.get("id")
        if not cid:
            continue
        if cid not in latest:
            order.append(cid)
        latest[cid] = r
    rows = [latest[c] for c in order if latest[c].get("status") == "open"]
    idx = {id(r): i for i, r in enumerate(rows)}
    return sorted(rows, key=lambda r: (str(r.get("at") or ""), idx[id(r)]))


REC_WORDS = re.compile(r"\((?:rec|recommended)\b", re.I)


def _options(row):
    """fleet_ui_calls._options, plus: an asker who wrote "(Recommended: ...)" or "(rec)" in an option's text, with no
    rec flag on any option, has that option counted as the rec (the live store has calls written that way)."""
    import fleet_ui_calls
    question, opts = fleet_ui_calls._options(row)
    if not any(o["rec"] for o in opts):
        marked = [o for o in opts if REC_WORDS.search(o["text"] or "")]
        if len(marked) == 1:
            marked[0]["rec"] = True
    return question, opts


def call_entry(row):
    """One call as a dict: the --json shape, and what the table draws."""
    question, opts = _options(row)
    info = stale.age_info(dict(row, status=row.get("status") or "open"))
    rec = next((o["letter"] for o in opts if o["rec"]), None)
    return {"id": row.get("id"), "at": row.get("at"), "asker": row.get("from"), "sourceTag": mesh.source_tag(row),
            "question": re.sub(r"\s+", " ", question).strip(),
            "options": [dict(o, tradeoff=o.get("downside") or NOT_GIVEN) for o in opts], "rec": rec,
            "age": info["age"], "ageText": info["text"], "openedAt": info["openedAt"],
            "refreshedAt": info["refreshedAt"], "refreshedAgo": info["refreshedAgo"], "ttl": info["ttl"],
            "stale": info["stale"], "dueAt": info["dueAt"], "subject": mesh.subject_text(row.get("subject")) or None}


def closed_on_desk():
    """Ids whose store row is still open but the desk goal file already closed (the doctor's "ghost"s). They are not
    waiting on the human, so `ll` leaves them out and names them; `fleet decisions doctor --apply` closes the rows."""
    try:
        import fleet_decisions_doctor as doctor
        return [g["id"] for g in doctor.scan()["ghost"]]
    except Exception:  # no or unreadable desk goal file: the store alone decides
        return []


def calls():
    hide = set(closed_on_desk())
    return [call_entry(r) for r in open_rows() if r.get("id") not in hide], sorted(hide)


def _wrap(text, width):
    return textwrap.wrap(str(text or ""), width=max(1, width), break_long_words=True, break_on_hyphens=True) or [""]


def _widths(entries, width):
    """Column widths that sum (with separators) to at most `width`; the three text columns share what is left."""
    idw = max([len(HEAD[0])] + [len(str(e["id"])) for e in entries])
    agew = 8  # "not refr", "refr 10m", "ttl 24h", "STALE"
    askw = max(len(HEAD[2]), min(max([len(str(e["asker"] or "?")) for e in entries]
                                     + [len(e.get("sourceTag") or "") for e in entries] or [5]), 14, max(8, width // 10)))
    recw = 6  # "no rec"
    left = width - len(SEP) * (len(HEAD) - 1) - idw - agew - askw - recw
    q = max(6, left * 4 // 11)
    o = max(6, (left - q) // 2)
    t = max(6, left - q - o)
    return [idw, agew, askw, q, o, recw, t]


def _age_cell(e):
    lines = [e["age"] or "?"]
    if e["stale"]:
        lines.append("STALE")
    lines.append("ttl " + e["ttl"])
    lines.append(("refr " + e["refreshedAgo"]) if e["refreshedAt"] else "not refr")
    return lines


def _row_lines(e, w):
    olines, tlines = [], []
    for o in e["options"]:
        mark = " (rec)" if o["rec"] and not REC_WORDS.search(o["text"] or "") else ""
        a = _wrap("%s: %s%s" % (o["letter"], o["text"], mark), w[4])
        b = _wrap(o["tradeoff"], w[6])
        h = max(len(a), len(b))
        olines += a + [""] * (h - len(a))
        tlines += b + [""] * (h - len(b))
    qlines = _wrap(e["question"], w[3])
    cap = max(QUESTION_LINES, len(olines), len(tlines))  # the question may use the row's height, then is cut
    if len(qlines) > cap:
        qlines = qlines[:cap]
        qlines[-1] = qlines[-1][:max(0, w[3] - 3)].rstrip() + "..."
    asker = _wrap(e["asker"] or "?", w[2]) + (_wrap(e["sourceTag"], w[2]) if e.get("sourceTag") else [])
    cells = [_wrap(e["id"], w[0]), _age_cell(e), asker, qlines,
             olines or ["(no options)"], [e["rec"] or "no rec"], tlines or [""]]
    return _grid(cells, w)


def _grid(cells, w):
    h = max(len(c) for c in cells)
    out = []
    for i in range(h):
        line = SEP.join((c[i] if i < len(c) else "").ljust(w[j]) for j, c in enumerate(cells))
        out.append(re.sub(r"(\s*\|)+\s*$", "", line).rstrip())  # no trailing empty cells
    return out


def render(entries, width, hidden=()):
    tail = ("%d more open in the store but already closed on the desk, left out (%s): fleet decisions doctor --apply"
            % (len(hidden), " ".join(hidden))) if hidden else ""
    if not entries:
        return "\n".join(textwrap.wrap("No open calls." + (" " + tail if tail else ""), width))
    w = _widths(entries, width)
    rule = "-+-".join("-" * x for x in w)
    out = _grid([[h] for h in HEAD], w) + [rule]
    for e in entries:
        out += _row_lines(e, w) + [rule]
    stale_n = sum(1 for e in entries if e["stale"])
    eg = " ".join(re.sub(r"^[Qq]", "", str(e["id"])) + (e["rec"] or (e["options"] or [{"letter": "a"}])[0]["letter"])
                  for e in entries[:2])
    out.append("%d open call%s, oldest first%s. Answer several in one line: %s."
               % (len(entries), "" if len(entries) == 1 else "s",
                  ("; %d STALE (past its TTL: its asker refreshes it before an irreversible pick)" % stale_n)
                  if stale_n else "", eg))
    if tail:
        out.append(tail)
    return "\n".join(textwrap.fill(ln, width) if len(ln) > width else ln for ln in out)


def term_width():
    """$COLUMNS, else the terminal, else (run from an agent's Bash tool, no tty) the tmux pane's width, else 100."""
    if os.environ.get("COLUMNS", "").isdigit():
        return max(40, int(os.environ["COLUMNS"]))
    size = shutil.get_terminal_size((0, 0)).columns
    if not size and os.environ.get("TMUX_PANE"):
        import subprocess
        try:
            p = subprocess.run(["tmux", "display", "-p", "-t", os.environ["TMUX_PANE"], "#{pane_width}"],
                               capture_output=True, text=True, timeout=3)
            size = int(p.stdout.strip() or 0)
        except (OSError, ValueError, subprocess.SubprocessError):
            size = 0
    return max(40, size or 100)


def main(args):
    """ll [--json] [--width N]"""
    as_json, width, i = False, None, 0
    while i < len(args):
        if args[i] == "--json":
            as_json = True
            i += 1
        elif args[i] == "--width" and i + 1 < len(args):
            width = int(args[i + 1])
            i += 2
        else:
            raise ValueError("usage: ll [--json] [--width N]")
    entries, hidden = calls()
    if as_json:
        print(json.dumps({"calls": entries, "closedOnDesk": hidden}, indent=1))
    else:
        print(render(entries, width or term_width(), hidden))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
