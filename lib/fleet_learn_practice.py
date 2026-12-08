"""The opt-in desk practice queue.

next_card() returns a lesson or one quiz with a token, or None when nothing is due.
act() accepts seen for lessons, answer for quizzes, and skip, bad or bad-similar
for either. A stale token is refused. An interrupted offer can be shown again.
history() returns practice transitions alongside legacy seen and review records.

Practice keeps one append-only transition per accepted action, under the existing
learning lock. It reuses card/source identities, lesson rendering and grading.
The existing lesson, due and review commands keep their own schedule and proof.

Once a lesson is shown, the quiz is due in 24 hours. A miss brings back the
lesson in 24 hours. The first and second passes bring it back in 7 and 30 days,
respectively, and the third pass completes practice for that lesson. A skip
defers the same offer for 24 hours. Bad retires the displayed lesson or quiz
format. Other quiz formats remain available within the same schedule.
Bad-similar also defers cards with the same normalized topic for seven days
and ranks them behind unreduced topics afterward. An empty topic matches none.
"""

import datetime
import fcntl
import hashlib
import json
import os
from collections import namedtuple

import fleet_learn as fl
import fleet_learn_lesson as lessons


DAY = datetime.timedelta(days=1)
REPEAT_DAYS = (7, 30)
EVENTS = "practice.jsonl"
FORMATS = ("short", "choice", "recall", fl.OUTCOME, "source", "explain", "apply")
ACTIONS = ("seen", "answer", "skip", "bad", "bad-similar")
KINDS = ("lesson", "quiz")
Offer = namedtuple("Offer", "rank view card row passes key topic_key lesson_keys lesson_retired has_alternate")


def _events():
    valid, skipped = [], 0
    for line in fl.mesh._read_lines(fl._p(EVENTS)):
        try:
            event = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if _valid_event(event):
            valid.append(event)
        else:
            skipped += 1
    return valid, skipped


def _valid_event(event):
    if not isinstance(event, dict) or event.get("kind") not in KINDS or event.get("action") not in ACTIONS:
        return False
    if not all(isinstance(event.get(k), str) and event[k] for k in ("cid", "ckey", "practiceKey", "reason")):
        return False
    if not fl._parse_ts(event.get("at")) or type(event.get("passes")) is not int or event["passes"] < 0:
        return False
    if "nextKind" not in event or event["nextKind"] not in (*KINDS, None) or "due" not in event:
        return False
    if event["nextKind"] is not None and not fl._parse_ts(event["due"]):
        return False
    if event["nextKind"] is None and event["due"] is not None:
        return False
    if event["action"] == "seen":
        keys = event.get("lessonKeys")
        return isinstance(keys, list) and bool(keys) and all(isinstance(k, str) and k for k in keys)
    if event["action"] == "bad-similar":
        return isinstance(event.get("similarTopic"), str)
    return True


def _valid_card(card):
    return isinstance(card, dict) and card.get("format") in FORMATS


def _append_event(event):
    # Preserve a damaged tail as its own line so it cannot swallow a later action.
    path = fl._guard(fl._p(EVENTS))
    with open(path, "a+b") as log:
        fcntl.flock(log.fileno(), fcntl.LOCK_EX)
        if log.seek(0, os.SEEK_END):
            log.seek(-1, os.SEEK_END)
            if log.read(1) != b"\n":
                log.write(b"\n")
        log.write((json.dumps(event, sort_keys=True) + "\n").encode("ascii"))
        log.flush()
        os.fsync(log.fileno())
    return event


def _next_after_answer(passes, grade, now, lesson_retired=False):
    kind = "quiz" if lesson_retired else "lesson"
    if grade == "fail":
        return kind, now + DAY, passes, "miss"
    if passes >= len(REPEAT_DAYS):
        return None, None, len(REPEAT_DAYS) + 1, "complete"
    passes += 1
    return kind, now + REPEAT_DAYS[passes - 1] * DAY, passes, "repeat"


def _legacy_state(legacy):
    # Reviews within 24 hours of the start of a sitting represent one return,
    # even if several formats were reviewed. The latest grade closes the sitting.
    sittings = []
    for _, review in legacy:
        at = fl._parse_ts(review["at"])
        if not sittings or at >= sittings[-1][0] + DAY:
            sittings.append((at, review))
        else:
            sittings[-1] = (sittings[-1][0], review)
    recent = sittings[-1][1]
    passes = min(len(REPEAT_DAYS) + 1, sum(r["grade"] == "pass" for _, r in sittings[:-1]))
    return _next_after_answer(passes, recent["grade"], fl._parse_ts(recent["at"]))


def _state(row, seen, legacy, last):
    if last:
        kind, due, passes, reason = last["nextKind"], fl._parse_ts(last["due"]), last["passes"], last["reason"]
        if kind is None and reason == "retired":
            if last["kind"] == "lesson":
                return kind, due, passes, reason
            # An alternate quiz can become available after the last format was retired.
            kind, due, reason = "quiz", fl._parse_ts(last["at"]), "first"
        if None in seen and kind != "lesson":
            return "lesson", fl._parse_ts(row.get("at")), passes, "first"
        if kind == "quiz":
            due = max(due, max(seen) + DAY)
        return kind, due, passes, reason
    if None in seen:
        return "lesson", fl._parse_ts(row.get("at")), 0, "first"
    if legacy:
        return _legacy_state(legacy)
    return "quiz", max(seen) + DAY, 0, "first"


def _offers(now, events):
    every = fl.items()
    rows = {r["lid"]: r for r in fl.taught_rows(every)}
    level = fl.card_level()
    order = fl.serve_order(every, now)
    first_seen = fl._first_seen()
    legacy, latest, reduced, retired_quizzes = {}, {}, {}, set()
    for seq, review in enumerate(fl.reviews()):
        if review.get("cid") and review.get("grade") in ("pass", "fail") and fl._parse_ts(review.get("at")):
            legacy.setdefault(review["cid"], []).append((seq, review))
    for seq, event in enumerate(events, 1):
        latest[event["practiceKey"]] = seq, event
        if event["action"] == "seen":
            for lesson_key in event["lessonKeys"]:
                at = fl._parse_ts(event["at"])
                if lesson_key not in first_seen or at < first_seen[lesson_key]:
                    first_seen[lesson_key] = at
        if event["action"] == "bad-similar" and event["similarTopic"]:
            reduced[event["similarTopic"]] = fl._parse_ts(event["at"])
        if event["kind"] == "quiz" and event["action"] in ("bad", "bad-similar"):
            retired_quizzes.add(event["ckey"])

    keys = {lid: fl.skey(row) for lid, row in rows.items()}
    tracks = {}
    for c in fl._cards():
        if not _valid_card(c):
            continue
        lid = c["lid"]
        cited = fl.taught_by(c)
        if c.get("retired") or not fl.served(c, level) or lid not in rows or any(l not in rows for l in cited):
            continue
        if fl.ckey(c, rows[lid]) in retired_quizzes:
            continue
        key = c.get("skey") or keys[lid]
        tracks.setdefault(key, []).append(c)

    offers = []
    for key, cards in tracks.items():
        seq, last = latest.get(key, (0, None))
        # Existing formats are alternative quizzes for one lesson, not extra repeat allowances.
        prior = last["cid"] if last else None
        past = sorted((r for c in cards for r in legacy.get(c["cid"], ())), key=lambda r: (r[1]["at"], r[0]))
        if not prior and past:
            prior = past[-1][1]["cid"]
        c = min(cards, key=lambda c: (c["cid"] != prior, FORMATS.index(c["format"]), fl._idnum(c["cid"])))
        lid, cited = c["lid"], fl.taught_by(c)
        row = rows[lid]
        seen = [min((ts for ts in (first_seen.get(l), first_seen.get(keys[l])) if ts), default=None) for l in cited]
        lesson_retired = bool(last and last.get("lessonRetired") and None not in seen)
        kind, due, passes, reason = _state(row, seen, past, last)
        if kind is None:
            continue
        topic = fl.topic_of(row)
        topic_key = " ".join(topic.casefold().split())
        reduced_at = reduced.get(topic_key)
        if reduced_at:
            due = max(due, reduced_at + 7 * DAY) if due else reduced_at + 7 * DAY
        if due and due > now:
            continue
        view = {"cid": c["cid"], "lid": lid, "topic": topic, "kind": kind, "due": fl._iso(due) if due else None,
                "reason": reason}
        if kind == "quiz":
            view.update(format=c["format"], prompt=c["prompt"])
            if c["format"] == "choice":
                view["options"] = c.get("options") or []
        else:
            view["lesson"] = lessons.lesson_model([rows[l] for l in cited])
        version = [seq, key, passes, view, c.get("answer"), c.get("grounding")]
        view["token"] = hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()
        rank = (bool(reduced_at), reason == "first" and kind == "lesson", order(row),
                view["due"] or "", fl._idnum(c["cid"]))
        offers.append(Offer(rank, view, c, row, passes, key, topic_key, [keys[l] for l in cited], lesson_retired,
                            len(cards) > 1))
    return sorted(offers, key=lambda offer: offer.rank)


def next_card(now=None):
    """Read the next due offer without consuming it. Quiz offers omit the expected answer and source."""
    events, _ = _events()
    offers = _offers(fl._now(now), events)
    return offers[0].view if offers else None


def history():
    """The existing seen and review history plus the practice event ledger, in append order per stream."""
    events, skipped = _events()
    return {"seen": fl.seen_rows(include_orphans=True), "reviews": fl.reviews(include_orphans=True),
            "practice": events, "skippedPracticeRows": skipped,
            "skippedCardRows": sum(not _valid_card(c) for c in fl._cards())}


def act(token, action, *, answer=None, rating=None, grade=None, now=None):
    """Apply an action from the human's shell to a due offer. Each accepted action appends one transition."""
    fl.human_only("record a practice action")
    now = fl._now(now)
    if action not in ACTIONS:
        raise fl.Refused("unknown practice action %r" % action)
    if action == "answer" and not (answer or "").strip():
        raise fl.Refused("answer requires nonempty --answer text")
    if action != "answer" and any(v is not None for v in (answer, rating, grade)):
        raise fl.Refused("answer, rating and grade are for the answer action")
    with fl._Lock():
        events, _ = _events()
        offer = next((o for o in _offers(now, events) if o.view["token"] == token), None)
        if not offer:
            raise fl.Refused("practice card changed, was handled already, or is no longer due; get the next card")
        _, view, c, row, passes, key, topic_key, lesson_keys, lesson_retired, has_alternate = offer
        kind, reason = view["kind"], view["reason"]
        record = {"at": fl._iso(now), "cid": c["cid"], "lid": row["lid"], "ckey": fl.ckey(c, row),
                  "practiceKey": key, "topic": view["topic"], "kind": kind, "action": action}
        if action == "seen":
            if kind != "lesson":
                raise fl.Refused("seen requires a lesson")
            kind, due = "quiz", now + DAY
            record["lessonKeys"] = lesson_keys
        elif action == "answer":
            if kind != "quiz":
                raise fl.Refused("answer requires a quiz")
            review = fl._grade_review(c, row, answer, rating, now, grade)
            kind, due, passes, reason = _next_after_answer(passes, review["grade"], now, lesson_retired)
            record.update(review=review, expected=c["answer"])
        elif action == "skip":
            due = now + DAY
        else:
            if kind == "lesson":
                lesson_retired = True
            if kind == "quiz" and has_alternate:
                due = now
            elif kind == "lesson" and reason != "first":
                # The lesson was taught before. The separately offered quiz can still return.
                kind, due = "quiz", now + DAY
            else:
                kind, due, reason = None, None, "retired"
            if action == "bad-similar":
                record["similarTopic"] = topic_key
        record.update(nextKind=kind, due=fl._iso(due) if due else None, passes=passes, reason=reason,
                      lessonRetired=lesson_retired)
        return _append_event(record)
