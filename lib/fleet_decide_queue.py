"""DECIDE's two-card pane view. Persist slot IDs, and re-read call contents on every render."""

import argparse
import datetime
import fcntl
import json
import os
import textwrap

import fleet_calls_table as table
import fleet_decisions as decisions
import fleet_decisions_doctor as doctor
import fleet_mesh as mesh
import fleet_stale as stale

SLOTS = 2
LAST = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
STATE_FILE = "decisions-queue.json"
CLASSIC = "Classic DECIDE view is enabled."


def read_goal(path, warnings):
    """Read only goal fields that feed ranking and desk reconciliation."""
    try:
        with open(path) as source:
            goal = json.load(source)
        if not isinstance(goal, dict):
            raise ValueError("goal is not an object")
        key = next((name for name in decisions.GOAL_OPEN_KEYS if name in goal), None)
        for name in ("done", key):
            if name is None:
                continue
            items = goal.get(name, [])
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ValueError("goal items are not objects")
        for item in goal.get(key, []):
            for name in ("id", "from", "short", "question"):
                if item.get(name) is not None and not isinstance(item[name], str):
                    raise ValueError("invalid goal call field")
            for name in ("blocks", "aliases"):
                values = item.get(name)
                if values is not None and (
                    not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                ):
                    raise ValueError("invalid goal call list")
        return goal, key
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError):
        warnings.add("Skipped malformed goal file: " + path)
        return {}, None


def blocking_calls(rows, warnings):
    """Open call IDs that a worker goal marks as blocking unfinished work."""
    roster = mesh.load_roster()
    askers = {mesh.live_name(row.get("from"), roster) for row in rows if row.get("from")}
    calls = set()
    for asker in askers:
        entry = roster.get(asker) or {}
        path = entry.get("goalFile")
        if not isinstance(path, str) or not path or entry.get("status") == "stopped":
            continue
        goal, key = read_goal(path, warnings)
        done = {item.get(key) for item in (goal.get("done") or []) if isinstance(item, dict)
                for key in ("phase", "step", "id", "gate") if isinstance(item.get(key), str)}
        for item in goal.get(key, []):
            if (isinstance(item, dict) and item.get("id")
                    and str(item.get("status", "")).lower() in ("open", "waiting", "pending")
                    and any(block not in done for block in (item.get("blocks") or []))):
                calls.add(item["id"])
    return calls


def choose_slots(saved, eligible, blocked):
    """Keep surviving IDs in their slots. Rank candidates when a slot frees up."""
    slots = [None] * SLOTS
    for i, cid in enumerate(saved[:SLOTS]):
        if isinstance(cid, str) and cid in eligible and cid not in slots:
            slots[i] = cid

    def rank(cid):
        card = eligible[cid]
        return (stale.parse_iso(card["dueAt"]) or LAST, cid not in blocked,
                stale.parse_iso(card["at"]) or LAST)

    waiting = iter(sorted((cid for cid in eligible if cid not in slots), key=rank))
    return [cid if cid else next(waiting, None) for cid in slots]


def shorten(text, width):
    words = " ".join(text.split())
    if len(words) <= width:
        return words
    return textwrap.shorten(words, width, placeholder="…") if " " in words[:width] else words[:width - 1] + "…"


def render(card, row, width):
    header = [card["id"], "rev %s" % (row.get("rev") or 1)]
    if card.get("sourceTag"):
        header.append(card["sourceTag"])
    heading = "  ".join(header)
    lines = [heading if len(heading) <= width else shorten(heading, width), "  " + shorten(card["question"], width - 2)]
    for option in card["options"]:
        label = "  %s: " % option["letter"]
        text = table._option_text(option)
        rec = " (rec)" if option["rec"] else ""
        if rec and text.endswith(rec):
            text = text[:-len(rec)]
        room = width - len(label) - len(rec)
        downside = option["tradeoff"]
        if downside:
            # Reserve a few words for the downside while favoring the option text.
            if len(text) + len(downside) + len(" (downside: )") > room:
                text = shorten(text, min(room - len(" (downside: …)"), room * 2 // 3))
            downside_room = room - len(text) - len(" (downside: )")
            downside = " (downside: %s)" % shorten(downside, downside_room)
        lines.append(label + shorten(text, room) + rec + (downside or ""))
    if not card["options"]:
        lines.append("  Answer in your own words.")
    return lines


def render_view(slots, cards, rows, legacy_open, warnings, width):
    lines = []
    for position, cid in enumerate(slots):
        if cid:
            if lines:
                lines.append("")
            lines.extend(render(cards[cid], rows[cid], width))
        elif position == 0 and any(slots[1:]):
            lines.append("First slot empty.")
    shown = {cid for cid in slots if cid}
    remaining = cards.keys() - shown
    if remaining:
        stale_count = sum(cards[cid]["stale"] for cid in remaining)
        count = "%d more open" % len(remaining)
        if stale_count:
            count += " (%d stale)" % stale_count
        lines.extend(table._wrap(count + ". Type ll for the full list.", width))
    elif any("…" in line for line in lines):
        lines.append("Type ll for the full text.")
    elif not shown and not legacy_open:
        lines.append("No open calls.")
    if legacy_open:
        lines.extend(table._wrap("Older desk-only calls are pending. Run fleet decisions desk open.", width))
    for cid in slots:
        if cid and cards[cid].get("conflict"):
            lines.extend(table._wrap("Warning: " + cards[cid]["conflict"], width))
    return "\n".join(lines + sorted(warnings))


def desk_findings(store, warnings):
    goal, key = read_goal(decisions.goal_path(), warnings)
    findings = doctor.scan(store, goal, key)
    return findings, {item.get("id"): item for item in goal.get(key, [])}


def add_conflicts(cards, rows, desk_items):
    aliases = {alias: cid for cid, row in rows.items() for alias in (row.get("aliases") or [])}
    for gid, item in desk_items.items():
        cid = aliases.get(gid, gid)
        if cid in cards:
            cards[cid]["conflict"] = decisions.question_conflict(
                cid, rows[cid].get("question"), item.get("question")
            )


def main(args):
    parser = argparse.ArgumentParser(prog="fleet decisions queue")
    parser.add_argument("--width", type=int)
    options = parser.parse_args(args)
    if decisions.load_config().get("quietQueue") is False:
        print(CLASSIC)
        return 0

    width = max(40, options.width or table.term_width())
    path = decisions.state_path(STATE_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    warnings = set()
    # This lock protects presentation state only. The mesh owns the decision store.
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = mesh._read_json(path).get("slots")
        saved = saved if isinstance(saved, list) else []
        store = mesh.decisions()
        findings, desk_items = desk_findings(store, warnings)
        hidden = {item["id"] for item in findings["ghost"]}
        legacy_open = any(item["status"] == "open" for item in findings["unrowed"])
        rows = {row["id"]: row for row in table.open_rows(store) if row["id"] not in hidden}
        now = stale.utcnow()
        cards = {cid: table.call_entry(row, now) for cid, row in rows.items()}
        add_conflicts(cards, rows, desk_items)
        snoozed = decisions.ui_state().get("snoozed")
        snoozed = snoozed if isinstance(snoozed, dict) else {}
        eligible = {cid: card for cid, card in cards.items()
                    if not card["stale"] and (stale.parse_iso(snoozed.get(cid)) or now) <= now}
        slots = choose_slots(saved, eligible, blocking_calls(rows.values(), warnings))
        if slots != saved and (any(slots) or saved):
            mesh._atomic_write(path, json.dumps({"slots": slots}) + "\n")

    print(render_view(slots, cards, rows, legacy_open, warnings, width))
    return 0
