#!/usr/bin/env python3
"""fleet decisions doctor: one store and one id per call (issue #58).

decisions.jsonl is the store of record; the desk goal file (openCalls[], or legacy openForHuman[]) holds the desk's
working copy under the same id. The doctor reads both and lists what breaks that:

  ghost      the desk closed the call, its decisions.jsonl row is still open
  stale      the row is closed, the desk item is still open
  dropped    an open row the desk never took
  twin       a desk item that copies a row under another id (its text says "mesh Q<n>", same asker)
  unrowed    a desk item with no decisions.jsonl row (a goal-only call from before the one store)
  dupid      one id used by two desk items, or an item whose aliases name a call it can't be joined with
  blank      a row that was closed with no answer: nobody answered it, so it is still a question
  damaged    a store line that cannot be decoded as a call row

  fleet decisions doctor [--json]    read-only; exit 0 clean, 1 findings
  fleet decisions doctor --apply     back up both stores and the log to $FLEET_STATE/archive/doctor-<ts>/, then:
                                     twin -> the desk item takes the row id, its old id goes in `aliases` (both
                                     stores) and its old text in `short`; unrowed -> a row with the item's own id
                                     (origin "desk"); ghost -> the row takes the desk answer (with none there,
                                     the desk item opens again); blank -> open again in both; stale -> the row
                                     reopens (its answer kept in earlierAnswers[]), so no open call is lost,
                                     unless the row was closed as overtaken (#384): then the desk item closes too;
                                     dropped -> taken verbatim onto the desk.
                                     dupid is reported only. Runs `fleet-goal check` on the goal file after.

Python 3.9+ stdlib only.
"""
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402

KEYS = ("openCalls", "openForHuman")
_LABEL = re.compile(r"\bmesh (Q\d+)\b")
CLOSED = ("answered", "answered-elsewhere", mesh.OVERTAKEN)


def _overtaken_fields(src):
    """Issue #384: the reason, who and when of a call closed as overtaken ({} for any other call)."""
    return {k: src.get(k) for k in mesh.OVERTAKEN_FIELDS} if src.get("status") == mesh.OVERTAKEN else {}


def goal_path():
    return os.environ.get("FLEET_DESK_GOAL") or os.path.join(mesh.state_dir(), "desk.goal.json")


def _load_goal():
    p = goal_path()
    if not os.path.exists(p):
        return None, None
    with open(p) as f:
        g = json.load(f)
    key = next((k for k in KEYS if k in g), KEYS[0])
    g.setdefault(key, [])
    return g, key


def _lane(name):
    """A lane name without a trailing -MM-DD date, for asker matching across renamed lanes."""
    return re.sub(r"-\d{1,2}-\d{1,2}$", "", name or "")


def _same_asker(a, b):
    a, b = _lane(a), _lane(b)
    return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))


def _same_call(row, it):
    """Does the desk item ask what the row asks, for the same lane? One that shows no options may still be the same."""
    options = it.get("options") or []
    return bool(row.get("from") and row.get("from") == it.get("from") and row.get("question")
                and row.get("question") == it.get("question")
                and (not options or options == (row.get("options") or []))
                and mesh._revisions().current_rev(row) == 1 and not row.get("revisions"))


# What the store keeps about a row that says nothing of what is asked. Its time is checked on its own.
_BOOKKEEPING = {"id", "at", "appendedAt", "status", "answer", "answeredAt", "aliases", "sameCallIds", "laneCall", "rev"}


def _same_choice(row, it):
    """Did the desk item show all that the row asks? Only then is an answer to it one to the row. Whatever the row holds
    has to be there and equal, fields nobody thought of here included: a copy that doesn't show it proves nothing."""
    return bool(_same_call(row, it) and row.get("options") and not it.get("revisions") and it.get("rev") in (None, 1)
                and (it.get("subject") or None) == (row.get("subject") or None)
                and all(it.get(key) == value or key == "source" and value == row["from"]
                        for key, value in row.items() if value and key not in _BOOKKEEPING))


def _answers(row, it):
    """Is the closed desk item's answer one to the row's call: the same choice, and asked before it was answered?"""
    return _closed_blank(it) or _same_choice(row, it) and mesh.asked_by(row, it.get("answeredAt"))


def _saved_words(row, item=None):
    """The words of an answer that a blank copy lost: in the item's saved line or the answers log. None with no such."""
    line = mesh.desk_elsewhere_line(item) if item else None
    if line and not mesh.blank_answer(line.get("verbatim")):
        return line["verbatim"]
    ids, log = set(mesh._decision_identities(row)), mesh.answer_log()
    if item:
        ids |= set(mesh._decision_identities(item))
    if log.unresolved_damage(row):  # the words may be in the torn line
        return "a damaged line"
    past = [e for e in row.get("earlierAnswers") or [] if isinstance(e, dict)][-1:]
    past = past and mesh._iso_epoch(past[0].get("reopenedAt") or past[0].get("answeredAt"))
    waiting = [dict(rec, id=row["id"]) for rec in row.get("pendingAnswerLog") or [] if isinstance(rec, dict)]
    line = next((rec for rec in reversed(log.rows + waiting)
                 if rec.get("id") in ids and not rec.get("action") and not rec.get("retry")
                 # lines up to the last reopening are of an answer that no longer stands
                 and not (past and (mesh._iso_epoch(rec.get("at")) or past + 1) <= past)
                 and (rec.get("takenBack") or not mesh.blank_answer(rec.get("verbatim")))), None) or {}
    return None if line.get("takenBack") else line.get("verbatim")


def _closed_blank(entry):
    answer = entry.get("answer")
    return entry.get("status") in ("answered", mesh.ELSEWHERE) and (
        answer is None or isinstance(answer, str) and mesh.blank_answer(answer))


def empty_report(entry):
    """Closed with an answer that is there but has no words. One with no answer field at all says nothing either way."""
    return _closed_blank(entry) and entry.get("answer") is not None


def _open_again(item):
    for field in ("answer", "answeredAt", "elsewhereLine"):
        item.pop(field, None)
    item["status"] = "open"


def scan(rows=None, goal=None, key=None, damaged=()):
    if rows is None:
        return mesh._with_decisions(lambda live, skipped: scan(live, goal, key, skipped),
                                    write=False, with_damage=True)
    if goal is None:
        goal, key = _load_goal()
    items = (goal or {}).get(key, []) if goal else []
    by_id = {r.get("id"): r for r in rows}
    alias = {a: r.get("id") for r in rows for a in (r.get("aliases") or [])}
    find = {"ghost": [], "stale": [], "dropped": [], "twin": [], "unrowed": [], "dupid": [], "blank": [],
            "damaged": [detail for _, _, detail in damaged]}
    seen, on_desk = {}, set()
    for it in items:
        iid = it.get("id")
        if not iid:
            continue
        if iid in seen:
            find["dupid"].append({"id": iid})
            continue
        seen[iid] = it
        on_desk.add(alias.get(iid, iid))
        for a in it.get("aliases") or []:
            on_desk.add(alias.get(a, a))
    claimed = set(alias.get(i, i) for i in seen)
    for iid, it in seen.items():
        rid = alias.get(iid, iid)
        try:
            row = mesh.decision_store_row(rows, damaged, rid, mesh._decision_identities(it))
        except mesh.Refused:
            continue  # preserve the opaque original for repair
        if row is None:
            m = _LABEL.search((it.get("short") or "") + " " + (it.get("question") or ""))
            tgt = by_id.get(m.group(1)) if m else None
            if tgt is not None and m.group(1) not in claimed and _same_asker(tgt.get("from"), it.get("from")):
                claimed.add(m.group(1))
                on_desk.add(m.group(1))
                find["twin"].append({"id": iid, "row": m.group(1), "rowStatus": tgt.get("status"),
                                     "deskStatus": it.get("status")})
            else:
                find["unrowed"].append({"id": iid, "status": it.get("status"),
                                        "label": m.group(1) if m else None})
            continue
        if row["id"] != rid:  # only the desk item says that both ids are this call
            if row["id"] in claimed or not _same_call(row, it) or (
                    row.get("status") == "open" and it.get("status") in ("answered", mesh.ELSEWHERE)
                    and not _answers(row, it)):  # it would close a call that this answer doesn't answer
                find["dupid"].append({"id": row["id"], "desk": iid})
            else:
                claimed.add(row["id"])
                find["twin"].append({"id": iid, "row": row["id"], "rowStatus": row.get("status"),
                                     "deskStatus": it.get("status")})
            continue
        _status_pair(find, rid, row, it)
    for t in find["twin"]:  # a twin's status pair is checked against its row too
        _status_pair(find, t["row"], by_id[t["row"]], seen[t["id"]], desk_id=t["id"])
    find["blank"] = [{"id": r.get("id"), "status": r.get("status")} for r in rows if _closed_blank(r)]
    if goal is not None:
        for r in rows:
            if r.get("status") == "open" and r.get("id") not in on_desk:
                find["dropped"].append({"id": r.get("id"), "from": r.get("from")})
    return find


def _status_pair(find, rid, row, it, desk_id=None):
    rs, ds = row.get("status"), it.get("status")
    if rs == "open" and ds in CLOSED:
        find["ghost"].append({"id": rid, "desk": desk_id or it.get("id"), "answer": it.get("answer"), "deskStatus": ds,
                              "blank": empty_report(it)})
    elif rs in CLOSED and ds == "open":
        find["stale"].append({"id": rid, "desk": desk_id or it.get("id"), "answer": row.get("answer")})


def clean(find):
    return not any(find.values())


def backup():
    st = mesh.state_dir()
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = dst = os.path.join(st, "archive", "doctor-%s" % ts)
    os.makedirs(os.path.dirname(base), exist_ok=True)
    n = 1
    while True:  # a second run in the same second gets its own directory (issue #472)
        try:
            os.mkdir(dst)
            break
        except FileExistsError:
            n += 1
            dst = "%s-%d" % (base, n)
    path = mesh._decisions_path()
    try:
        source = open(path, "rb")
    except FileNotFoundError:
        pass
    else:
        with source:
            fcntl.flock(source, fcntl.LOCK_SH)
            snapshot = mesh.decision_store.recover(source, path, repair=False, report=None)
            target = os.path.join(dst, os.path.basename(path))
            with open(target, "wb") as saved:
                saved.write(snapshot)
            shutil.copystat(path, target)
    for path in (goal_path(), mesh.decisions_log_path()):
        if os.path.exists(path):
            shutil.copy2(path, os.path.join(dst, os.path.basename(path)))
    return dst


def _goal_bin():
    if os.environ.get("FLEET_GOAL_BIN"):
        return os.environ["FLEET_GOAL_BIN"]
    return shutil.which("fleet-goal") or os.path.join(os.path.dirname(HERE), "bin", "fleet-goal")


# The desk copy says an answer was given elsewhere, but holds no saved log line: it is from before there were any.
NO_LINE = "; no answers-log row was written"


def apply():
    """Reconcile both stores. Returns (backup dir, actions, findings after, goal check output)."""
    dst = backup()
    actions = []
    goal, key = _load_goal()

    def go(rows, damaged):
        find = scan(rows, goal, key, damaged)
        by_id = {r.get("id"): r for r in rows}
        items = goal.get(key, []) if goal else []
        idx = {it.get("id"): it for it in reversed(items)}  # of two with one id the first, as in scan
        stamp, same = mesh.now(), {}
        for t in find["twin"]:
            it, row = idx[t["id"]], by_id[t["row"]]
            old = it["id"]
            if _same_choice(row, it):  # looked at before the lines below fill the item in from the row
                same[row["id"]] = old
            it["aliases"] = sorted(set((it.get("aliases") or []) + [old]))
            if it.get("question") != row.get("question"):
                it["short"] = it.get("short") or it.get("question")
                it["question"] = row.get("question")
            if row.get("options") and not it.get("options"):
                it["options"] = row.get("options")
            it["id"] = row["id"]
            row["aliases"] = sorted(set((row.get("aliases") or []) + [old]))
            actions.append("twin %s -> %s (alias kept)" % (old, row["id"]))
        for u in find["unrowed"]:
            it = idx[u["id"]]
            if _closed_blank(it) and not _saved_words(it, it):
                _open_again(it)
                actions.append("unrowed %s open again on the desk: it was closed there with no answer" % it["id"])
            elif it.get("status") in ("answered", mesh.ELSEWHERE) and mesh.blank_answer(it.get("answer")):
                why = ("an answer is saved, but not in the desk copy" if _closed_blank(it) else
                       "the desk copy's answer can't be read")
                actions.append("unrowed %s left for repair: %s" % (it["id"], why))
                continue
            q = it.get("question") or ""
            rec = {"id": it["id"], "at": it.get("at") or stamp, "from": it.get("from"), "question": q,
                   "options": it.get("options") or [], "status": it.get("status") or "open",
                   "answer": it.get("answer"), "answeredAt": it.get("answeredAt"), "origin": "desk",
                   "migratedAt": stamp}
            rec.update(_overtaken_fields(it))
            if it.get("aliases"):
                rec["aliases"] = it["aliases"]  # its answer row may stand under an earlier id
            line = mesh.desk_elsewhere_line(it)
            if line:
                mesh._queue_elsewhere_line(rec, line)
            rows.append(rec)
            by_id[rec["id"]] = rec
            actions.append("unrowed %s -> row (origin desk, %s)%s" % (
                rec["id"], rec["status"], NO_LINE if rec["status"] == mesh.ELSEWHERE and not line else ""))
        desk = {it.get("id"): it for it in reversed(items)}  # after the twin renames
        for bl in scan(rows, goal, key, damaged)["blank"]:
            row, copy = by_id[bl["id"]], desk.get(bl["id"])
            moot = copy and copy.get("status") == mesh.OVERTAKEN  # then the ghost step below closes the row the same way
            if _saved_words(row, copy) or copy and not moot and copy.get("status") in CLOSED and not _closed_blank(copy):
                actions.append("blank %s left for repair: an answer is saved, but not in decisions.jsonl" % bl["id"])
                continue
            mesh.reopen_decision(row, stamp, why="it was closed with no answer", by="doctor")
            if copy and not moot:
                _open_again(copy)
            actions.append("blank %s open again: it was closed with no answer" % bl["id"])
        refind = scan(rows, goal, key, damaged)
        for gh in refind["ghost"]:
            row = by_id[gh["id"]]
            if gh["deskStatus"] == mesh.OVERTAKEN:  # issue #384: closed without an answer
                row.update(_overtaken_fields(desk[gh["desk"]]), status=mesh.OVERTAKEN, via="doctor")
                actions.append("ghost %s closed as overtaken, as on the desk" % gh["id"])
                continue
            copy = desk[gh["desk"]]
            if _closed_blank(copy):
                if _saved_words(row, copy):
                    actions.append("ghost %s left for repair: an answer is saved, but not in the desk copy" % gh["id"])
                    continue
                _open_again(copy)  # nobody answered: never drop an open call
                actions.append("ghost %s open again on the desk: it was closed there with no answer" % gh["id"])
                continue
            recorded = dict(row, status=gh["deskStatus"], answer=gh.get("answer"),
                            answeredAt=copy.get("answeredAt"), aliases=[*mesh._decision_identities(row), gh["desk"]])
            try:
                answer = mesh.effective_answer_row(recorded)
            except mesh.UnverifiedDecisionAnswer as exc:
                actions.append("ghost %s left for repair: %s" % (gh["id"], exc))
                continue
            if answer.get("answerAmendment"):
                actions.append("ghost %s left for repair: the desk answer was amended" % gh["id"])
                continue
            given = copy.get("answeredAt") or "an unknown date"  # maybe long ago: this only copies it
            line = mesh.desk_elsewhere_line(copy)
            mesh.set_decision_answer(row, gh.get("answer"), {"via": "doctor", "givenAt": given},
                                     status=gh["deskStatus"], stamp=line["at"] if line else stamp, recorded=True,
                                     elsewhere=line or False)
            if gh["id"] in same:  # closed with the answer that was given under the old id, and to this question
                row["sameCallIds"] = [same[gh["id"]]]
            actions.append("ghost %s closed from the desk answer%s" % (
                gh["id"], NO_LINE if gh["deskStatus"] == mesh.ELSEWHERE and not line else ""))
        for sl in refind["stale"]:  # the desk still holds it open: reopen the row, never drop an open call
            row = by_id[sl["id"]]
            if row.get("status") == mesh.OVERTAKEN:  # issue #384: DECIDE closed it; only the copy missed it
                desk[sl["desk"]].update(_overtaken_fields(row), status=mesh.OVERTAKEN)
                actions.append("stale %s closed as overtaken on the desk" % sl["id"])
                continue
            try:
                amendment = mesh.current_answer_amendment(row)
            except mesh.UnverifiedDecisionAnswer as exc:
                actions.append("stale %s left for repair: %s" % (sl["id"], exc))
                continue
            if amendment:
                desk[sl["desk"]].update(status=row["status"], answer=amendment["verbatim"],
                                        answeredAt=row.get("answeredAt"))
                actions.append("stale %s restored the current amendment on the desk" % sl["id"])
                continue
            if row.get("status") == "answered" and row.get("joinedAnswerOf"):  # issue #925: its join answered it
                desk[sl["desk"]].update(status="answered", answer=row.get("answer"), answeredAt=row.get("answeredAt"))
                actions.append("stale %s closed on the desk with the answer of its join %s"
                               % (sl["id"], row["joinedAnswerOf"]))
                continue
            mesh.reopen_decision(row, stamp, why="the desk still had it open, so your answer was not recorded there",
                                 by="doctor")
            actions.append("stale %s reopened in decisions.jsonl (the desk still has it open)" % sl["id"])
        if goal is not None:
            for dr in refind["dropped"]:
                row = by_id[dr["id"]]
                item = {"id": row["id"], "at": row.get("at") or stamp, "from": row.get("from"), "status": "open",
                        "question": row.get("question"), "options": row.get("options") or [],
                        "relayTo": [row["from"]] if row.get("from") else []}
                if row.get("aliases"):
                    item["aliases"] = row["aliases"]
                items.append(item)
                actions.append("dropped %s taken onto the desk" % row["id"])
        return actions

    mesh._with_decisions(go, with_damage=True)
    try:
        mesh._recover_answer_logs(mesh.decisions())
    except OSError as exc:  # upkeep writes them
        mesh.log("doctor: answers-log lines are pending: %s" % type(exc).__name__)
    out = ""
    if goal is not None:
        if actions:
            goal.setdefault("changelog", []).append(
                {"at": mesh.now(), "change": "doctor: %d reconciled (one store, one id)" % len(actions),
                 "why": "issue #58 migration; backup %s" % dst})
            goal["lastReconciled"] = mesh.now()
            mesh._atomic_write(goal_path(), json.dumps(goal, indent=2) + "\n")
        try:
            p = subprocess.run([_goal_bin(), "check", goal_path()], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               universal_newlines=True, timeout=60)
            out = p.stdout.strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            out = "fleet-goal check not run: %s" % e
    return dst, actions, scan(), out


def report(find):
    lines = []
    for k in ("ghost", "stale", "dropped", "twin", "unrowed", "dupid", "blank", "damaged"):
        for f in find[k]:
            lines.append("%-8s %s" % (k, " ".join("%s=%s" % (a, b) for a, b in f.items() if b is not None)))
    counts = " ".join("%s=%d" % (k, len(v)) for k, v in find.items())
    lines.append(("CLEAN " if clean(find) else "NOT CLEAN ") + counts)
    return "\n".join(lines)


def main(args):
    as_json = "--json" in args
    if "--apply" in args:
        dst, actions, find, out = apply()
        if as_json:
            print(json.dumps({"backup": dst, "actions": actions, "after": find, "goalCheck": out}, indent=2))
        else:
            print("backup %s" % dst)
            for a in actions:
                print("  " + a)
            if out:
                print(out.split("\n", 1)[0])
            print(report(find))
        return 0 if clean(find) else 1
    find = scan()
    print(json.dumps(find, indent=2) if as_json else report(find))
    return 0 if clean(find) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
