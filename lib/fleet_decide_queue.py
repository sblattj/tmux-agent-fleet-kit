"""DECIDE's two-card pane view. Persist slot IDs, and re-read call contents on every render."""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import unicodedata
import uuid
from contextlib import contextmanager
from difflib import SequenceMatcher
from itertools import combinations

import fleet_call_labels
import fleet_calls_table as table
import fleet_decide_send
import fleet_outbox_numbers
import fleet_decide_lessons
import fleet_decide_hold as hold
import fleet_decisions as decisions
import fleet_mesh as mesh
import fleet_stale as stale
import fleet_ui_decide_typing

SLOTS = 2
LABEL_LINES = 3
LAST = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
STATE_FILE = "decisions-queue.json"
CLASSIC = "Classic DECIDE view is enabled."
# Q822: a release push puts its own calls first. decisions-ui.json {"releaseQueue": {"until", "repos", "lanes"}}.
RELEASE_KEY = "releaseQueue"
RELEASE_REPOS = ["tmux-agent-fleet-kit"]
RELEASE_LANES = ["kit-"]
RELEASE_FOR = "6h"
URGENT = datetime.timedelta(minutes=30)


class Changed(ValueError):
    pass


def release_push(config, warnings, now):
    """The release push from decisions-ui.json while it runs, else None. An expired push is simply off."""
    push = config.get(RELEASE_KEY)
    if push is None:
        return None
    valid = isinstance(push, dict) and all(
        isinstance(push.get(key, []), list) and all(isinstance(value, str) and value for value in push.get(key, []))
        for key in ("repos", "lanes"))
    until = stale.parse_iso(push.get("until")) if valid and isinstance(push.get("until"), str) else None
    if until is None:
        warnings.add("Invalid releaseQueue setting. Release push is off.")
        return None
    return push if until > now else None


def release_call(row, push):
    """Whether a call belongs to the release: its subject is in a release repo, or its asker, source or a joined
    asker is a release lane (by name prefix). A call ROUTE relays with no subject and no lane source is not one."""
    subject = row.get("subject")
    ref = subject.get("ref") if isinstance(subject, dict) else None
    if isinstance(ref, str):
        repo = ref.split("#", 1)[0].strip().lower()
        for want in (value.lower() for value in push.get("repos") or []):
            if repo == want or "/" not in want and repo.count("/") == 1 and repo.split("/")[1] == want:
                return True
    names = [row.get("from"), row.get("source"), *decisions.decision_askers(row)]
    return any(isinstance(name, str) and name.startswith(prefix)
               for name in names for prefix in push.get("lanes") or [])


def blocking_calls(rows, warnings):
    """Open call IDs that a worker goal marks as blocking unfinished work."""
    roster = table.read_display_object(decisions.state_path("roster.json"), warnings,
                                       "Could not read the roster. Work blockage is unavailable.")
    askers = {mesh.live_name(row.get("from"), roster) for row in rows if row.get("from")}
    calls = set()
    for asker in askers:
        entry = roster.get(asker, {})
        if not isinstance(entry, dict):
            warnings.add("Skipped malformed roster entry: " + asker)
            continue
        path = entry.get("goalFile")
        if not isinstance(path, str) or not path or entry.get("status") == "stopped":
            continue
        goal, key = table.read_goal(path, warnings)
        done = {item.get(key) for item in (goal.get("done") or []) if isinstance(item, dict)
                for key in ("phase", "step", "id", "gate") if isinstance(item.get(key), str)}
        for item in goal.get(key, []):
            if (isinstance(item, dict) and item.get("id")
                    and str(item.get("status", "")).lower() in ("open", "waiting", "pending")
                    and any(block not in done for block in (item.get("blocks") or []))):
                calls.add(item["id"])
    return calls


def choose_slots(saved, eligible, blocked, fill=True, now=None):
    """Keep surviving IDs in their slots. Rank candidates when a slot frees up.

    During a release push (cards marked "release") and only on a redraw that fills slots, release calls and calls due
    within 30 minutes rank first. A release call no empty slot can take frees a slot held by another call (the later
    slot first; a call due within 30 minutes keeps its slot), and only a release call fills that slot. Answer checks
    never fill, so they see the shown slots."""
    slots = [None] * SLOTS
    for i, cid in enumerate(saved[:SLOTS]):
        if isinstance(cid, str) and cid in eligible and cid not in slots:
            slots[i] = cid

    if not fill:
        return slots

    push = any("release" in card for card in eligible.values())
    first = {cid for cid, card in eligible.items() if card.get("release") or
             (stale.parse_iso(card["dueAt"]) or LAST) <= (now or stale.utcnow()) + URGENT} if push else set()

    def rank(cid):
        card = eligible[cid]
        return (push and cid not in first, stale.parse_iso(card["dueAt"]) or LAST, cid not in blocked,
                stale.parse_iso(card["at"]) or LAST)

    waiting = sorted((cid for cid in eligible if cid not in slots), key=rank)
    slots = [cid if cid else (waiting.pop(0) if waiting else None) for cid in slots]
    if push:
        # Empty slots fill first. Each release call still waiting then frees one slot (the later slot first; a call due
        # within 30 minutes keeps its slot), and only a release call takes a freed slot.
        release = [cid for cid in waiting if eligible[cid].get("release")]
        freed = [i for i in reversed(range(SLOTS)) if slots[i] not in first][:len(release)]
        for i, cid in zip(sorted(freed), release):
            slots[i] = cid
    return slots


ESCAPE = re.compile(r"[\x1b\x9b](?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[@-Z\\-_])")


def plain(text):
    text = ESCAPE.sub("", str(text or ""))
    return " ".join("".join(ch for ch in text if ch.isspace() or unicodedata.category(ch) not in
                            ("Cc", "Cf", "Cs")).split())


def columns(text):
    return sum(0 if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me") else
               2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in text)


def take(text, width):
    end, used = 0, 0
    for ch in text:
        used += columns(ch)
        if used > width:
            break
        end += 1
    return text[:end]


def wrap(text, width, lead="", follow=""):
    rest = plain(text)
    lines = []
    while rest:
        chunk = take(rest, width - columns(lead))
        if not chunk:
            break
        if len(chunk) < len(rest) and rest[len(chunk)] != " " and " " in chunk:
            chunk = chunk.rsplit(" ", 1)[0]
        lines.append(lead + chunk.rstrip())
        rest, lead = rest[len(chunk):].lstrip(), follow
    return lines


def clip(text, width, keep_end=False):
    if columns(text) <= width:
        return text
    if keep_end:
        end = take(text[::-1], (width - 1) // 2)[::-1]
        return take(text, width - columns(end) - 1).rstrip() + "…" + end.lstrip()
    return take(text, width - 1).rstrip() + "…"


def option_parts(option):
    lead = "  %s: " % plain(option["letter"])
    text = plain(table._option_text(dict(option, rec=False)))
    text = text if columns(text) else "(blank)"
    rec = " (rec)" if option["rec"] else ""
    downside = plain(option["tradeoff"])
    return lead, text, rec, " (downside: %s)" % downside if downside else ""


def card_lines(card, row, width):
    heading = [plain(card["id"]), "rev " + plain(row.get("rev") or 1)]
    if card.get("sourceTag"):
        heading.append(plain(card["sourceTag"]))
    title = "  ".join(heading)
    askers = decisions.decision_askers(row)
    asker_text = "Asked by " + ", ".join(plain(asker) for asker in askers) if askers else ""
    if asker_text and columns(title) + columns(asker_text) + 2 <= width:
        title += "  " + asker_text
        asker_text = ""
    joined = row.get("joinedWith") or []
    joined_text = ("Joined with %s: one answer answers %s, each asker under its own id"
                   % (", ".join(plain(cid) for cid in joined), "both" if len(joined) == 1 else "all")) if joined else ""
    groups = [[clip(title, width)], wrap(asker_text, width, "  ", "  "), wrap(joined_text, width, "  ", "  "),
              wrap("Version: " + mesh.decision_version(row), width, "  ", "  "),
              wrap(card["question"] or "(question unavailable)", width, "  ", "  ")]
    for note in mesh.recheck_notes(card):  # issue #1073: in the heading group, which a short screen never drops
        groups[0] += wrap(note, width, "  ", "  ")
    back = row.get("table") or {}
    import fleet_table

    notes = fleet_table.note_lines(back) if back.get("state") == "returned" else []
    groups.append([line for note in notes for line in wrap(plain(note), width, "  ", "  ")])
    for option in card["options"]:
        lead, text, rec, downside = option_parts(option)
        groups.append(wrap(text + rec + downside, width, lead, " " * columns(lead)))
    if not card["options"]:
        groups.append(wrap("Answer in your own words.", width, "  ", "  "))
    return groups


def differing_text(text, matches, width):
    """Keep the first differing span, with some context when the width allows."""
    prefix = len(os.path.commonprefix(matches))
    suffix = len(os.path.commonprefix([value[prefix:][::-1] for value in matches]))
    end = len(text) - suffix
    if prefix == end:
        return clip(text, width, keep_end=True)
    start = max(0, prefix - max(0, width // 4))
    fragment = ("…" if start else "") + text[start:]
    return clip(fragment, width)


def distinguishable(texts, shown):
    if len(set(shown)) != len(shown):
        return False
    words = [re.findall(r"\w+(?:-\w+)*", text) for text in texts]
    visible = [set(re.findall(r"\w+(?:-\w+)*", text)) for text in shown]
    for i, j in combinations(range(len(texts)), 2):
        match = SequenceMatcher(None, words[i], words[j], autojunk=False)
        # Distinct short summaries suffice for options that share little wording.
        if match.ratio() < 0.5:
            continue
        for change, a, b, c, d in match.get_opcodes():
            if change != "equal" and (not visible[i].issuperset(words[i][a:b])
                                      or not visible[j].issuperset(words[j][c:d])):
                return False
    return True


def compact_options(options, width):
    parts = [option_parts(option) for option in options]
    capacities = [width - columns(lead + rec) for lead, _, rec, _ in parts]
    compare_width = min(capacities)
    texts = [text for _, text, _, _ in parts]
    shown = [clip(text, compare_width, keep_end=True) for text in texts]
    collisions = {}
    for index, body in enumerate(shown):
        collisions.setdefault(body, []).append(index)
    for indexes in collisions.values():
        if len(indexes) > 1:
            matches = [texts[index] for index in indexes]
            for index in indexes:
                shown[index] = differing_text(texts[index], matches, compare_width)
    if not distinguishable(texts, shown):
        return None, True
    lines, omitted = [], False
    for index, (lead, _, rec, downside) in enumerate(parts):
        body = shown[index]
        if downside:
            available = capacities[index] - columns(body)
            if available >= len(" (downside: …"):
                body += clip(downside, available)
            else:
                omitted = True
        lines.append(lead + body + rec)
    return lines, omitted


def render(card, row, width, budget, bound=False):
    groups = card_lines(card, row, width)
    visible_texts = [option_parts(option)[1] for option in card["options"]]
    if sum(map(len, groups)) <= budget and len(set(visible_texts)) == len(visible_texts):
        return [line for group in groups for line in group], True, False
    question = clip("  " + plain(card["question"] or "(question unavailable)"), width, keep_end=True)
    # everything between the title and the options but the question (groups[4]), which is added clipped below
    details = [line for group in groups[1:4] + groups[5:-max(1, len(card["options"]))] for line in group]
    # keep room for the title with its recheck notes, the question and the options, or the line that stands for them
    spare = max(0, budget - (len(card["options"]) or len(groups[-1])) - 1 - len(groups[0]))
    shown = details[:spare]
    head = groups[0]
    if groups[5] and len(details) > spare:  # never cut a note without saying so
        where = plain(card["id"]) if bound else "ll"
        if shown:
            shown[-1] = clip("  Notes cut: %s shows them all" % where, width)
        else:  # no line to spare: the title says it
            mark = clip("  notes: " + where, width)
            head = [clip(head[0], width - columns(mark)) + mark] + head[1:]
    lines = head + shown + [question]
    options, omitted = None, False
    if not card["options"]:
        options = groups[-1]
    elif len(card["options"]) <= budget - len(lines):
        options, omitted = compact_options(card["options"], width)
    if options is not None and len(lines) + len(options) <= budget:
        return lines + options, False, omitted
    rec = next((option for option in card["options"] if option["rec"]), None)
    more = "Type %s for full options" % plain(card["id"]) if bound else "ll for full options"
    notice = "  " + more
    if rec:
        notice = "  %s (rec), %s" % (plain(rec["letter"]), more)
        if budget >= 4:
            lead, body, marker, _ = option_parts(rec)
            lines.append(lead + clip(body, width - columns(lead + marker), keep_end=True) + marker)
            notice = "  " + more
    return lines[:max(1, budget - 1)] + [clip(notice, width)], False, False


def overflow(cards, shown, now):
    remaining = cards.keys() - shown
    if not remaining:
        return ""
    stale_count = sum(cards[cid]["stale"] for cid in remaining)
    count = "%d more open" % len(remaining)
    if stale_count:
        count += " (%d stale)" % stale_count
    shown_due = max((stale.parse_iso(cards[cid]["dueAt"]) or LAST for cid in shown), default=now)
    urgent = []
    for cid in remaining:
        card = cards[cid]
        due = stale.parse_iso(card["dueAt"])
        if not card["stale"] and due and (due < shown_due or due <= now + datetime.timedelta(minutes=30)):
            urgent.append((due, cid))
    shown_urgent = sorted(urgent)[:2]
    if shown_urgent:
        count += ". Due " + ", ".join("%s in %s" % (cid, stale.short_dur((due - now).total_seconds()))
                                    for due, cid in shown_urgent)
        if len(urgent) > len(shown_urgent):
            count += " and %d more" % (len(urgent) - len(shown_urgent))
    return count + ". Type ll for the full list."


def label_lines(card, width, most=LABEL_LINES):
    """The call's label above its card (issue #1052), outside the card's receipt, so a new label never voids one."""
    label = card.get("callLabel")
    lines = wrap(fleet_call_labels.text(label), width, "", "  ") if label else []
    return lines if len(lines) <= most else lines[:most - 1] + [clip(lines[most - 1], width - 1) + "…"]


def render_view(slots, cards, rows, legacy_open, warnings, width, hidden=(), height=18, now=None, displayed=None):
    shown = {cid for cid in slots if cid}
    count = overflow(cards, shown, now or stale.utcnow())
    footer = wrap(count, width)
    held = [stale.parse_iso(card["heldUntil"]) for cid, card in cards.items() if card.get("heldUntil") and cid not in shown]
    if held:
        footer += wrap(hold.footer(len(held), max(held)), width)
    for cid in slots:
        if cid and cards[cid].get("conflict"):
            footer.append(clip("Warning: " + plain(cards[cid]["conflict"]), width))
    if hidden:
        names = sorted(hidden)[:3]
        more = " and %d more" % (len(hidden) - len(names)) if len(hidden) > len(names) else ""
        footer += wrap("Already closed on the desk: " + ", ".join(names) + more + ". Run fleet decisions doctor.", width)
    if legacy_open:
        footer += wrap("Older desk-only calls are pending. Run fleet decisions desk open.", width)
    footer += [line for warning in sorted(warnings) for line in wrap(warning, width)]
    footer_limit = max(2, height // 3)
    if len(footer) > footer_limit:
        footer = footer[:footer_limit - 1] + [clip("More notices. Run fleet decisions ll.", width)]
    if not shown:
        if not (count or hidden or legacy_open):
            footer.insert(0, "No open calls.")
        return "\n".join(footer)
    prefix = ["First slot empty."] if slots[0] is None else []
    if any("release" in card for card in cards.values()):
        others = sum(1 for cid, card in cards.items() if cid not in shown and not card["release"])
        held = " 1 other waits." if others == 1 else " %d others wait." % others if others else ""
        prefix.insert(0, clip("Release push: release calls first." + held, width))
    separator = len(shown) - 1
    budget = max(len(shown) * 2, height - len(footer) - separator - len(prefix) - 1)
    full = [sum(map(len, card_lines(cards[cid], rows[cid], width))) for cid in slots if cid]
    labels = {cid: label_lines(cards[cid], width) for cid in slots if cid}
    if sum(map(len, labels.values())) > budget - sum(full):
        # One line each. They never fold a card that fits, since only a whole card takes an answer.
        labels = {cid: label_lines(cards[cid], width, 1) for cid in labels}
        if sum(full) > budget:
            budget = max(len(shown) * 2, budget - sum(map(len, labels.values())))
    lines, omitted = prefix, False
    for index, cid in enumerate(cid for cid in slots if cid):
        if index:
            lines.append("")
        allowance = min(full[index], max(budget // (len(full) - index), budget - sum(full[index + 1:])))
        rendered, complete, downside_omitted = render(cards[cid], rows[cid], width, allowance, displayed is not None)
        if displayed is not None:
            displayed[cid] = {"lines": rendered, "complete": complete}
        omitted |= downside_omitted
        lines += labels[cid] + rendered
        budget -= allowance
    if omitted or any("…" in line for line in lines):
        footer.insert(0, clip("Type ll for the full text.", width))
    return "\n".join(lines + footer)


def add_conflicts(cards, rows, desk_items):
    aliases = {alias: cid for cid, row in rows.items() for alias in (row.get("aliases") or [])}
    for gid, item in desk_items.items():
        cid = aliases.get(gid, gid)
        if cid in cards:
            cards[cid]["conflict"] = decisions.question_conflict(
                cid, rows[cid].get("question"), item.get("question")
            )


def quiet_setting(warnings, strict=False):
    path = decisions.state_path("decisions-ui.json")
    try:
        with open(path) as source:
            config = mesh.decode_json(source.read())
        if not isinstance(config, dict):
            raise ValueError("expected a JSON object")
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError("Could not read %s: %s" % (path, exc)) from exc
        warnings.add("Invalid quietQueue settings. Using the quiet view.")
        config = {}
    if not isinstance(config.get("quietQueue", True), bool):
        warnings.add("Invalid quietQueue value. Using the quiet view.")
    return config


@contextmanager
def queue_lock(warnings=None):
    path = decisions.state_path(STATE_FILE)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lock = open(path + ".lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            lock.close()
            raise
    except OSError:
        if warnings is None:
            raise
        warnings.add("Could not lock queue slots. Showing saved order without writing slots.")
        yield None
        return
    with lock:
        yield path


def fill_parked(slots, saved, parked, add):
    """Issue #1073: a call that is out of date by time alone, its asker parked, shows only in a slot every other call
    left empty, so it never delays one. It keeps the slot it had when it can; ADD brings new ones in (not on an answer
    check, nor while the calendar says busy, when only the ones already shown stay)."""
    slots = list(slots)
    for i, cid in enumerate(saved[:len(slots)]):
        if isinstance(cid, str) and cid in parked and slots[i] is None and cid not in slots:
            slots[i] = cid
    shown = [cid for cid in saved[:len(slots)] if isinstance(cid, str) and cid in parked]
    waiting = sorted((cid for cid in (parked if add else shown) if cid not in slots),
                     key=lambda cid: (cid not in shown, stale.parse_iso(parked[cid]["dueAt"]) or LAST,
                                      stale.parse_iso(parked[cid]["at"]) or LAST))
    return [cid or (waiting.pop(0) if waiting else None) for cid in slots]


def view(store, saved, warnings=None, failed_checks=None, fill=True, push=None):
    warnings = warnings if warnings is not None else set()
    store = table.display_rows(warnings, rows=store)
    findings, desk_items = table.desk_findings(store, warnings, decisions.goal_path())
    hidden = {item["id"] for item in findings["ghost"] if not item["blank"]}
    legacy_open = any(item["status"] == "open" for item in findings["unrowed"])
    rows = {row["id"]: row for row in table.open_rows(store) if row["id"] not in hidden}
    now = stale.utcnow()
    cards = {cid: table.call_entry(row, now) for cid, row in rows.items()}
    if push is not None:
        for cid, card in cards.items():
            card["release"] = release_call(rows[cid], push)
    add_conflicts(cards, rows, desk_items)
    ui_state = table.read_display_object(decisions.state_path("decisions-ui-state.json"), warnings,
                                         "Could not read DECIDE UI state. Snoozes are unavailable.")
    snoozed = ui_state.get("snoozed")
    snoozed = snoozed if isinstance(snoozed, dict) else {}
    upkeep = getattr(mesh, "decision_upkeep", None)
    stale_facts = {} if upkeep else stale.stale_by_call(decisions._stale_paths()["stale"], set(rows))

    def fresh(cid):
        if (failed_checks or {}).get(cid) == decisions.pick_row_version(rows[cid]):
            return False
        if upkeep:
            return upkeep(rows[cid], now)["state"] == "fresh"
        return not cards[cid]["stale"] and not stale.current_fact_changes(rows[cid], stale_facts.get(cid, []))

    def held_only(cid):
        """Issue #1073: stale by time alone and nobody is rechecking it, so the human must still be able to see it."""
        if not upkeep or not cards[cid]["notRechecked"]:
            return False
        if (failed_checks or {}).get(cid) == decisions.pick_row_version(rows[cid]):
            return False
        return upkeep(rows[cid], now)["reasons"] == ["ttl"]

    for cid, card in cards.items():
        card["stale"] = not fresh(cid)
    awake = {cid for cid in cards if (stale.parse_iso(snoozed.get(cid)) or now) <= now}
    eligible = {cid: card for cid, card in cards.items() if not card["stale"] and cid in awake}
    parked = {cid: cards[cid] for cid in awake if cards[cid]["stale"] and held_only(cid)}  # fill_parked, last
    if fill:
        # Issue #633: while the calendar says busy, a free slot takes only urgent calls; the rest wait for the block's
        # end. Computed on every render and never stored, so a cancelled block or a stale calendar holds nothing.
        until = hold.busy_until(now)
        kept = {cid for cid in saved[:SLOTS] if isinstance(cid, str)}
        held = hold.held((rows[cid] for cid in eligible), until)
        for cid in held - kept:
            cards[cid]["heldUntil"] = stale.iso(until)
    else:
        until, held, kept = None, set(), set()
    blocked = blocking_calls(rows.values(), warnings)
    slots = choose_slots(saved, {cid: card for cid, card in eligible.items() if cid not in held - kept}, blocked,
                         fill, now)
    if held:  # an urgent call still waiting moves a held-kind card out, so it shows at once (#633)
        waiting = choose_slots([], eligible, blocked, True, now) + sorted(eligible)
        slots = hold.make_room(slots, waiting, lambda cid: cid not in held)
        for cid in slots:
            if cid:
                cards[cid].pop("heldUntil", None)
        for cid in held - set(slots):
            cards[cid]["heldUntil"] = stale.iso(until)
    slots = fill_parked(slots, saved, parked, fill and not until)
    shown = [cid for cid in slots if cid]
    for cid, label in fleet_call_labels.labels([rows[cid] for cid in shown], store, now).items():
        cards[cid]["callLabel"] = label
    return slots, rows, cards, legacy_open, warnings, hidden, now


def saved_slots(state):
    slots = state.get("slots")
    return slots if isinstance(slots, list) else []


def receipt_for(slots, rows, cards, state, meta=None):
    meta = decisions.calls_meta() if meta is None else meta
    # Issue #859: a topic change only files the call; it must not void the human's next letter.
    display_rows = {cid: {key: value for key, value in rows[cid].items()
                          if key not in ("askers", "pendingNotices", "pendingAnswerLog", "topic")}
                    for cid in slots if cid is not None}
    data = [state.get("epoch"), state.get("displayed"),
            [(display_rows.get(cid), meta.get(cid), cards.get(cid, {}).get("conflict")) for cid in slots]]
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def show(width=None, receipt=False):
    width = max(12, width or table.term_width())
    drafts = fleet_decide_send.drafts_line(mesh.state_dir()) if receipt else ""
    height = max(6, min(18, shutil.get_terminal_size((width, 18)).lines)) - int(receipt) - int(bool(drafts))
    warnings = set()
    if receipt:
        try:
            decisions.recover_answer_deliveries()
        except (OSError, ValueError) as exc:
            warnings.add("An earlier answer still needs delivery. Run fleet decisions retry: " + str(exc))
    lesson = fleet_decide_lessons.draw(width) if receipt else None
    if lesson and lesson["quiz"]:
        try:
            return show_quiz(lesson)
        except (OSError, ValueError):  # the calls below report the same fault
            fleet_decide_lessons.take_down()
            lesson = None
    with queue_lock(warnings) as locked_path:
        path = locked_path
        config = quiet_setting(warnings)
        if config.get("quietQueue") is False:
            print(CLASSIC + ("\n" + drafts if drafts else ""))
            return 0
        push = release_push(config, warnings, stale.utcnow())
        if path is None and receipt:
            raise ValueError("Could not lock the queue to issue a view receipt.")
        path = path or decisions.state_path(STATE_FILE)
        writable = locked_path is not None and not os.path.islink(path)
        if receipt and not writable:
            raise ValueError("Cannot issue a view receipt through a symbolic link.")
        state = queue_state(path, warnings)
        saved = saved_slots(state)
        slots, rows, cards, legacy_open, warnings, hidden, now = view(
            None, saved, warnings, failed_checks(state), push=push)
        checked = check_visible_pins(slots, rows)
        if checked:
            # Remote checks run outside the decision-store lock. Read the file again
            # and display only cards still matching the checked versions.
            current = table.display_rows(warnings)
            versions = {row["id"]: decisions.pick_row_version(row) for row in current}
            failures = {cid: value for cid, value in failed_checks(state).items() if versions.get(cid) == value}
            for index, cid in enumerate(slots):
                if cid not in checked:
                    continue
                version, status = checked[cid]
                if version != versions.get(cid):
                    slots[index] = None
                    warnings.add(cid + " changed during its recheck. Redraw the queue.")
                elif status.get("subjectCheck") == "unavailable" and "facts-changed" not in status["reasons"]:
                    if any(row["id"] == cid and mesh.not_rechecked(row) for row in current):  # #1073: only it can show
                        warnings.add(cid + " could not be rechecked: it shows as it was last checked.")
                    else:
                        slots[index] = None
                        warnings.add(cid + " could not be rechecked. Redraw the queue to retry.")
                elif status["state"] == "stale":
                    failures[cid] = version
                    warnings.add(cid + " is out of date. Run fleet decisions ll for details.")
            slots, rows, cards, legacy_open, warnings, hidden, now = view(
                current, slots, warnings, failures, fill=False, push=push)
            if failures:
                state["failedChecks"] = failures
            else:
                state.pop("failedChecks", None)
        state["slots"] = slots
        displayed = {} if receipt else None
        if receipt:
            screen = render_view(slots, cards, rows, legacy_open, warnings, width, hidden, height, now, displayed)
            state["displayed"] = displayed
        issued = receipt_for(slots, rows, cards, state) if receipt and any(slots) else None
        if receipt:  # a plain redraw ends no receipt
            state["issued"] = issued
        if writable and (receipt or checked or slots != saved and (any(slots) or saved)):
            try:
                mesh._atomic_write(path, json.dumps(state) + "\n")
            except OSError:
                if receipt:
                    raise
                warnings.add("Could not save queue slots.")
        if not receipt:
            screen = render_view(slots, cards, rows, legacy_open, warnings, width, hidden, height, now)
        if lesson:
            print("\n".join(lesson["lines"]))
            if lesson["receipt"]:
                print(fleet_decide_lessons.lesson_hint(sum(cid is not None for cid in slots)))
            print()
        print(screen)
        if drafts:
            print(drafts)
        if issued:
            print("View receipt: " + issued)
        if lesson and lesson["receipt"]:
            print("Card receipt: " + lesson["receipt"])
    if receipt and fleet_call_labels.reached_human():
        sys.stdout.flush()
        fleet_call_labels.record([rows[cid] for cid in slots if cid], redraw=True)
    return 0


def show_quiz(quiz):
    """Print a quiz alone. A new epoch ends every call receipt given out before it, and with no call on screen the
    slots are free, so a call with a close deadline gets one when it replaces the quiz."""
    with queue_lock() as path:
        state = queue_state(path)
        state.update(displayed={}, slots=[], epoch=uuid.uuid4().hex)
        mesh._atomic_write(path, json.dumps(state) + "\n")
    print("\n".join(quiz["lines"]))
    print("Card receipt: " + quiz["receipt"])
    return 0


def failed_checks(state):
    recorded = state.get("failedChecks")
    return recorded if isinstance(recorded, dict) else {}


def check_visible_pins(slots, rows):
    recheck = getattr(mesh, "decision_recheck", None)
    if not recheck:
        return {}
    return {cid: (decisions.pick_row_version(rows[cid]), recheck(rows[cid]))
            for cid in slots if cid and rows[cid].get("subject")}


def queue_state(path, warnings=None):
    if os.path.islink(path):
        if warnings is None:
            raise ValueError("Cannot bind a view receipt through a symbolic link.")
        warnings.add("Invalid saved queue slots. Rebuilt from open calls.")
        return {}
    state = table.read_display_object(path, warnings if warnings is not None else set(),
                                      "Could not read saved queue slots.")
    slots = state.get("slots") if isinstance(state, dict) else None
    if warnings is not None and os.path.exists(path) and (
            not isinstance(state, dict) or not state or
            slots is not None and (not isinstance(slots, list) or
                                   any(cid is not None and not isinstance(cid, str) for cid in slots))):
        warnings.add("Invalid saved queue slots. Rebuilt from open calls.")
    return state if isinstance(state, dict) else {}


def answered_since(store, state):
    """Issue #741: one line per shown call answered since it was shown (in the info pane, another frontend or another
    session), naming the answer, where and when, so DECIDE never shows or answers it again. Reads the rows of the store
    the caller holds (inside mesh._with_decisions a fresh read would wait on the lock this process holds)."""
    rows = {r.get("id"): r for r in store or [] if isinstance(r, dict)}
    out = []
    for cid in sorted(state.get("displayed") or {}):
        detail = decisions.answered_detail(cid, rows.get(cid) or {})
        if detail:
            out.append("%s was already answered: %s. Nothing recorded for it.\n" % (cid, detail))
    return "".join(out)


def require_view(store, state, shown, meta=None):
    slots, rows, cards, _, _, _, _ = view(store, saved_slots(state), failed_checks=failed_checks(state), fill=False)
    if not shown or not state.get("displayed") or receipt_for(slots, rows, cards, state, meta) != shown:
        raise Changed(answered_since(store, state) + "The shown calls changed or the view receipt is missing. "
                      "Review the current cards and answer again.")
    return [(rows[cid], cards[cid]) for cid in slots if cid]


def choices_for(shown, letter, target=None):
    with queue_lock() as path:
        state = queue_state(path)
        current = require_view(mesh.decisions(), state, shown)
    matching = [(row, card) for row, card in current
                if (target is None or row["id"] == target) and any(o["letter"] == letter for o in card["options"])]
    if target is None and len(current) == 2 and len(matching) == 1:  # Reading: ask for a call ID when only one card offers the letter.
        cid = matching[0][0]["id"]
        raise ValueError("Only %s offers %s. Which call did you mean? Use %s%s to choose it explicitly." %
                         (cid, letter, cid, letter))
    if not matching:
        raise ValueError("The displayed calls do not offer %s." % letter)
    for row, _ in matching:
        if not state["displayed"].get(row["id"], {}).get("complete"):
            cid = row["id"]
            raise ValueError("Open %s in full (type %s), then use the versioned pick command shown there." % (cid, cid))
    return matching


def keep_refused(picks):
    """Issue #1073: an answer refused because the view is old is kept, and its asker asked, for each call in PICKS
    {id: letter} whose facts changed. Call with no lock held."""
    for cid, letter in picks.items():
        row = mesh.get_decision(cid)
        if not row or row.get("status") != "open" or not stale.facts_changed(row, mesh.state_dir()):
            continue
        option = next((o for o in table.call_entry(row)["options"] if o["letter"] == letter), None)
        if option:
            mesh.refused_answer(row, "%s: %s" % (letter, option["text"]), "facts changed since the call was shown",
                                False)


def named_picks(letter, shown, target, targets):
    """{id: letter} an answer line names; a bare letter is an answer to every call on the cards it was typed at."""
    if targets is not None:
        return dict(targets)
    if target is None:
        with queue_lock() as path:
            state = queue_state(path)
        if not shown or state.get("issued") != shown:  # the cards were redrawn since: which call it meant is unknown
            return {}
        return {cid: letter for cid in state.get("displayed") or {}}
    return {target: letter}


def answer(letter, shown, target=None, targets=None):
    try:
        return _answer(letter, shown, target, targets)
    except Changed as exc:
        if not getattr(exc, "kept", False):
            keep_refused(named_picks(letter, shown, target, targets))
        raise


def _answer(letter, shown, target, targets):
    caller = mesh.answer_fence()
    if quiet_setting(set()).get("quietQueue") is False:
        raise ValueError(CLASSIC)
    prepared, direct = [], []
    if targets is None:
        selected = [(row, card, letter) for row, card in choices_for(shown, letter, target)]
    else:
        if len({cid for cid, _ in targets}) != len(targets):
            raise ValueError("Give one answer per call.")
        # Issue #924: a numbered pick names its call, so one that is open but not on the two cards is answered the
        # way `fleet decisions pick ID LETTER` answers it. Every target is checked before anything is recorded.
        with queue_lock() as path:
            state = queue_state(path)
            on_screen = {cid for cid in saved_slots(state) if cid}
            if shown and any(cid not in on_screen for cid, _ in targets):
                # A view that changed since the human saw it (a redraw, a quiz) still refuses the whole line.
                require_view(mesh.decisions(), state, shown)
        direct = [off_screen_target(cid, choice) for cid, choice in targets if cid not in on_screen]
        selected = [(row, card, choice) for cid, choice in targets if cid in on_screen
                    for row, card in choices_for(shown, choice, cid)]
    for row, displayed, letter in selected:
        cid = row["id"]
        mesh.check_send_answer(row)
        option = next(o for o in displayed["options"] if o["letter"] == letter)
        try:
            card = decisions.find_open(cid)
            verbatim, kind = decisions.resolve_answer(card, option=letter)
        except ValueError as exc:
            # An update can race the preparation as well as the store write.
            raise Changed("%s changed. Review the current cards and answer again." % cid) from exc
        if card.get("conflict") or "pick" not in card["allow"]:
            raise ValueError("%s cannot be answered from the compact view." % cid)
        if verbatim != "%s: %s" % (letter, option["text"]):
            raise Changed("%s changed. Review the current cards and answer again." % cid)
        try:
            note = mesh.pick_check(row, verbatim, kind)
        except mesh.Refused as exc:
            mesh.refused_answer(row, verbatim, str(exc), True)
            refused = Changed(str(exc))
            refused.kept = True
            raise refused from exc
        fields = {"answerKind": kind, "via": "quiet-queue", "answeredRev": row.get("rev") or 1,
                  "answerFrontend": "cli", "shownVersion": mesh.decision_version(row), "answerCaller": caller}
        if note.startswith("subject ") and note.endswith("re-checked: unchanged"):
            fields["subjectCheck"] = note
        prepared.append((card, verbatim, fields, note))

    if prepared:
        commit_on_screen(prepared, shown)
        mesh.flush_was_it_you(caller)
    for cid, choice in direct:
        res = decisions.pick(cid, option=choice, via="quiet-queue", frontend="cli")
        print("%s %s: %s" % (res["id"], res["status"], json.dumps(res["delivery"])))
        for item in res.get("notes") or []:
            print("WARN " + item)
    return 0


def off_screen_target(cid, letter):
    """Issue #924: the gates `fleet decisions pick ID LETTER` runs before it writes, so a numbered pick for a call off
    the cards is refused by id (no such call, already answered, closed, no such option, needs its version) before
    any answer on the line is recorded."""
    mesh.check_no_quiz()
    card = decisions.find_open(cid)
    if card.get("conflict"):
        raise ValueError("%s is ambiguous (%s); answer it in the desk pane" % (card["id"], card["conflict"]))
    verbatim, kind = decisions.resolve_answer(card, option=letter)
    if "pick" not in card["allow"]:
        raise ValueError("%s does not allow pick (allow: %s)" % (card["id"], ", ".join(card["allow"])))
    row = mesh.decision_write_target(card["id"])
    proposition = row or dict(decisions._goal_item(card["id"]) or {}, id=card["id"])
    mesh.check_answer_version(proposition, irreversible=mesh.decision_irreversible(proposition, verbatim, kind))
    mesh.check_send_answer(proposition, kind)
    return card["id"], letter


def commit_on_screen(prepared, shown):
    with decisions._lock():
        with queue_lock() as path:
            state = queue_state(path)
            if quiet_setting(set()).get("quietQueue") is False:
                raise Changed(CLASSIC)

            def commit(store, damaged):
                # Re-read both versions under the same lock used by revisers and all store writers.
                meta = decisions.calls_meta()
                require_view(store, state, shown, meta)
                marked = {}
                for card, verbatim, fields, note in prepared:
                    row = mesh.decision_store_row(store, damaged, card["id"], require_row=True)
                    mesh.set_decision_answer(row, verbatim, fields, explicit=True)
                    decisions.queue_pick_delivery(row, note, card["relayTo"])
                    marked[card["id"]] = row
                return meta, marked

            task_meta, marked = mesh._with_decisions(commit, with_damage=True)
        cfg = decisions.load_config()
        for card, verbatim, fields, note in prepared:
            cid = card["id"]
            decisions.include_marked_askers(card, marked[cid])
            warning = "" if "subjectCheck" in fields else note
            try:
                res = decisions.relay_pick(card, [cid], verbatim, fields, "cli", warning, cfg,
                                           task_meta=task_meta.get(cid) or {}, marked=marked[cid])
            except Exception as exc:
                print("WARN %s was answered. Delivery is pending: %s. Use fleet decisions retry %s." % (cid, exc, cid))
                continue
            print("%s %s: %s" % (cid, res["status"], json.dumps(res["delivery"])))
            for item in res["notes"]:
                print("WARN " + item)
    return 0


def background(cid):
    row = mesh.decision_write_target(cid) or decisions._goal_item(cid)
    if not row:
        raise ValueError("No call %s." % cid)
    entry = table.call_entry(row)
    card = None
    if row.get("status") == "open":
        try:
            card = decisions.find_open(row["id"])
        except (decisions.AlreadyAnswered, decisions.NotFound):
            pass
        entry["callLabel"] = fleet_call_labels.labels([row], table.display_rows(set()))[row["id"]]
        if card:
            options = [dict(opt, tradeoff=opt.get("downside")) for opt in card["options"]]
            entry = dict(entry, question=card["question"], options=options, pickVersion=card["pickVersion"],
                         rec=next((opt["letter"] for opt in options if opt.get("rec")), None))
    print("\n".join(table._block(entry, max(40, table.term_width()))))
    if card and card["options"]:
        print("Answer with the shown version: fleet decisions pick %s --version %s LETTER" %
              (card["id"], entry["pickVersion"]))
        print("Replace LETTER with the option letter.")
    recheck = getattr(mesh, "decision_recheck", None)
    if recheck and row.get("status") == "open":
        status = recheck(row)
        if status["state"] == "stale":
            detail = status.get("subjectDetail") or ", ".join(status["reasons"])
            print("Out of date: " + detail)
    for claim in row.get("claims") or []:
        print("Evidence: " + claim["text"])
        for source in [claim.get("source"), *(claim.get("refs") or [])]:
            if source:
                print("  " + source)
    for key in ("source", "url"):
        value = (row.get("watch") or {}).get(key)
        if value:
            print(value)
    for item in (row.get("revisions") or [])[-1:]:
        if item.get("why"):
            print("Revision reason: " + item["why"])
    if row.get("status") == "open" and fleet_call_labels.reached_human():
        fleet_call_labels.record([row], typed=True)
    return 0


def later(cid, when, shown):
    import fleet_table

    if cid is None:
        with queue_lock() as path:
            current = require_view(mesh.decisions(), queue_state(path), shown)
        if len(current) != 1:
            raise ValueError("Which call should return later? Use later QN.")
        cid = current[0][0]["id"]
    row = mesh.get_decision(cid)
    if not row:
        raise ValueError("No call %s." % cid)
    now = stale.utcnow()
    if when in (None, "tomorrow"):
        tomorrow = now.astimezone().date() + datetime.timedelta(days=1)
        requested = datetime.datetime.combine(tomorrow, datetime.time(9)).astimezone()
    else:
        duration = stale.parse_duration(when)
        if duration:
            requested = now + duration
        elif re.fullmatch(r"\d{1,2}:\d{2}", when):
            hh, mm = map(int, when.split(":"))
            try:
                local_time = datetime.time(hh, mm)
            except ValueError:
                raise ValueError("Use a valid local time such as 09:30.") from None
            today = now.astimezone().date()
            requested = datetime.datetime.combine(today, local_time).astimezone()
            if requested <= now:
                requested = datetime.datetime.combine(today + datetime.timedelta(days=1), local_time).astimezone()
        else:
            try:
                requested = fleet_table._clock(when)
            except ValueError:
                raise ValueError("Use tomorrow, a time such as 09:30, 30m, or a date and time with a timezone.") from None
    if requested <= now:
        raise ValueError("Give a return time in the future.")
    deadline = stale.due_at(row)
    if deadline is not None:
        lead = min(datetime.timedelta(minutes=15), max(datetime.timedelta(seconds=15), (deadline - now) / 2))
        requested = min(requested, deadline - lead)
        if requested <= now:
            raise ValueError("%s is too close to its deadline to defer." % cid)
    if row.get("status") == mesh.TABLED:
        fleet_table.reschedule_call(cid, requested)
        rc = 0
    else:
        rc = fleet_table.main(["call", cid, "--until", requested.isoformat(), "--reason", "Deferred in DECIDE"])
    if rc:
        return rc
    print("%s returns at %s." % (cid, requested.astimezone().isoformat(timespec="seconds")))
    return show(receipt=True)


SNOOZE_USAGE = ("Use snooze N [when] (default 1 day; 3h, 2d, 17:30, 9am, mon 9am, tomorrow), "
                "snooze topic NAME [when], snooze draft N [when] for an outbox draft, unsnooze draft N, "
                "or topic N NAME.")


def snooze_or_topic(text, shown):
    """Issue #859: `snooze [N] [when]` hides a call until a time (default one day) on the table, `snooze topic NAME
    [when]` every open call in a topic, `snooze draft N [when]` an outbox draft (#1054), `topic N NAME|-` sets or clears
    a call's topic. Without N, the one call on screen."""
    words = text.split()
    verb = words[0].lower()
    if verb == "topic":
        m = re.fullmatch(r"topic\s+Q?([1-9]\d*)\s+(\S+)", text, re.I)
        if not m:
            raise ValueError(SNOOZE_USAGE)
        res = decisions.set_topic("Q" + m[1], m[2])
        print("%s topic: %s" % (res["id"], res["topic"] or "(inferred)"))
        return show(receipt=True)
    if len(words) > 1 and words[1].lower() == "draft":  # issue #1054: a bare number always means a call
        if len(words) < 3 or verb == "unsnooze" and len(words) > 3:
            raise ValueError(SNOOZE_USAGE)
        print(fleet_decide_send.snooze_typed(verb, words[2], " ".join(words[3:])))
        return show(receipt=True)
    if len(words) > 1 and words[1].lower() == "topic":
        if len(words) < 3:
            raise ValueError(SNOOZE_USAGE)
        print(decisions.snooze_text(decisions.snooze_topic(words[2], " ".join(words[3:]) or None)))
        return show(receipt=True)
    m = re.fullmatch(r"snooze(?:\s+Q?([1-9]\d*)(?=\s|$))?(?:\s+(.+))?", text, re.I)
    if not m:
        raise ValueError(SNOOZE_USAGE)
    cid = "Q" + m[1] if m[1] else None
    if cid is None:
        with queue_lock() as path:
            current = require_view(mesh.decisions(), queue_state(path), shown)
        if len(current) != 1:
            raise ValueError("Which call should snooze? Use snooze N.")
        cid = current[0][0]["id"]
    print(decisions.snooze_text(decisions.snooze(cid, m[2])))
    return show(receipt=True)


def view_name(quiet):
    return "quiet" if quiet else "classic"


def mode(value):
    """Show the DECIDE view (no value, read-only), set it (quiet|classic) or flip it (toggle)."""
    if value is None:
        print("DECIDE view: %s" % view_name(quiet_setting(set()).get("quietQueue") is not False))
        return 0
    decisions.human_only("change the DECIDE view")
    with queue_lock() as path:
        config_path = decisions.state_path("decisions-ui.json")
        if os.path.islink(config_path) or os.path.islink(path):
            raise ValueError("Cannot change the DECIDE view through a symbolic link.")
        config = quiet_setting(set(), strict=True)
        quiet = config.get("quietQueue") is not False
        changed = not quiet if value == "toggle" else value == "quiet"
        if changed != quiet or not isinstance(config.get("quietQueue", True), bool):
            config["quietQueue"] = changed
            state = mesh._read_json(path)
            state = state if isinstance(state, dict) else {}
            state["epoch"] = uuid.uuid4().hex
            mesh._atomic_write(path, json.dumps(state) + "\n")
            mesh._atomic_write(decisions.state_path("decisions-ui.json"), json.dumps(config, indent=2) + "\n")
    print("DECIDE view: %s (%s)" % (view_name(changed),
                                    "was " + view_name(quiet) if changed != quiet else "unchanged"))
    return show(receipt=True)


def release_status(push):
    if not push:
        return "Release push is off."
    until = stale.parse_iso(push["until"]).astimezone().isoformat(timespec="minutes")
    return "Release push on until %s: repos %s; lanes %s" % (
        until, ", ".join(push.get("repos") or []) or "(none)", ", ".join(push.get("lanes") or []) or "(none)")


def release(action, duration=None, repos=None, lanes=None):
    """Turn the release push on or off, or show it. Any session may: it only orders the view, never answers."""
    now = stale.utcnow()
    with queue_lock() as path:
        config_path = decisions.state_path("decisions-ui.json")
        if action != "status" and (os.path.islink(config_path) or os.path.islink(path)):
            raise ValueError("Cannot change the DECIDE view through a symbolic link.")
        config = quiet_setting(set(), strict=True)
        if action == "on":
            if any(not value for value in (repos or []) + (lanes or [])):
                raise ValueError("--repo and --lane-prefix take a non-empty value.")
            span = stale.parse_duration(duration or RELEASE_FOR)
            if span is None:
                raise ValueError("--for takes a duration such as 90m, 6h or 1d.")
            try:
                until = (now + span).strftime("%Y-%m-%dT%H:%M:%SZ")
            except OverflowError:
                raise ValueError("--for takes a duration such as 90m, 6h or 1d.") from None
            config[RELEASE_KEY] = {
                "until": until, "repos": repos or RELEASE_REPOS,
                "lanes": lanes or RELEASE_LANES, "by": os.environ.get("FLEET_NAME") or "human",
                "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        elif action == "off" and RELEASE_KEY in config:
            del config[RELEASE_KEY]
        elif action == "off":
            action = "status"
        if action != "status":
            mesh._atomic_write(config_path, json.dumps(config, indent=2) + "\n")
        warnings = set()
        print(release_status(release_push(config, warnings, now)))
        for warning in sorted(warnings):
            print(warning)
    return 0


def call_showing(shown):
    """Whether a call on the screen could take a bare word as its answer. When in doubt, yes."""
    if shown:
        return True
    if quiet_setting(set()).get("quietQueue") is False:
        return any(row.get("status") == "open" for row in table.display_rows(set()))
    unreadable = set()
    with queue_lock(unreadable) as path:
        slots = path and saved_slots(queue_state(path, unreadable))
    return bool(unreadable) or any(slots)


SEND = r"send\s+(%s)" % fleet_decide_send.LABEL  # issue #950 (Q1331): a card label, 3 or 3b


def several_sends(text):
    """The numbers of one line made only of `send N send M`, each once, in order. None for anything else."""
    if len(text.splitlines()) != 1 or not re.fullmatch(r"%s(?:\s+%s)+" % (SEND, SEND), text, re.I):
        return None
    return list(dict.fromkeys(n.lower() for n in re.findall(SEND, text, re.I)))


def shown_card(number, cards):
    """(id, version) of the one displayed card with this number, or a refusal that names the number."""
    mine = {tuple(card[1:]) for card in cards if card[0] == number}
    if not mine:
        held = fleet_decide_send.held_send(number, mesh.state_dir())
        if held:
            raise ValueError(held)
        old = fleet_outbox_numbers.wrong("send " + number, mesh.state_dir())
        raise ValueError("Send %s needs its displayed draft preview.%s" % (number, " (%s)" % old if old else ""))
    if len(mine) > 1:
        raise ValueError("Send %s was given with two different cards." % number)
    draft_id, version = mine.pop()
    if not draft_id or not version:
        raise ValueError("Send %s: the displayed draft preview needs an ID and version." % number)
    why = fleet_decide_send.email_not_sent(draft_id, mesh.state_dir())
    if why:
        raise ValueError("Send %s can't be used: %s" % (number, why))
    return draft_id, version


def sends_route(words, numbers, cards):
    """Issue #896: each number with the card shown for it. One that has none refuses the whole line."""
    sends, seen = [], {}
    for number in numbers:
        try:
            draft_id, version = shown_card(number, cards)
        except ValueError as exc:
            raise ValueError("%s Nothing on the line was approved." % exc)
        if draft_id in seen:
            raise ValueError("Send %s and send %s name the same draft %s, so one of those cards is old. Nothing on the line "
                             "was approved." % (seen[draft_id], number, draft_id))
        seen[draft_id] = number
        sends.append({"number": int(re.match(r"[0-9]+", number)[0]), "label": number, "id": draft_id,
                      "version": version})
    plain = " ".join("send " + number for number in numbers)
    run = ["fleet", "outbox", "approve", "--words", plain]
    for send in sends:
        run += ["--send-card", send["label"], send["id"], send["version"]]
    print(json.dumps({"route": "sends", "text": words, "words": plain, "sends": sends, "run": run}))
    return 0


def route_input(words, context, shown, send_cards=None, card=None):
    decisions.human_only("handle DECIDE input")
    if fleet_call_labels.reached_human():
        fleet_call_labels.record([], typed=True)  # he is at the desk: what it draws next, he sees (issue #1052)
    handled = fleet_decide_lessons.handle(words, card)
    if handled is not None:
        return handled
    text = words.strip()
    if context == "quiz":
        print(json.dumps({"route": "quiz", "text": words}))
        return 0
    if re.match(r"send(?:\s|$)", text, re.I):
        fleet_ui_decide_typing.check_send(mesh.state_dir())
        several = several_sends(text) or []
        if len(several) > 1:
            return sends_route(words, several, send_cards or [])
        send = re.fullmatch(SEND, "send " + several[0] if several else text, re.I)
        if not send:
            raise ValueError("Use send NUMBER for a displayed draft. For several, the line holds only send NUMBER send "
                             "NUMBER. Nothing was approved.")
        ref = send[1].lower()
        draft_id, version = shown_card(ref, send_cards or [])
        print(json.dumps({"route": "send", "text": words, "words": "send " + ref,
                          "number": int(re.match(r"[0-9]+", ref)[0]), "label": ref, "id": draft_id, "version": version}))
        return 0
    sent = fleet_decide_send.sent_route(words, mesh.state_dir(), lambda: call_showing(shown))
    if sent:
        print(json.dumps(sent))
        return 0
    match = re.fullmatch(r"Q?([1-9]\d*)\??", text, re.I)
    if match:
        return background("Q" + match[1])
    if re.match(r"(?:(?:snooze|topic)(?:\s|$)|unsnooze\s+draft(?:\s|$))", text, re.I):
        # issue #859: claimed verbs, a bad form is refused
        try:
            return snooze_or_topic(text, shown)
        except Changed as exc:
            print(str(exc))
            show(receipt=True)
            return 4
    try:
        deferred = re.fullmatch(r"later(?:\s+Q?([1-9]\d*)(?=\s|$))?(?:\s+(?:until\s+)?(.+))?", text, re.I)
        if deferred:
            return later("Q" + deferred[1] if deferred[1] else None, deferred[2], shown)
        explicit_pattern = r"Q?([1-9]\d*)\s*([a-z])"
        explicit = re.fullmatch(r"(?:%s\s*)+" % explicit_pattern, text, re.I | re.ASCII)
        if explicit:
            targets = re.findall(explicit_pattern, text, re.I | re.ASCII)
            return answer(None, shown, targets=[("Q" + cid, letter.lower()) for cid, letter in targets])
        if re.fullmatch(r"[a-z]", text, re.I | re.ASCII):
            return answer(text.lower(), shown)
    except Changed as exc:
        print(str(exc))
        show(receipt=True)
        return 4
    print(json.dumps({"route": "decision", "text": words}))
    return 0


def main(args):
    if args[:1] == ["input"]:
        parser = argparse.ArgumentParser(prog="fleet decisions queue input")
        parser.add_argument("--shown")
        parser.add_argument("--send-card", nargs=3, action="append", metavar=("NUMBER", "ID", "VERSION"),
                            help="a draft card on screen; once per number for `send N send M`")
        parser.add_argument("--context", choices=("calls", "quiz"), default="calls")
        parser.add_argument("--card", metavar="RECEIPT")
        parser.add_argument("words")
        options = parser.parse_args(args[1:])
        return route_input(options.words, options.context, options.shown, options.send_card, options.card)
    if args[:1] == ["mode"]:
        parser = argparse.ArgumentParser(prog="fleet decisions queue mode")
        parser.add_argument("value", choices=("quiet", "classic", "toggle"), nargs="?",
                            help="set the view; toggle flips it; no value shows it and changes nothing")
        return mode(parser.parse_args(args[1:]).value)
    if args[:1] == ["release"]:
        parser = argparse.ArgumentParser(prog="fleet decisions queue release")
        parser.add_argument("action", choices=("on", "off", "status"), nargs="?", default="status")
        parser.add_argument("--for", dest="duration", metavar="DURATION", help="how long it stays on (default 6h)")
        parser.add_argument("--repo", action="append", help="a release repo, OWNER/NAME or NAME (repeat)")
        parser.add_argument("--lane-prefix", action="append", help="a release lane name prefix (repeat)")
        options = parser.parse_args(args[1:])
        return release(options.action, options.duration, options.repo, options.lane_prefix)
    parser = argparse.ArgumentParser(prog="fleet decisions queue")
    parser.add_argument("--width", type=int)
    parser.add_argument("--receipt", action="store_true")
    options = parser.parse_args(args)
    if options.receipt:
        decisions.human_only("bind the DECIDE view")
    return show(options.width, options.receipt)
