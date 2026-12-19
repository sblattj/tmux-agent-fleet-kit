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
  call   the call card of lib/fleet_ui_calls.py plus status, answer, answeredAt, live and version, each option with
         the command that picks it (`fleet decisions pick Qn x`) and the short answer typed in DECIDE (`nx`). A call
         sits in the stream at the time it was opened. version is what `pick --version` checks; null once the call is
         not open (live false), so an answered card has nothing to answer with.

Every card has id, type and at. Ids are stable across reads: a text block that splits into parts gives
"<block id>/<n>". The cursor is "<sessionId>:<byte offset>:<read time>"; a read with after=<cursor> returns only
cards from lines appended since and calls opened since, plus `patches`: the call cards opened before the cursor
whose state changed since. A client upserts call cards and patches by id (a patch for an id it lacks is inserted):
an --after read looks OVERLAP_S back for calls, so one may come again. A read that finds nothing keeps the read time.

A read with no cursor holds the newest `limit` cards, read from the end of the file, and `older`: the cursor of the
page before it, for before=<older>, or null at the start of the session. A page starts at a whole transcript record, so
it can hold a few cards more than `limit`. A cursor of another session, or of a file that shrank, gives the newest page
with reset true. Claude Code compacts into the same file, so a compaction keeps every cursor good.

The call store and the roster are parsed again only when their file changed. Read-only; Python 3.9+ stdlib only.
"""
import argparse
import datetime
import json
import os
import re
import sys
import threading
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh  # noqa: E402
import fleet_ui_calls  # noqa: E402
import fleet_ui_transcript as tr  # noqa: E402

# User text a person did not type, beyond the transcript module's own notices.
EXTRA_NOTICES = ("Another Claude session sent a message:", "<cross-session-message", "<pasted_content",
                 "[sent ", "<fleet-")
CHART_INFO = "fleet-chart"
# Seconds an --after read looks back past its cursor for calls: a row stamped just before it is written (a desk
# merge, a slow writer) still arrives. Call cards and patches are upserts by id, so a repeat is harmless.
OVERLAP_S = 30
CHUNK = 256 * 1024         # bytes, the first step of a read from the end of the transcript (doubles per step)
PAGE_BYTES = 16 * 1024 * 1024  # a page of a transcript with little chat stops after this much, once it has a card
SOURCE_TTL = 5.0           # seconds the session's file path is remembered between polls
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


def _iso(t):
    """Epoch seconds as an ISO time that _ts reads back to the same microsecond."""
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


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


def _queued(rec):
    """The user record behind words typed while the desk was mid-turn, or None. Claude Code saves those as a
    queued_command attachment, never as a user record; a queued notice or peer message has another origin."""
    a = rec.get("attachment")
    if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("isMeta"):
        return None
    origin = a.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        return None
    return dict(rec, type="user", message={"role": "user", "content": a.get("prompt")})


def record_cards(rec):
    """The cards of one transcript record: user words and desk text, split into parts."""
    if rec.get("type") == "attachment":
        rec = _queued(rec) or rec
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


def _record(raw):
    """The record on one raw line, or None for a blank, torn or foreign line."""
    if not raw.strip():
        return None
    try:
        rec = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _records(lines):
    for _, raw in lines:
        rec = _record(raw)
        if rec is not None:
            yield rec


def _lines_back(path, end):
    """(start offset, raw line) of every whole line before byte `end`, newest first, read in growing chunks so a caller
    that stops early never reads the rest. `end` must be a line start."""
    with open(path, "rb") as f:
        pos, step, carry = end, CHUNK, b""
        while pos > 0:
            at = max(0, pos - step)
            f.seek(at)
            data = f.read(pos - at) + carry
            pos, step = at, step * 2
            cut = 0 if pos == 0 else data.find(b"\n") + 1
            if pos and not cut:  # one line longer than the chunk: read further back
                carry = data
                continue
            carry, stop = data[:cut], len(data)
            while stop > cut:
                start = data.rfind(b"\n", cut, stop - 1) + 1 or cut
                yield pos + start, data[start:stop].rstrip(b"\n")
                stop = start


def _whole_end(path):
    """The offset just past the last newline: a last line still being written is left for a later read."""
    with open(path, "rb") as f:
        pos = f.seek(0, 2)
        while pos > 0:
            at = max(0, pos - CHUNK)
            f.seek(at)
            nl = f.read(pos - at).rfind(b"\n")
            if nl >= 0:
                return at + nl + 1
            pos = at
    return 0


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
                 "version": fleet_mesh.decision_version(row) if status == "open" else None,
                 "answer": row.get("answer"), "answeredAt": row.get("answeredAt")})
    return card


_cache, _cache_lock = {}, threading.Lock()


def _by_stat(path, load):
    """load(), remembered until the file at `path` changes. The stat comes first, so a write during the load only
    costs one more load. Callers never change what they get."""
    try:
        st = os.stat(path)
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return load()
    with _cache_lock:
        hit = _cache.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    value = load()
    with _cache_lock:
        _cache[path] = (sig, value)
    return value


def _call_rows(ctx):
    """[(opened, changed, row)] of every call, times in epoch seconds; the last row of an id wins."""
    path = ctx.path("decisions.jsonl")

    def load():
        latest = {}
        for r in ctx.mesh.decisions(path=path, repair=False):
            if isinstance(r, dict) and r.get("id"):
                latest[r["id"]] = r
        return [(_ts(r.get("at")), changed_at(r), r) for r in latest.values()]
    try:
        return _by_stat(path, load)
    except (OSError, ValueError):
        return []


# ---------------------------------------------------------------- the desk and its transcript

def desk_entry(ctx):
    """(name, roster row) of the desk in the decide slot; the row is {} when the roster has none."""
    def load():
        name = fleet_ui_calls.decide_desk(ctx)
        entry = tr._roster(ctx).get(name)
        return name, entry if isinstance(entry, dict) else {}
    return _by_stat(ctx.path("roster.json"), load)


_sources = {}


def _source(ctx, desk, entry):
    """(path, sessionId) of the desk's transcript as the transcript route finds it (tr.find_source): the roster's
    session first, so a restarted desk moves to its new session on the next read. Remembered for SOURCE_TTL."""
    sid = entry.get("session_id")
    if (entry.get("cli") or "claude") != "claude":
        return None, sid  # no Claude transcript to look for, and the search by name reads every one there is
    key = (ctx.projects, desk, sid)
    hit = _sources.get(key)
    if hit and time.monotonic() - hit[1] < SOURCE_TTL and os.path.exists(hit[0][0]):
        return hit[0]
    found = tr.find_source(ctx, desk, sid)
    if found[0]:
        _sources.clear()  # one desk: an old session's path is of no more use
        _sources[key] = (found, time.monotonic())
    return found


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


def _page(path, sid, rows, end, limit, until, inclusive):
    """(cards, older) of the page that ends at byte `end`: at least the newest `limit` cards there, calls opened from
    the page's first words up to `until` included."""
    talk, count, scanned = [], 0, end
    for start, raw in _lines_back(path, end):
        rec = _record(raw)
        cards = record_cards(rec) if rec else []
        scanned = start
        if cards:
            talk.append((start, cards))
            count += len(cards)
        if count >= limit or (count and end - start >= PAGE_BYTES):
            break
    talk = [(start, c) for start, cards in reversed(talk) for c in cards]
    if not talk:
        return [], None
    offsets = {c["id"]: start for start, c in talk}
    first = min((t for t in (_ts(c["at"]) for _, c in talk) if t is not None), default=None)
    calls = [call_card(r) for opened, _, r in rows if opened is not None and first is not None
             and first <= opened and (opened <= until if inclusive else opened < until)]
    merged = _sorted([c for _, c in talk] + calls)
    if len(merged) > limit:  # keep the newest, then widen to whole records and whole seconds so no page loses a card
        kept = merged[-limit:]
        cut = min([offsets[c["id"]] for c in kept if c["type"] != "call"] or [end])
        since = min([t for t in [_ts(c["at"]) for c in kept]
                     + [_ts(c["at"]) for start, c in talk if start >= cut] if t is not None] or [first])
        merged = [c for c in merged if (_ts(c["at"]) >= since if c["type"] == "call" else offsets[c["id"]] >= cut)]
    else:
        cut, since = talk[0][0], first
    if scanned == 0 and cut == talk[0][0] or since is None:
        return merged, None
    return merged, "%s:%d:%s" % (sid, cut, _iso(since))


def chat(ctx, after=None, limit=200, now=None, before=None, max_lag=None):
    """{decide, sessionId, source, cursor, older, reset, cards, patches}. before wins over after. With max_lag, a cursor
    more than that many bytes behind gives the newest page with reset true instead of everything since."""
    now = now or _now_iso()
    now_t = _ts(now)
    desk, entry = desk_entry(ctx)
    path, sid = _source(ctx, desk, entry)
    asked = before or after
    body = {"decide": desk, "sessionId": sid, "source": "claude" if path else None, "cursor": None, "older": None,
            "reset": False, "cards": [], "patches": []}
    if not path:
        return dict(body, reset=bool(asked))
    cur = _parse_after(asked) if asked else None
    size = os.path.getsize(path)
    good = (cur is not None and cur[0] == sid and cur[1] <= size and tr._at_line_start(path, cur[1])
            and (before or max_lag is None or size - cur[1] <= max_lag))
    rows = _call_rows(ctx)
    if good and before:
        cards, older = _page(path, sid, rows, cur[1], limit, cur[2], False)
        return dict(body, cards=cards, older=older)
    if good:
        lines, _ = tr.read_lines(path, cur[1])
        end = lines[-1][0] if lines else cur[1]
        cards = [c for r in _records(lines) for c in record_cards(r)]
        since = cur[2] - OVERLAP_S
        calls, patches = [], []
        for opened, changed, row in rows:
            if opened is None:
                continue
            if since < opened <= now_t:
                calls.append(call_card(row))
            elif opened <= since and changed is not None and since < changed <= now_t:
                patches.append(call_card(row))
        read = now if cards or calls or patches else asked.split(":", 2)[2]
        return dict(body, cursor="%s:%d:%s" % (sid, end, read), cards=_sorted(cards + calls),
                    patches=sorted(patches, key=lambda c: c.get("at") or ""))
    end = _whole_end(path)
    cards, older = _page(path, sid, rows, end, limit, now_t, True)
    return dict(body, cursor="%s:%d:%s" % (sid, end, now), older=older, reset=bool(asked), cards=cards)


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
    p.add_argument("--before")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--follow", action="store_true")
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--polls", type=int, default=0)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 2
    if a.before and (a.after or a.follow):
        print("fleet decisions chat: --before goes with neither --after nor --follow", file=sys.stderr)
        return 2
    import fleet_ui_api
    ctx = fleet_ui_api.Ctx()
    limit = max(1, min(1000, a.limit))
    if not a.follow:
        body = chat(ctx, after=a.after, limit=limit, before=a.before)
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
