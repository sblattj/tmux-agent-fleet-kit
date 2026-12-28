#!/usr/bin/env python3
"""fleet learn turns: the prompts LEARN's Claude session received, so LEARN can prove the human typed something
(issue #275).

The human takes lessons and quizzes in LEARN's own pane, in chat. LEARN then records "seen" or a review with the
human's words (`fleet learn seen --human-words`, `fleet learn review --human-words`), and the kit checks those
words against this log: they must sit inside a recent turn the human typed, not text the kit typed into the pane
(`[fleet] ...` pointers, `/goal` re-arms, decision relays) and not a cross-session message.

  fleet_learn_turns.py hook     UserPromptSubmit hook (roles/learn.claude.json): reads the hook payload on stdin,
                                appends {at, session, text, human, why} to $FLEET_STATE/learn/turns.jsonl.
                                Only FLEET_ROLE=learn records. Never blocks the prompt: always exit 0, no output.

Like the role check, this is a norm, not a security boundary: an agent that can write the state dir can forge a
turn. A CLI with no UserPromptSubmit hook (codex, kiro, opencode, agy) logs no turns, so LEARN's verbs fail closed
there and the human runs them in their own shell.

Python 3.9+ stdlib only.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

MAX_TEXT = 4000
# Pane text the kit (or a peer) types, never the human: mesh pointers, decision relays and refreshes, DECIDE answer
# copies, restart and re-arm text, slash commands, a desk's start brief (bin/fleet-desks "You are LEARN, a standing
# desk ..."), and any prompt that opens with a tag (cross-session messages, task notifications, system reminders).
KIT_PREFIX = re.compile(r"^\s*(\[(fleet|decision|answer|refreshed|DECISIONS)\b|/[a-z][\w:-]*(\s|$)|<[a-zA-Z][\w-]*[\s>]"
                        r"|You are [A-Z]+, (a|the) standing\b)")


def classify(text):
    """(human, why) for one prompt's text."""
    t = text or ""
    if not t.strip():
        return False, "empty"
    m = KIT_PREFIX.match(t)
    if m:
        return False, "kit or peer text (%s)" % m.group(1).strip()[:30]
    return True, "typed"


def turns_path():
    import fleet_learn as fl
    return fl._p("turns.jsonl")


def record(payload, now=None):
    """Append one turn row; returns it, or None when this is not LEARN or not a prompt."""
    if (os.environ.get("FLEET_ROLE") or "") != "learn":
        return None
    if not isinstance(payload, dict):
        return None
    text = payload.get("prompt")
    if not isinstance(text, str):
        return None
    import fleet_learn as fl
    human, why = classify(text)
    row = {"at": fl._iso(fl._now(now)), "session": payload.get("session_id"), "text": text[:MAX_TEXT],
           "human": human, "why": why}
    os.makedirs(fl.learn_dir(), exist_ok=True)
    fl._append("turns.jsonl", row)
    return row


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] != ["hook"]:
        sys.stderr.write(__doc__)
        return 2
    try:
        record(json.loads(sys.stdin.read() or "{}"))
    except Exception:  # noqa: BLE001  a hook never blocks the human's prompt
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
