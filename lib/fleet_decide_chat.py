#!/usr/bin/env python3
"""`fleet decisions chat`: the decisions desk's chat as cards a UI renders (issue #956).

Reads the DECIDE desk's Claude transcript (found the way GET /api/v1/lanes/<name>/transcript finds it,
lib/fleet_ui_transcript.py) and the calls in decisions.jsonl, and returns one ordered list of cards:

  text   {role: user|assistant, text}  a person's typed words or a desk message. Notices (mesh pointers, hook output,
         system reminders, pasted content, cross-session messages) are never human bubbles; tool calls and thinking
         are left out.
  table  {columns, align, rows}        a markdown table in a desk message, split out of the text around it.
  chart  {kind: bar, title, unit, bars: [{label, value}]}  a fenced ```fleet-chart block of JSON in a desk message.
         Tokens or counts only: a money unit, or JSON that is not a chart, stays text.
  call   the call card of lib/fleet_ui_calls.py plus status, answer, answeredAt and live, each option with the
         command that picks it (`fleet decisions pick Qn x`) and the short answer typed in DECIDE (`nx`). A call sits
         in the stream at the time it was opened.

Every card has id, type and at. Ids are stable across reads: a text block that splits into parts gives
"<block id>/<n>". The cursor is "<sessionId>:<byte offset>:<read time>"; a read with after=<cursor> returns only
cards from lines appended since and calls opened since, plus `patches`: the call cards opened before the cursor
whose state changed since. A client upserts call cards and patches by id (a patch for an id it lacks is inserted):
an --after read looks OVERLAP_S back for calls, so one may come again. Read-only; Python 3.9+ stdlib only.
"""
import argparse
import datetime
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_ui_calls  # noqa: E402
import fleet_ui_transcript as tr  # noqa: E402

# User text a person did not type, beyond the transcript module's own notices.
EXTRA_NOTICES = ("Another Claude session sent a message:", "<cross-session-message", "<pasted_content",
                 "[sent ", "<fleet-")
CHART_INFO = "fleet-chart"
# Seconds an --after read looks back past its cursor for calls: a row stamped just before it is written (a desk
# merge, a slow writer) still arrives. Call cards and patches are upserts by id, so a repeat is harmless.
OVERLAP_S = 30
MONEY = re.compile(r"[$\u20ac\u00a3\u00a5]|\b(usd|eur|gbp|dollars?|cents?)\b", re.I)
FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*([^`\s]*)")
SEP_CELL = re.compile(r"^\s*(:?)-{1,}(:?)\s*$")


# ---------------------------------------------------------------- time

def _ts(s):
    """Epoch seconds from an ISO time ('...Z', with or without fractions), or None."""
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- text -> parts

def _cells(line):
    """A table row's cells: outer pipes dropped, split on unescaped pipes, `\\|` kept as a pipe."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    out, cur, i = [], [], 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if s[i] == "|":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(s[i])
        i += 1
    out.append("".join(cur).strip())
    return out


def _separator(line, n):
    """The column alignments when `line` is a table separator row for n columns, else None."""
    if "-" not in line or "|" not in line and n > 1:
        return None
    cells = _cells(line)
    if len(cells) != n:
        return None
    align = []
    for c in cells:
        m = SEP_CELL.match(c)
        if not m:
            return None
        left, right = bool(m.group(1)), bool(m.group(2))
        align.append("center" if left and right else "right" if right else "left" if left else None)
    return align


def _chart(body):
    """A chart card's fields from a fleet-chart block's JSON, or None when it is not a valid token or count chart."""
    try:
        d = json.loads(body)
    except ValueError:
        return None
    if not isinstance(d, dict) or not isinstance(d.get("bars"), list) or not d["bars"]:
        return None
    title, unit = d.get("title"), d.get("unit")
    if title is not None and not isinstance(title, str) or unit is not None and not isinstance(unit, str):
        return None
    bars = []
    for b in d["bars"]:
        if not isinstance(b, dict) or not isinstance(b.get("label"), str):
            return None
        v = b.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        bars.append({"label": b["label"], "value": v})
    words = " ".join([title or "", unit or ""] + [b["label"] for b in bars])
    if MONEY.search(words):
        return None  # tokens only, never money
    return {"kind": "bar", "title": title, "unit": unit, "bars": bars}


def split_parts(text):
    """[(type, fields)] for one desk text block: text, table and chart parts in order."""
    lines = text.split("\n")
    parts, buf = [], []

    def flush():
        t = "\n".join(buf).strip("\n")
        if t.strip():
            parts.append(("text", {"text": t.strip()}))
        del buf[:]

    i = 0
    while i < len(lines):
        ln = lines[i]
        m = FENCE.match(ln)
        if m:
            mark = m.group(1)
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith(mark):
                j += 1
            block = lines[i:j + 1]
            chart = _chart("\n".join(lines[i + 1:j])) if m.group(2) == CHART_INFO and j < len(lines) else None
            if chart:
                flush()
                parts.append(("chart", chart))
            else:
                buf.extend(block)
            i = j + 1
            continue
        if "|" in ln and i + 1 < len(lines):
            head = _cells(ln)
            align = _separator(lines[i + 1], len(head)) if len(head) > 1 or ln.strip().startswith("|") else None
            if align is not None:
                rows, j = [], i + 2
                while j < len(lines) and "|" in lines[j] and lines[j].strip():
                    row = _cells(lines[j])
                    rows.append((row + [""] * len(head))[:len(head)])
                    j += 1
                flush()
                parts.append(("table", {"columns": head, "align": align, "rows": rows}))
                i = j
                continue
        buf.append(ln)
        i += 1
    flush()
    return parts


# ---------------------------------------------------------------- transcript -> cards

def _notice(rec, text):
    return tr.is_notice(rec, text) or text.lstrip().startswith(EXTRA_NOTICES)


def record_cards(rec):
    """The cards of one transcript record: user words and desk text, split into parts."""
    if rec.get("type") not in ("user", "assistant") or rec.get("isSidechain"):
        return []
    out = []
    for m in tr.record_messages(rec)[0]:
        if m["kind"] != "text":
            continue
        if m["role"] == "user":
            if _notice(rec, m["text"]):
                continue
            out.append({"id": m["id"], "type": "text", "at": m["at"], "role": "user", "text": m["text"].strip()})
            continue
        parts = split_parts(m["text"])
        for n, (kind, fields) in enumerate(parts):
            card = {"id": m["id"] if len(parts) == 1 else "%s/%d" % (m["id"], n), "type": kind, "at": m["at"]}
            if kind == "text":
                card["role"] = "assistant"
            card.update(fields)
            if m.get("truncated"):
                card["truncated"] = True
            out.append(card)
    return out


def _records(lines):
    for off, raw in lines:
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(rec, dict):
            yield rec


# ---------------------------------------------------------------- calls

CHANGE_KEYS = ("answeredAt", "refreshedAt", "factsRefreshedAt", "overtakenAt", "migratedAt")


def changed_at(row):
    """When the call last changed state (its open time when nothing since), epoch seconds."""
    times = [_ts(row.get("at"))] + [_ts(row.get(k)) for k in CHANGE_KEYS]
    revs = row.get("revisions")
    if isinstance(revs, list):
        times += [_ts(r.get("at")) for r in revs if isinstance(r, dict)]
    times = [t for t in times if t is not None]
    return max(times) if times else None


def call_card(row):
    card = fleet_ui_calls._card(row)
    cid = card["id"]
    for o in card["options"]:
        o["pick"] = "fleet decisions pick %s %s" % (cid, o["letter"])
        o["typed"] = "%s%s" % (card["num"], o["letter"])
    status = row.get("status") or "open"
    card.update({"type": "call", "call": cid, "status": status, "live": status == "open",
                 "answer": row.get("answer"), "answeredAt": row.get("answeredAt")})
    return card


def _call_rows(ctx):
    try:
        rows = ctx.mesh.decisions(path=ctx.path("decisions.jsonl"))
    except (OSError, ValueError):
        return []
    latest = {}
    for r in rows:
        if isinstance(r, dict) and r.get("id"):
            latest[r["id"]] = r
    return list(latest.values())


# ---------------------------------------------------------------- the page

def _parse_after(after):
    """(sessionId, offset, read time epoch) from a cursor, or None."""
    if not isinstance(after, str):
        return None
    bits = after.split(":", 2)
    if len(bits) != 3:
        return None
    try:
        off = int(bits[1])
    except ValueError:
        return None
    t = _ts(bits[2])
    return (bits[0], off, t) if off >= 0 and t is not None else None


def _sorted(cards):
    """Cards in time order; equal or missing times keep their read order."""
    keyed = [(_ts(c.get("at")), i, c) for i, c in enumerate(cards)]
    last = None
    out = []
    for t, i, c in keyed:
        last = t if t is not None else last
        out.append(((last if last is not None else 0), i, c))
    return [c for _, _, c in sorted(out, key=lambda x: (x[0], x[1]))]


def chat(ctx, after=None, limit=200, now=None):
    """{decide, sessionId, source, cursor, reset, cards, patches}."""
    now = now or _now_iso()
    now_t = _ts(now)
    desk = fleet_ui_calls.decide_desk(ctx)
    entry = tr._roster(ctx).get(desk)
    sid = entry.get("session_id") if isinstance(entry, dict) else None
    path, sid = tr.find_source(ctx, desk, sid)
    if not path:
        return {"decide": desk, "sessionId": sid, "source": None, "cursor": None, "reset": bool(after),
                "cards": [], "patches": []}
    cur = _parse_after(after) if after else None
    reset = bool(after) and (cur is None or cur[0] != sid or cur[1] > os.path.getsize(path)
                             or not tr._at_line_start(path, cur[1]))
    rows = _call_rows(ctx)
    if after and not reset:
        lines, _ = tr.read_lines(path, cur[1])
        end = lines[-1][0] if lines else cur[1]
        cards = [c for r in _records(lines) for c in record_cards(r)]
        since = cur[2] - OVERLAP_S
        calls, patches = [], []
        for row in rows:
            opened, changed = _ts(row.get("at")), changed_at(row)
            if opened is not None and since < opened <= now_t:
                calls.append(call_card(row))
            elif opened is not None and opened <= since and changed is not None and since < changed <= now_t:
                patches.append(call_card(row))
        cards = _sorted(cards + calls)
    else:
        lines, _ = tr.read_lines(path, 0)
        end = lines[-1][0] if lines else 0
        talk = [c for r in _records(lines) for c in record_cards(r)][-limit:]
        start = _ts(talk[0]["at"]) if talk else None
        calls = [call_card(r) for r in rows
                 if _ts(r.get("at")) is not None and start is not None and start <= _ts(r["at"]) <= now_t]
        cards = _sorted(talk + calls)[-limit:]
        patches = []
    return {"decide": desk, "sessionId": sid, "source": "claude", "cursor": "%s:%d:%s" % (sid, end, now),
            "reset": reset, "cards": cards, "patches": sorted(patches, key=lambda c: c.get("at") or "")}


# ---------------------------------------------------------------- CLI

def _clock(at):
    t = _ts(at)
    return time.strftime("%H:%M", time.localtime(t)) if t is not None else "--:--"


def plain(card, desk):
    """One card as plain lines for a terminal."""
    k = card["type"]
    if k == "text":
        who = "you" if card["role"] == "user" else desk
        return "%s %s: %s" % (_clock(card.get("at")), who, card["text"])
    if k == "table":
        rows = [card["columns"]] + card["rows"]
        return "%s table\n%s" % (_clock(card.get("at")), "\n".join("  " + " | ".join(r) for r in rows))
    if k == "chart":
        bars = ", ".join("%s %s" % (b["label"], b["value"]) for b in card["bars"])
        unit = " (%s)" % card["unit"] if card.get("unit") else ""
        return "%s chart %s%s: %s" % (_clock(card.get("at")), card.get("title") or "", unit, bars)
    if k == "call":
        opts = "; ".join("%s%s: %s" % (o["letter"], " (rec)" if o["rec"] else "", o["text"]) for o in card["options"])
        state = card["status"] if card["live"] else "%s %s" % (card["status"], card.get("answer") or "")
        return "%s %s %s from %s: %s / %s" % (_clock(card.get("at")), card["id"], state.strip(), card.get("from"),
                                              card["question"], opts)
    return json.dumps(card)


def main(argv):
    p = argparse.ArgumentParser(prog="fleet decisions chat", add_help=False)
    p.add_argument("--json", action="store_true")
    p.add_argument("--after")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--follow", action="store_true")
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--polls", type=int, default=0)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 2
    import fleet_ui_api
    ctx = fleet_ui_api.Ctx()
    limit = max(1, min(1000, a.limit))
    if not a.follow:
        body = chat(ctx, after=a.after, limit=limit)
        if a.json:
            print(json.dumps(body))
        else:
            for c in body["cards"] + body["patches"]:
                print(plain(c, body["decide"]))
        return 0
    cursor, n, sent = a.after, 0, {}
    try:
        while True:
            body = chat(ctx, after=cursor, limit=limit)
            if body["reset"]:
                sent = {}
            for c, patch in [(c, False) for c in body["cards"]] + [(c, True) for c in body["patches"]]:
                sig = json.dumps({k: v for k, v in c.items() if k != "ageText"}, sort_keys=True)  # ages tick
                if c["type"] == "call" and sent.get(c["id"]) == sig:
                    continue  # the overlap read it again unchanged
                if c["type"] == "call":
                    sent[c["id"]] = sig
                print(json.dumps(dict(c, patch=True) if patch else c))
            print(json.dumps({"type": "cursor", "cursor": body["cursor"], "reset": body["reset"]}))
            sys.stdout.flush()
            cursor = body["cursor"] or cursor
            n += 1
            if a.polls and n >= a.polls:
                return 0
            time.sleep(max(0.2, a.interval))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
