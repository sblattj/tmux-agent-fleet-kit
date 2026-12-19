"""Lessons and quizzes in DECIDE's quiet view (issue #502). Off by default.

  fleet decisions lessons on|off     the switch (the human's shell or DECIDE)
  fleet decisions lessons pause      take the card down, so calls can be answered; it returns at the next redraw
  fleet decisions lessons next       show the next card at the next redraw
  fleet decisions lessons status     is it on, and is a card up (read-only, any role)
  fleet decisions lessons list       past cards and how they went (read-only, any role, no answers)

The practice queue (fleet_learn_practice) picks the material, grades and schedules. This file keeps the switch, the
count of answered calls and the card that is up. A quiz that is up blocks every answer path DECIDE has. A card counts as
up only while this state and the practice log can both be written (standing). If they can't be read or written, nothing
is blocked and calls work as if lessons were off.
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from contextlib import contextmanager

import fleet_mesh as mesh

CARD_EVERY = 5  # answered calls between two cards
DEADLINE = datetime.timedelta(minutes=30)  # the queue's own limit for a call that is due soon
LOCK_WAIT = float(os.environ["FLEET_DECIDE_LESSONS_LOCK_WAIT"]) \
    if os.environ.get("FLEET_DECIDE_LESSONS_LOCK_WAIT") else 2  # seconds; tests shorten it: FLEET_DECIDE_LESSONS_LOCK_WAIT (issue #611)
READ_LIMIT = float(os.environ["FLEET_DECIDE_LESSONS_READ_LIMIT"]) \
    if os.environ.get("FLEET_DECIDE_LESSONS_READ_LIMIT") else 5  # seconds for one read of the ledger; the env knob exists for tests
LIST_MAX = 20
STATE_FILE = "decisions-lessons.json"
TWO_STEP = ("recall", "outcome", "explain", "apply")  # the human compares their answer with the expected one
WORDS = {"ok": "seen", "skip": "skip", "bad": "bad", "bad and fewer like this": "bad-similar",
         "bad and don't show cards like this": "bad-similar"}
NAMED = {"ok lesson": "seen", "skip lesson": "skip", "bad lesson": "bad"}
DONE = {"seen": "Read.", "skip": "Skipped for today.", "bad": "That card won't come back.",
        "bad-similar": "That card won't come back, and cards like it will be rarer."}
NOWHERE = "That was for a card that is no longer on screen. Nothing was recorded."
QUIZ_UP = ("A quiz is up in DECIDE, so this can't answer a call. Answer or skip the quiz first. To answer calls "
           "without it, run fleet decisions lessons pause.")


class Unreadable(Exception):
    """Lesson data can't be used right now. Calls go on without it."""


class Busy(Unreadable):
    """Another command holds a lock or just changed the state. Not a fault, so ROUTE isn't told."""


# ---------------------------------------------------------------- state

def state_path():
    return os.path.join(mesh.state_dir(), STATE_FILE)


def read_state():
    """The saved state. Missing means off. A damaged file raises Unreadable."""
    try:
        with open(state_path(), "rb") as source:
            data = source.read()
    except FileNotFoundError:
        return {"on": False}
    except OSError as exc:
        raise Unreadable("%s: %s" % (STATE_FILE, exc.strerror)) from exc
    try:
        state = mesh.decode_json(data.decode("utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("on"), bool):
            raise ValueError
    except ValueError:
        raise Unreadable("%s is damaged (%s)" % (STATE_FILE, hashlib.sha256(data).hexdigest()[:8])) from None
    card = state.get("card")
    if not (isinstance(card, dict) and card.get("kind") in ("lesson", "quiz")
            and all(isinstance(card.get(key), str) and card[key] for key in ("token", "receipt"))):
        state["card"] = None
    elif card.get("step") == "rate" and not isinstance(card.get("answer"), str):
        card["step"] = "ask"
    if state["card"]:
        card["wait"] = card.get("wait") is True
        card["up"] = card.get("up") is True and not card["wait"]
    if not isinstance(state.get("missed"), list):
        state["missed"] = []
    return state


def save(state, force=False):
    """`off` and `pause` can go on without the lock, so a slower command must not write over them."""
    if force:
        state["turn"] = uuid.uuid4().hex
    elif read_state().get("turn") != state.get("turn"):
        raise Busy("%s was changed by another command" % STATE_FILE)
    try:
        mesh._atomic_write(state_path(), json.dumps(state) + "\n")
    except OSError as exc:  # without its file name, which has the process ID in it
        raise Unreadable("%s can't be written: %s" % (STATE_FILE, exc.strerror)) from exc


@contextmanager
def state_lock(force=False):
    """Serialize changes. `force` goes on without a lock that stays busy or can't be opened."""
    try:
        mesh._ensure_write_dir(state_path())
        lock = open(state_path() + ".lock", "a")
    except OSError as exc:
        if not force:
            raise Unreadable("%s.lock can't be opened: %s" % (STATE_FILE, exc.strerror)) from exc
        lock = None
    if lock is None:
        yield
        return
    with lock:
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    if force:
                        break
                    raise Busy("%s is locked by another command" % STATE_FILE) from None
                time.sleep(0.05)
        yield


def quiet():
    import fleet_decide_queue as queue
    return queue.quiet_setting(set()).get("quietQueue") is not False


def up(state, kind=None):
    card = state.get("card")
    return bool(state["on"] and card and card.get("up") is True and kind in (None, card["kind"]) and quiet())


def standing():
    """The state, once a card that is up in it has been checked: the state was just written and the practice log can be.
    Anything else raises Unreadable, and then no card is up, whatever the file says. A busy lock is not a fault."""
    state = read_state()
    if not up(state):
        return state
    try:
        with state_lock():
            state = read_state()
            if up(state):
                save(state)
                ask_practice("check_writable")
            return state
    except Busy:
        return read_state()


def quiz_is_up():
    """For the answer commands. Every fault means no, so lesson data can never stop a call."""
    try:
        return up(standing(), "quiz")
    except Exception:
        return False


def tell_route(exc):
    """One inbox line per fault, however often a redraw meets it. Busy is no fault."""
    if isinstance(exc, Busy):
        return
    text = "Lessons in DECIDE can't be used: %s. Calls go on as if lessons were off." % exc
    to = mesh.orch_name()
    key = "decide-lessons-" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
    try:
        mesh.append_once(mesh._inbox_path(to), {
            "id": key, "at": mesh.now(), "from": os.environ.get("FLEET_NAME") or mesh.desk_name(), "to": to,
            "text": text}, "id")
    except OSError:
        pass


# ---------------------------------------------------------------- how many calls were answered

def answered():
    """(id, time) per call the human answered. Elsewhere, overtaken and tabled calls have another status."""
    return [(row["id"], row["answeredAt"]) for row in mesh.decisions()
            if isinstance(row, dict) and row.get("status") == "answered" and row.get("via") != "doctor"
            and isinstance(row.get("id"), str) and isinstance(row.get("answeredAt"), str)]


def count_from_now():
    """The store keeps whole seconds, so also keep the IDs answered in this very second."""
    at = mesh.now()
    return {"at": at, "ids": [cid for cid, when in answered() if when >= at]}


def count(state):
    since = state.get("since")
    if not isinstance(since, dict) or not isinstance(since.get("at"), str):
        return 0
    ids = since.get("ids") if isinstance(since.get("ids"), list) else []
    return sum(when > since["at"] or when == since["at"] and cid not in ids for cid, when in answered())


# ---------------------------------------------------------------- the practice queue

@contextmanager
def time_limit():
    """A ledger held by a stuck process must not hold up the calls."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum, frame):
        raise Unreadable("the learning ledger didn't answer in %g seconds" % READ_LIMIT)

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, READ_LIMIT)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def ask_practice(call, *args):
    """Run one read or check_writable. Any failure in the learning data becomes Unreadable."""
    try:
        import fleet_learn_practice as practice
        with time_limit():
            return getattr(practice, call)(*args)
    except Unreadable:
        raise
    except OSError as exc:
        if isinstance(exc, PermissionError) and exc.errno is None:
            raise  # the caller guard, not a file
        # Without the file name: a temporary one differs each time.
        raise Unreadable("the learning ledger: %s" % (exc.strerror or exc)) from exc
    except Exception as exc:
        raise Unreadable("the learning ledger: %s %s" % (type(exc).__name__, exc)) from exc


def record(token, action, **fields):
    """Record through the one path DECIDE has. None means the card was handled or changed elsewhere."""
    import fleet_learn as learn
    import fleet_learn_practice as practice
    try:
        return practice.act_from_decide(token, action, lock_wait=LOCK_WAIT, **fields)
    except learn.Busy:
        raise Busy("the learning ledger is locked by another command") from None
    except learn.Refused:
        return None
    except PermissionError as exc:
        if exc.errno is None:
            raise
        raise Unreadable(str(exc)) from exc
    except Exception as exc:
        raise Unreadable("the learning ledger: %s %s" % (type(exc).__name__, exc)) from exc


# ---------------------------------------------------------------- drawing

def wrapped(text, width, lead="", follow=None):
    import fleet_decide_queue as queue
    return queue.wrap(text, width, lead, " " * len(lead) if follow is None else follow)


def same(text):
    """For comparing a quote with text already shown, so a full stop doesn't print it twice."""
    return " ".join(str(text or "").split()).rstrip(".")


def answer_lines(offer, width):
    """The expected answer and its source. Only for a card whose answer is saved or recorded."""
    lines = []
    for index, part in enumerate(offer["expected"].splitlines()):
        lines += wrapped(part, width, "Answer: " if not index else "        ")
    if same(offer["quote"]) not in same(offer["expected"]):
        lines += wrapped('"%s"' % offer["quote"], width, "  ")
    return lines + wrapped(offer["source"], width, "Source: ")


def quiz_lines(card, offer, width, waiting):
    view = offer["view"]
    lines = wrapped(view["prompt"], width, "Quiz: ")
    for letter, option in zip("abcd", view.get("options") or []):
        lines += wrapped(option, width, "  %s: " % letter)
    if card.get("step") == "rate":
        lines += wrapped(card["answer"], width, "You said: ") + answer_lines(offer, width)
        lines += wrapped("Were you right? Type right or wrong.", width)
    else:
        lines += wrapped("Type your answer, skip or bad.", width)
    if waiting:
        lines.append("%d call%s." % (waiting, " waits" if waiting == 1 else "s wait"))
    return lines


def lesson_lines(view, width):
    lesson = view["lesson"]
    lines = wrapped(view["topic"] or "something new", width, "Lesson: ")
    shown = set()

    def add(text, lead="  "):
        key = same(text)
        if key and key not in shown:
            shown.add(key)
            lines.extend(wrapped(text, width, lead))

    for item in lesson["study"]:
        add(item.get("prompt"))
        for part in item["text"].splitlines():
            add(part, "    " if item.get("prompt") else "  ")
    for item in lesson["context"]:
        if not any(same(item["quote"]) in text for text in shown):
            add('"%s"' % item["quote"])
        lines += wrapped(item["source"], width, "  Source: ")
    return lines


def lesson_hint(calls):
    """With exactly one call on screen a bare ok could mean either, so name the lesson."""
    return "Type ok lesson, skip lesson or bad lesson." if calls == 1 else "Type ok, skip or bad."


def end_showing(state):
    """A lesson the human passed over. The second time counts as skip, so it stops coming up today."""
    card, state["card"] = state["card"], None
    if card["token"] not in state["missed"]:
        state["missed"] = (state["missed"] + [card["token"]])[-50:]
        return
    try:
        record(card["token"], "skip")
        state["missed"].remove(card["token"])
    except Busy:
        pass
    except Unreadable as exc:
        tell_route(exc)


def take_down(wait=False):
    """Open the answer commands again. True if a card was up. It returns at the next redraw, or with `wait` after five
    more answers. If the state can't be written this does nothing, and standing() keeps the card from counting as up."""
    try:
        with state_lock(force=True):
            state = read_state()
            if not up(state):
                return False
            state["card"].update(up=False, wait=wait)
            if wait:
                state["since"] = count_from_now()
            save(state, force=True)
            return True
    except (Unreadable, OSError):
        return False


def draw(width):
    """The card for this redraw: {lines, quiz, receipt}, or None. A redraw is the human's screen, so it also brings
    back a card that a deadline or `lessons pause` took down."""
    try:
        if not read_state()["on"] or not quiet():
            return None
        import fleet_decide_queue as queue
        _, _, calls, _, _, _, now = queue.view(None, [])
        snoozed = mesh._read_json(os.path.join(mesh.state_dir(), "decisions-ui-state.json")) or {}
        snoozed = snoozed.get("snoozed") if isinstance(snoozed, dict) else None
        snoozed = snoozed if isinstance(snoozed, dict) else {}
        fresh = [call for cid, call in calls.items()
                 if not call["stale"] and (queue.stale.parse_iso(snoozed.get(cid)) or now) <= now]
        due = [queue.stale.parse_iso(call["dueAt"]) for call in fresh]
        urgent = any(at and at <= now + DEADLINE for at in due)
        with state_lock():
            state = read_state()
            return _draw(state, width, urgent, len(fresh)) if state["on"] else None
    except Exception as exc:
        tell_route(exc)
        take_down()
        return None


def _draw(state, width, urgent, waiting):
    answers = count(state)
    card = state["card"]
    if card and card["kind"] == "lesson" and card.get("up") and answers:
        end_showing(state)
        save(state)
        card = None
    if urgent:
        if card and card.get("up"):
            card["up"] = False
            save(state)
        if state.get("want"):
            return {"lines": ["A call is due soon, so it comes before the card."], "quiz": False, "receipt": None}
        return None
    enough, asked = answers >= CARD_EVERY, state.get("want") is True
    if not (asked or enough or card and not card.get("wait")):
        return None
    notice = []
    try:
        offer = ask_practice("offer_for_decide", card["token"]) if card else None
        if card and not offer:
            notice = ["The last card was handled or changed elsewhere."]
            card = None
        if not card and (asked or enough):
            view = ask_practice("next_card")
            offer = ask_practice("offer_for_decide", view["token"]) if view else None
            if offer:
                card = {"token": view["token"], "kind": view["kind"], "step": "ask"}
        if offer:
            ask_practice("check_writable")  # a card that can't be recorded would come back at every redraw
            lines = (quiz_lines(card, offer, width, waiting) if card["kind"] == "quiz"
                     else lesson_lines(offer["view"], width))
    except Exception as exc:
        # Wait for the next five answers before trying again, so a broken ledger doesn't slow every redraw.
        if card:
            card.update(up=False, wait=True)
        state.update(card=card, since=count_from_now(), want=False)
        save(state)
        tell_route(exc)
        return None
    state.update(card=card, want=False)
    if card and not card.get("up"):
        card.update(up=True, wait=False, receipt="%s-%s" % (card["kind"], uuid.uuid4().hex))
        state["since"] = count_from_now()
    elif enough and not card:
        state["since"] = count_from_now()
    save(state)
    if card:
        return {"lines": notice + lines, "quiz": card["kind"] == "quiz", "receipt": card["receipt"]}
    if asked:
        notice.append("Nothing to learn right now.")
    return {"lines": notice, "quiz": False, "receipt": None} if notice else None


# ---------------------------------------------------------------- what the human types

def say(lines):
    print("\n".join(lines))


def redraw(code):
    import fleet_decide_queue as queue
    try:
        queue.show(receipt=True)
    except OSError as exc:  # no view receipt can be saved, with or without lessons
        print("The calls can't be drawn here: %s. Run fleet decisions ll." % exc.strerror)
        return code or 1
    return code


def nowhere(text=NOWHERE):
    print(text)
    return redraw(4)


def normal(text):
    return " ".join(text.replace("’", "'").casefold().split()).rstrip(".!")


def handle(words, receipt):
    """Take DECIDE's input before any call path sees it. Returns an exit code, or None when it isn't for lessons."""
    text = normal(words)
    if text in ("lessons on", "lessons off"):
        code = switch(text.endswith("on"))
        return redraw(code) if quiet() else code
    if text == "learn list":
        return show_list()
    if text == "learn":
        return ask_next(typed=True)
    for_quiz = bool(receipt) and not receipt.startswith("lesson-")
    try:
        state = standing()
    except Unreadable as exc:
        tell_route(exc)
        state = {"on": False}
    card = state.get("card")
    current = up(state) and receipt == card["receipt"]
    if for_quiz and not (current and card["kind"] == "quiz"):
        return nowhere()
    if up(state, "quiz"):
        if not current:
            return nowhere("A quiz is up, and this came without its card receipt. Nothing was recorded.")
        return at_quiz(words, receipt)
    if text in WORDS or text in NAMED:
        if current:
            return at_lesson(text, receipt)
        if receipt:
            return nowhere()
        if up(state):
            return nowhere("A lesson is up, and this came without its card receipt. Nothing was recorded.")
    return None


@contextmanager
def card_on_screen(receipt):
    """Lock the state and yield it, with the card None if it changed since the receipt was checked."""
    with state_lock():
        state = read_state()
        if not up(state) or state["card"]["receipt"] != receipt:
            state["card"] = None
        yield state


def failed(exc):
    """Nothing was recorded. A busy ledger keeps the card. Any other fault takes it down and shows the calls."""
    if isinstance(exc, Busy):
        print("The learning data is busy. Nothing was recorded. Try again.")
        return 1
    tell_route(exc)
    take_down(wait=True)
    print("Lessons can't be used right now. Nothing was recorded.")
    return redraw(1)


def finish(receipt, action, lines, **fields):
    """Record one action for the card that is up, then show the calls again."""
    try:
        with card_on_screen(receipt) as state:
            card = state["card"]
            event = None
            if card:
                event = record(card["token"], action, **fields)
                state.update(card=None, since=count_from_now())
                state["missed"] = [token for token in state["missed"] if token != card["token"]]
                try:
                    save(state)
                except (Unreadable, OSError):
                    pass  # the next redraw finds the card handled and drops it
    except (Unreadable, OSError) as exc:
        return failed(exc)
    if not event:
        return nowhere("That card was handled or changed elsewhere. Nothing was recorded.")
    say(lines(event) + [""])
    return redraw(0)


def shown_calls():
    """How many calls the last redraw put on screen. None if that can't be read."""
    import fleet_decide_queue as queue
    try:
        displayed = queue.queue_state(os.path.join(mesh.state_dir(), queue.STATE_FILE), set()).get("displayed")
    except (OSError, ValueError):
        return None
    return sorted(displayed) if isinstance(displayed, dict) else None


def at_lesson(text, receipt):
    """ok, skip and bad go to the lesson with no call or two calls on screen. With exactly one, ok could also be meant
    for the call, so nothing is recorded until the human names the lesson."""
    calls = shown_calls()
    if text in ("ok", "skip", "bad") and (calls is None or len(calls) == 1):
        call = calls[0] if calls else "the call"
        print("Did you mean the lesson or %s? Type %s lesson, or answer %s with its number and letter. "
              "Nothing was recorded." % (call, text, call))
        return 4
    action = WORDS.get(text) or NAMED[text]
    return finish(receipt, action, lambda event: [DONE[action]])


def call_words(words):
    """Text at a quiz that clearly names an open call, or is a queue command, as the human should type it after the quiz.
    Such text is never a quiz answer. "" for any other text."""
    import fleet_calls_table as table
    text = words.strip().rstrip(".! ")
    label = r"([1-9]\d*(?:[b-z](?:[1-9]\d*)?)?)"  # a card label: 3, or 3b for a later version (#950)
    sent = re.fullmatch(r"(?:(not)[\s-]+)?(sent|send(?=.*\d))(?:[\s#]*0*%s)?" % label, text, re.I)
    if sent:  # the send path takes only the plain form, so "sent #02" becomes "sent 2"
        return " ".join(filter(None, sent.groups())).lower() if sent[3] else " ".join(filter(None, sent.groups()))
    one_send = r"(not[\s-]+)?(sent|send)[\s#]*0*" + label
    if re.fullmatch(r"%s(?:[\s,;.&!]*(?:and\s+)?%s)+" % (one_send, one_send), text, re.I):  # a line of them, issue #896
        return " ".join(("not " if no else "") + verb + " " + number.lower()
                        for no, verb, number in re.findall(one_send, text, re.I))
    if re.fullmatch(r"later(\s+Q?[1-9]\d*)?(\s+(until\s+)?(tomorrow|\d\S*))?", text, re.I):
        return text
    opened = {row["id"]: row for row in mesh.decisions() if row.get("status") == "open"}
    asked = re.fullmatch(r"Q([1-9]\d*)\??|([1-9]\d*)\?", text, re.I)
    if asked:
        return text if "Q" + (asked[1] or asked[2]) in opened else ""
    one = r"Q?([1-9]\d*)\s*([a-z])"
    if not re.fullmatch(r"(?:%s\s*)+" % one, text, re.I | re.ASCII):
        return ""
    named = any("Q" + cid in opened and letter.lower() in
                [option["letter"] for option in table.call_entry(opened["Q" + cid])["options"]]
                for cid, letter in re.findall(one, text, re.I | re.ASCII))
    return text if named else ""


def at_quiz(words, receipt):
    import fleet_decide_queue as queue
    import fleet_learn as learn
    text = normal(words)
    if text in WORDS and text != "ok":  # ok can be an answer
        return finish(receipt, WORDS[text], lambda event: [DONE[WORDS[text]]])
    if not text:
        print("Type your answer, skip or bad.")
        return 4
    command = call_words(words)
    if command:
        print("A quiz is up. Answer it or type skip, then %s." % queue.plain(command))
        return 4
    width = max(12, queue.table.term_width())
    try:
        card = read_state()["card"]
        offer = ask_practice("offer_for_decide", card["token"]) if card else None
        if not offer:
            return redraw(4)  # the redraw says that the card was handled elsewhere
        view = offer["view"]
        if view["format"] in TWO_STEP:
            if card.get("step") != "rate":
                return commit_answer(words, receipt, offer, width)
            if text not in ("right", "wrong"):
                print("Type right or wrong. Your answer is saved.")
                return 4
            return finish(receipt, "answer", lambda event: ["Saved."], answer=card["answer"],
                          grade="pass" if text == "right" else "fail")
        if view["format"] == "choice":
            options = view.get("options") or []
            picked = learn._choice_pick({"options": options}, words)
            words = next((option for option in options if normal(option) == normal(picked)), None)
            if words is None:
                print("Type one of %s, or skip." % ", ".join("abcd"[:len(options)]))
                return 4
    except (Unreadable, OSError) as exc:
        return failed(exc)
    return finish(receipt, "answer", lambda event: [
        "Right." if event["review"]["grade"] == "pass" else "Wrong."] + answer_lines(offer, width), answer=words)


def commit_answer(words, receipt, offer, width):
    """Save the human's answer first. Only then does the expected one go on screen."""
    with card_on_screen(receipt) as state:
        card = state["card"]
        if card and card.get("step") != "rate":
            # A new receipt, so the same input sent twice can't also grade the answer.
            card.update(step="rate", answer=words, receipt="quiz-" + uuid.uuid4().hex)
            save(state)
    if not card:
        return nowhere()
    say(quiz_lines(card, offer, width, 0))
    print("Card receipt: " + card["receipt"])
    return 0


# ---------------------------------------------------------------- commands

def switch(on):
    try:
        with state_lock(force=not on):
            try:
                state = read_state()
            except Unreadable:
                state = {"on": False}
            if on and not state["on"]:
                save({"on": True, "since": count_from_now(), "card": None, "missed": []}, force=True)
            elif not on and (state["on"] or os.path.lexists(state_path())):
                try:
                    save({"on": False}, force=True)
                except Unreadable:
                    try:
                        os.unlink(state_path())  # no file means off, and a full disk still allows this
                    except OSError:
                        pass
                    if os.path.lexists(state_path()):
                        raise
    except Unreadable as exc:
        print("Lessons can't be switched %s: %s.%s" % ("on" if on else "off", exc, "" if on else (
            " No card stops a call while that lasts. Type lessons off again once it is fixed.")))
        return 1
    if not on:
        print("Lessons are off.")
    else:
        print("Lessons are on. A card comes after every %d answered calls.%s" % (
            CARD_EVERY, "" if quiet() else " Cards show in the quiet view only."))
    return 0


def pause():
    """Take the card down so DECIDE can answer calls. What is typed for the old screen still goes nowhere."""
    try:
        standing()
    except Unreadable as exc:
        tell_route(exc)
        take_down(wait=True)
        print("Lessons can't be used: %s. No card stops a call." % exc)
        return 0
    print("The card is down. It comes back when the queue is next drawn with a receipt." if take_down()
          else "No card is up.")
    return 0


def ask_next(typed=False):
    """Only typed input draws. A draw from another shell would end the receipts DECIDE holds."""
    if not quiet():
        print("Cards show in the quiet view only.")
        return 1
    try:
        with state_lock():
            state = read_state()
            if not state["on"]:
                print("Lessons are off. Type lessons on.")
                return 1
            # A lesson comes down at the next draw once a call was answered, so it doesn't count as up here.
            if not up(state) or state["card"]["kind"] == "lesson" and count(state):
                state["want"] = True
                save(state)
    except Unreadable as exc:
        tell_route(exc)
        print("Lessons can't be used right now.")
        return redraw(1) if typed else 1
    if typed:
        return redraw(0)
    print("The next card comes when DECIDE draws the queue.")
    return 0


def show_status():
    try:
        # The check writes, so a lane that may only look gets what the file says.
        state = standing() if mesh.human_caller(allow_decide=True) else read_state()
    except Unreadable as exc:
        print("Lessons can't be used: %s. Calls work as if lessons were off. Type lessons off, then lessons on." % exc)
        return 1
    if not state["on"]:
        print("Lessons are off.")
        return 0
    print("Lessons are on. A card comes after every %d answered calls. Since the last one: %d." % (
        CARD_EVERY, count(state)))
    if up(state):
        print("A %s is up." % state["card"]["kind"])
    elif state["card"]:
        print("A card waits.")
    return 0


def past_cards():
    """(event, title) for the newest cards. A title is a quiz question the practice queue checked for its answer."""
    import fleet_learn as learn
    import fleet_learn_practice as practice
    rows = {row["lid"]: row for row in learn.items(include_retired=True)}
    cards = {card["cid"]: card for card in practice._read_rows("cards.jsonl", practice._valid_card)[0]}
    out = []
    for event in practice.history()["practice"][-LIST_MAX:]:
        row, card = rows.get(event.get("lid")), cards.get(event["cid"])
        title = None
        if row and card:
            try:
                title = practice._quiz_prompt(card, practice._fact(row, card["answer"]))
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        out.append((event, title or event["cid"]))
    return out


def show_list():
    import fleet_decide_queue as queue
    try:
        with time_limit():
            cards = past_cards()
    except Exception as exc:
        print("Past cards can't be read: %s" % queue.plain(exc))
        return 1
    if not cards:
        print("No past cards.")
    width = max(40, queue.table.term_width())
    for event, title in reversed(cards):
        how = {"seen": "read", "skip": "skipped"}.get(event["action"], "bad")
        if event["action"] == "answer":
            how = "right" if (event.get("review") or {}).get("grade") == "pass" else "wrong"
        say(wrapped(title, width, "%s  %-6s  %-7s  " % (event["at"][:10], event["kind"], how)))
    return 0


def main(args):
    import fleet_decisions as decisions
    verbs = {"on": lambda: switch(True), "off": lambda: switch(False), "pause": pause, "next": ask_next,
             "status": show_status, "list": show_list}
    if len(args) != 1 or args[0] not in verbs:
        bad = " ".join(args) or "(none)"  # issue #783: name what was refused
        sys.stderr.write("lessons: unknown argument %s; usage: fleet decisions lessons on|off|pause|next|status|list\n"
                         % bad)
        return 2
    if args[0] not in ("status", "list"):
        decisions.human_only("change lessons")
    return verbs[args[0]]()
