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

`fleet decisions lc` (issue #612, grouped by #655) draws the same calls, one line each, under a header per subject:
  g1  acme/widget#12  3 calls  1 STALE  by widget-pr12, widget-tests
    Q901   5h STALE    <question, clipped to the width with …>              posts [a]
    Q905   1h due 20m  <question>                                                 [b]
    batch 2 cheap: g1r = 905b 907a
Groups (pr:owner/repo#N, ticket:owner/repo#N, lane:NAME, solo:<id>; one-call groups fold into `other`) are ordered by
their oldest call. A cheap call has a rec, is not stale, cannot post outside the fleet, has no unchecked claims and is
not urgent; a batch line needs two of them. `--json` adds the grouping fields to each call and a `groups` list.

`fleet decisions lr` (issue #758) draws the same calls, one line each, oldest first, with what each recommends:
  Q364   5h STALE  rec a: post needs work
  Q910  20m        rec a: approve  DECIDE b: comment only
  Q912  10m        no options
`rec` is the asker's rec with its option text; `DECIDE` is the rec the PR action policy prefilled (#552), shown only
where it differs from the asker's. Texts are clipped to the width with an ellipsis; `--json` keeps them whole.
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

import fleet_call_labels as call_labels  # noqa: E402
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


def display_rows(warnings, rows=None, lines=None):
    """Resolve identity before reading fields used for display. `lines` are the store's raw lines, when already read."""
    latest = {}
    source = rows if rows is not None else decision_lines() if lines is None else lines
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
        clean_fields(row, warning, warnings, texts=("status", "from", "question", "source", "overtakenReason", "topic",
                                              "summary"),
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
                clean_fields(row[key], warning, warnings, texts=fields,
                             lists=("files", "notes") if key == "table" else ())
        for note in (row.get("table") or {}).get("notes") or []:
            if isinstance(note, dict):
                clean_fields(note, warning, warnings, texts=("at", "by", "text"))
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


def call_entry(row, now=None, roster=None):
    """One call as a dict: the --json shape, and what the table draws."""
    question, opts = _options(row)
    topic, topic_from = mesh.call_topic(row, roster)  # issue #859
    info = stale.age_info(dict(row, status=row.get("status") or "open"), now)
    table = row.get("table") or {}
    rec = next((o["letter"] for o in opts if o["rec"]), None)
    return {"id": row.get("id"), "at": row.get("at"), "asker": row.get("from"), "sourceTag": mesh.source_tag(row),
            "summary": mesh.call_summary(row),  # issue #996: null when the asker gave none
            "question": re.sub(r"\s+", " ", question).strip(), "rev": row.get("rev") or 1,
            "pickVersion": mesh.decision_version(row),
            "options": [dict(o, tradeoff=o.get("downside") or None) for o in opts], "rec": rec,
            "age": info["age"], "ageText": info["text"], "openedAt": info["openedAt"],
            "refreshedAt": info["refreshedAt"], "refreshedAgo": info["refreshedAgo"], "ttl": info["ttl"],
            "stale": info["stale"], "dueAt": info["dueAt"], "subject": mesh.subject_text(row.get("subject")) or None,
            "policy": row.get("policy") or None,  # issue #552: the PR action policy row that prefilled the rec
            "topic": topic, "topicFrom": topic_from,
            "notRechecked": mesh.not_rechecked(row, now), "refusedAnswer": mesh.refused_answer_of(row),
            "joinedWith": list(row.get("joinedWith") or []),  # issue #925: one answer answers every joined call
            **({"returnedFromTable": table} if table.get("state") == "returned" else {})}


def desk_findings(store, warnings, goal_path=None):
    import fleet_decisions_doctor as doctor
    goal, key = read_goal(goal_path or doctor.goal_path(), warnings)
    items = {}
    for item in goal.get(key, []):
        items.setdefault(item["id"], item)
    return doctor.scan(store, goal, key), items


def closed_on_desk(rows=None, warnings=None):
    """IDs whose store row is open but the desk already closed. A copy under another
    id that was closed with no answer hides nothing."""
    warnings = warnings if warnings is not None else set()
    store = rows if rows is not None else display_rows(warnings)
    findings, _ = desk_findings(store, warnings)
    return [item["id"] for item in findings["ghost"] if not item["blank"]]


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
        if item is desk and ghost and ghost["blank"]:
            continue
        if item.get("status") in doctor.CLOSED + ("tabled", "table-dropped"):
            if item is desk:
                return "is already closed on the desk"
            if item.get("status") in doctor.CLOSED:
                return "is already closed in the store"
    return None


def _listing(warnings, drawn, entry):
    """What ll, lc and lr list: entry(row, now, roster) per open call with its label (issue #1052), and the hidden ids.
    `drawn` collects the listed rows by id, for count_showing."""
    rows = display_rows(warnings)
    hide = set(closed_on_desk(rows, warnings))
    listed = [r for r in open_rows(rows) if r.get("id") not in hide]
    now, roster, labels = stale.utcnow(), _roster(), call_labels.labels(listed, rows)
    if drawn is not None:
        drawn.update({r["id"]: r for r in listed})
    return [dict(entry(r, now, roster), callLabel=labels[r["id"]]) for r in listed], sorted(hide)


def count_showing(entries, drawn):
    """Issue #1052: count a printed list as shown, when it was printed for the human. A list on a timer or --json never
    gets here."""
    if call_labels.reached_human():
        sys.stdout.flush()
        call_labels.record([drawn[e["id"]] for e in entries], typed=True)


def calls(warnings=None, drawn=None):
    return _listing(warnings if warnings is not None else set(), drawn, call_entry)


def _roster():
    """The roster once per listing, for call_topic's lane-repo inference (issue #859). {} when unreadable."""
    try:
        roster = mesh.load_roster()
    except (OSError, ValueError, RecursionError):
        return {}
    return roster if isinstance(roster, dict) else {}


def same_topic(entries, topic):
    """Issue #859: the entries whose topic is `topic` (case-insensitive), in their order."""
    want = mesh.clean_topic(topic).lower()
    return [e for e in entries if str(e.get("topic") or "").lower() == want]


def list_args(cmd, args, by=False):
    """The flags ll, lc and lr share: --json, --width N, --topic NAME (issue #859), and for lc --by subject|topic.
    -> (as_json, width, topic, by)."""
    as_json, width, topic, group_by, i = False, None, None, "subject", 0
    usage = "%s [--json] [--width N] [--topic NAME]%s" % (cmd, " [--by subject|topic]" if by else "")
    while i < len(args):
        if args[i] == "--json":
            as_json = True
            i += 1
        elif args[i] == "--width" and i + 1 < len(args):
            width = int(args[i + 1])
            i += 2
        elif args[i] == "--topic" and i + 1 < len(args):
            topic = mesh.clean_topic(args[i + 1])
            i += 2
        elif by and args[i] == "--by" and i + 1 < len(args) and args[i + 1] in ("subject", "topic"):
            group_by = args[i + 1]
            i += 2
        else:
            raise ValueError("%s: unknown or empty flag %s; usage: %s" % (cmd, args[i], usage))
    return as_json, width, topic, group_by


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
    if e.get("topic") and e.get("topicFrom") != "lane":  # a topic taken from the asker only repeats `by`
        parts.append("topic " + str(e["topic"]))
    if e.get("joinedWith"):
        parts.append(joined_mark(e))
    return _parts_wrap(parts, width)


def joined_mark(e):
    """`joined Q<m>` (issue #925): this call and the named ones take one answer, each asker under its own ID."""
    return "joined " + " ".join(str(cid) for cid in e.get("joinedWith") or [])


def _option_text(o):
    """The option as the human reads it: a trailing "|" left over from an inline split is dropped (display only)."""
    text = re.sub(r"(\s*\|)+\s*$", "", o["text"] or "").strip()
    mark = " (rec)" if o["rec"] and not REC_WORDS.search(text) else ""
    return text + mark


def _block(e, width):
    out = _wrap(call_labels.text(e["callLabel"]), width, "", INDENT) if e.get("callLabel") else []
    out += _header(e, width)
    out += _wrap("Version: " + e["pickVersion"], width, INDENT)
    if e.get("summary"):  # issue #996
        out += _wrap("In short: " + e["summary"], width, INDENT)
    out += _wrap(e["question"], width, INDENT)
    table = e.get("returnedFromTable")
    if table:
        for label, field in (("Returned from table", "reason"), ("Saved note", "note"), ("Next step", "next")):
            if table.get(field):
                out += _wrap(label + ": " + table[field], width, INDENT)
        import fleet_table

        for line in fleet_table.note_lines(table):
            out += _wrap(line, width, INDENT)
        if table.get("files"):
            out += _wrap("Files: " + ", ".join(table["files"]), width, INDENT)
    for line in mesh.recheck_notes(e):  # issue #1073
        out += _wrap(line, width, INDENT)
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


LC_DUE_SOON = 30 * 60  # issue #655: a call due to go stale within this many seconds shows "due Nm"
LC_QUESTION_MIN = 20  # issue #612: the question keeps at least this many columns before the markers are dropped


def _lc_id(cid):
    """How the desk takes an answer for a call: `Q1490` -> `1490` (the terse `1490a` form), any other id as is."""
    m = re.match(r"^Q(\d+)$", str(cid or ""))
    return m.group(1) if m else str(cid or "")


def lc_group_key(row):
    """Issue #655: the stable group id of a call. A pinned PR subject (it has a head) -> `pr:owner/repo#N`; an issue
    subject (#313, no head) -> `ticket:owner/repo#N`; else the original asker -> `lane:NAME`; else `solo:<id>`."""
    subject = row.get("subject") if isinstance(row.get("subject"), dict) else {}
    ref = subject.get("ref")
    if isinstance(ref, str) and ref.strip():
        return ("pr:" if subject.get("headSha") else "ticket:") + ref.strip(), ref.strip()
    askers = mesh.decision_askers(row)
    if askers:
        return "lane:" + askers[0], "lane " + askers[0]
    return "solo:" + str(row.get("id")), "call " + str(row.get("id"))


def lc_posts(row):
    """Issue #655: can answering this call post or change something outside the fleet? The pick path's own test
    (mesh.decision_irreversible -> fleet_stale.option_irreversible) on every option: an option's `irreversible` flag
    wins, then safe wording, then post verbs, then any option of a call with a pinned subject. True when any option
    would post, so no batch letter can post. A call with no options posts when its kind is external."""
    options = mesh.option_list(row)
    if not options:
        return stale.call_kind(row) == "external"
    return any(stale.option_irreversible(o, row) for o in options)


def lc_topic_key(e):
    """Issue #859: the group of a call when lc groups by topic: `topic:NAME` (lower case), titled `topic NAME`."""
    topic = str(e.get("topic") or "unknown")
    return "topic:" + topic.lower(), "topic " + topic


def lc_entry(e, row=None, now=None):
    """One `lc` call (issues #612, #655): id, age, STALE, the question, the rec with its text, plus what the grouped
    view needs: options, pickVersion, asker(s), group, groupTitle, dueAt, dueSoon, posts, unchecked, urgent, cheap;
    issue #947: recImpact (the rec option's impact sentence, or None) and recPosts (picking the rec posts or sends)."""
    rec = next((o for o in e["options"] if o["letter"] == e["rec"]), None) if e["rec"] else None
    rec_text = re.sub(r"\s+", " ", _option_text(dict(rec, rec=False))).strip() if rec else None
    row = row or {}
    group, title = lc_group_key(row) if row else ("solo:" + str(e["id"]), "call " + str(e["id"]))
    now = now or stale.utcnow()
    due = stale.parse_iso(e.get("dueAt"))
    left = (due - now).total_seconds() if due else None
    posts = lc_posts(row)
    unchecked = len(mesh.unchecked_claims(row)) if row else 0
    urgent = row.get("urgent") is True
    # issue #947: the rec option as stored (impact and the irreversible flag survive only there), for the info
    # pane's RECS line and its Take all, which leaves out a rec that posts or sends (the pick path's own test)
    raw = next((o for o in mesh.option_list(row) if o["letter"] == e["rec"]), None) if row and e["rec"] else None
    rec_posts = bool(rec and (stale.option_irreversible(raw or dict(rec), row or None) or (
        raw and raw.get("impact") and not isinstance(raw.get("irreversible"), bool)
        and stale.option_irreversible({"text": raw["impact"]}))))  # the impact saying it posts holds it too
    return {"id": e["id"], "age": e["age"], "stale": e["stale"], "summary": e.get("summary"),
            "question": e["question"], "rec": e["rec"],
            "recText": rec_text, "recImpact": (raw or {}).get("impact"), "recPosts": rec_posts, "asker": e.get("asker"), "askers": mesh.decision_askers(row) if row else [],
            "options": [{"letter": o["letter"], "text": o["text"], "downside": o.get("downside") or None}
                        for o in e["options"]],
            "pickVersion": e.get("pickVersion"), "group": group, "groupTitle": title, "dueAt": e.get("dueAt"),
            "dueSoon": bool(not e["stale"] and left is not None and 0 < left <= LC_DUE_SOON),
            "dueIn": stale.short_dur(left) if left is not None and left > 0 else None,
            "posts": posts, "unchecked": unchecked, "urgent": urgent,
            "topic": e.get("topic"), "topicFrom": e.get("topicFrom"), "joinedWith": e.get("joinedWith") or [],
            "cheap": bool(e["rec"] and not e["stale"] and not posts and not unchecked and not urgent)}


def lc_groups(rows, by="subject"):
    """Issue #655: the lc calls grouped by subject, groups ordered by their oldest call, calls in `ll` order inside.
    A group of one call folds into a last `other` group (its calls keep their own `group` key). Each group:
    {n, id, title, askers, calls, staleCount, cheap, batch, batchExpands}. `batch` answers every cheap call at once:
    `gNa` when all of them share the rec letter a, else `gNr` (each its own rec); null with fewer than two cheap
    calls. `batchExpands` is the same answer as ordinary picks (`1490a 1493b`), what the desk feeds the pick path."""
    if by == "topic":  # issue #859: one group per topic, a lone call keeps its own (no `other` fold)
        rows = [dict(r, group=lc_topic_key(r)[0], groupTitle=lc_topic_key(r)[1]) for r in rows]
    fold = by != "topic"
    by, order = {}, []
    for r in rows:
        if r["group"] not in by:
            by[r["group"]] = []
            order.append(r["group"])
        by[r["group"]].append(r)
    groups = [(key, by[key][0]["groupTitle"], by[key]) for key in order if len(by[key]) > 1 or not fold]
    others = [r for key in order if len(by[key]) == 1 for r in by[key]] if fold else []
    if others:
        groups.append(("other", "other", others))
    out = []
    for n, (key, title, calls) in enumerate(groups, 1):
        askers = []
        for c in calls:
            for a in c["askers"] or ([c["asker"]] if c["asker"] else []):
                if a not in askers:
                    askers.append(a)
        cheap = []
        for c in calls:  # issue #925: a joined call is answered with its partner, so a batch names only the first
            if c["cheap"] and not set(c.get("joinedWith") or []) & {x["id"] for x in cheap}:
                cheap.append(c)
        letters = {c["rec"] for c in cheap}
        batch = expands = None
        if len(cheap) >= 2:
            batch = "g%d%s" % (n, letters.pop() if len(letters) == 1 else "r")
            expands = " ".join(_lc_id(c["id"]) + c["rec"] for c in cheap)
        out.append({"n": n, "id": key, "title": title, "askers": askers, "calls": calls,
                    "staleCount": sum(1 for c in calls if c["stale"]), "cheap": [c["id"] for c in cheap],
                    "batch": batch, "batchExpands": expands})
    return out


def _lc_rec_mark(r):
    if r["rec"]:
        return "[%s]" % r["rec"]
    return "[--]" if r["options"] else "[??]"


LABEL_ROOM = 60  # issue #1052: columns a one-line list keeps for the call; with less, the label gets its own line


def _label_width(rows, width):
    """The label column of a one-line list, or 0 when the labels go on their own lines above the calls."""
    size = max((len(r["callLabel"]["short"]) for r in rows if r.get("callLabel")), default=0)
    return size if width - size >= LABEL_ROOM else 0


def _labelled(line, r, label_w, id_end, indent=""):
    """`line` with the call's label right after its ID (which ends at id_end), or on a line above it."""
    label = (r.get("callLabel") or {}).get("short")
    if not label:
        return [line]
    return [line[:id_end] + "  " + label.ljust(label_w) + line[id_end:]] if label_w else [indent + label, line]


def _lc_line(r, id_w, age_w, width):
    """`  Q1490   1h due 30m  <question…>  1 unchecked URGENT posts [a]`; id, age, STALE/due and the rec stay whole."""
    from fleet_decide_queue import clip, columns, plain
    mark = "STALE" if r["stale"] else ("due " + r["dueIn"]) if r["dueSoon"] else ""
    head = "  " + plain(r["id"]).ljust(id_w) + "  " + (r["age"] or "?").rjust(age_w) + " " + mark.ljust(7) + "  "
    tail = [_lc_rec_mark(r)]
    if r.get("joinedWith"):
        tail.insert(0, joined_mark(r))
    for flag, on in (("posts", r["posts"]), ("URGENT", r["urgent"]),
                     ("%d unchecked" % r["unchecked"], r["unchecked"])):
        if on and columns(head) + LC_QUESTION_MIN + 2 + columns(" ".join([flag] + tail)) <= width:
            tail.insert(0, flag)
    tail = " ".join(tail)
    question = plain(r["question"]) or "(no question)"
    room = width - columns(head) - 2 - columns(tail)
    if room < 2:
        return head + tail
    question = clip(question, room)
    return head + question + " " * (width - columns(head) - columns(question) - columns(tail)) + tail


def _lc_header(g, width):
    parts = ["g%d" % g["n"], g["title"], "%d call%s" % (len(g["calls"]), "" if len(g["calls"]) == 1 else "s")]
    if g["staleCount"]:
        parts.append("%d STALE" % g["staleCount"])
    lines = _parts_wrap(parts, width, sub="    ")
    by = "by " + (", ".join(g["askers"]) or "?")
    if len(lines[-1]) + 2 + len(by) <= width:
        lines[-1] += "  " + by
        return lines
    return lines + _wrap(by, width, indent="    ")


def render_lc(entries, width, hidden=(), by="subject"):
    """`fleet decisions lc` (issues #612, #655): the `ll` calls one line each, grouped by subject, each group under a
    header with its askers and followed by its batch line."""
    from fleet_decide_queue import columns, plain
    rows = entries if entries and "group" in entries[0] else [lc_entry(e) for e in entries]
    tail = ("%d more open in the store but already closed on the desk, left out (%s): fleet decisions doctor --apply"
            % (len(hidden), " ".join(hidden))) if hidden else ""
    if not rows:
        return "\n".join(_wrap("No open calls." + (" " + tail if tail else ""), width))
    id_w = max(columns(plain(r["id"])) for r in rows)
    age_w = max(columns(r["age"] or "?") for r in rows)
    groups = lc_groups(rows, by)
    label_w = _label_width(rows, width)
    room = width - (label_w + 2 if label_w else 0)
    out = []
    for g in groups:
        out += _lc_header(g, width)
        for r in g["calls"]:
            out += _labelled(_lc_line(r, id_w, age_w, room), r, label_w, 2 + id_w, "  ")
        if g["batch"]:
            out += _wrap("batch %d cheap: %s = %s" % (len(g["cheap"]), g["batch"], g["batchExpands"]), width,
                         indent="  ", sub="    ")
    stale_n = sum(1 for r in rows if r["stale"])
    out += _wrap("%d open call%s, %d group%s, oldest first%s. [a] = rec, posts = acts outside. Type ll for the full "
                 "text." % (len(rows), "" if len(rows) == 1 else "s", len(groups), "" if len(groups) == 1 else "s",
                            ("; %d STALE" % stale_n) if stale_n else ""), width)
    batches = [g["batch"] for g in groups if g["batch"]]
    if batches:
        out += _wrap("answer: ids with a letter (%s), or a batch line (%s) for every cheap call in a group." % (
            next(g["batchExpands"].split()[0] for g in groups if g["batch"]), " ".join(batches)), width)
    if tail:
        out += _wrap(tail, width)
    return "\n".join(out)


def lc_calls(warnings=None, drawn=None):
    """`calls()` for lc: the same entries and order, each with its store row's lc fields (issue #655)."""
    return _listing(warnings if warnings is not None else set(), drawn,
                    lambda r, now, roster: lc_entry(call_entry(r, now, roster), r, now))


def lc_json(entries=None, hidden=None, warnings=None, by="subject"):
    """The `lc --json` object (issue #655): {calls, groups, closedOnDesk[, warnings]}, from lc_calls() and
    lc_groups(). `lc --tui` reads it in process each refresh, so the pane and the JSON never drift."""
    warnings = warnings if warnings is not None else set()
    if entries is None:
        entries, hidden = lc_calls(warnings)
    groups = lc_groups(entries, by)
    result = {"calls": entries, "groups": [{k: g[k] for k in ("id", "title", "askers", "calls", "batch",
                                                              "batchExpands", "staleCount", "cheap")}
                                           for g in groups], "closedOnDesk": hidden or []}
    if warnings:
        result["warnings"] = sorted(warnings)
    return result


def main_lc(args):
    """lc [--json] [--width N] (issues #612, #655); lc --tui [--width N] [--interval SECS] (issue #655)"""
    if "--tui" in args:  # issue #655: the interactive grouped pane (lib/fleet_lc_tui.py)
        import fleet_lc_tui
        return fleet_lc_tui.main([a for a in args if a != "--tui"])
    as_json, width, topic, by = list_args("lc", args, by=True)
    warnings = set()
    drawn = {}
    entries, hidden = lc_calls(warnings, drawn)
    if topic:
        entries = same_topic(entries, topic)
    if as_json:
        print(json.dumps(lc_json(entries, hidden, warnings, by), indent=1))
    else:
        width = width or term_width()
        print(render_lc(entries, width, hidden, by))
        for warning in sorted(warnings):
            print("\n".join(_wrap(warning, width)))
        count_showing(entries, drawn)
    return 0


def lr_entry(e, row=None):
    """One `lr` call (issue #758): the rec the asker gave with its own text, and the desk side's rec where it differs.
    The card's rec (`cardRec`, what ll and lc show) is the asker's unless the PR action policy (#552) moved it: then
    `rec` is the policy's `askerRec` and `deskRec` the prefilled letter. `deskRec` is null when the two agree."""
    row = row or {}
    by = {o["letter"]: o for o in e["options"]}
    text = lambda letter: (re.sub(r"\s+", " ", _option_text(dict(by[letter], rec=False))).strip()  # noqa: E731
                           if letter in by else None)
    pol = row.get("policy") if isinstance(row.get("policy"), dict) else {}
    card = e["rec"]
    asker, desk = card, None
    if pol.get("letter") and pol["letter"] == card:
        mine = pol.get("askerRec")
        asker = mine if mine in by else None
        desk = card if card != asker else None
    return {"id": e["id"], "age": e["age"], "stale": e["stale"], "summary": e.get("summary"),
            "question": e["question"], "options": len(e["options"]), "rec": asker, "recText": text(asker) if asker else None,
            "deskRec": desk, "deskRecText": text(desk) if desk else None, "cardRec": card,
            "policyRow": pol.get("row") if desk else None, "pickVersion": e.get("pickVersion"),
            "topic": e.get("topic"), "topicFrom": e.get("topicFrom"), "joinedWith": e.get("joinedWith") or []}


def lr_calls(warnings=None, drawn=None):
    """`calls()` for lr: the same entries and order as ll (issue #758)."""
    return _listing(warnings if warnings is not None else set(), drawn,
                    lambda r, now, roster: lr_entry(call_entry(r, now, roster), r))


def _lr_line(r, id_w, age_w, width):
    """`Q910   1h        rec a: approve  DECIDE b: comment only`; id, age, STALE and the letters stay whole, the
    rec texts share what is left of the width and are clipped with an ellipsis."""
    from fleet_decide_queue import clip, columns, plain
    head = plain(r["id"]).ljust(id_w) + "  " + (r["age"] or "?").rjust(age_w) + " " + \
        ("STALE" if r["stale"] else "").ljust(5) + "  "
    if not r["options"]:
        parts = [["no options", None]]
    else:
        parts = [["rec %s: " % plain(r["rec"]), plain(r["recText"])] if r["rec"] else ["no rec", None]]
    if r.get("summary"):  # issue #996: what is asked, before what is recommended
        parts.insert(0, ["", plain(r["summary"])])
    if r["deskRec"]:
        parts.append(["DECIDE %s: " % plain(r["deskRec"]), plain(r["deskRecText"])])
    if r.get("joinedWith"):
        parts.append([plain(joined_mark(r)), None])
    room = width - columns(head) - sum(columns(p[0]) for p in parts) - 2 * (len(parts) - 1)
    texts = [p[1] for p in parts if p[1] is not None]
    if texts and room > 0:
        need = [columns(t) for t in texts]
        if sum(need) > room:  # share the room: a short text keeps what it needs, the longer ones split the rest
            share, left = [None] * len(need), room
            for i in sorted(range(len(need)), key=lambda k: need[k]):
                rest = sum(1 for x in share if x is None)
                share[i] = max(1, min(need[i], left // rest))
                left -= share[i]
            texts = [clip(t, s) for t, s in zip(texts, share)]
    elif texts:
        texts = [clip(t, 1) for t in texts]
    it = iter(texts)
    body = "  ".join(p[0] + (next(it) if p[1] is not None else "") for p in parts)
    line = (head + body).rstrip()
    return clip(line, width) if columns(line) > width else line


def render_lr(entries, width, hidden=()):
    """`fleet decisions lr` (issue #758): every open call one line each, oldest first, with its rec and the rec's text,
    and the desk side's rec where it differs."""
    from fleet_decide_queue import columns, plain
    tail = ("%d more open in the store but already closed on the desk, left out (%s): fleet decisions doctor --apply"
            % (len(hidden), " ".join(hidden))) if hidden else ""
    if not entries:
        return "\n".join(_wrap("No open calls." + (" " + tail if tail else ""), width))
    id_w = max(columns(plain(r["id"])) for r in entries)
    age_w = max(columns(r["age"] or "?") for r in entries)
    label_w = _label_width(entries, width)
    room = width - (label_w + 2 if label_w else 0)
    out = [line for r in entries for line in _labelled(_lr_line(r, id_w, age_w, room), r, label_w, id_w)]
    stale_n = sum(1 for r in entries if r["stale"])
    desk = any(r["deskRec"] for r in entries)
    out += _wrap("%d open call%s, oldest first%s. rec = the asker's rec%s. Type ll for the full text."
                 % (len(entries), "" if len(entries) == 1 else "s", ("; %d STALE" % stale_n) if stale_n else "",
                    ", DECIDE = the rec the PR action policy prefilled where it differs" if desk else ""), width)
    if tail:
        out += _wrap(tail, width)
    return "\n".join(out)


def main_lr(args):
    """lr [--json] [--width N] [--topic NAME] (issues #758, #859)"""
    as_json, width, topic, _ = list_args("lr", args)
    warnings = set()
    drawn = {}
    entries, hidden = lr_calls(warnings, drawn)
    if topic:
        entries = same_topic(entries, topic)
    if as_json:
        result = {"calls": entries, "closedOnDesk": hidden}
        if warnings:
            result["warnings"] = sorted(warnings)
        print(json.dumps(result, indent=1))
    else:
        width = width or term_width()
        print(render_lr(entries, width, hidden))
        for warning in sorted(warnings):
            print("\n".join(_wrap(warning, width)))
        count_showing(entries, drawn)
    return 0


def term_width():
    """$COLUMNS, else the terminal, else (run from an agent's Bash tool, no tty) the tmux pane's width, else 100."""
    if os.environ.get("COLUMNS", "").isdigit():
        return max(40, int(os.environ["COLUMNS"]))
    size = shutil.get_terminal_size((0, 0)).columns
    if not size and os.environ.get("TMUX_PANE"):
        import subprocess
        try:
            # issue #680: a fleet with its own socket gives lanes a decoy $TMUX, so name the server with -L
            sock = os.environ.get("FLEET_TMUX_SOCKET", "")
            argv = ["tmux"] + (["-L", sock] if sock else [])
            argv += ["display", "-p", "-t", os.environ["TMUX_PANE"], "#{pane_width}"]
            p = subprocess.run(argv, capture_output=True, text=True, timeout=3)
            size = int(p.stdout.strip() or 0)
        except (OSError, ValueError, subprocess.SubprocessError):
            size = 0
    return max(40, size or 100)


def main(args):
    """ll [--json] [--width N] [--topic NAME] (issue #859)"""
    if len(args) == 3 and args[0] == "--desk-closed":
        reason = desk_closed_reason(*args[1:])
        if reason:
            print(reason)
            return 0
        return 1
    as_json, width, topic, _ = list_args("ll", args)
    warnings = set()
    drawn = {}
    entries, hidden = calls(warnings, drawn)
    if topic:
        entries = same_topic(entries, topic)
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
        count_showing(entries, drawn)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
