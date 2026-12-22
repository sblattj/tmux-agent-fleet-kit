"""The call label (issue #1052) for displays that redraw themselves: the decisions pages and the TUI panes.

lib/fleet_call_labels.py owns the rule and the wording. This module adds what a redrawing display needs: labels that
never cost it a card, and a count of the calls the human had in front of them. Drawing never counts. A page reports a
call once it was on screen in a visible tab; a TUI reports the call the human moved to or opened, after drawing it.
"""
import os
import re
import sys
import threading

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


def label_shorts(rows, store_rows):
    """{id: short label} of the open `rows`, for a pane that draws a call on another subject's line."""
    return {cid: _plain(short({"callLabel": label})) for cid, label in labels(rows, store_rows).items()}


class DeskLabels:
    """The short labels of the open desk calls, for lane-view and desk-view: decisions.jsonl is read once, read-only,
    and only when a lane waits on a desk call. Asked from several threads."""

    def __init__(self, root):
        self.path, self.lock, self.by_id = os.path.join(str(root), "decisions.jsonl"), threading.Lock(), None

    def of(self, name, cid):
        """The label of lane `name`'s open call `cid`; "" when it is no open call of the lane or can't be read."""
        if not re.fullmatch(r"Q[0-9]+", str(cid)):
            return ""
        with self.lock:
            if self.by_id is None:
                self.by_id = {}
                try:
                    self._read()
                except Exception as exc:
                    mesh.log("call labels: %s" % type(exc).__name__)
        askers, label = self.by_id.get(cid, ((), ""))
        return label if name in askers else ""

    def _read(self):
        if not os.path.lexists(self.path):
            return
        rows = mesh.decisions(path=self.path, repair=False)
        opened = [r for r in rows if str(r.get("status") or "open").lower() == "open"]
        shorts = label_shorts(opened, rows)
        for r in opened:
            entry = (set(mesh.decision_askers(r)) | set(mesh.current_askers(r)), shorts.get(r["id"], ""))
            for cid in [r["id"]] + list(r.get("aliases") or []):
                self.by_id[cid] = entry


def lead(call):
    """The label and two spaces, to put in front of a call's question; "" without a label."""
    name = _plain(short(call))
    return name + "  " if name else ""


def _plain(text):
    from fleet_decide_queue import plain
    return plain(text)


def full(call):
    """`LABEL: line` for a call shown in full, "" for a call without a label."""
    label = call.get("callLabel")
    if not isinstance(label, dict) or not label.get("label"):
        return ""
    return str(label["label"]) + (": " + str(label["line"]) if label.get("line") else "")


def count(calls, typed=False):
    """Count a showing of each {"id", "version"}: the version that was drawn. A call that was closed or changed since,
    or an entry that is neither, is skipped: what was on screen is no longer what is asked. Returns how many were
    counted; 0 also when the record can't be written. typed: the human's own key brought them here. Never raises."""
    try:
        import fleet_call_labels
        import fleet_decisions
        wanted = {c["id"]: c["version"] for c in (calls if isinstance(calls, list) else [])[:MOST]
                  if isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("version"), str)}
        if not wanted:
            return 0
        rows = fleet_decisions.shown_rows(wanted)
        return len(rows) if rows and fleet_call_labels.record(rows, typed=typed) else 0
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
    return count([{"id": str(call.get("id")), "version": call.get("pickVersion")}], typed=True)
