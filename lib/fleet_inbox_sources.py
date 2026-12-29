"""INBOX source lists (issue #402): a SUGGESTED list of what INBOX could read, and an ACCEPTED list that only the human
writes. `fleet inbox poll` reads accepted sources and conversations only. WATCH's repo lists (#166) are the model.

  fleet inbox sources suggested [--refresh] [--json]   what INBOX could read (--refresh: run the list commands now)
  fleet inbox sources accepted [--json]                what INBOX does read, and the open ask
  fleet inbox sources accept SOURCE [ID... | --all]    the human accepts a source, or conversations of one
  fleet inbox sources drop SOURCE [ID...]              the human drops conversations, or the whole source
  fleet inbox sources ask                              one pass now: apply an answered call, or open one

accept and drop refuse every FLEET_ROLE, DECIDE included: the human's answer to the call, or their own shell, is the
only way in. A source without a list_cmd is accepted or left out whole. A source with one (inbox.toml: argv, no shell)
is accepted per conversation; list_cmd prints JSONL {"id", "label", "count", "last"}, only id required, and any other
key is thrown away, so no message text is ever stored.

The row with id "new-senders" stands for conversations that start later. Once accepted, the poll also lets through an
item marked "via": "new-senders", unless its thread is declined. Declined: what the human dropped, and what was listed
but not accepted when new-senders was accepted.

A source with a list_cmd reads every chat (watch = "all", issues #670 and #1070) or per conversation as above. Read
whole, it needs no accept step: a dropped conversation is muted (declined) and stays out, and nothing is offered in a
call for it. Its cmd gets "watch": "all" and "allSince" (when this fleet first saw the mode on, kept in
watch-all.json) in the handed file, so the first poll does not replay old messages. Which one applies: the source's
watch line in inbox.toml, else what accepted.json says for this setup ("chats"). A new setup (no accepted.json, no
sources log, nothing seen) is written with "chats": "all". An older one has no "chats", stays per conversation, and is
asked once whether to read them all; the answer is kept there.

A conversation missing from the list is never proposed for removal and stays read.

Upgrade: with no accepted.json and no sources-log.jsonl yet, the sources in inbox.toml that have no list_cmd start out
accepted. A source added later is a suggestion until the human accepts it.

State, all 0600 in $FLEET_STATE/inbox-poll/:
  suggested.json     {"sources": {NAME: {"at", "rows": [{"id", "label", "count", "last"}]}}}; a list_cmd runs again
                     after 24 h. A failed one keeps the last good list.
  accepted.json      {"sources": {NAME: at}, "conversations": {NAME: {ID: {"at", "label"}}}, "declined": {NAME: [ID]},
                     "chats"?: "all"|"accepted", "at", "by"}. One that can't be read stops the poll: nothing is read on
                     a guess.
  sources-ask.json   {"pending": {"callId", "at", "rows", "unseen"}, "settled": [key], "unseen": {key: last},
                     "chatsAsked", "lastCallId", "lastOutcome"}. pending has "kind": "chats" for the read-them-all
                     call. settled: the human saw the row or named it, never asked again.
                     unseen: no call showed it, so it is asked once its "last" moves.
  watch-all.json     {NAME: at}: when each source read whole was first seen in that mode; gone once it is off.
  watch-all-seen.json {NAME: at}: its cmd has printed a chat nobody accepted, so it honors "watch".
  sources-log.jsonl  one row per change: {"at", "by", "how": "upgrade"|"cli"|"call", "source", "added", "dropped",
                     "callId"?, "answer"?}
"""
import argparse
import contextlib
import fcntl
import glob
import json
import os
import re
import shlex
import sys
import tempfile
import threading
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_inbox as I  # noqa: E402  (config, run_source, state dir)
import fleet_watch_active as A  # noqa: E402  (private writes, clock)

NEW = "new-senders"
REFRESH_HOURS = 24
SHOWN = 20  # conversations one call offers; "accept all" never takes one the human did not see
DOWNSIDE = "lets in messages from people you never picked"
_NUM = r"[+-]?\d{1,3}"
_PICK = re.compile(r"^(?:\(?b\)?\s*:?\s*)?(?:pick\s*:?\s*)?(%s(?:(?:\s*,\s*|\s+)(?:and\s+)?%s)*)$" % (_NUM, _NUM), re.I)
_ZONED = re.compile(r"(?:Z|[+-]\d\d:?\d\d)$")
_SECONDS = re.compile(r"\d\d:\d\d:\d\d")
_ALL = re.compile(r"^(?:\(?a\)?\s*:?\s*)?accept all\.?$", re.I)  # the option's name typed, not its letter
_READ_ALL = re.compile(r"^(?:\(?a\)?\s*:?\s*)?(?:yes|read (?:them )?all)\.?$", re.I)  # the same for read them all


class ListError(Exception):
    pass


def paths():
    d = I.state_dir()
    return {"dir": d, "suggested": os.path.join(d, "suggested.json"), "accepted": os.path.join(d, "accepted.json"),
            "ask": os.path.join(d, "sources-ask.json"), "log": os.path.join(d, "sources-log.jsonl"),
            "all": os.path.join(d, "watch-all.json"), "read": os.path.join(d, "watch-read.json"), "proof": os.path.join(d, "watch-all-seen.json")}


def watches_all(doc, src):
    """This list_cmd source is read whole, but for the muted chats. Its watch line decides; with none, the setup does."""
    if not src.get("list_cmd"):
        return False
    return (src.get("watch") or doc.get("chats")) == "all"


def _stamps(key):
    d = A._read_json(paths()[key])
    return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(d, dict) else {}


def stamp_all(cfg, doc):
    """Record when each source read whole was first seen in that mode, and forget the ones that left it. Call it
    under locked(). Returns {NAME: at}."""
    have, read = _stamps("all"), _stamps("read")
    # with new-senders accepted its strangers were being read already, so nothing since its last good read is lost
    want = {n: have.get(n) or read_floor(doc, n, read) or _now() for n, src in cfg.items() if watches_all(doc, src)}
    if want != have:
        A._write_private(paths()["all"], want)
    proof = _stamps("proof")
    if set(proof) - set(want):
        A._write_private(paths()["proof"], {n: v for n, v in proof.items() if n in want})
    return want


def read_floor(doc, name, read):
    """With new-senders accepted, its strangers were being read: from the last good read, or else from when it was
    accepted. None without it."""
    entry = doc["conversations"].get(name, {}).get(NEW)
    return (read.get(name) or entry.get("at")) if entry is not None else None


def note_read(name, at):
    """When the last marking poll that read this source began. Call it under locked()."""
    A._write_private(paths()["read"], dict(_stamps("read"), **{name: at}))


def turned_on(name):
    """When the source was first read whole, or None before a marking poll or a yes recorded it."""
    return _stamps("all").get(name)


def all_since(name):
    """The turn-on time of a source read whole; now when none was recorded yet (a --no-mark poll before the first
    marking one), so nothing older is asked for."""
    return turned_on(name) or _now()


def too_old(doc, name, src, item, since):
    """A message from before a chat source was read whole, in a chat that was not accepted then. The exporter is asked
    not to print it; this is the kit not taking its word. An item with no zoned time passes."""
    if not since or not src.get("list_cmd") or src.get("kind") == "calendar" or not watches_all(doc, src):
        return False
    th, stamp = str(item.get("thread")), item.get("time")
    if not isinstance(stamp, str) or not _ZONED.search(stamp):
        return False
    when, floor = A._parse(stamp), A._parse(since)
    if not (when and floor):
        return False
    entry = doc["conversations"].get(name, {}).get(th)
    if entry is not None:
        at = A._parse(entry.get("at")) if entry.get("at") else None
        if not at or at < floor:
            return False
    back = A._parse(doc.get("returned", {}).get(name, {}).get(th) or "")  # left out until the yes
    if back and back > floor:
        floor = back
    if not _SECONDS.search(stamp):
        floor = floor.replace(second=0, microsecond=0)
    return when < floor


def muted_by_hand():
    """({source: the ids someone dropped}, the sources where that can't be told; None for all of them). Accepting
    new-senders also declines what it leaves out, with no drop logged, and reading every chat brings those back. An
    earlier version's drop row did not name such a chat, so after any hand drop of its own nothing can be told."""
    out, unsure = {}, set()
    try:
        with open(paths()["log"], encoding="utf-8", errors="replace") as f:
            for text in f:
                try:
                    row = json.loads(text)
                    out.setdefault(row["source"], set()).update(i for i in row["dropped"] if isinstance(i, str))
                    if row.get("how") == "cli" and not row.get("full") and not row["added"]:
                        unsure.add(row["source"])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    except FileNotFoundError:
        return out, None
    return out, unsure


def prove(doc, name, items):
    """Record that cmd printed a chat nobody accepted, which one that ignores "watch" never does. Call under
    locked()."""
    acc, proof = doc["conversations"].get(name, {}), _stamps("proof")
    if name not in proof and any(str(o.get("thread")) not in acc and o.get("via") != NEW for o in items):
        A._write_private(paths()["proof"], dict(proof, **{name: _now()}))


def unproven(cfg, doc):
    """[(source, count, text)] for each source read whole whose cmd has not yet shown it knows how. count: listed
    chats nobody accepted that have had a message since the turn-on."""
    since, proof, out = _stamps("all"), _stamps("proof"), []
    for name, src in cfg.items():
        if not watches_all(doc, src) or name in proof or name not in since:
            continue
        skip = set(doc["conversations"].get(name, {})) | set(doc["declined"].get(name, [])) | {NEW}
        n = sum(c["id"] not in skip and (c.get("last") or "") > since[name] for c in suggested(name))
        had = ", though %d such chat(s) have had a message since %s" % (n, since[name]) if n else ""
        out.append((name, n, '%s is set to read every chat, but no chat you had not accepted has arrived from it yet%s. '
                             'An exporter that ignores "watch" and "allSince" prints accepted chats only.'
                             % (name, had)))
    return out


def mute_command(name, src, item):
    """The command that mutes this item's chat, for the human's own shell; None with no chat to name. The id is the
    exporter's text, so it is quoted for a paste."""
    th = item.get("thread")
    if not src.get("list_cmd") or th is None or isinstance(th, (dict, list, bool)):
        return None
    th = str(th)
    if not th or th == NEW or len(th) > 200 or th != _clean(th, None):
        return None
    return "fleet inbox sources drop %s %s%s" % (name, "-- " if th.startswith("-") else "", shlex.quote(th))


@contextlib.contextmanager
def locked():
    """The poll's own lock. Not reentrant: never call a function that takes it from inside."""
    d = paths()["dir"]
    os.makedirs(d, mode=0o700, exist_ok=True)
    with open(os.path.join(d, ".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _now():
    return A._iso(A.now())


def _log(row):
    fd = os.open(paths()["log"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


# --- the accepted list -----------------------------------------------------------------------------------------
def load(cfg):
    """(doc, seeded): the accepted list. seeded: nothing on disk yet, so this is the upgrade list, still unwritten."""
    p = paths()
    try:
        with open(p["accepted"], encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {"sources": {}, "conversations": {}, "declined": {}}
        if not cfg or os.path.exists(p["log"]):  # a deleted list is not an upgrade: nothing is accepted
            return d, False
        d["sources"] = {n: _now() for n, s in cfg.items() if not s.get("list_cmd")}
        # nothing was ever read or listed: a new setup
        if not (os.path.exists(p["suggested"]) or glob.glob(os.path.join(glob.escape(p["dir"]), "seen-*.jsonl"))):
            d["chats"] = "all"
        return d, True
    except (OSError, ValueError) as e:
        raise ListError("%s: %s" % (p["accepted"], e))
    good = isinstance(d, dict) and all(isinstance(d.get(k), dict) for k in ("sources", "conversations", "declined"))
    pending = d.get("previewDrops", []) if good else []
    good = good and isinstance(pending, list) and all(isinstance(n, str) and I._NAME.fullmatch(n) for n in pending)
    if not (good and all(isinstance(v, dict) and all(isinstance(c, dict) for c in v.values())
                         for v in d["conversations"].values())
            and all(isinstance(v, list) for v in d["declined"].values())
            and d.get("chats") in (None, "all", "accepted")):
        raise ListError("%s: not an accepted list" % p["accepted"])
    return d, False


def _ensure(cfg):
    """load(), with the upgrade list written and logged. Call it under locked()."""
    doc, seeded = load(cfg)
    if seeded:
        doc.update(at=_now(), by="upgrade")
        A._write_private(paths()["accepted"], doc)
        _log({"at": doc["at"], "by": "upgrade", "how": "upgrade", "source": None, "added": sorted(doc["sources"]),
              "dropped": []})
    stamp_all(cfg, doc)
    return doc


def is_read(doc, name, src):
    """The poll may run this source's cmd."""
    if src.get("relay"):  # a peer's items: claiming the account and allowing the lane is the acceptance
        return True
    if watches_all(doc, src):
        return True
    return bool(doc["conversations"].get(name)) if src.get("list_cmd") else name in doc["sources"]


def lets_through(doc, name, src, item):
    """One item cmd printed may be shown. cmd is never trusted to have filtered."""
    if not is_read(doc, name, src):
        return False
    if not src.get("list_cmd"):
        return True
    acc = doc["conversations"].get(name, {})
    th = item.get("thread")
    if th in (None, "") or isinstance(th, (dict, list, bool)):
        return False
    th = str(th)
    if th == NEW:  # the special row is not a conversation
        return False
    if watches_all(doc, src):  # every conversation but the muted ones
        return th not in doc["declined"].get(name, [])
    return th in acc or (item.get("via") == NEW and NEW in acc and th not in doc["declined"].get(name, []))


@contextlib.contextmanager
def handed(doc, name, src):
    """The environment for a source's cmd: FLEET_INBOX_ACCEPTED names a 0600 file that lives as long as the run."""
    env = {k: v for k, v in os.environ.items() if k != "FLEET_INBOX_ACCEPTED"}
    if not src.get("list_cmd"):
        yield env
        return
    acc = doc["conversations"].get(name, {})
    fd, p = tempfile.mkstemp(prefix="handed-", suffix=".json", dir=paths()["dir"])  # mkstemp: 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            handed_doc = {"source": name, "accepted": sorted(acc), "since": {i: c.get("at") for i, c in acc.items()},
                          "declined": sorted(doc["declined"].get(name, []))}
            if watches_all(doc, src):
                handed_doc.update(watch="all", allSince=all_since(name))
            json.dump(handed_doc, f)
        yield dict(env, FLEET_INBOX_ACCEPTED=p)
    finally:
        os.unlink(p)


def finish_preview_drops(cfg, doc):
    """Retry durable cleanup before reading previews or changing approval. Call under locked()."""
    pending = doc.get("previewDrops", [])
    failed = {}
    for name in pending:
        try:
            I.purge_backlog(cfg, doc, name, lets_through, is_read)
        except (OSError, ValueError) as e:
            failed[name] = str(e)
        else:
            I.clear_queue_outage(name)
    if len(failed) != len(pending):
        if failed:
            doc["previewDrops"] = sorted(failed)
        else:
            del doc["previewDrops"]
        A._write_private(paths()["accepted"], doc)
    return failed


def _change(cfg, rows, by, how, call_id=None, answer=None):
    """Apply [{"op": "+"|"-", "source", "id" (None = the whole source), "label"}] and log who decided, one log row per
    source. Call it under locked()."""
    doc = _ensure(cfg)
    pending = finish_preview_drops(cfg, doc)
    if any(r["op"] == "+" and r["source"] in pending for r in rows):
        raise ValueError("preview cleanup still pending for %s" % ", ".join(sorted(pending)))
    at, done = _now(), {}
    for r in rows:
        name, i = r["source"], r["id"]
        log = done.setdefault(name, {"added": [], "dropped": []})
        if i is None:
            if r["op"] == "+" and name not in doc["sources"]:
                doc["sources"][name] = at
                log["added"].append(name)
            elif r["op"] == "-" and doc["sources"].pop(name, None):
                log["dropped"].append(name)
            continue
        acc = doc["conversations"].setdefault(name, {})
        no = doc["declined"].setdefault(name, [])
        if r["op"] == "+":
            if i not in acc:
                acc[i] = {"at": at, "label": r.get("label") or ""}
                log["added"].append(i)
            if i in no:
                no.remove(i)
        else:
            acc.pop(i, None)
            log["dropped"].append(i)  # also when already left out: it is what makes a mute one the human chose
            if i != NEW and i not in no:
                no.append(i)
    for name, log in done.items():
        if NEW in log["added"] and not watches_all(doc, cfg.get(name) or {}):  # it is for conversations that start later, so what is listed now stays out
            acc, no = doc["conversations"][name], doc["declined"][name]
            no += [c["id"] for c in suggested(name) if c["id"] != NEW and c["id"] not in acc and c["id"] not in no]
    dropped = {r["source"] for r in rows if r["op"] == "-"}
    if dropped:
        doc["previewDrops"] = sorted(dropped.union(doc.get("previewDrops", [])))
    doc.update(at=at, by=by)
    A._write_private(paths()["accepted"], doc)
    for name, log in done.items():
        row = dict(log, at=at, by=by, how=how, source=name, full=True)  # "dropped" names every mute asked for
        if call_id:
            row.update(callId=call_id, answer=answer)
        _log(row)
    for name, why in finish_preview_drops(cfg, doc).items():
        print("INBOX-ERR %s preview cleanup pending: %s" % (name, why), file=sys.stderr)
    return doc


# --- the suggested list ----------------------------------------------------------------------------------------
def _load_suggested():
    d = A._read_json(paths()["suggested"]) or {}
    return d if isinstance(d.get("sources"), dict) else {"sources": {}}


def suggested(name):
    s = _load_suggested()["sources"].get(name)
    return (s.get("rows") or []) if isinstance(s, dict) else []


def _clean(v, cut):
    """One line with no control or direction characters: a group chat's name is written by other people."""
    return I.one_line("".join(c if unicodedata.category(c)[0] != "C" else " " for c in str(v or "")), cut)


def parse_rows(text):
    """(rows, bad count) from a list_cmd: id, label, count and last, nothing else."""
    items, bad = I.parse_items(text)
    rows = {}
    for o in items:
        i = o["id"]
        if len(i) > 200 or i != _clean(i, None):
            bad += 1
            continue
        n, last = o.get("count"), A._parse(o.get("last")) if o.get("last") else None
        rows.setdefault(i, {"id": i, "label": _clean(o.get("label"), 60),
                            "count": n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None,
                            "last": A._iso(last) if last else None})
    return list(rows.values()), bad


def refresh(cfg, names=None, force=False):
    """Run the list_cmd of each source whose list is missing or older than REFRESH_HOURS (force: of all), at once.
    Returns [(source, error)]. Takes the lock only to write."""
    have = _load_suggested()["sources"]

    def stale(n):
        t = A._parse((have.get(n) or {}).get("at"))
        return force or t is None or (A.now() - t).total_seconds() >= REFRESH_HOURS * 3600

    todo = [n for n, s in cfg.items() if s.get("list_cmd") and (names is None or n in names) and stale(n)]
    res = {}
    env = {k: v for k, v in os.environ.items() if k != "FLEET_INBOX_ACCEPTED"}

    def work(n):
        res[n] = I.run_source(cfg[n]["list_cmd"], cfg[n]["timeout"], env)

    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in todo]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    errs, new = [], {}
    for n in todo:
        text, e = res[n]
        if e:
            errs.append((n, "list_cmd " + e))
            continue
        rows, bad = parse_rows(text)
        if bad and not rows:
            errs.append((n, "list_cmd printed %d bad line(s) and no conversation" % bad))
            continue
        new[n] = {"at": _now(), "rows": rows}
    if new:
        with locked():
            doc = _load_suggested()
            doc["sources"].update(new)
            A._write_private(paths()["suggested"], doc)
    return errs


# --- the difference and the ask --------------------------------------------------------------------------------
def differences(cfg, doc):
    """[{"op", "source", "id", "label", "count", "last"}]: whole sources, then conversations newest first, then the
    new-senders rows. Only additions: a chat that left the list is no reason to drop it (#1070)."""
    whole, convs, special = [], [], []
    for name, src in cfg.items():
        if not src.get("list_cmd"):
            if name not in doc["sources"]:
                whole.append({"op": "+", "source": name, "id": None, "label": name})
            continue
        if watches_all(doc, src):  # everything is read already
            continue
        rows = suggested(name)
        acc, no = doc["conversations"].get(name, {}), doc["declined"].get(name, [])
        for c in rows:
            if c["id"] in acc or (NEW in acc and c["id"] not in no):  # accepted, or new-senders reads it already
                continue
            (special if c["id"] == NEW else convs).append(dict(c, op="+", source=name))
    convs.sort(key=lambda c: c.get("last") or "", reverse=True)
    return whole + convs + special


def _key(r):
    return "\t".join((r["op"], r["source"], r["id"] or ""))


def offer(diffs):
    """The rows one call shows, numbered from 1, and how many it leaves out."""
    rows, n = [], 0
    for r in diffs:
        if r["id"] not in (None, NEW):
            n += 1
            if n > SHOWN:
                continue
        rows.append(r)
    return [dict(r, n=i) for i, r in enumerate(rows, 1)], len(diffs) - len(rows)


def _facts(r):
    out = ["%d messages" % r["count"]] if r.get("count") is not None else []
    out += ["last %s" % r["last"][:10]] if r.get("last") else []
    return ", ".join(out)


def question(rows, more):
    parts = []
    for r in rows:
        head = "%s%d %s" % (r["op"], r["n"], r["source"])
        if r["id"] is None:
            parts.append("%s (the whole source)" % head)
        elif r["id"] == NEW:
            parts.append("%s: new senders, conversations that start later (downside: %s)" % (head, DOWNSIDE))
        else:
            facts = _facts(r)
            parts.append("%s: %s%s" % (head, json.dumps(r.get("label") or "(no name)", ensure_ascii=False),
                                       " (%s)" % facts if facts else ""))
    tail = (" %d more are not in this call: see `fleet inbox sources suggested`, and accept them in your own shell."
            % more) if more else ""
    return ("Add to what INBOX reads? %s. INBOX reads these only once you accept them.%s" % ("; ".join(parts), tail))


def options(rows):
    first = {"text": "accept all: add every one listed here", "rec": True}
    if any(r["id"] == NEW for r in rows):
        first["downside"] = DOWNSIDE
    return [first, {"text": "pick: type the numbers to take, like +1 +3",
                    "downside": "what you leave out stays unread and is not asked about again"},
            {"text": "keep as is: change nothing",
             "downside": "none of these are read, and they are not asked about again"}]


def chats_due(cfg, doc, ask):
    """The sources the one read-them-all call is about: a setup older than #1070 that was not asked yet."""
    if doc.get("chats") or ask.get("chatsAsked"):
        return []
    return [n for n, src in cfg.items() if src.get("list_cmd") and not src.get("watch")]


def _stays_muted(doc, name, by_hand):
    ids, unsure = by_hand
    keep_all = unsure is None or name in unsure
    return [i for i in doc["declined"].get(name, []) if keep_all or i == NEW or i in ids.get(name, ())]


def chats_question(doc, names):
    listed = ", ".join("%s (%d chat(s) accepted)" % (n, len(doc["conversations"].get(n, {}))) for n in names)
    by_hand = muted_by_hand()
    muted = sum(i != NEW for n in names for i in _stays_muted(doc, n, by_hand))
    again = sum(i != NEW for n in names for i in doc["declined"].get(n, [])) - muted
    return ("Read every chat from now on? INBOX reads only the chats you accepted in %s. Yes reads new messages of "
            "every chat there and in chat sources added later, and asks about none; old messages are not replayed. %s%sMute any one with `fleet inbox "
            "sources drop SOURCE ID` in your own shell. The exporter has to honor \"watch\" and \"allSince\", which "
            "`fleet inbox sources accepted` checks." % (listed, "%d muted chat(s) stay muted. " % muted if muted else "",
                                 "%d chat(s) left out without you muting them are read again. " % again if again else ""))


def chats_options():
    return [{"text": "read them all from now on", "rec": True,
             "downside": "more tokens and more items to look at, people you never picked included"},
            {"text": "keep per-chat accept: INBOX asks about new chats",
             "downside": "a chat you have not accepted is not read, so its messages are missed"}]


def picked(answer, rows):
    """The rows a typed answer names, or None when it is anything but row numbers: free text with a number in it is
    never a pick, and neither is a sign that does not match its row."""
    m = _PICK.match((answer or "").strip())
    if not m:
        return None
    by, out = {r["n"]: r for r in rows}, []
    for t in re.findall(_NUM, m.group(1)):
        r = by.get(int(t.lstrip("+-")))
        if r is None or (t[0] in "+-" and t[0] != r["op"]):
            return None
        out.append(r)
    return out


def _load_ask():
    return A._read_json(paths()["ask"]) or {}


def _mark_settled(ask, seen, unseen):
    """seen: keys the human saw or named. unseen: {key: last} of the rest of that difference."""
    done = set(ask.get("settled") or []) | set(seen)
    ask["settled"] = sorted(done)
    ask["unseen"] = {k: v for k, v in dict(ask.get("unseen") or {}, **unseen).items() if k not in done}


def _to_ask(ask, diffs):
    done, unseen = set(ask.get("settled") or []), ask.get("unseen") or {}
    return [r for r in diffs if _key(r) not in done
            and not (_key(r) in unseen and (r.get("last") or "") <= (unseen[_key(r)] or ""))]


def _settle(cfg):
    """Apply an answered call. Returns a line, or None with no answer waiting. Call it under locked()."""
    import fleet_mesh as mesh
    import fleet_watch_repos as W
    ask = _load_ask()
    pend = ask.get("pending")
    if not pend:
        return None
    cid, chats = pend.get("callId"), pend.get("kind") == "chats"
    row = mesh.effective_answer_row(mesh.get_decision(cid))
    if row is not None and row.get("status") == "open":
        return None
    check = mesh.check_answer(row)
    if check.wait:
        return None  # just answered: its log line isn't there yet, so the next poll looks again
    if row is None:
        said = "is gone; will ask again"
    elif row.get("status") == "overtaken":  # issue #384: DECIDE closed it, nobody answered
        said = "closed as overtaken, no answer: nothing written"
    elif row.get("answerAmendment"):
        said = "answer amended: nothing written"
        ask["chatsAsked"] = ask.get("chatsAsked") or chats
        _mark_settled(ask, [_key(r) for r in pend["rows"]], pend.get("unseen") or {})
    else:
        by = check.by
        if not check.ok:
            said = W.refused(check)
        elif chats:
            said = _settle_chats(cfg, W._choice(row), row.get("answer") or "", by, cid,
                                 pend.get("at"), row.get("answeredAt"))
            ask["chatsAsked"] = True
        else:
            choice, answer = W._choice(row), row.get("answer") or ""
            if choice == "own" and _ALL.match(answer.strip()):
                choice = "accept"
            take = pend["rows"] if choice == "accept" else picked(answer, pend["rows"]) if choice == "own" else []
            left = 0
            if choice == "accept":  # a call an earlier version opened may list drops: only a number takes one (#1070)
                take, left = [r for r in take if r["op"] == "+"], sum(r["op"] == "-" for r in take)
            if take:
                _change(cfg, take, by, "call", cid, answer)
                said = "%s (%s): %d change(s) made" % (choice, by, len(take))
            elif choice == "pick":
                said = "pick (%s) without row numbers: nothing changed, will ask again" % by
            elif take is None:
                said = ("(%s): no row numbers in the answer, so nothing changed; the human can still run `fleet inbox "
                        "sources accept`" % by)
            else:
                said = "%s (%s): nothing changed" % (choice, by)
            if left:
                said += "; %d removal(s) from an older call left in place (mute with `fleet inbox sources drop`)" % left
            # only the human's answer settles it; what they saw and did not take is not asked again
            if choice != "pick":
                _mark_settled(ask, [_key(r) for r in pend["rows"]], pend.get("unseen") or {})
    ask.pop("pending")
    ask.update(lastCallId=cid, lastOutcome=said)
    A._write_private(paths()["ask"], ask)
    return "%s %s" % (cid, said)


def _settle_chats(cfg, choice, answer, by, call_id, opened, answered):
    """The human's answer to the read-them-all call. Only a yes widens. Call it under locked()."""
    yes = choice == "read" or (choice == "own" and bool(_READ_ALL.match(answer.strip())))
    if not (yes or choice == "keep"):
        return ('(%s): neither yes nor keep, so nothing changed and it is not asked again; watch = "all" in '
                'inbox.toml reads every chat' % by)
    doc = _ensure(cfg)
    doc.update(chats="all" if yes else "accepted", at=_now(), by=by)
    if yes:  # only the sources the call was about: one with its own watch line is left as it is
        by_hand = muted_by_hand()
        have, read = _stamps("all"), _stamps("read")
        for n, src in cfg.items():
            if not src.get("list_cmd") or src.get("watch"):
                continue
            kept = _stays_muted(doc, n, by_hand)
            back = [i for i in doc["declined"].get(n, []) if i not in kept]
            if back:
                doc["declined"][n] = kept
                doc.setdefault("returned", {})[n] = dict.fromkeys(back, A._iso(A._parse(answered) or A.now()))
            if n in have:
                continue
            # on from the answer, not from this poll. With new-senders accepted its strangers were already being
            # read, so from when the call opened, or the last good read if that is earlier
            if NEW in doc["conversations"].get(n, {}):
                times = [t for t in (A._parse(opened or ""), A._parse(read_floor(doc, n, read) or "")) if t]
                when = min(times) if times else None
            else:
                when = A._parse(answered or "")
            have[n] = A._iso(when) if when else _now()
        A._write_private(paths()["all"], have)  # first: a failure after this leaves the right time behind
    A._write_private(paths()["accepted"], doc)
    _log({"at": doc["at"], "by": by, "how": "call", "source": None, "added": [], "dropped": [], "chats": doc["chats"],
          "callId": call_id, "answer": answer})
    stamp_all(cfg, doc)
    return "(%s): %s" % (by, "every chat is read from now on" if yes else "per-chat accept kept")


def settle(cfg):
    """_settle for the poll: never raises, so a broken call store never stops the messages."""
    try:
        with locked():
            return _settle(cfg)
    except Exception as e:
        return "answer not applied: %s: %s" % (type(e).__name__, str(e)[:160])


def ask_now(cfg, names=None):
    """Open one call when the lists differ in a way not asked before. Returns a line or None. Never raises."""
    try:
        import fleet_mesh as mesh
        with locked():
            ask = _load_ask()
            if ask.get("pending"):
                return None  # one call at a time
            doc = _ensure(cfg)
            active = cfg if names is None else {n: cfg[n] for n in names if n in cfg}
            due = chats_due(cfg, doc, ask)  # before any per-chat call: a yes leaves nothing to add
            if set(due) & set(active):  # one answer for the setup, so it names every chat source, polled or not
                pending = {"kind": "chats", "rows": [], "unseen": {}}
                text, opts = chats_question(doc, due), chats_options()
                brief = "Should INBOX read every chat from now on?"
            else:
                diffs = _to_ask(ask, differences(active, doc))
                if not diffs:
                    return None
                rows, more = offer(diffs)
                shown = {_key(r) for r in rows}
                pending = {"rows": rows, "unseen": {_key(r): r.get("last") for r in diffs if _key(r) not in shown}}
                text, opts = question(rows, more), options(rows)
                brief = "Should INBOX start reading these too?"
            res = mesh.t_decision_open({"from": os.environ.get("FLEET_NAME") or "INBOX", "source": "inbox",
                                        "question": text, "summary": brief, "options": opts,
                                        "allow": ["pick", "own", "snooze", "refuse"]})
            m = re.match(r"opened (Q\d+)", res or "")
            if not m:
                return "ask not opened: %s" % (res or "")[:160]
            ask["pending"] = dict(pending, callId=m.group(1), at=_now())
            A._write_private(paths()["ask"], ask)
            return "asked DECIDE %s: update what INBOX reads" % m.group(1)
    except Exception as e:
        return "ask failed: %s: %s" % (type(e).__name__, str(e)[:160])


def scheduled(cfg, names):
    """The end of a poll: refresh stale lists of the polled sources, then ask. Returns (line or None, [(source, error)]).
    Cost mode holds both, as it does for WATCH's repos."""
    try:
        import fleet_cost_mode
        if fleet_cost_mode.auto_part_on():
            return None, []
    except Exception:
        pass
    errs = refresh(cfg, names)
    return ask_now(cfg, names), errs


# --- the human's own verbs -------------------------------------------------------------------------------------
def guard(verb):
    role = os.environ.get("FLEET_ROLE") or ""
    if role:
        raise PermissionError("role %s can't %s: only the human says what INBOX reads (answer INBOX's call in DECIDE, "
                              "or run it in your own shell)" % (role, verb))


def curate(cfg, op, name, ids=(), every=False):
    """accept or drop from the human's shell. It also answers the current difference of that source."""
    guard("accept a source" if op == "+" else "drop a source")
    with locked():
        doc = _ensure(cfg)
        src = cfg.get(name)
        if src is None and not (op == "-" and (name in doc["sources"] or name in doc["conversations"])):
            raise ValueError("no [sources.%s] in %s" % (name, I.config_path()))
        acc = doc["conversations"].get(name, {})
        labels = {c["id"]: c["label"] for c in suggested(name)}
        by_conv = bool(src and src.get("list_cmd"))
        if ids or every:
            if not by_conv and not (op == "-" and acc):
                raise ValueError("%s has no list_cmd, so it is accepted or dropped whole: leave out the ids" % name)
            ids = list(dict.fromkeys(labels if every else ids))
            # any thread id it reads can be muted, a stranger's that new-senders let in too
            mute = op == "-" and src is not None and (watches_all(doc, src) or NEW in acc)
            bad = [i for i in ids if i not in labels and not (op == "-" and i in acc)
                   and not (mute and i != NEW and len(i) <= 200 and i == _clean(i, None))]
            if bad or not ids:
                raise ValueError("not in the suggested list of %s: %s (`fleet inbox sources suggested --refresh`)"
                                 % (name, ", ".join(bad) or "it is empty"))
            rows = [{"op": op, "source": name, "id": i, "label": labels.get(i)} for i in ids]
        elif op == "-" and src is not None and watches_all(doc, src):
            raise ValueError('%s reads every chat, so dropping it whole would change nothing: set watch = "accepted" '
                             'in %s to stop, or name the conversations to mute' % (name, I.config_path()))
        elif op == "+" and by_conv:
            raise ValueError("%s is accepted per conversation: name the ids (`fleet inbox sources suggested`), or --all"
                             % name)
        else:
            rows = [{"op": op, "source": name, "id": i} for i in sorted(acc)] if op == "-" else []
            if not by_conv:
                rows.append({"op": op, "source": name, "id": None})
        doc = _change(cfg, rows, "human:" + (os.environ.get("USER") or "shell"), "cli")
        ask = _load_ask()
        named = {(r["source"], r["id"]) for r in rows}
        left = [r for r in _to_ask(ask, differences(cfg, doc)) if r["source"] == name]
        seen = [_key(dict(r, op="+")) for r in rows] if op == "-" else []  # a dropped row is not offered back
        _mark_settled(ask, seen, {_key(r): r.get("last") for r in left if (r["source"], r["id"]) not in named})
        A._write_private(paths()["ask"], ask)
    return doc


# --- output ----------------------------------------------------------------------------------------------------
def _why_all(src):
    return 'watch = "all"' if src.get("watch") else "every chat is read here"


def render_suggested(cfg, doc):
    out = ["what INBOX could read (* = accepted; nothing here has an effect until you accept it):"]
    for name, src in cfg.items():
        if not src.get("list_cmd"):
            out.append("%s %s (the whole source)" % ("*" if name in doc["sources"] else " ", name))
            continue
        rows, acc = suggested(name), doc["conversations"].get(name, {})
        every, muted = watches_all(doc, src), doc["declined"].get(name, [])
        out.append("  %s: %s%s" % (name, "%d conversation(s)" % sum(c["id"] != NEW for c in rows) if rows
                                   else "no list yet (--refresh runs its list_cmd)",
                                   '; %s: every one is read but the muted (drop one to mute it)' % _why_all(src)
                                   if every else ""))
        for c in rows:
            if every and c["id"] == NEW:
                continue
            note = ("conversations that start later; " + DOWNSIDE) if c["id"] == NEW else _facts(c)
            on = c["id"] not in muted if every else c["id"] in acc
            out.append("%s   %s  %s%s" % ("*" if on else " ", c["id"], c["label"] or "(no name)",
                                          "  (%s)" % note if note else ""))
    return out


def render_accepted(cfg, doc):
    out = []
    for name, src in cfg.items():
        if not is_read(doc, name, src):
            out.append("  %s: nothing accepted, so it is not read" % name)
        elif not src.get("list_cmd"):
            out.append("  %s: the whole source" % name)
        elif watches_all(doc, src):
            muted = doc["declined"].get(name, [])
            out.append('  %s: every conversation (%s), %d muted' % (name, _why_all(src), sum(i != NEW for i in muted)))
            out += ["    muted  %s" % i for i in sorted(muted) if i != NEW]
        else:
            out.append("  %s:" % name)
            out += ["    %s  %s  (since %s)" % (i, c.get("label") or "(no name)", c.get("at"))
                    for i, c in sorted(doc["conversations"][name].items())]
    out += ["WARN %s" % text for _, _, text in unproven(cfg, doc)]
    ask = _load_ask()
    if ask.get("pending"):
        out.append("waiting on DECIDE call %s" % ask["pending"].get("callId"))
    elif ask.get("lastOutcome"):
        out.append("last ask: %s %s" % (ask.get("lastCallId"), ask["lastOutcome"]))
    return ["what INBOX reads:" if cfg else "no sources configured (%s)" % I.config_path()] + out


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet inbox sources", description=__doc__.split("\n\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("suggested")
    s.add_argument("--refresh", action="store_true")
    s.add_argument("--json", action="store_true")
    sp.add_parser("accepted").add_argument("--json", action="store_true")
    for verb in ("accept", "drop"):
        x = sp.add_parser(verb)
        x.add_argument("source")
        x.add_argument("ids", nargs="*", metavar="ID")
        if verb == "accept":
            x.add_argument("--all", action="store_true", help="every conversation in the suggested list")
    sp.add_parser("ask")
    a = ap.parse_args(argv)
    try:
        cfg, switches = I.load_config(I.config_path())
        enabled = [n for n, src in cfg.items() if I.switch_status(src, switches)[0]]
        if a.cmd in ("accept", "drop"):
            doc = curate(cfg, "+" if a.cmd == "accept" else "-", a.source, a.ids, getattr(a, "all", False))
            print("\n".join(render_accepted(cfg, doc)))
            return 0
        rc = 0
        if a.cmd == "ask" or (a.cmd == "suggested" and a.refresh):
            with locked():
                _ensure(cfg)  # before suggested.json exists, which would read as an earlier version's
            for n, e in refresh(cfg, enabled, force=a.cmd == "suggested"):
                sys.stderr.write("INBOX-ERR %s %s\n" % (n, e))
                rc = 0 if a.cmd == "ask" else 1
        if a.cmd == "ask":
            said = [x for x in (settle(cfg), ask_now(cfg, enabled)) if x]
            print("\n".join(said) or "nothing to ask")
            return rc
        doc, _ = load(cfg)
        failed = I.last_errors() if a.cmd == "accepted" else {}  # #1039
        if a.json:
            out = _load_suggested() if a.cmd == "suggested" else doc
            print(json.dumps(dict(out, lastErrors=failed) if failed else out, sort_keys=True))
        else:
            C = I._calendar()
            print("\n".join((render_suggested if a.cmd == "suggested" else render_accepted)(cfg, doc)))
            for n, e in sorted(failed.items()):
                print(C.failure_line("inbox source %s" % n, e))
        return rc
    except PermissionError as e:
        sys.stderr.write("fleet inbox sources: %s\n" % e)
        return 3
    except (ValueError, ListError, I.ConfigError) as e:
        sys.stderr.write("fleet inbox sources: %s\n" % e)
        return 1
