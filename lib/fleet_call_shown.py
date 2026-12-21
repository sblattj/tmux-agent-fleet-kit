"""The call label (issue #1052) for displays that redraw themselves: the decisions pages and the TUI panes.

lib/fleet_call_labels.py owns the rule and the wording. This module adds what a redrawing display needs: labels that
never cost it a card, and a count of the calls the human had in front of them. Drawing never counts. A page reports a
call once it was on screen in a visible tab; a TUI reports the call the human moved to or opened, after drawing it.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402

MOST = 200  # calls in one report


def labels(rows, store_rows):
    """{id: label} for `rows`; {} when the labels can't be made, so the calls are drawn without them."""
    try:
        import fleet_call_labels
        return fleet_call_labels.labels(rows, store_rows)
    except Exception as exc:
        mesh.log("call labels: %s" % type(exc).__name__)
        return {}


def short(call):
    """The label for a one-line list, "" for a call without one (an older hub or `lc --json`)."""
    label = call.get("callLabel")
    return str(label.get("short") or "") if isinstance(label, dict) else ""


def full(call):
    """`LABEL: line` for a call shown in full, "" for a call without a label."""
    label = call.get("callLabel")
    if not isinstance(label, dict) or not label.get("label"):
        return ""
    return str(label["label"]) + (": " + str(label["line"]) if label.get("line") else "")


def count(calls):
    """Count a showing of each {"id", "version"}: the version that was drawn. A call that was closed or changed since,
    or an entry that is neither, is skipped: what was on screen is no longer what is asked. Returns how many were
    counted; 0 also when the record can't be written. Never raises."""
    try:
        import fleet_call_labels
        import fleet_decisions
        wanted = {c["id"]: c["version"] for c in (calls if isinstance(calls, list) else [])[:MOST]
                  if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("version"), str)}
        if not wanted:
            return 0
        rows = fleet_decisions.shown_rows(wanted)
        return len(rows) if rows and fleet_call_labels.record(rows) else 0
    except Exception as exc:
        mesh.log("showing not counted: %s" % type(exc).__name__)
        return 0


def count_moved(call):
    """Count the call a TUI's human moved to or opened, when this process draws for the human."""
    try:
        import fleet_call_labels
        if not fleet_call_labels.reached_human():
            return 0
    except Exception as exc:
        mesh.log("showing not counted: %s" % type(exc).__name__)
        return 0
    return count([{"id": str(call.get("id")), "version": call.get("pickVersion")}])
