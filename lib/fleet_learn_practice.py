"""The opt-in desk practice queue.

next_card() returns a lesson or one quiz with a token, or None when nothing is due.
act() accepts seen for lessons, answer for quizzes, and skip, bad or bad-similar
for either. A stale token is refused. An interrupted offer can be shown again.
history() returns practice transitions alongside legacy seen and review records.

Practice keeps one append-only transition per accepted action, under the existing
learning lock. It reuses card/source identities, lesson rendering and grading.
The existing lesson, due and review commands keep their own schedule and proof.

History follows source rows as cards join and split. A quiz after a lesson
and a lesson after a miss become due on the next local calendar day. The first
and second passes bring material back in 7 and 30 days, and the third completes
practice for that material. Skip defers the offer with a cap tied to its due
date. Bad retires only the material or detail format that was offered.
Bad-similar also defers cards with the same normalized topic for seven days
and ranks them behind unreduced topics afterward. An empty topic matches none.
"""

import datetime
import fcntl
import hashlib
import json
import os
import re
from collections import defaultdict, namedtuple
from dataclasses import dataclass, field

import fleet_learn as fl
import fleet_learn_lesson as lessons


DAY = datetime.timedelta(days=1)
REPEAT_DAYS = (7, 30)
EVENTS = "practice.jsonl"
FORMATS = ("short", "choice", "recall", fl.OUTCOME, "source", "explain", "apply")
ACTIONS = ("seen", "answer", "skip", "bad", "bad-similar")
KINDS = ("lesson", "quiz")
Offer = namedtuple("Offer", "rank view card row state key topic_key facts studies lesson_retired has_alternate")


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


def _valid_time(value):
    stamp = fl._parse_ts(value)
    return stamp is not None and 1 < stamp.year < 9999


def _valid_event(event):
    if not isinstance(event, dict) or event.get("kind") not in KINDS or event.get("action") not in ACTIONS:
        return False
    if not all(isinstance(event.get(k), str) and event[k] for k in ("cid", "ckey", "practiceKey", "reason")):
        return False
    if event.get("lid") is not None and not isinstance(event["lid"], str):
        return False
    if not _valid_time(event.get("at")) or type(event.get("passes")) is not int or event["passes"] < 0:
        return False
    if "nextKind" not in event or event["nextKind"] not in (*KINDS, None) or "due" not in event:
        return False
    if event["nextKind"] is not None and not _valid_time(event["due"]):
        return False
    if event["nextKind"] is None and event["due"] is not None:
        return False
    if event["action"] == "skip" and event["due"] is None:
        return False
    if "offerDue" in event and not _valid_time(event["offerDue"]):
        return False
    if event["action"] == "seen" or "lessonKeys" in event:
        keys = event.get("lessonKeys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            return False
    if "studyKeys" in event:
        keys = event["studyKeys"]
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return False
    if event["action"] == "answer":
        review = event.get("review")
        if not isinstance(review, dict) or review.get("grade") not in ("pass", "fail"):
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
                      and all(row.get(k) is None or isinstance(row[k], str) for k in ("skey", "cid", "ckey", "lid"))
                      and (not row.get("ckey") or "/" in row["ckey"])
                      and (row.get("at") is None or _valid_time(row["at"])))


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


@dataclass
class SourceHistory:
    seen: datetime.datetime | None = None
    study: set = field(default_factory=set)
    events: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    lesson_retired: bool = False
    retired_formats: set = field(default_factory=set)


@dataclass(frozen=True)
class State:
    kind: str
    due: datetime.datetime
    passes: int
    reason: str


@dataclass(frozen=True)
class Fact:
    key: str
    row: dict
    text: str
    requires_study: bool

    @property
    def digest(self):
        return _study_key(self.text, [self.key])


def _next_day(at, days=1):
    date = at.astimezone().date() + days * DAY
    return datetime.datetime.combine(date, datetime.time()).astimezone(datetime.timezone.utc)


def _after_grade(passes, grade, at, kind):
    if grade == "fail":
        return State(kind, _next_day(at), passes, "miss")
    if passes >= len(REPEAT_DAYS):
        return None
    return State(kind, at + REPEAT_DAYS[passes] * DAY, passes + 1, "repeat")


def _legacy_coverage(review, cards_by_key, cards_by_id, rows, by_source, by_owner):
    """Old records lack coverage. Prefer their saved card identity, then its work-item alias."""
    at = fl._parse_ts(review["at"])
    saved = review.get("ckey")
    if saved:
        skey, fmt = saved.rsplit("/", 1)
        if fmt != fl.OUTCOME:
            row = by_source.get(skey)
            return [skey] if row and _existed(row, at) else []
        exact = cards_by_key.get(saved, ())
        owner = skey.removeprefix("outcome:")
        aliases = cards_by_key.get(("alias", saved), ())
        candidates = exact or aliases
        owned = [r for r in by_owner.get(owner, ()) if _existed(r, at)]
        if review["grade"] == "fail":
            related = {owner, *(k for c in (*exact, *aliases) for k in c.get("keys") or ())}
            return [fl.skey(r) for key in related for r in by_owner.get(key, ()) if _existed(r, at)]
    else:
        candidates = cards_by_id.get(review.get("cid"), ())
        owned = []
    c = next((c for c in candidates if c["cid"] == review.get("cid")), None)
    c = c or next(iter(candidates), None)
    if not c:
        return [fl.skey(r) for r in owned] if len(owned) == 1 else []
    cited = [rows[lid] for lid in fl.taught_by(c) if lid in rows and _existed(rows[lid], at)]
    if owned and any(r not in owned for r in cited):
        # The current card's citations may have been replaced after a join.
        cited = [r for r in cited if r in owned]
    if not cited:
        anchor = rows.get(review.get("lid"))
        cited = [anchor] if anchor in owned else owned if len(owned) == 1 else []
    return [fl.skey(r) for r in cited]


def _existed(row, at):
    start = fl._parse_ts(row.get("at"))
    return start is None or start <= at


def _histories(events, seen_rows, reviews, cards, rows):
    histories = defaultdict(SourceHistory)
    cards_by_key, cards_by_id = defaultdict(list), defaultdict(list)
    by_owner, by_source = defaultdict(list), {}
    for row in rows.values():
        by_owner[fl.item_key(row)].append(row)
        by_source[fl.skey(row)] = row
    for c in cards:
        cards_by_id[c["cid"]].append(c)
        if c.get("skey"):
            cards_by_key[c["skey"] + "/" + c["format"]].append(c)
        if c["format"] == fl.OUTCOME:
            for key in c.get("keys") or ():
                cards_by_key[("alias", "outcome:" + key + "/" + fl.OUTCOME)].append(c)
    for r in seen_rows:
        at = fl._parse_ts(r.get("at"))
        if r.get("skey") and at:
            h = histories[r["skey"]]
            h.seen = min(h.seen or at, at)
    for seq, review in enumerate(reviews):
        if review.get("grade") not in ("pass", "fail") or not review.get("at") or review.get("unrecoverable"):
            continue
        for key in set(_legacy_coverage(review, cards_by_key, cards_by_id, rows, by_source, by_owner)):
            histories[key].reviews.append((seq, review))
    lids = {lid: fl.skey(row) for lid, row in rows.items()}
    shown, reduced = {}, {}
    for seq, event in enumerate(events, 1):
        track = event["practiceKey"], event["cid"]
        if event["action"] == "seen":
            shown[track] = event["lessonKeys"]
        material = event.get("lessonKeys") or shown.get(track) or [lids.get(event.get("lid"))]
        if event["action"] == "bad-similar" and event["similarTopic"]:
            reduced[event["similarTopic"]] = fl._parse_ts(event["at"])
        for key in set(material) - {None}:
            h = histories[key]
            h.events.append((seq, event))
            if event["action"] == "seen":
                h.study.update(event.get("studyKeys") or ())
                continue
            if event["action"] not in ("bad", "bad-similar"):
                continue
            fmt = event["ckey"].rsplit("/", 1)[-1]
            if fmt != fl.OUTCOME and event["kind"] == "lesson" and event["reason"] != "retired":
                h.lesson_retired = True
            else:
                h.retired_formats.add(fmt)
    return histories, reduced


def _grade_history(history):
    """Fold practice grades and legacy sittings in time order for one source."""
    grades = [(fl._parse_ts(r["at"]), 0, seq, r["grade"], r.get("cid")) for seq, r in history.reviews]
    grades += [(fl._parse_ts(e["at"]), 1, seq, e["review"]["grade"], e["cid"])
               for seq, e in history.events if e["action"] == "answer" and "review" in e]
    sittings = []
    for at, practice, _, grade, cid in sorted(grades):
        if not practice and sittings and not sittings[-1][0] and at < sittings[-1][1] + DAY:
            _, start, _, previous, _ = sittings[-1]
            sittings[-1] = (0, start, at, "fail" if "fail" in (previous, grade) else "pass", cid)
        else:
            sittings.append((practice, at, at, grade, cid))
    if not sittings:
        return 0, None, None, None
    _, _, at, grade, cid = sittings[-1]
    return min(3, sum(s[3] == "pass" for s in sittings[:-1])), at, grade, cid


def _state(fact, history, grades, now, lesson_retired=False):
    passes, graded_at, grade, _ = grades
    last = history.events[-1][1] if history.events else {}
    practice_seen = next((fl._parse_ts(e["at"]) for _, e in reversed(history.events) if e["action"] == "seen"), None)
    exposed = practice_seen or history.seen
    studied = exposed and (not fact.requires_study or fact.digest in history.study)
    kind = "quiz" if lesson_retired and studied else "lesson"
    if graded_at:
        state = _after_grade(passes, grade, graded_at, kind)
        if not state:
            return None
        if practice_seen and practice_seen >= state.due and studied:
            state = State("quiz", _next_day(practice_seen), state.passes, state.reason)
    elif studied:
        state = State("quiz", _next_day(exposed), 0, "first")
    else:
        state = State("lesson", fl._parse_ts(fact.row.get("at")) or now, 0, "first")
    if last.get("action") in ("bad", "bad-similar") and last["kind"] == "lesson" and kind == "quiz":
        state = State("quiz", max(state.due, _next_day(fl._parse_ts(last["at"]))), state.passes, state.reason)
    if last.get("action") == "skip" and (not graded_at or fl._parse_ts(last["at"]) >= graded_at):
        cap = _next_day(fl._parse_ts(last.get("offerDue")) or state.due, 7)
        state = State(state.kind, max(state.due, min(fl._parse_ts(last["due"]), cap)), state.passes, state.reason)
    return state


def _study_key(text, lesson_keys):
    payload = json.dumps([text, sorted(lesson_keys)])
    return hashlib.sha256(payload.encode()).hexdigest()


def _fact(row, text, requires_study=False):
    return Fact(fl.skey(row), row, text, requires_study or not fl.ground(text, row["quote"], allow_rewording=False))


def _outcome_facts(card, rows, calls):
    cited = list(dict.fromkeys(fl.taught_by(card)))
    parts = {r["lid"]: r["study"] for r in (card.get("grounding") or {}).get("rows") or ()
             if isinstance(r.get("study"), str) and r["study"]}
    if card.get("summary") == "command" and len(cited) == 1:
        parts[cited[0]] = card["answer"]
    for lid in dict.fromkeys(cited + (card.get("lids") or [])):
        if lid in rows:
            row = rows[lid]
            yield _fact(row, parts[lid], True) if lid in parts else _fact(row, fl.recall_answer(row, calls))


def _hidden_prompt(card, facts):
    # Compare words to detect punctuation-only changes such as an outcome
    # answer's terminal period or a title wrapped in quotes.
    def words(text):
        return " " + " ".join(re.findall(r"\w+", text.casefold())) + " "

    protected = [words(text) for f in facts for text in (f.text, f.row["quote"])]
    fallback = {
        "outcome": "What did this piece of work deliver?",
        "source": "What did the source say?",
        "apply": "Why was this approach used?",
        "explain": "What changed here?",
    }.get(card["format"], "What was learned here?")
    return next((p for p in (card["prompt"], fallback) if not any(t in words(p) for t in protected)), "?")


def _offer(card, facts, state, studies, histories, now, order, reduced,
           excluded_quotes=(), lesson_retired=False, has_alternate=False):
    row = facts[0].row
    key = card.get("skey") or facts[0].key
    topic = fl.topic_of(row)
    topic_key = " ".join(topic.casefold().split())
    reduced_at = reduced.get(topic_key)
    due = max(state.due, reduced_at + 7 * DAY) if reduced_at else state.due
    if due > now:
        return None
    view = {"cid": card["cid"], "lid": row["lid"], "topic": topic, "kind": state.kind,
            "due": fl._iso(due), "reason": state.reason}
    if state.kind == "quiz":
        view.update(format=card["format"], prompt=_hidden_prompt(card, facts))
        if card["format"] == "choice":
            view["options"] = card.get("options") or []
    else:
        view["lesson"] = lessons.lesson_model([f.row for f in facts])
        view["lesson"]["terms"] = [t for t in view["lesson"]["terms"] if t["quote"] not in excluded_quotes]
        view["lesson"]["study"] = [{"format": fmt, "text": fact.text} for fmt, fact in studies]
    sequences = [(f.key, histories[f.key].events[-1][0] if histories[f.key].events else 0) for f in facts]
    version = [sequences, key, state.passes, view, card["answer"], card.get("grounding")]
    view["token"] = hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()
    rank = (bool(reduced_at), state.reason == "first" and state.kind == "lesson", order(row),
            view["due"], fl._idnum(card["cid"]), tuple(f.key for f in facts))
    return Offer(rank, view, card, row, state, key, topic_key, facts, studies, lesson_retired, has_alternate)


def _offers(now, events):
    every = fl.items()
    taught = {r["lid"]: r for r in fl.taught_rows(every)}
    level = fl.card_level()
    order = fl.serve_order(every, now)
    cards, _ = _read_rows("cards.jsonl", _valid_card)
    seen, _ = _legacy_rows("seen.jsonl")
    reviews, _ = _legacy_rows("reviews.jsonl")
    histories, reduced = _histories(events, seen, reviews, cards, {r["lid"]: r for r in every})
    offers, detail, calls = [], defaultdict(list), [None]
    retired_quotes = defaultdict(set)
    for row in taught.values():
        for fmt in histories[fl.skey(row)].retired_formats:
            retired_quotes[fmt].add(row["quote"])
    for card in cards:
        lid = card["lid"]
        if card.get("retired") or not fl.served(card, level) or lid not in taught:
            continue
        if card["format"] != fl.OUTCOME:
            detail[lid].append(card)
            continue
        groups = defaultdict(list)
        for fact in _outcome_facts(card, taught, calls):
            h = histories[fact.key]
            if fl.OUTCOME in h.retired_formats:
                continue
            state = _state(fact, h, _grade_history(h), now)
            if state and state.due <= now:
                groups[state].append(fact)
        for state, facts in groups.items():
            row = facts[0].row
            answer = "\n".join(f.text for f in facts)
            item = {"keys": card.get("keys") or [], "rows": [f.row for f in facts]}
            selected = dict(card, lid=row["lid"], answer=answer, prompt=fl.outcome_prompt(item, row, answer))
            studies = [(fl.OUTCOME, f) for f in facts]
            offer = _offer(selected, facts, state, studies, histories, now, order, reduced, retired_quotes[fl.OUTCOME])
            if offer:
                offers.append(offer)
    for lid, formats in detail.items():
        row = taught[lid]
        h = histories[fl.skey(row)]
        variants = [(c, _fact(row, c["answer"])) for c in formats if c["format"] not in h.retired_formats]
        grades = _grade_history(h)
        prior = grades[-1]
        if h.events and h.events[-1][1]["action"] == "answer":
            prior = h.events[-1][1]["cid"]
        variants.sort(key=lambda v: (v[0]["cid"] != prior, FORMATS.index(v[0]["format"]), fl._idnum(v[0]["cid"])))
        for c, fact in variants:
            state = _state(fact, h, grades, now, h.lesson_retired)
            if state:
                studies = [(card["format"], f) for card, f in variants]
                offer = _offer(c, [fact], state, studies, histories, now, order, reduced,
                               excluded_quotes=retired_quotes[c["format"]],
                               lesson_retired=h.lesson_retired, has_alternate=len(variants) > 1)
                if offer:
                    offers.append(offer)
            break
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
        _, view, c, row, state, key, topic_key, facts, studies, lesson_retired, has_alternate = offer
        kind, reason, passes = state.kind, state.reason, state.passes
        lesson_keys = [f.key for f in facts]
        outcome = c["format"] == fl.OUTCOME
        record = {"at": fl._iso(now), "cid": c["cid"], "lid": row["lid"], "ckey": fl.ckey(c, row),
                  "practiceKey": key, "topic": view["topic"], "kind": kind, "action": action,
                  "lessonKeys": lesson_keys}
        if action == "seen":
            if kind != "lesson":
                raise fl.Refused("seen requires a lesson")
            kind, due = "quiz", _next_day(now)
            record["studyKeys"] = [fact.digest for _, fact in studies]
        elif action == "answer":
            if kind != "quiz":
                raise fl.Refused("answer requires a quiz")
            review = fl._grade_review(c, row, answer, rating, now, grade)
            following = _after_grade(passes, review["grade"], now, "quiz" if lesson_retired else "lesson")
            if following:
                kind, due, passes, reason = following.kind, following.due, following.passes, following.reason
            else:
                kind, due, passes, reason = None, None, len(REPEAT_DAYS) + 1, "complete"
            record.update(review=review, expected=c["answer"])
        elif action == "skip":
            record["offerDue"] = view["due"]
            due = min(_next_day(now), _next_day(fl._parse_ts(view["due"]), 7))
        else:
            if kind == "lesson":
                lesson_retired = True
            if not outcome and kind == "quiz" and has_alternate:
                due = now
            elif not outcome and kind == "lesson" and reason != "first":
                # The lesson was taught before. The separately offered quiz can still return.
                kind, due = "quiz", _next_day(now)
            else:
                kind, due, reason = None, None, "retired"
            if action == "bad-similar":
                record["similarTopic"] = topic_key
        record.update(nextKind=kind, due=fl._iso(due) if due else None, passes=passes, reason=reason,
                      lessonRetired=lesson_retired)
        return _append_event(record)
