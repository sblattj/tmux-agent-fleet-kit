"""Did the human just type this in DECIDE? For `fleet sleep|wake --words` (issue #1077).

A Claude transcript shows more than typed text as user turns: other sessions' messages, relay text, hook output, task
notices and tool results. Only a row that Claude marks as typed by a person counts, only while it is recent, only once,
and only when the whole message is a plain request: a question, a "don't", or a longer text that mentions sleep is none.

This can't be proof. Keys the kit sends through tmux are marked as typed too; that text opens with a mark of its own
(fleet_learn_turns.KIT_PREFIX) and is dropped here, but a program that types without one can't be told from a person. So a
sleep is never started from here: DECIDE hands the request to ROUTE. A wake is, since it only lets the fleet go on.
Python 3.8+ stdlib only."""
import json
import os
import re

import fleet_burn
import fleet_learn_turns
import fleet_pause as fp

RECENT = 1800  # seconds; FLEET_SLEEP_WORDS_AGE
NICE = r"(?:(?:ok|okay|yes|hey|hi|decide|please|pls|now|then|so|and|go ahead|go ahead and)[,:]? )*"
END = r"(?: (?:now|please|pls|thanks|thank you))*"
UNTIL = r"(?: (?:until|till) (?P<until>[\w:+. -]+?))?"
FLEET = r"(?:the |this |my )?(?:whole |entire )?fleet"
ASKS = {"sleep": re.compile(NICE + r"(?:(?:put|send) " + FLEET + r" (?:to sleep|to bed|asleep)|sleep " + FLEET + r"|fleet sleep)"
                            + UNTIL + END, re.I),
        "wake": re.compile(NICE + r"(?:wake (?:up )?" + FLEET + r"(?: up)?|fleet wake(?: up)?)" + END, re.I)}


class Refused(Exception):
    pass


def flat(text):
    return " ".join(str(text or "").split())


def request(what, text):
    """The match of TEXT as a plain request to sleep or wake, or None."""
    return ASKS[what].fullmatch(re.sub(r"[.!]+$", "", flat(text)))


def typed_rows(path):
    """(id, epoch, text) of each message a person typed, oldest first."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            if '"human"' not in ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(r, dict) or r.get("isSidechain") or r.get("isMeta") or r.get("isCompactSummary"):
                continue
            if r.get("type") == "attachment":  # typed while a turn ran
                a = r.get("attachment")
                if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("isMeta"):
                    continue
                origin, body = a.get("origin"), a.get("prompt")
            elif r.get("type") == "user" and r.get("promptSource") == "typed" and not r.get("turnOrigin"):
                origin, body = r.get("origin"), (r.get("message") or {}).get("content")
            else:
                continue
            if not isinstance(origin, dict) or origin.get("kind") != "human":
                continue
            if isinstance(body, list):
                if not all(isinstance(b, dict) and b.get("type") == "text" for b in body):
                    continue
                body = "\n".join(str(b.get("text") or "") for b in body)
            at = fleet_burn.to_epoch(r.get("timestamp"))
            if isinstance(body, str) and r.get("uuid") and at and fleet_learn_turns.classify(body)[0]:
                yield r["uuid"], at, body


def used_path():
    return os.path.join(fp.state_dir(), "sleep", "used-words.json")


def check(what, words, path, ready=None):
    """The match of the request the human typed. Raises Refused. The message is used up: it counts for one request.
    READY gets the match first; what it raises leaves the message unused."""
    got = request(what, words)
    if not got:
        raise Refused("%r is no plain request to %s the fleet. Ask the human to type one, such as: %s" % (
            flat(words)[:80], what, "put the fleet to sleep" if what == "sleep" else "wake the fleet"))
    try:
        oldest = fp.now() - fp._float("FLEET_SLEEP_WORDS_AGE", RECENT)
        rows = [r for r in typed_rows(path) if flat(r[2]) == flat(words) and r[1] >= oldest]
    except (OSError, TypeError) as e:
        raise Refused("DECIDE's transcript can't be read: %s" % e)
    try:
        with open(used_path(), encoding="utf-8") as f:
            used = [x for x in json.load(f) if isinstance(x, str)]
    except (OSError, ValueError, TypeError):
        used = []
    rows = [r for r in rows if r[0] not in used]
    if not rows:
        raise Refused("the human did not type exactly that in DECIDE in the last %d minutes, or it was used already. Another "
                      "session's message, relay text or a notice does not count" % (
                          fp._float("FLEET_SLEEP_WORDS_AGE", RECENT) // 60))
    if ready:
        ready(got)
    fp._write_json(used_path(), (used + [r[0] for r in rows])[-200:])
    return got
