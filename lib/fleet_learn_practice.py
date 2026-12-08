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
defers the same offer for 24 hours. Bad retires the displayed lesson or quiz.
Bad-similar also defers cards with the same normalized topic for seven days
and ranks them behind unreduced topics afterward. An empty topic matches none.
"""

import datetime
import hashlib
import json
from collections import namedtuple

import fleet_learn as fl
import fleet_learn_lesson as lessons


DAY = datetime.timedelta(days=1)
REPEAT_DAYS = (7, 30)
EVENTS = "practice.jsonl"
FORMATS = ("short", "choice", "recall", fl.OUTCOME, "source", "explain", "apply")
Offer = namedtuple("Offer", "rank view card row passes key topic_key lesson_keys lesson_retired")


def _events():
    return fl.mesh._parse_lines(fl._p(EVENTS))


def _next_after_answer(passes, grade, now, lesson_retired=False):
    kind = "quiz" if lesson_retired else "lesson"
    if grade == "fail":
        return kind, now + DAY, passes, "miss"
    passes += 1
    if passes > len(REPEAT_DAYS):
        return None, None, passes, "complete"
    return kind, now + REPEAT_DAYS[passes - 1] * DAY, passes, "repeat"


def _state(c, row, first_seen, legacy, last):
    if last:
        return last["nextKind"], fl._parse_ts(last["due"]), last["passes"], last["reason"]
    seen = [first_seen.get(lid) for lid in fl.taught_by(c)]
    if None in seen:
        return "lesson", fl._parse_ts(row.get("at")), 0, "first"
    # Import only actual grades. Old FSRS/fixed reps count attempts, including misses, and cannot stand in for passes.
    if legacy:
        at, grade = fl._parse_ts(legacy[-1]["at"]), legacy[-1]["grade"]
        passes = sum(r["grade"] == "pass" for r in legacy[:-1])
        if passes > len(REPEAT_DAYS):
            return None, None, passes, "complete"
        return _next_after_answer(passes, grade, at)
    return "quiz", max(seen) + DAY, 0, "first"


def _offers(now, events):
    every = fl.items()
    rows = {r["lid"]: r for r in fl.taught_rows(every)}
    level = fl.card_level()
    order = fl.serve_order(every, now)
    first_seen = fl._first_seen()
    legacy, latest, reduced = {}, {}, {}
    for review in fl.reviews():
        if review.get("cid") and review.get("grade") in ("pass", "fail") and fl._parse_ts(review.get("at")):
            legacy.setdefault(review["cid"], []).append(review)
    for seq, event in enumerate(events, 1):
        latest[event["practiceKey"]] = seq, event
        if event["action"] == "seen":
            for lesson_key in event["lessonKeys"]:
                at = fl._parse_ts(event["at"])
                if lesson_key not in first_seen or at < first_seen[lesson_key]:
                    first_seen[lesson_key] = at
        if event["action"] == "bad-similar" and event["similarTopic"]:
            reduced[event["similarTopic"]] = fl._parse_ts(event["at"])

    keys = {lid: fl.skey(row) for lid, row in rows.items()}
    tracks = {}
    for c in fl._cards():
        lid = c["lid"]
        cited = fl.taught_by(c)
        if c.get("retired") or not fl.served(c, level) or lid not in rows or any(l not in rows for l in cited):
            continue
        key = c.get("skey") or keys[lid]
        tracks.setdefault(key, []).append(c)

    offers = []
    for key, cards in tracks.items():
        seq, last = latest.get(key, (0, None))
        # Existing formats are alternative quizzes for one lesson, not extra repeat allowances.
        prior = last["cid"] if last else None
        past = sorted((r for c in cards for r in legacy.get(c["cid"], ())), key=lambda r: r["at"])
        if not prior and past:
            prior = past[-1]["cid"]
        c = min(cards, key=lambda c: (c["cid"] != prior, FORMATS.index(c["format"]), fl._idnum(c["cid"])))
        lid, cited = c["lid"], fl.taught_by(c)
        row = rows[lid]
        lesson_retired = bool(last and last.get("lessonRetired"))
        exposures = {l: min(ts for ts in (first_seen.get(l), first_seen.get(keys[l])) if ts)
                     for l in cited if l in first_seen or keys[l] in first_seen}
        kind, due, passes, reason = _state(c, row, exposures, past, last)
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
        offers.append(Offer(rank, view, c, row, passes, key, topic_key, [keys[l] for l in cited], lesson_retired))
    return sorted(offers, key=lambda offer: offer.rank)


def next_card(now=None):
    """Read the next due offer without consuming it. Quiz offers omit the expected answer and source."""
    offers = _offers(fl._now(now), _events())
    return offers[0].view if offers else None


def history():
    """The existing seen and review history plus the practice event ledger, in append order per stream."""
    return {"seen": fl.seen_rows(include_orphans=True), "reviews": fl.reviews(include_orphans=True),
            "practice": _events()}


def act(token, action, *, answer=None, rating=None, grade=None, now=None):
    """Apply an action from the human's shell to a due offer. Each accepted action appends one transition."""
    fl.human_only("record a practice action")
    now = fl._now(now)
    if action not in ("seen", "answer", "skip", "bad", "bad-similar"):
        raise fl.Refused("unknown practice action %r" % action)
    if action != "answer" and any(v is not None for v in (answer, rating, grade)):
        raise fl.Refused("answer, rating and grade are for the answer action")
    with fl._Lock():
        events = _events()
        offer = next((o for o in _offers(now, events) if o.view["token"] == token), None)
        if not offer:
            raise fl.Refused("practice card changed, was handled already, or is no longer due; get the next card")
        _, view, c, row, passes, key, topic_key, lesson_keys, lesson_retired = offer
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
            if kind == "lesson" and reason != "first":
                # The lesson was taught before. The separately offered quiz can still return.
                kind, due = "quiz", now + DAY
            else:
                kind, due, reason = None, None, "retired"
            if action == "bad-similar":
                record["similarTopic"] = topic_key
        record.update(nextKind=kind, due=fl._iso(due) if due else None, passes=passes, reason=reason,
                      lessonRetired=lesson_retired)
        return fl._append(EVENTS, record)
