"""The desk names a fresh install is checked against, and the read-back save file's path."""
import json

RETIRED = ("WATCH", "LEARN", "LISTEN", "BROWSE")
KEPT = ("ROUTE", "DECIDE", "AUTH", "OUTBOX")


def jsonl(path):
    out = []
    for ln in path.read_text().splitlines() if path.exists() else []:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass  # a damaged line
    return out


def save_path(fleet):
    return fleet.state / "migration-1.0/saved-work.json"
