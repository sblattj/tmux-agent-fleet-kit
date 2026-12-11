"""`fleet decisions ll` (issue #141, reshaped by #283): every open call, so the human can answer several in one line.

One block per open decisions.jsonl call, oldest first, blank line between blocks:
  Q901  5h  STALE  ttl 2h  not refreshed  rec a  by <asker>  from probe
    <the full question, word-wrapped, never cut>
    a: <option text> (rec)
         downside: <that option's downside, wrapped under it>
    b: <option text>
- header: id, age, STALE past its TTL, the TTL, the last refresh (issue #140), the rec letter or `no rec`, the asker
  and the call's source tag ("from probe", "from listen"; Q385). Header parts wrap between parts, never inside a name.
- options: the asker's letters, `(rec)` where the rec sits; a downside line only when the asker gave one.
- No column grid and no "|" separator, so a "|" in the asker's text cannot break the layout.
Width: --width, else $COLUMNS, else the terminal, else the tmux pane, else 100; no line is longer (a single word longer
than the width is the one exception for a name, which is never split; other long words are hard-broken).
`--json` prints {"calls": [...], "closedOnDesk": [...]}; each option's `tradeoff` is its downside or null.
A call whose store row is open but the desk goal file closed (a doctor "ghost") is left out and named in the footer.

`fleet decisions lc` (issue #612) draws the same calls, same order, one line each:
  Q901  5h STALE  <question, clipped to the width with …>  rec a: <rec option text, clipped>
The id, age, STALE and the rec letter (or `no rec`) are never cut; the rec text is clipped before the question gets
shorter than 20 columns. `--json` prints {"calls": [{id, age, stale, question, rec, recText}], "closedOnDesk": [...]}
with the full question and rec text.
"""
import copy
import fcntl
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

INDENT = "  "  # question and option lines
DOWN_INDENT = INDENT + "   "  # a downside sits under its option's text


SURROGATES = re.compile(r"[\ud800-\udfff]")


def valid_id(value):
    return isinstance(value, str) and value.strip() and not SURROGATES.search(value)


def clean_fields(record, warning, warnings, *, texts=(), lists=(), objects=()):
    """Keep usable fields, including the identity and status of a damaged record."""
    for key in texts:
        value = record.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            record.pop(key)
        elif SURROGATES.search(value):
            record[key] = SURROGATES.sub("\ufffd", value)
        else:
            continue
        warnings.add(warning)
    for key, kind in [(key, list) for key in lists] + [(key, dict) for key in objects]:
        value = record.get(key)
        if value is not None and not isinstance(value, kind):
            record.pop(key)
            warnings.add(warning)
    for key in ("aliases", "blocks", "files"):
        if key in lists and record.get(key):
            values = [value for value in record[key] if valid_id(value)]
            if values != record[key]:
                record[key] = values
                warnings.add(warning)


def read_display_object(path, warnings, warning):
    try:
        with open(path, encoding="utf-8") as source:
            data = mesh.decode_json(source.read())
        if not isinstance(data, dict):
            raise ValueError("expected an object")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        warnings.add(warning)
        return {}


def read_goal(path, warnings):
    """Keep valid desk and worker identities even when display fields are corrupt."""
    goal = read_display_object(path, warnings, "Skipped malformed goal file: " + path)
    key = next((name for name in ("openCalls", "openForHuman") if name in goal), None)
    done = goal.get("done", [])
    if not isinstance(done, list):
        warnings.add("Skipped malformed goal file done list: " + path)
        done = []
    goal["done"] = [item for item in done if isinstance(item, dict)]
    if key is None:
        return goal, None
    items = goal[key]
    if not isinstance(items, list):
        warnings.add("Skipped malformed goal file call list: " + path)
        items = []
    valid = []
    for position, item in enumerate(items, 1):
        label = "goal file item %d: %s" % (position, path)
        if not isinstance(item, dict) or not valid_id(item.get("id")):
            warnings.add("Skipped malformed " + label)
            continue
        clean_fields(item, "Ignored malformed fields in " + label, warnings,
                     texts=("status", "from", "short", "question", "overtakenReason"),
                     lists=("blocks", "aliases"))
        valid.append(item)
    goal[key] = valid
    return goal, key


def decision_lines():
    """Read the recovered snapshot, preserving each line for display diagnostics."""
    from fleet_decision_store import recover

    path = mesh._decisions_path()
    try:
        source = open(path, "rb")
    except FileNotFoundError:
        return []
    with source:
        try:
            fcntl.flock(source, fcntl.LOCK_SH)
        except OSError:
            pass  # Match the store reader's fallback on filesystems without flock.
        return recover(source, path, repair=False, report=None).split(b"\n")


def display_rows(warnings, rows=None):
    """Resolve identity before reading fields used for display."""
    latest = {}
    source = decision_lines() if rows is None else rows
    for position, raw in enumerate(source, 1):
        label = "line %d" % position
        try:
            if rows is None:
                if not raw.strip():
                    continue
                line = raw.decode("utf-8", errors="surrogateescape")
                row = mesh.decode_json(line)
                if SURROGATES.search(line):
                    warnings.add("Invalid UTF-8 in decision row %s (%s)" % (
                        row.get("id") if isinstance(row, dict) else "unknown", label))
            else:
                row = copy.deepcopy(raw)
            if not isinstance(row, dict) or not valid_id(row.get("id")):
                raise ValueError("invalid row ID")
        except (ValueError, RecursionError):
            warnings.add("Skipped malformed decision row " + label)
            continue
        latest[row["id"]] = row, "%s (%s)" % (row["id"], label)
    for row, label in latest.values():
        warning = "Ignored malformed fields in decision row " + label
        clean_fields(row, warning, warnings, texts=("status", "from", "question", "source", "overtakenReason"),
                     lists=("aliases",))
        if row.get("status") != "open":
            continue
        clean_fields(row, warning, warnings, lists=("options",), objects=("table", "subject"))
        for field in ("at", "refreshedAt", "recheckAfter"):
            if row.get(field):
                timestamp = stale.parse_iso(row[field])
                try:
                    if timestamp is None:
                        raise ValueError("invalid timestamp")
                    stale.iso(timestamp)
                except (ValueError, OverflowError):
                    row.pop(field)
                    warnings.add(warning)
        for key, fields in (("subject", ("ref", "headSha", "state")), ("table", ("reason", "note", "next"))):
            if row.get(key):
                clean_fields(row[key], warning, warnings, texts=fields, lists=("files",) if key == "table" else ())
        raw_options = row.get("options") or []
        if any(not isinstance(option, (dict, str)) for option in raw_options):
            warnings.add(warning)
        for option in mesh.option_list(row):
            clean_fields(option, warning, warnings, texts=("letter", "text", "downside"))
        if row.get("ttl") is not None:
            duration = stale.parse_duration(row["ttl"])
            if duration is None:
                warnings.add("%s: malformed stored TTL, using the default TTL" % row["id"])
            elif stale.ttl_of(row)[2] == "asker (capped)":
                warnings.add("%s: stored TTL capped at 366d" % row["id"])
        try:
            stale.due_at(row)
        except (ValueError, OverflowError):
            row.pop("ttl", None)
            warnings.add(warning)
            try:
                stale.due_at(row)
            except (ValueError, OverflowError):
                row.pop("at", None)
                row.pop("refreshedAt", None)
    return [row for row, _ in latest.values()]


def open_rows(rows=None):
    """The open decisions.jsonl rows, oldest first (by at, then file order). A later row for the same id wins."""
    latest, order = {}, []
    for r in mesh.decisions() if rows is None else rows:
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
    for option in opts:
        clean_fields(option, "", set(), texts=("letter", "text", "downside"))
        option.setdefault("downside", None)
    if not any(o["rec"] for o in opts):
        marked = [o for o in opts if REC_WORDS.search(o["text"] or "")]
        if len(marked) == 1:
            marked[0]["rec"] = True
    return question, opts


def call_entry(row, now=None):
    """One call as a dict: the --json shape, and what the table draws."""
    question, opts = _options(row)
    info = stale.age_info(dict(row, status=row.get("status") or "open"), now)
    table = row.get("table") or {}
    rec = next((o["letter"] for o in opts if o["rec"]), None)
    return {"id": row.get("id"), "at": row.get("at"), "asker": row.get("from"), "sourceTag": mesh.source_tag(row),
            "question": re.sub(r"\s+", " ", question).strip(), "rev": row.get("rev") or 1,
            "pickVersion": mesh.decision_version(row),
            "options": [dict(o, tradeoff=o.get("downside") or None) for o in opts], "rec": rec,
            "age": info["age"], "ageText": info["text"], "openedAt": info["openedAt"],
            "refreshedAt": info["refreshedAt"], "refreshedAgo": info["refreshedAgo"], "ttl": info["ttl"],
            "stale": info["stale"], "dueAt": info["dueAt"], "subject": mesh.subject_text(row.get("subject")) or None,
            "policy": row.get("policy") or None,  # issue #552: the PR action policy row that prefilled the rec
            **({"returnedFromTable": table} if table.get("state") == "returned" else {})}


def desk_findings(store, warnings, goal_path=None):
    import fleet_decisions_doctor as doctor
    goal, key = read_goal(goal_path or doctor.goal_path(), warnings)
    items = {}
    for item in goal.get(key, []):
        items.setdefault(item["id"], item)
    return doctor.scan(store, goal, key), items


def closed_on_desk(rows=None, warnings=None):
    """IDs whose store row is open but the desk already closed."""
    warnings = warnings if warnings is not None else set()
    store = rows if rows is not None else display_rows(warnings)
    findings, _ = desk_findings(store, warnings)
    return [item["id"] for item in findings["ghost"]]


def desk_closed_reason(cid, goal_path):
    import fleet_decisions_doctor as doctor
    warnings = set()
    rows = display_rows(warnings)
    findings, items = desk_findings(rows, warnings, goal_path)
    row = next((row for row in rows if row["id"] == cid), None)
    if row is None:
        row = next((row for row in rows if cid in (row.get("aliases") or [])), None)
    canonical = row["id"] if row else cid
    ghost = next((ghost for ghost in findings["ghost"] if ghost["id"] == canonical), None)
    desk = items.get(ghost["desk"] if ghost else canonical, {})
    for item in (row or {}, desk):
        if item.get("status") == mesh.OVERTAKEN:
            return "was closed as overtaken, not answered: " + (item.get("overtakenReason") or "no reason kept")
        if item.get("status") in doctor.CLOSED + ("tabled", "table-dropped"):
            if item is desk:
                return "is already closed on the desk"
            if item.get("status") in doctor.CLOSED:
                return "is already closed in the store"
    return None


def calls(warnings=None):
    warnings = warnings if warnings is not None else set()
    rows = display_rows(warnings)
    hide = set(closed_on_desk(rows, warnings))
    return [call_entry(r) for r in open_rows(rows) if r.get("id") not in hide], sorted(hide)


def _wrap(text, width, indent="", sub=None):
    """Word-wrap to `width` columns including the indent. Words split only when one alone is wider than the line."""
    sub = indent if sub is None else sub
    return textwrap.wrap(str(text or ""), width=max(len(sub) + 1, width), initial_indent=indent, subsequent_indent=sub,
                         break_long_words=True, break_on_hyphens=False) or [indent.rstrip()]


def _parts_wrap(parts, width, sep="  ", sub=INDENT):
    """Greedy-fill whole parts onto lines; a part (e.g. `by <asker>`) is never split, even when wider than the line."""
    lines, cur = [], ""
    for p in parts:
        if not cur:
            cur = (sub if lines else "") + p
        elif len(cur) + len(sep) + len(p) <= width:
            cur += sep + p
        else:
            lines.append(cur)
            cur = sub + p
    return lines + ([cur] if cur else [])


def _header(e, width):
    parts = [str(e["id"]), e["age"] or "?"]
    if e["stale"]:
        parts.append("STALE")
    parts.append("ttl " + e["ttl"])
    parts.append(("refreshed " + e["refreshedAgo"] + " ago") if e["refreshedAgo"] else "not refreshed")
    parts.append(("rec " + e["rec"]) if e["rec"] else "no rec")
    parts.append("by " + str(e["asker"] or "?"))
    if e.get("sourceTag"):
        parts.append(e["sourceTag"])
    return _parts_wrap(parts, width)


def _option_text(o):
    """The option as the human reads it: a trailing "|" left over from an inline split is dropped (display only)."""
    text = re.sub(r"(\s*\|)+\s*$", "", o["text"] or "").strip()
    mark = " (rec)" if o["rec"] and not REC_WORDS.search(text) else ""
    return text + mark


def _block(e, width):
    out = _header(e, width)
    out += _wrap("Version: " + e["pickVersion"], width, INDENT)
    out += _wrap(e["question"], width, INDENT)
    table = e.get("returnedFromTable")
    if table:
        for label, field in (("Returned from table", "reason"), ("Saved note", "note"), ("Next step", "next")):
            if table.get(field):
                out += _wrap(label + ": " + table[field], width, INDENT)
        if table.get("files"):
            out += _wrap("Files: " + ", ".join(table["files"]), width, INDENT)
    if e.get("policy"):  # issue #552
        out += _wrap(mesh._pr_policy().policy_line(e["policy"]), width, INDENT, INDENT + "  ")
    if not e["options"]:
        out += _wrap("(no options: answer in your own words)", width, INDENT)
    for o in e["options"]:
        lead = "%s%s: " % (INDENT, o["letter"])
        out += _wrap(_option_text(o), width, lead, " " * len(lead) if len(lead) < len(DOWN_INDENT) else DOWN_INDENT)
        if o.get("tradeoff"):
            out += _wrap("downside: " + o["tradeoff"], width, DOWN_INDENT, DOWN_INDENT + "  ")
    return out


def render(entries, width, hidden=()):
    tail = ("%d more open in the store but already closed on the desk, left out (%s): fleet decisions doctor --apply"
            % (len(hidden), " ".join(hidden))) if hidden else ""
    if not entries:
        return "\n".join(_wrap("No open calls." + (" " + tail if tail else ""), width))
    out = []
    for e in entries:
        out += _block(e, width) + [""]
    stale_n = sum(1 for e in entries if e["stale"])
    eg = " ".join(re.sub(r"^[Qq]", "", str(e["id"])) + (e["rec"] or (e["options"] or [{"letter": "a"}])[0]["letter"])
                  for e in entries[:2])
    out += _wrap("%d open call%s, oldest first%s. Answer several in one line: %s."
                 % (len(entries), "" if len(entries) == 1 else "s",
                    ("; %d STALE (past its TTL: its asker refreshes it before an irreversible pick)" % stale_n)
                    if stale_n else "", eg), width)
    if tail:
        out += _wrap(tail, width)
    return "\n".join(out)


LC_QUESTION_MIN = 20  # issue #612: the rec text is clipped before the question drops below this many columns


def lc_entry(e):
    """One `lc` row (issue #612): the `ll` entry cut down to id, age, STALE, the question and the rec with its text."""
    rec = next((o for o in e["options"] if o["letter"] == e["rec"]), None) if e["rec"] else None
    rec_text = re.sub(r"\s+", " ", _option_text(dict(rec, rec=False))).strip() if rec else None
    return {"id": e["id"], "age": e["age"], "stale": e["stale"], "question": e["question"], "rec": e["rec"],
            "recText": rec_text}


def _lc_line(r, id_w, age_w, width):
    """`Q901  5h STALE  <question…>  rec a: <text…>`; id, age, STALE and the rec letter always stay whole."""
    from fleet_decide_queue import clip, columns, plain
    age = (r["age"] or "?") + (" STALE" if r["stale"] else "")
    head = plain(r["id"]).ljust(id_w) + "  " + age.ljust(age_w) + "  "
    question = plain(r["question"]) or "(no question)"
    if not r["rec"]:
        rec = "no rec"
    else:
        rec = "rec " + plain(r["rec"])
        text = plain(r["recText"])
        room = width - columns(head) - 2 - LC_QUESTION_MIN - columns(rec) - 2
        rec += (": " + clip(text, room)) if text and room >= 4 else ""
    room = width - columns(head) - 2 - columns(rec)
    return head + (clip(question, room) + "  " if room >= 2 else "") + rec


def render_lc(entries, width, hidden=()):
    """`fleet decisions lc` (issue #612): one line per open call, the same calls and order as `ll`."""
    from fleet_decide_queue import columns, plain
    rows = [lc_entry(e) for e in entries]
    tail = ("%d more open in the store but already closed on the desk, left out (%s): fleet decisions doctor --apply"
            % (len(hidden), " ".join(hidden))) if hidden else ""
    if not rows:
        return "\n".join(_wrap("No open calls." + (" " + tail if tail else ""), width))
    id_w = max(columns(plain(r["id"])) for r in rows)
    age_w = max(columns((r["age"] or "?") + (" STALE" if r["stale"] else "")) for r in rows)
    out = [_lc_line(r, id_w, age_w, width) for r in rows]
    stale_n = sum(1 for r in rows if r["stale"])
    out += _wrap("%d open call%s, oldest first%s. Type ll for the full text." % (
        len(rows), "" if len(rows) == 1 else "s", ("; %d STALE" % stale_n) if stale_n else ""), width)
    if tail:
        out += _wrap(tail, width)
    return "\n".join(out)


def main_lc(args):
    """lc [--json] [--width N] (issue #612)"""
    as_json, width, i = False, None, 0
    while i < len(args):
        if args[i] == "--json":
            as_json = True
            i += 1
        elif args[i] == "--width" and i + 1 < len(args):
            width = int(args[i + 1])
            i += 2
        else:
            raise ValueError("usage: lc [--json] [--width N]")
    warnings = set()
    entries, hidden = calls(warnings)
    if as_json:
        result = {"calls": [lc_entry(e) for e in entries], "closedOnDesk": hidden}
        if warnings:
            result["warnings"] = sorted(warnings)
        print(json.dumps(result, indent=1))
    else:
        width = width or term_width()
        print(render_lc(entries, width, hidden))
        for warning in sorted(warnings):
            print("\n".join(_wrap(warning, width)))
    return 0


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
    if len(args) == 3 and args[0] == "--desk-closed":
        reason = desk_closed_reason(*args[1:])
        if reason:
            print(reason)
            return 0
        return 1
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
    warnings = set()
    entries, hidden = calls(warnings)
    if as_json:
        result = {"calls": entries, "closedOnDesk": hidden}
        if warnings:
            result["warnings"] = sorted(warnings)
        print(json.dumps(result, indent=1))
    else:
        width = width or term_width()
        print(render(entries, width, hidden))
        for warning in sorted(warnings):
            print("\n".join(_wrap(warning, width)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
