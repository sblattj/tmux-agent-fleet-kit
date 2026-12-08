"""DECIDE's two-card pane view. Persist slot IDs, and re-read call contents on every render."""

import argparse
import datetime
import fcntl
import json
import os
import re
import shutil
import unicodedata
import uuid
from contextlib import contextmanager
from difflib import SequenceMatcher
from itertools import combinations

import fleet_calls_table as table
import fleet_decisions as decisions
import fleet_mesh as mesh
import fleet_stale as stale

SLOTS = 2
LAST = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
STATE_FILE = "decisions-queue.json"
CLASSIC = "Classic DECIDE view is enabled."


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
    groups = [[clip("  ".join(heading), width)], wrap(plain(card["question"]) or "(question unavailable)", width, "  ", "  ")]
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


def render(card, row, width, budget):
    groups = card_lines(card, row, width)
    visible_texts = [option_parts(option)[1] for option in card["options"]]
    if sum(map(len, groups)) <= budget and len(set(visible_texts)) == len(visible_texts):
        return [line for group in groups for line in group], False
    question = clip("  " + plain(card["question"] or "(question unavailable)"), width, keep_end=True)
    lines = groups[0] + [question]
    options, omitted = None, False
    if not card["options"]:
        options = groups[2]
    elif len(card["options"]) <= budget - len(lines):
        options, omitted = compact_options(card["options"], width)
    if options is not None and len(lines) + len(options) <= budget:
        return lines + options, omitted
    rec = next((option for option in card["options"] if option["rec"]), None)
    notice = "  ll for full options"
    if rec:
        notice = "  %s (rec), ll for full options" % plain(rec["letter"])
        if budget >= 4:
            lead, body, marker, _ = option_parts(rec)
            lines.append(lead + clip(body, width - columns(lead + marker), keep_end=True) + marker)
            notice = "  ll for full options"
    return lines[:max(1, budget - 1)] + [clip(notice, width)], False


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


def render_view(slots, cards, rows, legacy_open, warnings, width, hidden=(), height=18, now=None):
    shown = {cid for cid in slots if cid}
    count = overflow(cards, shown, now or stale.utcnow())
    footer = wrap(count, width)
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
    separator = len(shown) - 1
    budget = max(len(shown) * 2, height - len(footer) - separator - len(prefix) - 1)
    full = [sum(map(len, card_lines(cards[cid], rows[cid], width))) for cid in slots if cid]
    lines, omitted = prefix, False
    for index, cid in enumerate(cid for cid in slots if cid):
        if index:
            lines.append("")
        allowance = min(full[index], max(budget // (len(full) - index), budget - sum(full[index + 1:])))
        card_output, downside_omitted = render(cards[cid], rows[cid], width, allowance)
        omitted |= downside_omitted
        lines += card_output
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
            config = json.load(source)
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


def mode(value):
    decisions.human_only("change the DECIDE view")
    with queue_lock() as path:
        config_path = decisions.state_path("decisions-ui.json")
        if os.path.islink(config_path) or os.path.islink(path):
            raise ValueError("Cannot change the DECIDE view through a symbolic link.")
        config = quiet_setting(set(), strict=True)
        quiet = config.get("quietQueue") is not False
        changed = not quiet if value is None else value == "quiet"
        if changed != quiet or not isinstance(config.get("quietQueue", True), bool):
            config["quietQueue"] = changed
            state = mesh._read_json(path)
            state = state if isinstance(state, dict) else {}
            state["epoch"] = uuid.uuid4().hex
            mesh._atomic_write(path, json.dumps(state) + "\n")
            mesh._atomic_write(config_path, json.dumps(config, indent=2) + "\n")
    return main([])


def main(args):
    if args[:1] == ["mode"]:
        parser = argparse.ArgumentParser(prog="fleet decisions queue mode")
        parser.add_argument("value", choices=("quiet", "classic"), nargs="?")
        return mode(parser.parse_args(args[1:]).value)
    parser = argparse.ArgumentParser(prog="fleet decisions queue")
    parser.add_argument("--width", type=int)
    options = parser.parse_args(args)
    width = max(12, options.width or table.term_width())
    height = max(6, min(18, shutil.get_terminal_size((width, 18)).lines))
    warnings = set()
    with queue_lock(warnings) as writable_path:
        path = decisions.state_path(STATE_FILE)
        if quiet_setting(warnings).get("quietQueue") is False:
            print(CLASSIC)
            return 0
        bad_slots = "Invalid saved queue slots. Rebuilt from open calls."
        if os.path.islink(path):
            warnings.add(bad_slots)
            state, writable_path = {}, None
        else:
            state = table.read_display_object(path, warnings, bad_slots)
        saved = state.get("slots", [])
        if not isinstance(saved, list) or any(cid is not None and not isinstance(cid, str) for cid in saved):
            warnings.add(bad_slots)
        saved = saved if isinstance(saved, list) else []
        store = table.display_rows(warnings)
        findings, desk_items = table.desk_findings(store, warnings)
        hidden = {item["id"] for item in findings["ghost"]}
        legacy_open = any(item["status"] == "open" for item in findings["unrowed"])
        rows = {row["id"]: row for row in table.open_rows(store) if row["id"] not in hidden}
        now = stale.utcnow()
        cards = {cid: table.call_entry(row, now) for cid, row in rows.items()}
        add_conflicts(cards, rows, desk_items)
        ui_state = table.read_display_object(decisions.state_path("decisions-ui-state.json"), warnings,
                                             "Could not read DECIDE UI state. Snoozes are unavailable.")
        snoozed = ui_state.get("snoozed")
        snoozed = snoozed if isinstance(snoozed, dict) else {}
        eligible = {cid: card for cid, card in cards.items()
                    if not card["stale"] and (stale.parse_iso(snoozed.get(cid)) or now) <= now}
        slots = choose_slots(saved, eligible, blocking_calls(rows.values(), warnings))
        if writable_path and slots != saved and (any(slots) or saved):
            state["slots"] = slots
            try:
                mesh._atomic_write(writable_path, json.dumps(state) + "\n")
            except OSError:
                warnings.add("Could not save queue slots.")
    print(render_view(slots, cards, rows, legacy_open, warnings, width, hidden, height, now))
    return 0
