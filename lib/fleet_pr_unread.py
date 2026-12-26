"""PRs that could not be read, counted per PR (Q1489): the poller and find-new tell ROUTE and DECIDE about a PR once,
when it failed TELL_AFTER of their runs in a row. A run with a few unread PRs is no failed run; a host none of whose
PRs could be read is, and `fleet schedule` tells about that.

The rows are {KEY: {"runs": n, "since": epoch, "why": text, "told": [desk, ...]}}; each caller keeps its own in its
state file. `why` is hosts.failure_reason text: fixed words, never the host's own."""

import datetime
import sys
import time

import fleet_mesh as mesh

TELL_AFTER = 3
SHOWN = 10  # PRs named in one message


def repair(rows):
    """(rows without the damaged ones, what was dropped as text or None)."""
    if not isinstance(rows, dict):
        return {}, "reset unread"
    good = {key: row for key, row in rows.items() if isinstance(row, dict)
            and type(row.get("runs")) is int and row["runs"] > 0
            and type(row.get("since")) is int and 0 <= row["since"] < 1 << 33
            and isinstance(row.get("why"), str) and isinstance(row.get("told"), list)}
    lost = len(rows) - len(good)
    return good, "reset %d invalid unread row(s)" % lost if lost else None


def count(rows, failed, keep):
    """The rows after a run: FAILED ({key: why}) adds one, KEEP(key) stays as it was, anything else was read or is gone."""
    out = {key: row for key, row in rows.items() if key not in failed and keep(key)}
    for key, why in failed.items():
        old = rows.get(key) or {"runs": 0, "since": int(time.time()), "told": []}
        out[key] = dict(old, runs=old["runs"] + 1, why=why)
    return out


def tell(sender, rows):
    """One message per desk with the PRs it was not told about yet. False when one could not be delivered: the caller's
    run fails and its next one tries again."""
    done = True
    for desk, name in (("route", mesh.orch_name), ("decide", mesh.desk_name)):
        due = [key for key in sorted(rows) if rows[key]["runs"] >= TELL_AFTER and desk not in rows[key]["told"]]
        if not due:
            continue
        said = ", ".join("%s (%s)" % (key, rows[key]["why"]) for key in due[:SHOWN])
        more = " and %d more" % (len(due) - SHOWN) if len(due) > SHOWN else ""
        since = datetime.datetime.fromtimestamp(min(rows[key]["since"] for key in due), datetime.timezone.utc)
        text = ("PR-UNREAD %s could not read %s%s in %d runs in a row, since %s. Other PRs of the same host were read. "
                "It keeps trying; the next message about a PR comes only after it was read again."
                % (sender, said, more, TELL_AFTER, since.strftime("%Y-%m-%d %H:%MZ")))
        try:
            mesh.deliver(sender, name(), text)
        except Exception as e:  # noqa: BLE001  the next run tries again
            print("%s: could not tell %s about unread PRs: %s" % (sender, desk, type(e).__name__), file=sys.stderr)
            done = False
            continue
        for key in due:
            rows[key]["told"] = rows[key]["told"] + [desk]
    return done
