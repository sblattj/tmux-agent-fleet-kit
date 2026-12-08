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


def _read_rows(name, valid_row):
    valid, skipped = [], 0
    try:
        with open(fl._p(name), "rb") as log:
            fcntl.flock(log.fileno(), fcntl.LOCK_SH)
            for line in log:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line.decode("utf-8"))
                except ValueError:
                    skipped += 1
                    continue
                if valid_row(row):
                    valid.append(row)
                else:
                    skipped += 1
    except FileNotFoundError:
        pass
    return valid, skipped


def _events():
    return _read_rows(EVENTS, _valid_event)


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
    if event["action"] == "seen" or "lessonKeys" in event:
        keys = event.get("lessonKeys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            return False
    if "studyKeys" in event:
        keys = event["studyKeys"]
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return False
    if event["action"] == "bad-similar":
        return isinstance(event.get("similarTopic"), str)
    return True


def _valid_card(card):
    if (not isinstance(card, dict) or card.get("format") not in FORMATS
            or not all(isinstance(card.get(k), str) and card[k] for k in ("lid", "cid", "prompt", "answer"))):
        return False
    if card.get("skey") is not None and not isinstance(card["skey"], str):
        return False
    for name in ("keys", "lids", "options"):
        seq = card.get(name)
        if seq is not None and (not isinstance(seq, list) or not all(isinstance(x, str) for x in seq)):
            return False
    grounding = card.get("grounding") or {}
    if not isinstance(grounding, dict):
        return False
    cited = grounding.get("rows") or []
    return isinstance(cited, list) and all(isinstance(r, dict) and isinstance(r.get("lid"), str) for r in cited)


def _legacy_rows(name):
    return _read_rows(name, lambda row: isinstance(row, dict)
                      and all(row.get(k) is None or isinstance(row[k], str) for k in ("skey", "cid", "ckey", "lid")))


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
    # even if several formats were reviewed. Every format must pass.
    sittings = []
    for _, review in legacy:
        at = fl._parse_ts(review["at"])
        passed = review["grade"] == "pass"
        if not sittings or at >= sittings[-1][0] + DAY:
            sittings.append((at, at, passed))
        else:
            start, _, previous = sittings[-1]
            sittings[-1] = (start, at, previous and passed)
    _, at, passed = sittings[-1]
    passes = min(len(REPEAT_DAYS) + 1, sum(ok for _, _, ok in sittings[:-1]))
    return _next_after_answer(passes, "pass" if passed else "fail", at)


def _state(row, seen, legacy, last, lesson_retired):
    if last:
        kind, due, passes, reason = last["nextKind"], fl._parse_ts(last["due"]), last["passes"], last["reason"]
        later_misses = [fl._parse_ts(r["at"]) for _, r in legacy if r["grade"] == "fail"
                        and fl._parse_ts(r["at"]) > fl._parse_ts(last["at"])]
        if later_misses:
            kind, due, passes, reason = _next_after_answer(passes, "fail", max(later_misses), lesson_retired)
        if kind is None and reason == "retired":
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


def _aliases(card, key):
    return {key, *("outcome:" + k for k in card.get("keys", []) or [])} if card["format"] == fl.OUTCOME else {key}


def _transitions(events, row_keys):
    """Index transitions and recover material coverage for earlier records."""
    tracks, shown = {}, {}
    for seq, event in enumerate(events, 1):
        key = event["practiceKey"]
        if event["action"] == "seen":
            shown[key] = event["lessonKeys"]
        material = event.get("lessonKeys") or shown.get(key) or [row_keys.get(event.get("lid"), key)]
        tracks.setdefault(key, []).append((seq, event, set(material)))
    return tracks


def _outcome_material(card, key, transitions, rows, keys):
    """Carry absorbed material and scoped retirements across a work-item join."""
    cited = fl.taught_by(card)
    inherited, retired, retired_lessons = set(), set(), set()
    for _, event, material in transitions:
        if event["practiceKey"] != key:
            inherited.update(material)
        if event["action"] not in ("bad", "bad-similar"):
            continue
        if event["kind"] == "quiz" or event["reason"] == "retired":
            retired.update(material)
        else:
            retired_lessons.update(material)
    members = card.get("lids") or ()
    candidates = list(dict.fromkeys(cited + [lid for lid in members if keys.get(lid) in inherited]))
    candidates = [lid for lid in candidates if lid in rows and keys[lid] not in retired]
    if not candidates and inherited:
        # The joined summary can cite only the absorbed card's retired material.
        # Finishers from the surviving item can still be taught.
        candidates = [lid for lid in members if lid in rows and keys[lid] not in retired
                      and rows[lid]["kind"] in fl.FINISHING_KINDS]
    active = [lid for lid in candidates if keys[lid] not in retired_lessons]
    excluded = retired | (retired_lessons if active else set())
    return active or candidates, {rows[lid]["quote"] for lid in members if keys.get(lid) in excluded}


def _study_key(text, lesson_keys):
    payload = json.dumps([text, sorted(lesson_keys)])
    return hashlib.sha256(payload.encode()).hexdigest()


def _needs_study(card, cited_rows):
    """Legacy seen rows attest to source quotes, without added answer material."""
    if card["format"] == fl.OUTCOME:
        return (card.get("summary") == "command" or "  [picked " in card["answer"]
                or any(r.get("answer") and not fl.ground(r["answer"], r["quote"]) for r in cited_rows))
    return not fl.ground(card["answer"], cited_rows[0]["quote"])


def _offers(now, events):
    every = fl.items()
    rows = {r["lid"]: r for r in fl.taught_rows(every)}
    level = fl.card_level()
    order = fl.serve_order(every, now)
    cards, _ = _read_rows("cards.jsonl", _valid_card)
    seen_rows, _ = _legacy_rows("seen.jsonl")
    review_rows, _ = _legacy_rows("reviews.jsonl")
    first_seen, study_seen = {}, {}
    for r in seen_rows:
        at = fl._parse_ts(r.get("at"))
        if r.get("skey") and at:
            k = r["skey"]
            first_seen[k] = min(first_seen.get(k, at), at)
    legacy, reduced, retired_quizzes = {}, {}, set()
    for seq, review in enumerate(review_rows):
        identity = review.get("ckey") or review.get("cid")
        if (identity and not review.get("unrecoverable")
                and review.get("grade") in ("pass", "fail") and fl._parse_ts(review.get("at"))):
            legacy.setdefault(identity, []).append((seq, review))
    for event in events:
        if event["action"] == "seen":
            at = fl._parse_ts(event["at"])
            for digest in event.get("studyKeys") or ():
                study_seen[digest] = min(study_seen.get(digest, at), at)
            for lesson_key in event["lessonKeys"]:
                if lesson_key not in first_seen or at < first_seen[lesson_key]:
                    first_seen[lesson_key] = at
        if event["action"] == "bad-similar" and event["similarTopic"]:
            reduced[event["similarTopic"]] = fl._parse_ts(event["at"])
        if event["kind"] == "quiz" and event["action"] in ("bad", "bad-similar"):
            retired_quizzes.add(event["ckey"])

    by_lid = {r["lid"]: fl.skey(r) for r in every}
    keys = {lid: by_lid[lid] for lid in rows}
    transitions = _transitions(events, by_lid)
    tracks = {}
    for c in cards:
        lid = c["lid"]
        cited = fl.taught_by(c)
        if c.get("retired") or not fl.served(c, level) or lid not in rows or any(l not in rows for l in cited):
            continue
        if c["format"] != fl.OUTCOME and fl.ckey(c, rows[lid]) in retired_quizzes:
            continue
        key = c.get("skey") or keys[lid]
        tracks.setdefault(key, []).append(c)

    offers = []
    for key, cards in tracks.items():
        aliases = _aliases(cards[0], key)
        timeline = sorted(t for alias in aliases for t in transitions.get(alias, ()))
        outcome = cards[0]["format"] == fl.OUTCOME
        cited, excluded_quotes = (_outcome_material(cards[0], key, timeline, rows, keys)
                                  if outcome else ([cards[0]["lid"]], set()))
        if not cited:
            continue
        material = {keys[lid] for lid in cited}
        relevant = [(seq, e) for seq, e, coverage in timeline
                    if material & coverage or (e["practiceKey"] == key and e["action"] in ("seen", "answer", "skip"))]
        seq, last = relevant[-1] if relevant else (0, None)
        if last and last["kind"] == "lesson" and last["reason"] == "retired":
            continue
        # Existing formats are alternative quizzes for one lesson, not extra repeat allowances.
        prior = last["cid"] if last else None
        review_keys = {c["cid"] for c in cards} | {fl.ckey(c, rows[c["lid"]]) for c in cards}
        if outcome:
            review_keys.update(alias + "/" + fl.OUTCOME for alias in aliases)
        past = sorted((r for identity in review_keys for r in legacy.get(identity, ())),
                      key=lambda r: (fl._parse_ts(r[1]["at"]), r[0]))
        if not prior and past:
            prior = past[-1][1]["cid"]
        c = min(cards, key=lambda c: (c["cid"] != prior, FORMATS.index(c["format"]), fl._idnum(c["cid"])))
        lid = c["lid"] if c["lid"] in cited or not outcome else cited[0]
        row = rows[lid]
        cited_rows = [rows[l] for l in cited]
        if outcome and cited != fl.taught_by(c):
            calls = [None]
            answer = "\n".join(fl.recall_answer(r, calls) for r in cited_rows)
            item = {"keys": c.get("keys") or [], "rows": cited_rows}
            c = dict(c, lid=lid, answer=answer, prompt=fl.outcome_prompt(item, row, answer))
            cards = [c]
        seen = [first_seen.get(keys[l]) for l in cited]
        lesson_keys = [keys[l] for l in cited]
        if _needs_study(c, cited_rows):
            seen.append(study_seen.get(_study_key(c["answer"], lesson_keys)))
        lesson_retired = bool(last and last.get("lessonRetired") and None not in seen)
        kind, due, passes, reason = _state(row, seen, past, last, lesson_retired)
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
            view["lesson"] = lessons.lesson_model(cited_rows)
            view["lesson"]["terms"] = [t for t in view["lesson"]["terms"] if t["quote"] not in excluded_quotes]
            view["lesson"]["study"] = [{"format": card["format"], "text": card["answer"]} for card in cards]
        version = [seq, key, passes, view, c.get("answer"), c.get("grounding")]
        view["token"] = hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()
        rank = (bool(reduced_at), reason == "first" and kind == "lesson", order(row),
                view["due"] or "", fl._idnum(c["cid"]))
        offers.append(Offer(rank, view, c, row, passes, key, topic_key, lesson_keys, lesson_retired,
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
    cards, skipped_cards = _read_rows("cards.jsonl", _valid_card)
    seen, skipped_seen = _legacy_rows("seen.jsonl")
    reviews, skipped_reviews = _legacy_rows("reviews.jsonl")
    return {"seen": fl._resolve([r for r in seen if r.get("skey")], cards=cards),
            "reviews": fl._resolve(reviews, cards=cards), "practice": events, "skippedPracticeRows": skipped,
            "skippedCardRows": skipped_cards, "skippedSeenRows": skipped_seen, "skippedReviewRows": skipped_reviews}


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
                  "practiceKey": key, "topic": view["topic"], "kind": kind, "action": action,
                  "lessonKeys": lesson_keys}
        if action == "seen":
            if kind != "lesson":
                raise fl.Refused("seen requires a lesson")
            kind, due = "quiz", now + DAY
            record["studyKeys"] = [_study_key(s["text"], lesson_keys) for s in view["lesson"]["study"]]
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
