"""DECIDE's two-card pane view. Persist slot IDs, and re-read call contents on every render."""

import argparse
import datetime
import fcntl
import json
import os

import fleet_calls_table as table
import fleet_decisions as decisions
import fleet_decisions_doctor as doctor
import fleet_mesh as mesh
import fleet_stale as stale

SLOTS = 2
LAST = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
STATE_FILE = "decisions-queue.json"
CLASSIC = "Classic DECIDE view is enabled."


def blocking_calls(rows):
    """Open call IDs that a worker goal marks as blocking unfinished work."""
    roster = mesh.load_roster()
    askers = {mesh.live_name(row.get("from"), roster) for row in rows if row.get("from")}
    calls = set()
    for asker in askers:
        entry = roster.get(asker) or {}
        path = entry.get("goalFile")
        if not isinstance(path, str) or not path or entry.get("status") == "stopped":
            continue
        goal = mesh._read_json(path)
        done = {item.get(key) for item in (goal.get("done") or []) if isinstance(item, dict)
                for key in ("phase", "step", "id", "gate") if isinstance(item.get(key), str)}
        for item in goal.get("openCalls", goal.get("openForHuman", [])) or []:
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


def render(card, row, width):
    header = [card["id"], "rev %s" % (row.get("rev") or 1)]
    if card.get("sourceTag"):
        header.append(card["sourceTag"])
    lines = table._parts_wrap(header, width)
    lines += table._wrap(card["question"], width, "  ")
    for option in card["options"]:
        label = "  %s: " % option["letter"]
        text = table._option_text(option)
        if option["tradeoff"]:
            text += " (downside: %s)" % option["tradeoff"]
        lines += table._wrap(text, width, label, " " * len(label))
    if not card["options"]:
        lines.append("  Answer in your own words.")
    return lines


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
    # This lock protects presentation state only. The mesh owns the decision store.
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = mesh._read_json(path).get("slots")
        saved = saved if isinstance(saved, list) else []
        store = mesh.decisions()
        goal = mesh._read_json(decisions.goal_path())
        goal_key = next((key for key in decisions.GOAL_OPEN_KEYS if key in goal), None)
        if goal_key and not isinstance(goal[goal_key], list):
            goal = {}
        findings = doctor.scan(store, goal, goal_key)
        hidden = {item["id"] for item in findings["ghost"]}
        legacy_open = any(item["status"] == "open" for item in findings["unrowed"])
        rows = {row["id"]: row for row in table.open_rows(store) if row["id"] not in hidden}
        now = stale.utcnow()
        cards = {cid: table.call_entry(row, now) for cid, row in rows.items()}
        snoozed = decisions.ui_state().get("snoozed")
        snoozed = snoozed if isinstance(snoozed, dict) else {}
        eligible = {cid: card for cid, card in cards.items()
                    if not card["stale"] and (stale.parse_iso(snoozed.get(cid)) or now) <= now}
        slots = choose_slots(saved, eligible, blocking_calls(rows.values()))
        if slots != saved and (any(slots) or saved):
            mesh._atomic_write(path, json.dumps({"slots": slots}) + "\n")

    shown = [cid for cid in slots if cid]
    lines = []
    for cid in shown:
        lines += render(eligible[cid], rows[cid], width) + [""]
    remaining = len(cards) - len(shown)
    if remaining:
        lines += table._wrap("%d more open. Type ll for the full list." % remaining, width)
    elif not shown and not legacy_open:
        lines.append("No open calls.")
    if legacy_open:
        lines += table._wrap("Older desk-only calls are pending. Run fleet decisions desk open.", width)
    print("\n".join(lines).rstrip())
    return 0
