"""For tests: a real answer whose line in the decisions log is gone, or not written yet."""
import json
import os


def _read(path):
    with open(path) as f:
        return [json.loads(x) for x in f if x.strip()]


def _write(path, rows):
    with open(path, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


def unlog(state, cid, late=False):
    """Take call CID's lines out of the log, and give them back. late: as in the moment between the answer and its line."""
    path, store = (os.path.join(str(state), n) for n in ("decisions-log.jsonl", "decisions.jsonl"))
    lines = _read(path)
    gone = [x for x in lines if x.get("id") == cid]
    assert gone, "%s has no log line" % cid
    _write(path, [x for x in lines if x.get("id") != cid])
    rows = _read(store)
    for row in rows:
        if row["id"] == cid:
            row["answerDelivery"]["logged"] = not late
            if late:
                del row["answerDelivery"]["logged"]
    _write(store, rows)
    return gone


def relog(state, lines):
    path = os.path.join(str(state), "decisions-log.jsonl")
    _write(path, (_read(path) if os.path.exists(path) else []) + lines)
