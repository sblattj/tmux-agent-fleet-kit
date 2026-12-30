#!/usr/bin/env python3
"""fleet decisions: the DECISIONS UI. A second front end on the desk's state, never a new source of truth.

Python 3.9+ stdlib only. Reads decisions.jsonl, the desk goal file (openCalls[], or legacy openForHuman[]), decisions-log.jsonl,
decisions-reports.jsonl and the roster; writes only through the desk's own paths (fleet_mesh mark/deliver,
desk.sh answer/revise), so the desk pane and the UI end in the same state.

  fleet decisions serve [--port P] [--bind 127.0.0.1] [--open]   local web page (loopback + per-launch token)
  fleet decisions tui [--one] [--plain]                           terminal / tmux fallback (also a display-popup)
  fleet decisions pick <id> [--version TOKEN] <letter|--text "..."|--edit "..."|--refuse ["why"]>
  fleet decisions retry <id>                                      re-wake the targets whose relay failed or queued
  fleet decisions upkeep                                          run one call upkeep and answer recovery pass
  fleet decisions revise <id> [--question Q] [--summary S] [--options-json JSON] --why W [--source S] [--by NAME]
                                                                  new rev of an open call (old text kept, same topic);
                                                                  a new question or options drop the old summary (#996)
  fleet decisions overtaken <id> --reason "<why>"                 DECIDE: close a call events have overtaken (#384);
                                                                  not an answer: nothing logged or forwarded, no
                                                                  lane woken; works on a stale or moved call
  fleet decisions overtaken <id> --rule "<rule>" [--option a]     DECIDE: the same close, under a standing rule of the
                                                                  human's (their answer Q8, or its words)
  fleet decisions join <id> <id>... | join --undo <id>            DECIDE: one answer to any joined call answers them
                                                                  all, each asker under its own id; options must
                                                                  match; kept in the rows, so a compact keeps it (#925)
  fleet decisions snooze <id> [when]                              hide a call until a time you pick, default 1 day
                                                                  (3h, 2d, 17:30, 9am, mon 9am, tomorrow, ISO with a
                                                                  zone; a bare number is minutes), on the table (#859)
  fleet decisions snooze --topic NAME [when]                      snooze every open call in a topic (#859)
  fleet decisions topic <id> NAME|-                               set or change a call's topic; - goes back to the
                                                                  inferred one (subject repo, lane repo, lane) (#859)
  fleet decisions state [--json]                                  open cards and the Called list
  fleet decisions queue [--width N] [--receipt]                    DECIDE pane: up to two stable call cards
  fleet decisions queue mode [quiet|classic|toggle]               set/flip the pane view (no argument shows it)
  fleet decisions queue input [--shown RECEIPT] -- "WORDS"         route the exact operator input
      [--card RECEIPT]                                            the lesson or quiz on screen (#502)
  fleet decisions chat [--json] [--after CURSOR] [--limit N]    the DECIDE chat as cards a UI renders: text (both
      [--before CURSOR]                                         sides, notices left out), table, chart (a ```fleet-chart
      [--follow [--interval SECS] [--polls N]]                  JSON block, tokens only) and live call cards with a
                                                                  pick command per option; --after returns what was
                                                                  appended since plus changed calls as patches;
                                                                  --before (the last reply's "older") pages back;
                                                                  --follow streams NDJSON cards and cursor lines (#956)
  fleet decisions lessons on|off|pause|next|status|list           lessons and quizzes in the quiet view (#502),
                                                                  off by default
  fleet decisions ll [--json] [--width N]                         every open call, one block each, fit to the width:
                                                                  age (STALE, ttl, last refresh), rec, asker, the
                                                                  full question, options with their downsides (#141)
  fleet decisions lc [--json] [--width N]                         the same open calls, one line each: id, age, STALE,
                                                                  the question clipped to the width, the rec (#612)
  fleet decisions lc --tui [--width N] [--interval SECS]          the calls grouped by subject in a standing pane: a
                                                                  cursor, the selected call or group in full, a letter
                                                                  answers through pick with its version (#655)
  fleet decisions lr [--json] [--width N]                         the same open calls, one line each: id, age, STALE,
                                                                  the asker's rec letter and its text, the rec the PR
                                                                  action policy prefilled where it differs (#758)
  fleet decisions refresh-call <id> [--note N] [--ttl D]          the asker: the call still holds (decision_refresh,
      [--host H]                                                  #140); restarts its TTL, re-pins its subject (read
                                                                  on host H: bitbucket, gitlab, ado, github, #471)
  fleet decisions ask "<q>" [--options a,b] [--allow pick,own] [--wait] [--timeout 30m] [--new]
                     [--source S] [--send-approval true|false] [--summary "one plain sentence, up to 90 characters"]
                                                                  exit 0 picked, 1 refused / own answer, 2 no answer yet,
                                                                  3 closed as overtaken (nobody answered)
  fleet decisions find "<text>"                                   past answered calls matching the text
  fleet decisions recent [--json] [--limit N] [--width N]         answered calls, newest answer first (default 20): id,
                                                                  date, pick (the option letter, else the log's kind:
                                                                  own, refuse, ...),
                                                                  the question on one line clipped to the width (#953);
                                                                  --json adds the summary and the options as answered
  fleet decisions undelivered           answers that have not reached every asker, one line each: id, lanes (read-only)
  fleet decisions learn [<id>]                                    learn this: one LEARN row with the human's words
  fleet decisions intake ["<WATCH lines>"|-]                      DECIDE: FYI lines to ROUTE alone; TASK-CANDIDATE
                                                                  lines become calls (ROUTE hears only after a yes);
                                                                  PROBE-ASK lines start a read-only probe (#86)
  fleet decisions forward                                         settle task calls answered in the desk pane
  fleet decisions report <id> ok|fail [note]                      the asker says whether it acted on the answer
  fleet decisions desk <verb> [args...]                         the desk helper (issue #83): runs the kit's own
                                                                  skills/running-the-decisions-desk/desk.sh, the
                                                                  same file this page runs; never an installed copy
  fleet decisions desk-path                                       print that desk.sh path
  fleet decisions doctor [--apply] [--json]                       one store, one id (issue #58): calls open in one
                                                                  store only, desk items without a row; --apply
                                                                  reconciles after a backup (exit 1 = not clean)
  fleet decisions refresh [--json] | refresh choose <id> A|B | refresh confirm <id>
                                                                  ask every lane to re-sync, look for answers given
                                                                  elsewhere; B rows relay only after choose B + confirm;
                                                                  the request to ROUTE names who started it (#783)
Every subcommand prints its own usage on -h or --help (anywhere before a --) and does nothing else; an unknown flag
is refused (issue #783).
Config: $FLEET_STATE/decisions-ui.json  {port, notify, notifyCommand, copyOrchestrator, refreshSources, quietQueue}
"""
import datetime
import fcntl
import hashlib
import hmac
import http.server
import json
import os
import random
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_call_shown  # noqa: E402
import fleet_desks_retired  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_owed  # noqa: E402
import fleet_httpd  # noqa: E402
import fleet_stale as stale  # noqa: E402  issue #63: claim refs that changed, recheck times
import fleet_watch_contract as WC  # noqa: E402  issue #193: the TASK-CANDIDATE form WATCH sends

ROOT = os.path.dirname(HERE)
DESK_SH = os.path.join(ROOT, "skills", "running-the-decisions-desk", "desk.sh")
HTML = os.path.join(HERE, "decisions-ui.html")
LOOPBACK = ("127.0.0.1", "::1", "localhost")
EXIT_ALREADY = 3


class NotFound(ValueError):
    pass


AlreadyAnswered = mesh.AlreadyAnswered


# ---------------------------------------------------------------- config / paths

def state_path(name):
    return os.path.join(mesh.state_dir(), name)


def goal_path():
    return os.environ.get("FLEET_DESK_GOAL") or state_path("desk.goal.json")


def load_config():
    cfg = {"port": 7340, "notify": True, "notifyCommand": None, "copyOrchestrator": False, "quietQueue": True,
           "refreshSources": [{"kind": "jsonl", "path": "$FLEET_STATE/decisions-log.jsonl", "label": "decisions log"}]}
    try:
        with open(state_path("decisions-ui.json")) as f:
            user = mesh.decode_json(f.read())
        if isinstance(user, dict):
            cfg.update(user)
    except (OSError, ValueError):
        pass
    return cfg


def expand(p):
    return os.path.expanduser(str(p).replace("$FLEET_STATE", mesh.state_dir()).replace("${FLEET_STATE}",
                                                                                       mesh.state_dir()))


def _read_json(path, default):
    try:
        with open(path) as f:
            return mesh.decode_json(f.read())
    except (OSError, ValueError):
        return default


def _parse_at(at):
    try:
        return datetime.datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def ago(at):
    t = _parse_at(at)
    if not t:
        return ""
    s = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds())
    if s < 60:
        return "just now"
    if s < 3600:
        return "%dm ago" % (s // 60)
    if s < 86400:
        return "%dh ago" % (s // 3600)
    return "%dd ago" % (s // 86400)


def hhmm(at):
    t = _parse_at(at)
    return t.astimezone().strftime("%H:%M") if t else "?"


def _idnum(i):
    m = re.search(r"(\d+)$", i or "")
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- options

_INLINE = re.compile(r"\(([a-z])(\s*,\s*rec(?:ommended)?)?\)\s*", re.I)


def parse_option(o):
    """{text, rec, downside, letter}; letter is the asker's own, or None (parsing lives in fleet_mesh, issue #59)."""
    p = mesh.parse_option(o)
    p.setdefault("downside", None)
    return p


def split_inline(question):
    """'Ship now? (a, rec) yes (b) no' -> ('Ship now?', ['(a, rec) yes', '(b) no']); no markers -> (q, [])."""
    marks = list(_INLINE.finditer(question or ""))
    if len(marks) < 2 or marks[0].group(1).lower() != "a":
        return question, []
    opts = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(question)
        opts.append(question[m.start():end].strip())
    return question[:marks[0].start()].strip(), opts


def question_options(row):
    """Use structured options when supplied, otherwise read the options in the question."""
    question = str(row.get("question") or "")
    raw = row.get("options") or []
    return (question, raw) if raw else split_inline(question)


def build_options(raw):
    """Card options: the stored letters in the asker's order; rec is a flag and a badge, never a position (#59)."""
    opts = mesh.option_list({"options": list(raw or [])})
    for o in opts:
        o.setdefault("downside", None)
    return opts


# ---------------------------------------------------------------- reading state

def goal_items():
    return mesh.decision_desk_items(goal_path())


def latest_log():
    return mesh.latest_decision_answers()


def latest_reports():
    out = {}
    for rec in mesh._parse_lines(mesh.reports_path()):
        if rec.get("id") and isinstance(rec["id"], str):
            out[rec["id"]] = rec
    return out


def ui_state():
    s = _read_json(state_path("decisions-ui-state.json"), {})
    return s if isinstance(s, dict) else {}


def _save_ui_state(s):
    mesh._atomic_write(state_path("decisions-ui-state.json"), json.dumps(s, indent=2, sort_keys=True) + "\n")


def _uniq(xs):
    out = []
    for x in xs:
        if x and x not in out:
            out.append(x)
    return out


def decision_askers(row):
    """Use the store's asker list when available, with legacy row support."""
    askers = getattr(mesh, "decision_askers", None)
    if askers is not None:
        return askers(row)
    return _uniq([row.get("from")] + (row.get("askers") or []))


def include_marked_askers(card, marked):
    """Join store membership at the commit point with explicit desk relay targets."""
    askers = mesh.current_askers(marked, decision_askers(marked) + ([] if marked.get("laneCall") else card["relayTo"]))
    card["askers"] = askers
    card["askerOf"][marked["id"]] = askers


def question_conflict(cid, store_question, desk_question):
    """Report a material difference between two copies of a call's question."""
    gq = mesh._norm(split_inline(desk_question or "")[0])
    mq = mesh._norm(store_question or "")
    if gq and mq and gq not in mq and mq not in gq:
        return "the desk goal file has a different call under %s: %s" % (cid, desk_question)
    return None


def all_calls():
    """Every call keyed by id, merged across decisions.jsonl and the desk goal file."""
    calls = {}
    rows = mesh.decisions()
    for d in rows:
        question, raw_options = question_options(d)
        calls[d["id"]] = {"id": d["id"], "at": d.get("at"), "from": d.get("from"), "question": question,
                          "rawOptions": raw_options, "allow": d.get("allow"), "relayTo": [],
                          "mesh": d.get("status"), "goal": None,
                          "askers": decision_askers(d), "answerDelivery": d.get("answerDelivery"),
                          "watch": clean_watch(d.get("watch")), "source": d.get("source")}
    alias = {a: d["id"] for d in rows for a in (d.get("aliases") or [])}  # issue #58: old desk ids
    for g in goal_items():
        gid = g.get("id")
        if not gid or not isinstance(gid, str):
            continue
        if not isinstance(g.get("question") or "", str) or not isinstance(g.get("relayTo") or [], list):
            g = dict(g, question=str(g.get("question") or ""),  # damaged: one item never takes the lists down
                     relayTo=g["relayTo"] if isinstance(g.get("relayTo"), list) else [])
        gid = alias.get(gid, gid)
        c = calls.get(gid)
        if c is None:
            q, inline = split_inline(g.get("question") or "")
            inline = g.get("options") or inline
            c = calls[gid] = {"id": gid, "at": g.get("at"), "from": g.get("from"), "question": q,
                              "rawOptions": inline, "allow": None, "relayTo": [], "mesh": None, "goal": None,
                              "watch": None, "source": g.get("source")}
        elif c["mesh"] is not None:
            if not c["rawOptions"]:  # a desk-added row (#58) keeps its options inline in the question text
                q, inline = split_inline(g.get("question") or "")
                inline = g.get("options") or inline
                if inline:
                    c["rawOptions"] = inline
                    if mesh._norm(c["question"]) == mesh._norm(g.get("question") or ""):
                        c["question"] = q
            conflict = question_conflict(gid, c["question"], g.get("question"))
            if conflict:
                c["conflict"] = conflict
        c["goal"] = g.get("status")
        c["relayTo"] = list(g.get("relayTo") or [])
    closed = ui_state().get("closed") or {}
    for c in calls.values():
        stores = [s for s in (c["mesh"], c["goal"]) if s is not None]
        c["open"] = bool(stores) and all(s == "open" for s in stores) and c["id"] not in closed
    return calls


DEFAULT_ALLOW = ["pick", "edit", "own", "snooze", "refuse"]


def card_unchecked(cid):
    """Issue #62: claim texts on the call the asker's refute pass left unchecked, for the card. [] for none."""
    row = mesh.get_decision(cid)
    return mesh.unchecked_claims(row) if row else []


def open_cards(include_snoozed=False):
    calls = all_calls()
    meta = calls_meta()
    opened = sorted((c for c in calls.values() if c["open"]), key=lambda c: (c.get("at") or "", _idnum(c["id"])))
    snoozed = {k: v for k, v in (ui_state().get("snoozed") or {}).items()
               if (_parse_at(v) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc))
               > datetime.datetime.now(datetime.timezone.utc)}
    cards, n_snoozed = [], 0
    rows = _rev_rows()
    try:
        roster = mesh.load_roster()
    except (OSError, ValueError, RecursionError):
        roster = {}
    # The store owns equivalence. Distinct row IDs can bind different subjects
    # or actions, even when their questions have the same wording.
    for prim in opened:
        cid = prim["id"]
        relay_to = [] if rows.get(cid, {}).get("laneCall") else prim["relayTo"]
        askers = _uniq(prim.get("askers", [prim["from"]]) + relay_to)
        card = {"id": cid, "at": prim.get("at"), "ago": ago(prim.get("at")), "from": prim["from"],
                "question": prim["question"], "options": build_options(prim["rawOptions"]),
                "allow": prim.get("allow") or DEFAULT_ALLOW, "askers": askers,
                "alsoAskedBy": [a for a in askers if a != prim["from"]], "dupIds": [],
                "conflict": prim.get("conflict"), "askerOf": {cid: askers}, "relayTo": prim["relayTo"],
                "watch": watch_of(cid, prim, meta), "task": (meta.get(cid) or {}).get("kind"),
                "sourceTag": mesh.source_tag(prim)}
        card.update(_rev_fields(cid, rows))
        card["joinedWith"] = list((rows.get(cid) or {}).get("joinedWith") or [])  # issue #925: answered together
        card["policy"] = (rows.get(cid) or {}).get("policy")  # issue #552: the PR action policy row that prefilled
        card["pickVersion"] = pick_version(card, rows.get(cid) or {})
        card.update(card_claims(prim["id"], card["options"]))
        card["unchecked"] = card_unchecked(prim["id"])  # issue #62
        card["summary"] = mesh.call_summary(rows.get(cid))  # issue #996
        card["topic"], card["topicFrom"] = mesh.call_topic(rows.get(cid) or prim, roster)  # issue #859
        if prim["id"] in snoozed and not include_snoozed:
            n_snoozed += 1
            continue
        card["snoozedUntil"] = snoozed.get(prim["id"])
        card.update(stale_fields(prim))
        cards.append(card)
    cards.sort(key=lambda c: (c.get("at") or "", _idnum(c["id"])), reverse=True)
    labels = fleet_call_shown.labels([rows[c["id"]] for c in cards if c["id"] in rows], list(rows.values()))
    for card in cards:  # issue #1052: after pickVersion, which a label must never move
        card["callLabel"] = labels.get(card["id"])
    return cards, n_snoozed


def shown_rows(versions):
    """Issue #1052: the store rows of `versions` ({id: the version drawn}) that are still open at that version."""
    rows, calls = _rev_rows(), all_calls()
    wanted = {cid: v for cid, v in versions.items() if cid in rows and calls.get(cid, {}).get("open")}
    found = [cid for cid, v in wanted.items() if mesh.decision_version(rows[cid]) == v]
    if len(found) < len(wanted):  # a card's own version; building every card is slow, and a list's row never needs it
        found += [c["id"] for c in open_cards(include_snoozed=True)[0]
                  if c["id"] not in found and wanted.get(c["id"]) == c["pickVersion"]]
    return [rows[cid] for cid in found]


def _rev_rows():
    """Issue #60: id -> the row that carries rev/revisions (decisions.jsonl first, then the desk's copy)."""
    rows = {}
    for g in goal_items():
        if g.get("id") and isinstance(g["id"], str):
            rows[g["id"]] = g
    for d in mesh.decisions():
        rows[d["id"]] = d
    return rows


def _rev_fields(cid, rows):
    """Card fields rev, revSummary, changed, diff, revision for one call (rev 1: rev only)."""
    return mesh._revisions().card_view(rows.get(cid) or {})


def card_claims(cid, options):
    """Card fields for #61: `claims` (stored claims, each with `unsourced`) and `lint` (fleet_mesh.claims_lint)."""
    row = mesh.get_decision(cid) or {}
    claims = [dict(c, unsourced=not c.get("source")) for c in row.get("claims") or [] if isinstance(c, dict)]
    return {"claims": claims, "lint": mesh.claims_lint(options, claims)}


def classify(result):
    r = result or ""
    if "FAILED" in r:
        return "failed"
    if r.startswith("queued") or r.startswith("relayed ") and r.endswith(", ack pending"):
        return "queued"
    if r.startswith("reopened"):
        return "reopened"
    if r.startswith("delivered"):
        return "relayed"
    return "failed"


_RANK = {"failed": 3, "queued": 2, "reopened": 1, "relayed": 0}


def badge_of(delivery):
    if not delivery:
        return "relayed"
    return max((classify(v) for v in delivery.values()), key=lambda b: _RANK[b])


def called_list():
    calls = all_calls()
    logs, reports = latest_log(), latest_reports()
    meta, learned = calls_meta(), learned_ids()
    out = []
    for cid in mesh.answer_log().damage:  # a torn line is its only one: name it
        c = calls.get(cid) or {}
        if (c.get("mesh") or c.get("goal")) in ("answered", mesh.ELSEWHERE):
            logs.setdefault(cid, {"id": cid, "verbatim": "(this saved answer is damaged: its line can't be read)"})
    for cid, ln in logs.items():
        c = calls.get(cid) or {}
        if c.get("open"):
            continue
        bad = _damaged_line(ln)
        if bad:  # issue #1191: one damaged line never takes the list down, and is named in it
            words = "" if "verbatim" in bad else ln.get("verbatim") or ""
            ln = dict(ln, **{key: None for key in bad})
            ln["verbatim"] = ("%s (this saved answer is damaged: %s)" % (words, ", ".join(bad))).strip()
        delivery = ln.get("delivery") or {}
        receipt = c.get("answerDelivery") or {}
        if receipt.get("key") and ln.get("deliveryId") == receipt["key"]:
            delivery = {**delivery, **{lane: step["result"] for lane, step in (receipt.get("lanes") or {}).items()
                                      if step.get("result")}}
        elsewhere = mesh.is_elsewhere(ln)
        b = "elsewhere" if elsewhere else badge_of(delivery)
        rep = reports.get(cid)
        out.append({"id": cid, "at": ln.get("at"), "time": hhmm(ln.get("at")), "question": c.get("question", ""),
                    "asker": ln.get("asker"), "verbatim": ln.get("verbatim"), "kind": ln.get("kind"),
                    "relayedTo": ln.get("relayedTo") or [], "copiedTo": ln.get("copiedTo") or [],
                    "via": ln.get("via") or "desk", "delivery": delivery, "badge": b,
                    "retry": b in ("failed", "queued") and bool(delivery),
                    "acted": (None if not rep else ("acted on" if rep.get("ok") else "act failed")),
                    "actedNote": rep.get("note") if rep else None, "source": ln.get("source"),
                    "where": ln.get("where") if elsewhere else None, "how": ln.get("how") if elsewhere else None,
                    "watch": watch_of(cid, c, meta), "task": (meta.get(cid) or {}).get("kind"),
                    "forwarded": ln.get("forwarded"), "learned": learned.get(cid), "sourceTag": mesh.source_tag(c)})
    out.sort(key=lambda r: (r.get("at") or "", _idnum(r["id"])), reverse=True)
    return out


def snapshot():
    import fleet_table

    every = open_cards(include_snoozed=True)[0]
    cards = [c for c in every if not c.get("snoozedUntil")]
    away = snoozed_calls(every)
    called = called_list()
    return {"open": cards, "called": called, "snoozed": len(away), "snoozedCalls": away,
            "snoozePresets": list(fleet_table.SNOOZE_PRESETS), "openCount": len(cards),
            "calledCount": len(called), "desk": mesh.desk_name(), "orchestrator": mesh.orch_name(),
            "notify": bool(load_config().get("notify", True))}


# ---------------------------------------------------------------- writes

def _lock():
    path = state_path(".decisions-pick.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a+")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    return f


def _desk_sh(args, extra=None):
    env = dict(os.environ)
    env["FLEET_DESK_GOAL"] = goal_path()
    if extra is not None:
        env["FLEET_DECISION_EXTRA"] = json.dumps(extra)
    try:
        p = subprocess.run(["bash", DESK_SH] + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def resolve_answer(card, option=None, text=None, kind=None, refuse=False):
    if refuse:
        return (text or "refused"), "refuse"
    if option is not None:
        o = str(option).strip()
        for opt in card["options"]:
            if o.lower() == opt["letter"] or o == opt["text"]:
                return "%s: %s" % (opt["letter"], opt["text"]), "pick"
        raise ValueError("%s has no option %r (options: %s)" % (
            card["id"], o, ", ".join(x["letter"] for x in card["options"]) or "none, answer with --text"))
    if text is None or not str(text).strip():
        raise ValueError("an option letter or answer text is required")
    if kind and kind not in mesh.ANSWER_KINDS:
        raise ValueError("unknown kind of answer %r (one of: %s)" % (kind, ", ".join(mesh.ANSWER_KINDS)))
    return str(text), (kind or "own")


def find_open(cid):
    mesh.decision_write_target(cid)
    cards, _ = open_cards(include_snoozed=True)
    for c in cards:
        if c["id"] == cid or cid in c["dupIds"]:
            return c
    for r in (mesh.get_decision(cid), _goal_item(cid)):
        if r and r.get("status") in (mesh.OVERTAKEN, mesh.TABLED, mesh.TABLE_DROPPED):
            raise mesh.closed_error(r)
    if cid in all_calls():
        detail = answered_detail(cid)
        raise AlreadyAnswered("%s is already answered%s" % (cid, ": " + detail if detail else ""))
    raise NotFound("no such call: %s" % cid)


def answered_detail(cid, row=None):
    """Issue #741: what an answered call was answered with, where and when (`a: alone (info-pane, at T)`), or "".
    A caller holding the decisions store lock passes the row it already has: get_decision would take it again."""
    if row is None:
        try:
            row = mesh.get_decision(cid) or {}
        except (OSError, ValueError):
            return ""
    if row.get("status") != "answered" or row.get("answer") is None:
        return ""
    where = [x for x in (row.get("answerFrontend"), "at " + row["answeredAt"] if row.get("answeredAt") else "") if x]
    return "%s%s" % (row["answer"], " (%s)" % ", ".join(where) if where else "")


PICK_FRONTENDS = ("cli", "info-pane", "lc-tui")  # what `fleet decisions pick --frontend` may name (issue #741)


def picked_by_decide():
    """True when DECIDE's own session runs this pick (its lane name and role), not the human in another frontend."""
    return os.environ.get("FLEET_NAME") == mesh.desk_name() and os.environ.get("FLEET_ROLE") == "decide"


def tell_decide_answered_elsewhere(cid, option, kind, frontend, caller=None, verbatim=None, stored=False):
    """Issue #741: a call answered outside the DECIDE pane (the info pane, the lc TUI, the page, the human's shell)
    sends DECIDE one `ANSWERED-ELSEWHERE Qn <letter> (<frontend>)` line with a wake, so it stops showing the call.
    The pick may run under DECIDE's own name (no FLEET_NAME), so the wake is wake_self. No dedup key: a reopened call
    answered again keeps its rev, and each answer is news to DECIDE. Issue #1045: when the caller is one the kit can't be
    sure of, the line also has DECIDE ask the human once; a stored answer queued that line with its own write."""
    if mesh.asks_was_it_you(caller):
        if stored:
            sent = mesh.flush_was_it_you(caller).get((cid, mesh.HUMAN))
            if sent:
                return sent
            waiting = any(n["from"] == mesh.HUMAN and not n.get("sent")
                          for n in (mesh.get_decision(cid) or {}).get("pendingNotices") or [])
            return "%s %s -> %s%s" % ("queued" if waiting else "delivered", mesh.HUMAN, mesh.desk_name(),
                                      " (kept with the call, sent by the next upkeep)" if waiting else "")
        return mesh.tell_was_it_you({"id": cid, "caller": caller, "via": frontend}, verbatim, kind)
    if frontend == "cli" and picked_by_decide():
        return None
    what = option if kind == "pick" and option else kind
    desk = mesh.desk_name()
    return mesh.deliver(mesh.acting_name(), desk, "ANSWERED-ELSEWHERE %s %s (%s)" % (cid, what, frontend), wake_self=True)


class PickChanged(ValueError):
    def __init__(self, card):
        self.card = card
        super().__init__("%s changed. Review current rev %s before answering." % (card["id"], card["rev"]))


def pick_row_version(row):
    """Bind the call content, including refreshes, independently of recipient joins."""
    return mesh.decision_version(row)


def pick_version(card, row):
    if not card["options"] or card["options"] == build_options(question_options(row)[1]):
        return mesh.decision_version(row)
    # Some historical desk mirrors are the only copy of the display options.
    return mesh.decision_version(dict(row, deskOptions=card["options"]))


def queue_pick_delivery(row, note, relay_to=()):
    mesh.queue_decision_delivery(row, mesh.answer_sender(row.get("answerCaller")), note, askers=relay_to)


def mark_checked_pick(card, checked, verbatim, fields, note):
    try:
        return mesh.mark_decision(card["id"], verbatim, fields, only_open=True, checked=checked,
                                  answer_delivery=(mesh.answer_sender(fields.get("answerCaller")), note),
                                  askers=card["relayTo"])
    except mesh.AnswerVersionChanged:
        raise PickChanged(card) from None


def pick(cid, option=None, text=None, kind=None, refuse=False, via="ui", extra=None, frontend="web",
         rev=None, version=None):
    """Validate the displayed call, commit the checked row, then relay its answer."""
    caller = mesh.answer_fence()
    cfg = load_config()
    pre = find_open(cid)
    if ((rev is not None and str(rev) != str(pre["rev"])) or
            (version is not None and version != pre["pickVersion"])):
        raise PickChanged(pre)
    if pre.get("conflict"):
        raise ValueError("%s is ambiguous (%s); answer it in the desk pane" % (pre["id"], pre["conflict"]))
    verbatim, kind = resolve_answer(pre, option, text, kind, refuse)
    if kind in ("pick", "own", "edit", "refuse") and kind not in pre["allow"]:
        raise ValueError("%s does not allow %s (allow: %s)" % (pre["id"], kind, ", ".join(pre["allow"])))
    row = mesh.decision_write_target(pre["id"])
    if row is not None and pick_version(pre, row) != pre["pickVersion"]:
        raise PickChanged(find_open(cid))
    proposition = row or dict(_goal_item(pre["id"]) or {}, id=pre["id"])
    if row is None:
        mesh.check_legacy_desk_answer(proposition, verbatim, kind)
    irreversible = mesh.decision_irreversible(proposition, verbatim, kind)
    mesh.check_answer_version(proposition, rev, mesh.decision_version(proposition) if version else None,
                              irreversible=irreversible)
    mesh.check_send_answer(proposition, kind)
    note = ""
    try:
        mesh.check_answer_facts(proposition, kind)
    except mesh.Refused as exc:
        if row is not None:
            mesh.refused_answer(row, verbatim, str(exc), irreversible)
        raise
    if row is not None:
        try:
            note = mesh.pick_check(row, verbatim, kind)
        except mesh.Refused as e:
            mesh.refused_answer(row, verbatim, str(e), True)
            mesh.log("decisions-ui pick %s refused: %s" % (pre["id"], e))
            raise
    late = None
    with _lock():
        card = find_open(cid)
        if pre["pickVersion"] == card["pickVersion"] and kind != "refuse" and card.get("factsChanged"):
            late = card
    if late:  # asked with the lock released
        if row is not None:
            mesh.refused_answer(row, verbatim, "facts changed since the call was shown", irreversible)
        raise PickChanged(late)
    with _lock():
        card = find_open(cid)
        if pre["pickVersion"] != card["pickVersion"] or (kind != "refuse" and card.get("factsChanged")):
            raise PickChanged(card)
        fields = {"answerKind": kind, "via": via, "answeredRev": card["rev"], "answerFrontend": frontend,
                  "answerCaller": caller}
        if version:
            fields["shownVersion"] = version
        if note.startswith("subject ") and note.endswith("re-checked: unchanged"):
            fields["subjectCheck"] = note
        marked = None
        if row is None:
            if mesh.decision_write_target(card["id"]) is not None:
                raise PickChanged(card)
            st = ui_state()
            st.setdefault("closed", {})[card["id"]] = verbatim
            _save_ui_state(st)
        else:
            try:
                marked = mark_checked_pick(card, row, verbatim, fields, note)
            except PickChanged:
                raise PickChanged(find_open(cid)) from None
            include_marked_askers(card, marked)
        warning = "" if "subjectCheck" in fields else note
        res = relay_pick(card, [card["id"]], verbatim, fields, frontend, warning, cfg, extra, marked=marked)
    if res.get("status") != "superseded":
        try:
            told = tell_decide_answered_elsewhere(card["id"], option, kind, frontend, caller, verbatim,
                                                   stored=marked is not None)
            if told:
                res["delivery"]["%s (answered elsewhere)" % mesh.desk_name()] = told
        except (ValueError, OSError) as exc:  # the answer is committed and relayed; a lost notice is only a note
            res.setdefault("notes", []).append("DECIDE was not told %s was answered here: %s" % (card["id"], exc))
    return res


def relay_pick(card, ids, verbatim, fields, frontend, stale, cfg, extra=None, task_meta=None, marked=None):
    if marked is None:
        return _relay_pick(card, ids, verbatim, fields, frontend, stale, cfg, extra, task_meta, marked)
    try:
        with mesh.decision_delivery_lock(marked["id"]):
            current = mesh.get_decision(marked["id"]) or {}
            amendment = mesh.current_answer_amendment(current)
            current_key = (current.get("answerDelivery") or {}).get("key")
            marked_key = (marked.get("answerDelivery") or {}).get("key")
            if (current_key != marked_key or current.get("status") != "answered" or amendment
                    or mesh.answer_delivery_identity(current) != mesh.answer_delivery_identity(marked)):
                return {"ok": True, "id": card["id"], "ids": ids,
                        "verbatim": (amendment or {}).get("verbatim", current.get("answer")),
                        "kind": fields["answerKind"], "delivery": {}, "status": "superseded", "copiedTo": [],
                        "notes": ["Answer superseded before relay"], "forwarded": None}
            if marked_key:
                return _relay_pick(card, ids, verbatim, fields, frontend, stale, cfg, extra, task_meta, marked)
        return _relay_pick(card, ids, verbatim, fields, frontend, stale, cfg, extra, task_meta, marked)
    except mesh.UnverifiedDecisionAnswer as exc:
        return {"ok": True, "id": card["id"], "ids": ids, "verbatim": verbatim,
                "kind": fields["answerKind"], "delivery": {}, "status": "saved, not delivered", "copiedTo": [],
                "notes": [str(exc)], "forwarded": None}


def _relay_pick(card, ids, verbatim, fields, frontend, stale, cfg, extra, task_meta, marked):
    """Deliver and log answers already committed by a pick."""
    kind, via, arev = fields["answerKind"], fields["via"], fields["answeredRev"]
    frm = mesh.answer_sender(fields.get("answerCaller"))
    delivery = {}
    for i in ids:
        if marked is not None and marked.get("answerDelivery"):
            durable = mesh.retry_decision_delivery(i, expected_key=marked["answerDelivery"]["key"], locked=True)
        else:
            durable = retry_store_delivery(i)
        if durable is not None:
            delivery.update(durable)
        else:
            for to in card["askerOf"].get(i, []):
                try:
                    delivery[to] = mesh.deliver(frm, to, mesh.decision_answer_line(i, verbatim, stale, kind, fields))
                except (ValueError, OSError) as exc:
                    delivery[to] = "FAILED %s: %s" % (to, exc)
    copied = []
    orch = mesh.orch_name()
    tmeta = (calls_meta().get(card["id"]) or {}) if task_meta is None else task_meta
    forwarded, notes = None, []
    if tmeta.get("kind") in TASK_KINDS:  # a task reaches ROUTE only as TASK, only after a yes (Q88, 3.7)
        first = []
        try:
            row = mesh.get_decision(card["id"])
            told = not row or _follow_earlier(card["id"], tmeta, row, mesh.decisions(), [], first)
        except Exception as exc:
            told, first = False, [{"notes": ["a change to the last answer can't be read: %s" % exc]}]
        if told:
            forwarded, notes = _settle_task(card["id"], tmeta, verbatim, kind, card["options"], marked)
        else:
            notes = ["not settled yet, the next run tries again"]
        notes = [n for entry in first for n in entry["notes"]] + notes
        if forwarded:
            delivery[orch] = forwarded
    elif cfg.get("copyOrchestrator", False) and orch not in card["askers"]:
        delivery[orch] = mesh.deliver(frm, orch, "[DECISIONS UI copy] %s from %s -> %s: %s" % (
            card["id"], card["from"], ", ".join(card["askers"]), verbatim))
        copied.append(orch)
    rec_extra = {"via": via, "frontend": frontend, "kind": kind, "copiedTo": copied,
                 "delivery": delivery, "answeredRev": arev}
    for field, key in (("shownVersion", "shownVersion"), ("subjectCheck", "subjectCheck"), ("answerCaller", "caller")):
        if field in fields:
            rec_extra[key] = fields[field]
    if stale:
        rec_extra.update(answeredRev=arev, warning=stale)
    if forwarded:
        rec_extra["forwarded"] = orch
    rec_extra.update(extra or {})
    goal_open = {g.get("id") for g in goal_items() if g.get("status") == "open" and isinstance(g.get("id"), str)}
    for i in ids:
        if marked is not None and marked.get("answerDelivery"):
            mesh.record_answer_delivery_log(marked, delivery, rec_extra, locked=True)
            if i in goal_open:
                ok, out = _desk_sh(["_record-answer", i, verbatim] + card["askers"])
                if not ok:
                    notes.append("desk.sh answer %s failed: %s" % (i, out))
            continue
        done = False
        if i in goal_open:
            ok, out = _desk_sh(["answer", i, verbatim] + card["askers"], rec_extra)
            done = ok
            if not ok:
                notes.append("desk.sh answer %s failed: %s" % (i, out))
        if not done:
            c = all_calls().get(i) or {}
            line = {"id": i, "at": mesh.now(), "asker": c.get("from") or card["from"], "verbatim": verbatim,
                    "relayedTo": card["askers"]}
            line.update(rec_extra)
            mesh._append_line(mesh.decisions_log_path(), json.dumps(line))
    if tmeta.get("kind") in TASK_KINDS and told and not forwarded:  # after its log line: the signature is read there
        told = []
        try:
            row = mesh.get_decision(card["id"])
            if row:
                _follow_new_answer(card["id"], row, mesh.decisions(), [], told)
        except Exception as exc:  # the answer is saved and relayed; the next run tells it
            told.append({"notes": ["ROUTE not told of the new answer yet: %s" % exc]})
        notes += [n for entry in told for n in entry["notes"]]
    mesh.log("decisions-ui pick %s kind=%s via=%s badge=%s" % (card["id"], kind, via, badge_of(delivery)))
    if stale:
        notes.append(stale)
    return {"ok": True, "id": card["id"], "ids": ids, "verbatim": verbatim, "kind": kind, "delivery": delivery,
            "status": badge_of(delivery), "copiedTo": copied, "notes": notes,
            "forwarded": orch if forwarded else None}


def rewake(frm, to, text):
    """Wake `to` again without writing a second inbox line (the first relay already wrote it). For a desk that 1.0
    retired that line is in its successor's inbox, or the update saved it for the successor."""
    if to in fleet_desks_retired.RETIRED:
        to = mesh.live_name(to, sure=True)
    if mesh.quiet_reason(frm, to) == "self":  # issue #698: a lane never wakes itself
        return "delivered %s -> %s (inbox written; no wake: sent to itself)" % (frm, to)
    entry = mesh.load_roster().get(to)
    if not entry:
        return "queued (no live lane): %s -> %s" % (frm, to)
    if mesh.move_pending(to):
        return "delivered %s -> %s (inbox written; CLI move in progress)" % (frm, to)
    rows = [r for r in mesh._parse_lines(mesh._inbox_path(to))
            if isinstance(r, dict) and r.get("from") == frm and r.get("text") == text]
    line = rows[-1].get("id") if rows else ""
    woken = mesh.line_landed(to, line)  # before a reopen, whose new session never saw that wake
    prefix = ""
    if entry.get("status") in ("parked", "done"):
        prefix, entry, detail = mesh.reopen_or_heal(frm, to, entry)  # issue #337: a live lane's stale row is healed
        if prefix is None and mesh.held_by_restart(detail):  # issues #764, #790
            return "delivered %s -> %s (inbox written; %s)" % (frm, to, detail)
        if prefix is None:
            return "delivered %s -> %s (inbox written; reopen FAILED: %s)" % (frm, to, detail)
    if not prefix and mesh.woken_for(to, line):  # issue #1060: its waker got there first
        return "%sdelivered %s -> %s (inbox already written; its wake has landed)" % (prefix, frm, to)
    how, ok, detail = mesh.wake(frm, to, text, entry, None if woken and prefix else line or "")
    return mesh.wake_result(prefix, frm, to, how, ok, detail)


def recover_answer_deliveries():
    """Find answers interrupted between the store commit, inbox writes and shared log."""
    entries = mesh.answer_log()
    logged = {line.get("deliveryId") for line in entries.rows}
    amendments = {line.get("amendmentId") for line in entries.amendments}
    with _lock():
        for row in mesh.decisions():
            try:
                amendment = mesh.current_answer_amendment(row, entries)
                if amendment:
                    if row.get("answerAmendment") != amendment or amendment.get("amendmentId") not in amendments:
                        retry_store_delivery(row["id"])
                    continue
                receipt = row.get("answerDelivery")
                if not receipt or row.get("status") != "answered":
                    continue
                pending = any(not lane["inbox"] and not lane.get("handoff")
                              for lane in (receipt.get("lanes") or {}).values())
                if pending or receipt["key"] not in logged:
                    results = retry_store_delivery(row["id"])
                    if results is not None:
                        mesh.record_answer_delivery_log(row, results)
            except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
                print("WARN %s answer recovery: %s. Use fleet decisions retry %s." %
                      (row["id"], exc, row["id"]), file=sys.stderr)


def retry_store_delivery(cid, *, retry_wakes=False):
    retry_store = getattr(mesh, "retry_decision_delivery", None)
    return retry_store(cid, retry_wakes=retry_wakes) if retry_store else None


def retry(cid):
    lk = _lock()
    try:
        row = mesh.decision_write_target(cid)
        cid = row["id"] if row is not None else cid
        with mesh.decision_delivery_lock(cid):
            durable = mesh.retry_decision_delivery(cid, retry_wakes=True, locked=True)
            if durable is not None:
                current = mesh.effective_answer_row(mesh.get_decision(cid)) or {}
                status = "amended" if current.get("answerAmendment") else badge_of(durable)
                return {"ok": True, "id": cid, "delivery": durable, "status": status}
            return _retry_legacy(cid, mesh.decision_write_target(cid))
    except OSError as exc:
        raise mesh.Refused("%s retry could not run: %s" % (cid, exc)) from exc
    finally:
        lk.close()


def _retry_legacy(cid, row):
    ln = latest_log().get(cid)
    current = row if row is not None else _goal_item(cid)
    if (not current or current.get("laneCall") or current.get("status") != "answered"
            or not (ln and not ln.get("amend") and ln.get("delivery") and ln.get("verbatim"))
            or current.get("answer") != ln["verbatim"]):
        raise NotFound("no UI relay recorded for %s" % cid)
    delivery = dict(ln["delivery"])
    frm = mesh.answer_sender(ln.get("caller"))
    askers = _uniq(decision_askers(row or {}) + (ln.get("relayedTo") or []))
    answer = mesh.decision_answer_line(cid, ln.get("verbatim"), ln.get("warning"), ln.get("kind"), ln)
    if any(to in fleet_desks_retired.RETIRED for to in askers + list(delivery)):
        fleet_desks_retired.check()  # before the first send, so a refusal leaves nothing half done
    for to in askers:
        if to not in delivery:
            delivery[to] = mesh.deliver(frm, to, answer)
    for to, res in (ln.get("delivery") or {}).items():
        if classify(res) in ("failed", "queued"):
            line = answer if to in askers else "[DECISIONS UI copy] %s: %s" % (cid, ln.get("verbatim"))
            # "FAILED NAME: reason" is an exception, so a retired desk's successor may not have the line yet
            unwritten = res.startswith("FAILED ") and fleet_desks_retired.successor(to)
            delivery[to] = (mesh.deliver if unwritten else rewake)(frm, to, line)
    new = dict(ln)
    new.update(at=mesh.now(), delivery=delivery, retry=True, relayedTo=askers)
    mesh._append_line(mesh.decisions_log_path(), json.dumps(new))
    return {"ok": True, "id": cid, "delivery": delivery, "status": badge_of(delivery)}


def snooze(cid, when=None, minutes=None):
    """Issue #859: hide a call until a time the human picks (default one day) on the table mechanism, the same one
    `later` and `fleet table call` use. `when` takes fleet_table.parse_when's forms; `minutes` (a bare number) is the
    old page and CLI shape. A call already snoozed moves to the new time."""
    import fleet_table

    if minutes is not None:
        requested = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=float(minutes))
    else:
        requested = fleet_table.parse_when(when)
    cid = mesh.canonical_id(cid) if isinstance(cid, str) and cid else cid
    row = mesh.get_decision(cid) if isinstance(cid, str) and cid else None
    if not (row and row.get("status") == mesh.TABLED):
        card = find_open(cid)
        if "snooze" not in card["allow"]:
            raise ValueError("%s does not allow snooze" % cid)
        cid = card["id"]
    cid = fleet_table.snooze_call(cid, requested)
    until = requested.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"ok": True, "id": cid, "snoozedUntil": until}


def _local_stamp(at):
    """An aware time in this machine's zone, zone named: the zone parse_when reads "9am" in."""
    return at.astimezone().strftime("%a %Y-%m-%d %H:%M %Z")


NO_RETURN_TIME = "no return time is saved"


def _trigger_time(ref):
    """The aware time of a time trigger, read as fleet_table reads it, else None."""
    import fleet_table

    try:
        return fleet_table._clock(ref)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return None


def back_text(trigger):
    """When a tabled call comes back, in words, from its trigger ({"kind", "ref"})."""
    kind, ref = trigger.get("kind"), trigger.get("ref")
    if not (isinstance(kind, str) and isinstance(ref, str) and kind and ref):
        return NO_RETURN_TIME
    if kind != "time":
        return "back when " + {"call-answered": "%s is answered", "goal-done": "%s's goal is done",
                               "issue-closed": "%s is closed", "account-reset": "account %s resets"}.get(
                                   kind, kind.replace("%", "%%") + " %s happens") % ref
    at = _trigger_time(ref)
    if at is None:
        return NO_RETURN_TIME
    try:
        past = at <= datetime.datetime.now(datetime.timezone.utc)
        return ("due back since " if past else "back ") + _local_stamp(at)
    except (OverflowError, ValueError):
        return NO_RETURN_TIME


# What fleet_table reads of a tabled call when it returns it: a row without one of them can't be brought back.
_TABLE_KEYS = ("kind", "owner", "token", "reason", "note", "next", "files")


def _can_return(table):
    return isinstance(table, dict) and all(k in table for k in _TABLE_KEYS) and bool(table["token"] and table["owner"])


def tabled_words(table):
    """What people wrote while a call was tabled, for the decisions page (#1078): {"reason", "note", "next", "files",
    "notes": [{"at", "by", "text"}]}, or None when there are none of these. A plain snooze's own reason is no word. `notes`
    are read when the row has them; a half-written part is left empty and never costs the list."""
    import fleet_table

    def text(value):
        return " ".join(value.split()) if isinstance(value, str) else ""

    def rows(key):
        return table[key] if isinstance(table.get(key), list) else []

    if not isinstance(table, dict):
        return None
    out = {key: text(table.get(key)) for key in ("reason", "note", "next")}
    if out["reason"] == fleet_table.SNOOZE_REASON:
        out["reason"] = ""
    out["files"] = [text(f) for f in rows("files") if text(f)]
    out["notes"] = [{key: text(n.get(key)) for key in ("at", "by", "text")}
                    for n in rows("notes") if isinstance(n, dict) and text(n.get("text"))]
    return out if any(out.values()) else None


def snoozed_calls(cards=None):
    """Issue #1069: every call that is hidden until later, soonest first: the tabled ones (a snooze, `later`, `fleet table
    call`) and any old UI-state snooze still running. Both pages list these and their count is this list's length.
    `cards` are open_cards(include_snoozed=True)'s, for a caller that has them. Snoozed OUTBOX drafts are no calls: the
    Drafts panel counts those."""
    cards = open_cards(include_snoozed=True)[0] if cards is None else cards
    try:
        roster = mesh.load_roster()
    except (OSError, ValueError, RecursionError):
        roster = {}
    out = {}

    def add(row, topic, trigger, token, can, words=None):
        back = back_text(trigger)
        timed = trigger.get("kind") == "time" and back != NO_RETURN_TIME
        out[row["id"]] = {
            "id": row["id"], "question": str(row.get("question") or ""), "summary": mesh.call_summary(row),
            "from": str(row.get("from") or ""), "topic": topic, "back": back, "token": token, "canReturn": can,
            "tabled": words,
            "kind": "time" if timed else "unknown" if back == NO_RETURN_TIME else "event",
            "until": _trigger_time(trigger["ref"]).strftime("%Y-%m-%dT%H:%M:%SZ")
            if timed else None}

    for row in {r["id"]: r for r in mesh.decisions() if r.get("id")}.values():  # the last row of an id is the call
        if row.get("status") == mesh.TABLED:
            table = row.get("table") if isinstance(row.get("table"), dict) else {}
            trigger = table.get("trigger") if isinstance(table.get("trigger"), dict) else {}
            can = _can_return(table)
            add(row, mesh.call_topic(row, roster)[0], trigger, table["token"] if can else None, can,
                tabled_words(table))
    for card in cards:
        if card.get("snoozedUntil") and card["id"] not in out:
            add(card, card.get("topic") or "", {"kind": "time", "ref": card["snoozedUntil"]},
                "ui:" + card["snoozedUntil"], True)
    return sorted(out.values(), key=lambda r: (r["until"] is None, r["until"] or "", _idnum(r["id"])))


class NotSnoozed(AlreadyAnswered):
    """The call to bring back is open already, or was snoozed until another time since."""


def _was_moved(cid):
    return NotSnoozed("%s was moved to another time since this list was drawn. Nothing was changed; "
                      "look at the new time and try again." % cid)


def unsnooze(cid, token=None):
    """Issue #1069: bring a snoozed call back to the open calls now, as `fleet table resume` does; it is never answered.
    `token` is the listed one: a call snoozed anew since is left alone. Only the human or DECIDE."""
    import fleet_table

    mesh.overtaken_fence("bring back a snoozed call")
    if not isinstance(cid, str) or not cid:
        raise NotFound("no such call: %s" % cid)
    cid = mesh.canonical_id(cid)
    done = {"ok": True, "id": cid, "text": "%s is back in the open calls." % cid}
    row = mesh.get_decision(cid) or {}
    if row.get("status") == mesh.TABLED:
        table = row.get("table")
        if not _can_return(table):
            raise ValueError("%s can't be brought back here: its saved return details are damaged. Nothing was "
                             "changed." % cid)
        if token and token != table["token"]:
            raise _was_moved(cid)
        returned, errors = fleet_table._return_calls([(cid, table["token"])])
        if returned:
            return done
        if errors:
            raise ValueError("%s was not brought back: %s" % (cid, "; ".join(errors)))
        row = mesh.get_decision(cid) or {}  # another writer got there first
        if row.get("status") == mesh.TABLED:
            raise _was_moved(cid)
    card = find_open(cid)  # answered, closed or unknown: its own words
    until = card.get("snoozedUntil")
    if not until:
        raise NotSnoozed("%s is already back in the open calls." % cid)
    if token and token != "ui:" + until:
        raise _was_moved(cid)
    lk = _lock()
    try:
        st = ui_state()
        (st.get("snoozed") or {}).pop(card["id"], None)
        _save_ui_state(st)
    finally:
        lk.close()
    return done


def snooze_topic(topic, when=None, ids=None):
    """Issue #859: snooze every open call in a topic until one time. Calls that refuse deferral, conflict or fail are
    skipped and named, never half-applied: each call is tabled on its own. Raises ValueError for a topic with none.
    `ids` (#1069) are the calls a page showed under the topic: only those are snoozed, so one that came in since stays."""
    import fleet_table

    if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
        raise ValueError("ids must be a list of call ids")
    requested = fleet_table.parse_when(when)
    if requested <= datetime.datetime.now(datetime.timezone.utc):
        raise ValueError("Give a return time in the future.")
    # A topic that open calls have is one, also where clean_topic would refuse it typed: the name of another fleet's lane.
    want = topic.strip() if isinstance(topic, str) else ""
    cards = [c for c in open_cards(include_snoozed=True)[0] if want and (c.get("topic") or "").lower() == want.lower()]
    if not cards:
        want = mesh.clean_topic(topic)
        raise ValueError("no open call has topic %s (fleet decisions lc --by topic lists them)" % want)
    done, skipped = [], []
    if ids is not None:
        here = {c["id"] for c in cards}
        cards = [c for c in cards if c["id"] in ids]
        skipped = [{"id": i, "why": "no longer an open call with this topic"} for i in _uniq(ids) if i not in here]
    for card in sorted(cards, key=lambda c: _idnum(c["id"])):
        if "snooze" not in card["allow"] or card.get("conflict"):
            skipped.append({"id": card["id"], "why": "conflicting versions" if card.get("conflict")
                            else "does not allow snooze"})
            continue
        try:
            done.append(fleet_table.snooze_call(card["id"], requested))
        except (ValueError, mesh.TabledDecision, mesh.Overtaken) as exc:
            skipped.append({"id": card["id"], "why": str(exc)})
    return {"ok": bool(done), "topic": want, "snoozed": done, "skipped": skipped,
            "snoozedUntil": requested.strftime("%Y-%m-%dT%H:%M:%SZ")}


def snooze_text(res):
    """One line for a snooze result, in local time."""
    stamp = _local_stamp(datetime.datetime.fromisoformat(res["snoozedUntil"].replace("Z", "+00:00")))
    if "topic" not in res:
        return "%s snoozed until %s." % (res["id"], stamp)
    line = "topic %s: %s snoozed until %s." % (res["topic"], " ".join(res["snoozed"]) or "nothing", stamp)
    for s in res["skipped"]:
        line += "\n  skipped %s: %s" % (s["id"], s["why"])
    return line


def set_topic(cid, topic):
    """Issue #859: DECIDE or the human sets or changes a call's topic ("-" clears it, back to the inferred one). Not
    part of the call's pick version, so a displayed card still answers."""
    card = find_open(cid)
    value = None if topic == "-" else mesh.clean_topic(topic)

    def save(row):
        if row.get("status") not in ("open", mesh.TABLED):
            raise mesh.closed_error(row)
        if value is None:
            row.pop("topic", None)
        else:
            row["topic"] = value
    mesh.update_decision(card["id"], save)
    return {"ok": True, "id": card["id"], "topic": value}


def _goal_item(cid):
    return mesh.decision_desk_item(cid, goal_path())


def revise(cid, new_q=None, question=None, options=None, claims=None, why=None, source=None, by=None, pr=None,
           summary=None):
    """Issue #60: the one revise path (decision_revise, desk.sh revise, the UI, refresh). Appends a revisions[] entry
    {rev, at, by, why, source, old, new, changed} and bumps rev on the decisions.jsonl row, mirrors the result onto
    the desk's copy (desk.sh _revised), then tells the other side (the desk when the asker revised, else the asker).
    Refuses (ValueError): no why, nothing changed, a call no longer open, a different topic from rev 1, a lane that isn't
    one of the call's current askers (#496: its PR may have moved while the subject was read)."""
    rv = mesh._revisions()
    changes = {}
    q = question if question is not None else new_q
    if q is not None:
        changes["question"] = q
    if options is not None:
        changes["options"] = mesh._clean_options(options)
    if claims is not None:
        changes["claims"] = mesh._clean_claims(claims, {}) or []
    summary = mesh.clean_summary(summary)  # issue #996
    if summary:
        changes["summary"] = summary
    by = by or mesh.acting_name()
    gi = _goal_item(cid)
    current = mesh.decision_write_target(cid, gi, require_row=True)
    if current.get("status") != "open":
        raise rv.closed_revision(current)
    # issue #552: new PR facts or new options get the PR action policy's prefill again. A revise that only moves the
    # rec is the asker overriding the policy: its rec stands and the policy line goes.
    policy = mesh._pr_policy()
    prefilled, drop_policy = None, False
    if pr is not None:
        facts = policy.clean_facts(pr)
        if not facts:
            raise ValueError("`pr` needs at least one PR fact")
        if facts != current.get("pr"):
            changes["pr"] = facts
    facts_now = changes.get("pr", current.get("pr"))
    stored = mesh.option_list(current)
    only_rec = ("options" in changes and "pr" not in changes
                and policy.same_but_rec(changes["options"], stored))
    if only_rec:
        drop_policy = bool(current.get("policy"))
    elif facts_now and ("options" in changes or "pr" in changes):
        base = changes.get("options")
        if base is None:
            base = policy.asker_options(stored, current.get("policy"))
        prefilled = policy.apply({"pr": facts_now, "options": base})
        changes["options"] = prefilled["options"]
    got = {}
    pin, unread = _repin(current)

    def fn(r):
        if r.get("status") != "open":
            raise rv.closed_revision(r)
        askers = mesh.current_askers(r)
        if by not in askers and by != mesh.desk_name() and not mesh.human_caller(allow_decide=True):
            raise mesh.revise_refusal(r, askers)
        r["factsRefreshedAt"] = stale.facts_refreshed_at(r)
        got.update(e=rv.apply_revision(r, changes, why, by, source))
        if prefilled is not None or drop_policy:
            r.pop("policy", None)
            if prefilled is not None and prefilled.get("policy"):
                r["policy"] = prefilled["policy"]
        if unread or got["e"]["changed"] == ["summary"]:  # issue #996: a new summary is no recheck of the facts
            return
        stale.record_refresh(r, got["e"].get("at") or mesh.now(), by, checked_claims=by in askers)
        r.pop("subjectChangedAt", None)
        r.pop("recheckAfter", None)
        if pin:
            r["subject"] = pin

    row = mesh.update_decision(current["id"], fn, desk_item=gi)
    entry = got["e"]
    if gi is not None:
        fields = {k: row[k] for k in ("question", "options", "claims", "rev", "revisions", "factsRefreshedAt")
                  if k in row}
        ok, out = _desk_sh(["_revised", gi["id"], json.dumps(fields)])
        if not ok:
            raise ValueError("desk.sh _revised %s failed: %s" % (gi["id"], out))
    askers = mesh.current_askers(row)
    desk = mesh.desk_name()
    recipients = _uniq(askers + ([desk] if by != desk else []))
    text = "[revised %s rev %d by %s] changed: %s; why: %s%s; now: %s" % (
        row.get("id") or cid, entry["rev"], by, ", ".join(entry["changed"]), entry["why"],
        ("; source: " + entry["source"]) if entry.get("source") else "", row.get("question"))
    text += (" (%s)" % unread) if unread else ""
    opts = mesh.option_list(row)
    if opts:
        text += " options: " + " | ".join(mesh.option_text(o) for o in opts)
    deliveries = {to: fleet_owed.send(mesh.deliver, by, to, text, record_only=True) for to in recipients if to != by}
    delivery = next(iter(deliveries.values()), None) if len(deliveries) <= 1 else deliveries
    mesh.log("decisions revise %s rev=%d by=%s changed=%s" % (row.get("id") or cid, entry["rev"], by,
                                                               ",".join(entry["changed"])))
    return {"ok": True, "id": row.get("id") or cid, "question": row.get("question"), "rev": entry["rev"],
            "changed": entry["changed"], "why": entry["why"], "revSummary": rv.summary(row),
            "summary": mesh.call_summary(row), "delivery": delivery, **({"subjectUnread": unread} if unread else {}),
            **({"summaryDropped": "the old summary was dropped because the call now asks something else: revise again "
                                  "with a new one"} if "summary" in entry["new"] and not entry["new"]["summary"]
               else {})}


def _closing_rule(cid, rule, option=None):
    """What a call closed under a standing rule keeps: the rule, the human's answers it names, the option it went by.
    Each answer it names has to be on record as the human's."""
    rule = " ".join(str(rule or "").split())
    if not rule:
        raise ValueError("name the rule: fleet decisions overtaken <id> --rule \"<rule>\" [--option a]")
    names = []
    for name in dict.fromkeys("Q" + n for n in re.findall(r"(?<![A-Za-z])[Qq][^A-Za-z0-9]{0,3}([0-9]+)", rule)):
        row = mesh.get_decision(name)
        if row is None or row["id"] == _row_id(cid):
            raise ValueError("%s is no earlier call; nothing was closed" % name)
        check = mesh.check_answer(row)
        if not check.ok:
            raise ValueError("%s can't be the rule: %s; nothing was closed" % (name, check.why))
        names.append(row["id"])
    out = {"rule": rule}
    if names:
        out["answers"] = names
    if option is not None:
        letters = [o["letter"] for o in mesh.option_list(mesh.get_decision(cid) or _goal_item(cid) or {})]
        out["option"] = str(option).strip().lower()
        if out["option"] not in letters:
            raise ValueError("%s has no option %s; nothing was closed" % (cid, option))
    return out


def overtaken(cid, reason, rule=None):
    """Issue #384: DECIDE closes a call that events have overtaken. Not an answer: the row and the desk's copy get status
    `overtaken` with the reason, `answer` stays empty, no decisions-log.jsonl row, no pick forwarded. Each asker gets
    one inbox line and is never reopened, typed into or re-armed. No subject read and no TTL gate: a stale or moved call
    is what this is for. Joined askers on the committed row each receive the close notice.

    `rule` (from _closing_rule): DECIDE closed it under a standing rule of the human's. The row keeps it as
    `closedByRule`; it is no more the human's answer to this call than any other close."""
    mesh.overtaken_fence()
    reason = " ".join(str(reason or "").split())
    if not reason:
        raise ValueError("a reason is required: fleet decisions overtaken <id> --reason \"<why>\"")
    by = mesh.acting_name()
    lk = _lock()
    try:
        card = find_open(_row_id(cid))
        if card.get("conflict"):
            raise ValueError("%s is ambiguous (%s); fix the desk's copy first" % (card["id"], card["conflict"]))
        fields = dict(zip(mesh.OVERTAKEN_FIELDS, (reason, by, mesh.now())), status=mesh.OVERTAKEN)
        if rule:
            fields["closedByRule"] = rule

        def fn(r):
            if r.get("status") != "open":  # a racing decision_answer won
                raise mesh.closed_error(r)
            r.update(fields)
        closed, notes, tell = [], [], {}
        for i in [card["id"]] + card["dupIds"]:
            try:
                if mesh.decision_write_target(i) is not None:
                    include_marked_askers(card, mesh.update_decision(i, fn))
            except AlreadyAnswered:
                if i == card["id"]:
                    raise
                continue
            gi = _goal_item(i) or next((g for g in goal_items() if g.get("id") in
                                        ((mesh.get_decision(i) or {}).get("aliases") or [])), None)
            if gi is not None and gi.get("status") == "open":
                ok, out = _desk_sh(["_overtaken", gi["id"], json.dumps(fields)])
                if not ok and mesh.get_decision(i) is None:  # the desk's copy is the only one: nothing was closed
                    raise ValueError("desk.sh _overtaken %s failed: %s" % (gi["id"], out))
                if not ok:
                    notes.append("the desk's copy of %s is not closed (%s); run fleet decisions doctor --apply" % (i, out))
            closed.append(i)
            for to in card["askerOf"].get(i, []):
                if to != by:
                    tell.setdefault(to, []).append(i)
        told = {}
        for to, ids in tell.items():
            try:
                told[to] = mesh.inbox_note(by, to, "[overtaken %s by %s] closed, not an answer and not an approval: %s. Set it "
                                           "to status overtaken in your goal file; open a new call if you still need "
                                           "one." % (" ".join(ids), by, reason.rstrip(".")))
            except (OSError, ValueError) as e:
                told[to] = "not told: %s" % e
        mesh.log("decisions overtaken %s by=%s" % (" ".join(closed), by))
        return {"ok": True, "id": card["id"], "ids": closed, "reason": reason, "by": by, "told": told, "notes": notes}
    finally:
        lk.close()


def _row_id(cid):
    """The row id for an old desk id (issue #58 aliases), else cid itself."""
    return (mesh.get_decision(cid) or {}).get("id") or cid


def _repin(row):
    """(pin, unread). Issue #140: a revise re-pins the call's subject when it can be read now; else the old pin stays
    and UNREAD says why (issue #471)."""
    subj = (row or {}).get("subject")
    if not isinstance(subj, dict) or not subj.get("ref"):
        return None, ""
    try:
        cur = stale.read_subject(subj["ref"], subj.get("host"))
    except RuntimeError as e:
        return None, "subject %s not re-read, so this is no refresh: %s" % (subj["ref"], " ".join(str(e).split()))
    pin = {k: v for k, v in cur.items() if v}
    pin["pinnedAt"] = mesh.now()
    return pin, ""


# ---------------------------------------------------------------- find / ask / report

def find(text):
    hits = mesh.find_decisions(text)
    seen = {h["id"] for h in hits}
    want = mesh._norm(text)
    logs = latest_log()
    entries = mesh.answer_log()
    for g in goal_items():
        if not isinstance(g.get("id"), str) or g["id"] in seen or g.get("status") not in (
                "answered", "answered-elsewhere"):
            continue
        q = mesh._norm(str(g.get("question") or ""))
        if want and (q == want or want in q or q in want):
            try:
                if mesh.decision_write_target(g["id"], g) is not None:
                    continue
                g = mesh.effective_answer_row(g, entries)
            except (mesh.Refused, mesh.UnverifiedDecisionAnswer):
                continue
            lg = logs.get(g["id"]) or {}
            hits.append({"id": g["id"], "question": g.get("question"), "verbatim": lg.get("verbatim") or g.get("answer"),
                         "at": lg.get("at") or g.get("answeredAt"), "asker": g.get("from"), "exact": q == want})
    hits.sort(key=lambda h: not h["exact"])
    return hits


def _answer_pick(row, verbatim, kind):
    """issue #953: the option letter for a clean pick of one option, else the answer kind (own, refuse, ...). An answer
    given elsewhere keeps that kind beside the letter."""
    o = mesh._picked_option(row, verbatim)
    if kind == mesh.ELSEWHERE:
        return (o["letter"] if o else "own"), kind
    if o and kind in ("", "pick"):
        return o["letter"], "pick"
    kind = kind if kind and kind != "pick" else "own"
    return kind, kind


def _answer_kind(row, kind):
    """`kind`, unless the call was answered elsewhere: that comes from its status, log line or not."""
    return mesh.ELSEWHERE if row.get("status") == mesh.ELSEWHERE else kind


def _damaged_line(line):
    """The fields of an answers-log line that a list can't show because they have the wrong type, or []."""
    bad = [key for key in ("at", "verbatim", "kind") if line.get(key) is not None and not isinstance(line[key], str)]
    delivery = line.get("delivery")
    if delivery is not None and not (isinstance(delivery, dict) and all(
            isinstance(v, str) or v is None for v in delivery.values())):
        bad.append("delivery")
    return bad + [key for key in ("relayedTo", "copiedTo") if line.get(key) is not None and not (
        isinstance(line[key], list) and all(isinstance(v, str) for v in line[key]))]


def _damaged_row_ids(logs):
    """Ids of answered calls whose decisions.jsonl line can't be read: closed by that line, or with a saved answer."""
    rows, damaged = mesh._with_decisions(lambda rows, bad: (list(rows), list(bad)), write=False, with_damage=True)
    known, out = {i for row in rows for i in mesh._decision_identities(row)}, []
    for entry in damaged:
        try:
            row = json.loads(entry[1])
        except (ValueError, RecursionError):
            row = None
        if isinstance(row, dict) and isinstance(row.get("id"), str):  # its other ids are only mentioned
            found = [row["id"]] if row["id"] in logs or row.get("status") in ("answered", mesh.ELSEWHERE) else []
        else:
            found = sorted(i for i in mesh.damaged_decision_ids([entry]) if i in logs)
        out += [i for i in found if i not in known and i not in out]
    return out


def recent(limit=20):
    """issue #953: answered calls, newest answer first: [{id, at, date, pick, kind, question, answer, asker,
    summary, options}], the options as they were when answered (issue #996). An answer that is saved damaged is still
    listed: its pick and kind are "damaged", its answer is "" and `damaged` says what can't be read.
    The same sources as find: the store joined with the answer log (amendments applied), then desk-only answered
    items."""
    import fleet_calls_table  # lazy: it imports this module
    logs = latest_log()
    entries = mesh.answer_log()
    out, seen = [], set()

    def text(value):
        return value if isinstance(value, str) else ""

    def add_damaged(row, why):
        at = text(row.get("answeredAt"))
        out.append({"id": row.get("id"), "at": at, "date": at[:10], "pick": "damaged", "kind": "damaged",
                    "question": text(row.get("question")), "answer": "", "asker": text(row.get("from")),
                    "summary": "", "options": [], "damaged": why})
        seen.add(row.get("id"))

    def add(row, lg):
        bad = [key for key in _damaged_line(lg) if key in ("at", "verbatim", "kind")]
        bad += [key for key in ("answer", "answeredAt", "answerKind", "question", "from")
                if row.get(key) is not None and not isinstance(row[key], str)]
        if bad:
            return add_damaged(row, "wrong type: " + ", ".join(bad))
        try:
            _add(row, lg)
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
            add_damaged(row, "can't be read: %s" % type(exc).__name__)

    def _add(row, lg):
        verbatim = lg.get("verbatim") or row.get("answer") or ""
        row = mesh._revisions().as_of_rev(row, row.get("answeredRev") or lg.get("answeredRev"))  # issue #996
        pick, kind = _answer_pick(row, verbatim, _answer_kind(row, lg.get("kind") or row.get("answerKind")) or "")
        at = lg.get("at") or row.get("answeredAt") or ""
        out.append({"id": row.get("id"), "at": at, "date": at[:10], "pick": pick, "kind": kind,
                    "question": row.get("question") or "", "answer": verbatim, "asker": row.get("from") or "",
                    "summary": mesh.call_summary(row),
                    "options": [{k: o[k] for k in ("letter", "text", "rec", "downside")}
                                for o in fleet_calls_table._options(row)[1]]})
        seen.add(row.get("id"))

    for d in mesh.decisions():
        if d.get("status") not in ("answered", "answered-elsewhere") or d.get("id") in seen:
            continue
        lg = logs.get(d.get("id")) or {}
        try:
            d = mesh.effective_answer_row(d, entries)
        except mesh.UnverifiedDecisionAnswer as exc:
            add_damaged(d, str(exc))
            continue
        if d.get("answerAmendment"):
            lg = dict(lg, verbatim=d.get("answer"))
        add(d, lg)
    for g in goal_items():
        if g.get("status") not in ("answered", "answered-elsewhere"):
            continue
        if not isinstance(g.get("id"), str):
            add_damaged(dict(g, id="?"), "wrong type: id")
            continue
        if g["id"] in seen:
            continue
        try:
            if mesh.decision_write_target(g["id"], g) is not None:
                continue
            g = mesh.effective_answer_row(g, entries)
        except (mesh.Refused, mesh.UnverifiedDecisionAnswer) as exc:
            add_damaged(g, str(exc))
            continue
        add(g, logs.get(g["id"]) or {})
    for cid in _damaged_row_ids(logs):
        if cid not in seen:
            add_damaged({"id": cid, "answeredAt": (logs.get(cid) or {}).get("at")}, "the call's own line can't be read")

    def num(cid):
        m = re.match(r"^[A-Za-z]*(\d+)$", str(cid or ""))
        return int(m.group(1)) if m else -1
    out.sort(key=lambda r: (r["at"], num(r["id"])), reverse=True)
    # A damaged answer with no readable date would always sort last, so the limit never leaves it out.
    return out[:limit] + [r for r in out[limit:] if r.get("damaged") and not r["at"]]


def recent_text(rows, width):
    """One line per call: id, date and minute, pick, the question on one line clipped to the width (issue #953)."""
    if not rows:
        return "no answered decisions"
    idw = max(len(str(r["id"])) for r in rows)
    pw = max(len(r["pick"]) for r in rows)
    lines = []
    for r in rows:
        at = r["at"]
        when = "%s %sZ" % (at[:10], at[11:16]) if len(at) >= 16 else (at or "?").ljust(17)
        head = "%s  %s  %s  " % (str(r["id"]).ljust(idw), when, r["pick"].ljust(pw))
        q = " ".join((("[%s] " % r["damaged"] if r.get("damaged") else "") + r["question"]).split())
        room = max(4, width - len(head))
        if len(q) > room:
            q = q[:room - 3].rstrip() + "..."
        lines.append(head + q)
    return "\n".join(lines)


def recent_args(rest):
    """recent [--json] [--limit N] [--width N] -> (as_json, limit, width); a bad or unknown flag is refused."""
    usage = "usage: recent [--json] [--limit N] [--width N]"
    as_json, limit, width, i = False, 20, None, 0
    while i < len(rest):
        a = rest[i]
        if a == "--json":
            as_json, i = True, i + 1
        elif a in ("--limit", "--width") and i + 1 < len(rest) and re.match(r"^[1-9]\d*$", rest[i + 1]):
            if a == "--limit":
                limit = int(rest[i + 1])
            else:
                width = int(rest[i + 1])
            i += 2
        else:
            raise ValueError("recent: unknown or bad argument %s; %s" % (a, usage))
    return as_json, limit, width


def answer_code(verbatim, kind, raw_options):
    """0 = a clean pick of one of the options, 1 = refused / own answer / changes asked / answered elsewhere."""
    if kind == "pick":
        return 0
    if kind == mesh.ELSEWHERE:
        return 1
    if kind in ("own", "edit", "refuse", "found"):
        opts = build_options(raw_options or [])
        v = (verbatim or "").strip()
        return 0 if any(v == "%s: %s" % (o["letter"], o["text"]) or v == o["text"] for o in opts) and \
            kind == "found" else 1
    opts = build_options(raw_options or [])
    v = (verbatim or "").strip().lower()
    for o in opts:
        if v in (o["letter"], o["text"].lower(), "%s: %s" % (o["letter"], o["text"].lower())):
            return 0
    return 1


def parse_duration(s):
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", str(s))
    if not m:
        raise ValueError("bad duration %r (use 30s, 30m, 1h)" % s)
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _asked_before(cid, row, line):
    """For `ask`, about an earlier answer to the same question: (wait, why) when it doesn't count, else None. A call that
    only the desk's goal file holds has no row, so its log line has to be signed. A reported answer is never a pick."""
    if row.get("status") == mesh.ELSEWHERE or mesh.is_elsewhere(line):
        return None
    if not row:
        return None if mesh.answer_signed(line) else (False, "the decisions log doesn't show it as the human's")
    check = mesh.check_answer(row)
    return None if check.ok else (check.wait, check.why)


def ask(question, options, allow, wait, timeout, force_new, out=sys.stdout, source=None, send_approval=None,
        summary=None, follow_up_to=None):
    mesh.side_refuse("open")  # a side run asks through its parent lane, never the desk (issue #12)
    if not force_new and send_approval is None:
        try:
            for h in find(question):
                if h["exact"]:
                    row = mesh.effective_answer_row(mesh.get_decision(h["id"])) or {}
                    ln = latest_log().get(h["id"]) or {}
                    doubt = _asked_before(h["id"], row, ln)
                    if doubt:
                        waits, why = doubt
                        if waits and wait:
                            return _wait_for_answer(row["id"], timeout, out)
                        out.write("%s has an answer that doesn't count%s: %s\n" % (h["id"], " yet" if waits else "", why))
                        if waits:
                            return 2
                        continue
                    amended = row.get("answerAmendment") or (ln if ln.get("amend") else None)
                    verbatim = amended["verbatim"] if amended else h.get("verbatim")
                    raw = (all_calls().get(h["id"]) or {}).get("rawOptions") or options
                    out.write('answered before: %s at %s: "%s"\n' %
                              (h["id"], amended.get("at") if amended else h.get("at"), verbatim))
                    return answer_code(verbatim, _answer_kind(row, "own" if amended else ln.get("kind")), raw)
        except OSError as exc:
            out.write("prior answers unavailable: %s\n" % exc)
            return 2
    # the human's own shell: no lane name, no role (Q385: the call is asked by and tagged "human")
    human = not os.environ.get("FLEET_ROLE") and not os.environ.get("FLEET_NAME")
    args = {"question": question, "options": options, "from": os.environ.get("FLEET_NAME") or ("human" if human else None)}
    src = source or ("human" if human else None)
    if src:
        args["source"] = src
    if send_approval is not None:
        args["sendApproval"] = send_approval
    if allow:
        args["allow"] = allow
    if summary:
        args["summary"] = summary
    if follow_up_to:
        args["followUpTo"] = follow_up_to
    res = mesh.lane_decision_open(args)
    out.write(res + "\n")
    out.flush()
    did = re.match(r"opened (Q\d+)", res).group(1)
    return _wait_for_answer(did, timeout, out) if wait else 0


def _wait_for_answer(did, timeout, out):
    """`ask --wait`: the exit code of this call's answer once it counts, or 2 at the deadline."""
    deadline, late = time.time() + timeout, ""
    while time.time() < deadline:
        row, late = next((d for d in mesh.decisions() if d.get("id") == did), None), ""
        if row and row.get("status") == "answered":
            check = mesh.check_answer(row)
            if check.wait:
                late = check.why
                time.sleep(0.3)
                continue
            if not check.ok:
                out.write("%s has an answer that doesn't count: %s\n" % (did, check.why))
                return 2
        if row and row.get("status") == mesh.OVERTAKEN:  # issue #384: closed, but nobody said yes or no
            out.write("%s %s\n" % (did, mesh.overtaken_text(row)))
            return EXIT_ALREADY
        if row and row.get("status") == mesh.TABLE_DROPPED:
            out.write("%s\n" % mesh.closed_error(row))
            return EXIT_ALREADY
        if row and row.get("status") not in ("open", mesh.TABLED):
            try:
                row = mesh.effective_answer_row(row)
                ln = {} if row.get("answerAmendment") else latest_log().get(did) or {}
            except OSError as exc:
                out.write("%s answer unavailable: %s\n" % (did, exc))
                return 2
            kind = "own" if row.get("answerAmendment") else row.get("answerKind") or ln.get("kind")
            out.write("%s answered: %s\n" % (did, row.get("answer")))
            return answer_code(row.get("answer"), _answer_kind(row, kind), row.get("options"))
        time.sleep(0.3)
    out.write("no answer yet for %s after %ds%s\n" % (did, timeout, late and ": " + late))
    return 2


# ---------------------------------------------------------------- refresh all

def _run_source(run):
    argv = run if isinstance(run, list) else shlex.split(expand(run))
    p = subprocess.run([expand(a) for a in argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=60)
    return p.stdout


def _docs_from_lines(text):
    docs = []
    for ln in text.split("\n"):
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            docs.append({"text": ln.strip(), "at": None, "id": None})
            continue
        if isinstance(rec, dict):
            t = rec.get("text") or rec.get("verbatim") or rec.get("message") or rec.get("quote")
            if t:
                docs.append({"text": str(t), "at": rec.get("at"), "id": rec.get("id") or rec.get("refersTo")})
    return docs


def _in_source(quote, raw):
    return bool(quote) and (quote in raw or json.dumps(quote)[1:-1] in raw)


# issue #783: the refresh request says who started it, so ROUTE never takes a lane's command for the human
# "the human" only when no lane runs it: DECIDE may drive the TUI (tui --plain reads keys from stdin) or serve the page
def _origin(what):
    name = os.environ.get("FLEET_NAME") or ""
    if name:
        return "%s run by lane %s, not the human" % (what, name)
    return "the human, %s" % what


def origin_tui_key():
    return _origin("the r key in the decisions TUI")


def origin_page():
    return _origin("the Refresh button on the decisions page")


def cli_refresh_origin():
    name = os.environ.get("FLEET_NAME") or ""
    if name:
        return "`fleet decisions refresh` run by lane %s, not the human" % name
    return "`fleet decisions refresh` run in the human's own shell"


def _elsewhere_text(line):
    """A raw log line about an answer given elsewhere: a report, so refresh never offers it as the human's words."""
    try:
        row = json.loads(line)
    except ValueError:
        return False
    return isinstance(row, dict) and mesh.is_elsewhere(row)


def refresh_all(cfg=None, origin=None):
    cfg = cfg or load_config()
    cards, _ = open_cards(include_snoozed=True)
    frm = mesh.acting_name()
    ids = ", ".join(c["id"] for c in cards) or "none"
    request = mesh.deliver(frm, mesh.orch_name(), (
        "[DECISIONS UI] refresh all (started by: %s): please ask every live lane to re-sync (git, CI, tracker, "
        "whatever its goal file says) and report back. Open calls: %s." % (origin or "an unnamed caller", ids)))
    found, ungrounded, errors = {}, 0, []
    for src in cfg.get("refreshSources") or []:
        kind, label = src.get("kind"), src.get("label") or src.get("kind")
        try:
            if kind in ("jsonl", "file", "text"):
                path = expand(src["path"])
                if os.path.realpath(path) == os.path.realpath(mesh.decisions_log_path()):
                    raw = "\n".join(json.dumps(row) for row in mesh.decision_answer_history()
                                    if not mesh.is_elsewhere(row))
                else:
                    with open(path) as f:
                        raw = f.read()
                docs = _docs_from_lines(raw)
                label = src.get("label") or os.path.basename(src["path"])
            elif kind == "command":
                raw = _run_source(src["run"])
                docs = _docs_from_lines(raw)
            elif kind == "candidates":
                for ln in _run_source(src["run"]).split("\n"):
                    try:
                        cand = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(cand, dict) or not any(c["id"] == cand.get("id") for c in cards):
                        continue
                    try:
                        with open(expand(cand.get("path") or "")) as f:
                            ground = f.read()
                    except OSError:
                        ground = ""
                    if not _in_source(cand.get("quote"), ground):
                        ungrounded += 1
                        continue
                    found.setdefault(cand["id"], {"kind": cand.get("kind") or "answer", "quote": cand["quote"],
                                                  "text": cand.get("text") or cand["quote"], "at": cand.get("at"),
                                                  "source": label})
                continue
            else:
                errors.append("unknown source kind %r" % kind)
                continue
        except (OSError, KeyError, subprocess.TimeoutExpired, ValueError) as e:
            errors.append("%s: %s" % (label, e))
            continue
        for card in cards:
            if card["id"] in found:
                continue
            pat = re.compile(r"(?<![A-Za-z0-9])%s(?![0-9])" % re.escape(card["id"]))
            hits = [d for d in docs if d["id"] == card["id"] or pat.search(d["text"])]
            if not hits:
                continue
            d = sorted(hits, key=lambda x: x.get("at") or "")[-1]
            if not _in_source(d["text"], raw):
                ungrounded += 1
                continue
            found[card["id"]] = {"kind": "answer", "quote": d["text"], "text": d["text"], "at": d.get("at"),
                                 "source": label}
    # exact repeats of a past answered call, grounded in the decisions log
    try:
        with open(mesh.decisions_log_path(), encoding="utf-8", errors="replace") as f:
            lograw = "".join(line for line in f if not _elsewhere_text(line))
    except OSError:
        lograw = ""
    _stale_candidates(cards, found)
    for card in cards:
        if card["id"] in found:
            continue
        for h in find(card["question"]):
            if h["exact"] and h["id"] != card["id"] and h.get("verbatim"):
                if _in_source(h["verbatim"], lograw):
                    found[card["id"]] = {"kind": "answer", "quote": h["verbatim"], "text": h["verbatim"],
                                         "at": h.get("at"), "source": "decisions log (%s)" % h["id"]}
                else:
                    ungrounded += 1
                break
    rows = [{"id": c["id"], "from": c["from"], "question": c["question"], "b": found[c["id"]], "choice": None,
             "state": "pending", "pickVersion": c["pickVersion"]} for c in cards if c["id"] in found]
    res = {"at": mesh.now(), "request": request, "rows": rows, "ungrounded": ungrounded, "errors": errors}
    mesh._atomic_write(state_path("decisions-refresh.json"), json.dumps(res, indent=2) + "\n")
    return res


def _refresh_doc():
    d = _read_json(state_path("decisions-refresh.json"), None)
    if not d:
        raise NotFound("no refresh results: run refresh first")
    return d


def _row(doc, cid):
    for r in doc["rows"]:
        if r["id"] == cid:
            return r
    raise NotFound("no refresh row for %s" % cid)


def refresh_choose(cid, choice):
    if choice not in ("A", "B"):
        raise ValueError("choice must be A or B")
    lk = _lock()
    try:
        doc = _refresh_doc()
        r = _row(doc, cid)
        if r["state"] != "pending":
            raise AlreadyAnswered("%s row is already %s" % (cid, r["state"]))
        r["choice"] = choice
        mesh._atomic_write(state_path("decisions-refresh.json"), json.dumps(doc, indent=2) + "\n")
        return {"ok": True, "id": cid, "choice": choice}
    finally:
        lk.close()


def refresh_confirm(cid):
    lk = _lock()
    try:
        doc = _refresh_doc()
        r = _row(doc, cid)
        if r["state"] != "pending":
            raise AlreadyAnswered("%s row is already %s" % (cid, r["state"]))
        if r.get("choice") != "B":
            raise ValueError("confirm needs a prior choice of B for %s (choice is %s)" % (cid, r.get("choice")))
    finally:
        lk.close()
    b = r["b"]
    if b["kind"] == "stale":
        res = ask_revise(cid, b)
    elif b["kind"] == "revise":
        res = revise(cid, b["text"], why="refresh: a grounded source changed the call",
                     source=b.get("source") or b.get("quote"))
    else:
        version = r.get("pickVersion")
        if not version:
            raise ValueError("Run refresh again to display the current call before confirming.")
        res = pick(cid, text=b["quote"], kind="found", version=version,
                   extra={"source": b["source"], "quoteAt": b.get("at")})
    lk = _lock()
    try:
        doc = _refresh_doc()
        _row(doc, cid)["state"] = "applied"
        mesh._atomic_write(state_path("decisions-refresh.json"), json.dumps(doc, indent=2) + "\n")
    finally:
        lk.close()
    return res


# ---------------------------------------------------------------- stale calls (issue #63)
#
# WATCH writes watch/stale.jsonl (an open call's claim ref matched an event) and watch/recheck.jsonl (a call is past
# its recheckAfter) and sends DECIDE one STALE / RECHECK line each. Cards show the call's age, the stale claims and a
# recheck flag. A stale row joins refresh as kind "stale": choose B + confirm asks the asker to decision_revise (it
# never rewrites the call). A RECHECK line pings the asker once per recheckAfter value.

def _stale_paths():
    return stale.ledger_paths(mesh.state_dir())


def _age(at):
    t = _parse_at(at)
    if not t:
        return None, ""
    sec = max(0, int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()))
    if sec < 3600:
        return sec, "%dm" % (sec // 60)
    if sec < 172800:
        return sec, "%dh" % (sec // 3600)
    return sec, "%dd" % (sec // 86400)


def stale_fields(call):
    """Card fields: age (open for, e.g. 27h), ageSec, recheckAfter, recheck (past it), stale [{claim, ref, type}];
    issue #140: openedAt, refreshedAt, refreshedAgo, ttl, ttlSource, kind, dueAt, ageText (the one-line form),
    staleTtl (past its TTL) and subject (the pinned PR)."""
    row = dict(mesh.get_decision(call["id"]) or {})
    row.setdefault("at", call.get("at"))
    row.setdefault("status", "open")
    sec, age = _age(call.get("at"))
    table = row.get("table") or {}
    ra = row.get("recheckAfter")
    t = _parse_at(ra)
    hits = stale.stale_by_call(_stale_paths()["stale"], {call["id"]}).get(call["id"], [])
    rows = stale.current_fact_changes(row, hits)
    upkeep = getattr(mesh, "decision_upkeep", None)
    reasons = upkeep(row)["reasons"] if upkeep else []
    info = stale.age_info(row)
    return {"age": age, "ageSec": sec, "recheckAfter": ra,
            "recheck": bool(t and t <= datetime.datetime.now(datetime.timezone.utc)), "stale": rows,
            "factsChanged": bool(rows or "facts-changed" in reasons),
            "openedAt": info["openedAt"], "refreshedAt": info["refreshedAt"], "refreshedAgo": info["refreshedAgo"],
            "ttl": info["ttl"], "ttlSource": info["ttlSource"], "kind": info["kind"], "dueAt": info["dueAt"],
            "staleTtl": info["stale"], "ageText": info["text"], "subject": row.get("subject"),
            "subjectText": mesh.subject_text(row.get("subject")),
            "returnedFromTable": table if table.get("state") == "returned" else None,
            "notRechecked": mesh.not_rechecked(row),
            "refusedAnswer": mesh.refused_answer_of(row)}


def stale_card_lines(c):
    out = []
    table = c.get("returnedFromTable")
    if table:
        out.append("    returned from table: " + table["reason"])
        for label, field in (("saved note", "note"), ("next step", "next")):
            if table.get(field):
                out.append("    %s: %s" % (label, table[field]))
        import fleet_table

        out.extend("    " + line for line in fleet_table.note_lines(table))
        if table["files"]:
            out.append("    files: " + ", ".join(table["files"]))
    if c.get("ageText"):  # issue #140: every card says how old it is and when it was last refreshed
        out.append("    %s%s" % ("!! " if c.get("staleTtl") else "", c["ageText"]))
    if c.get("subjectText"):
        out.append("    subject: %s (re-checked before an irreversible pick)" % c["subjectText"])
    if c.get("recheck"):
        out.append("    recheck: open %s, recheck time %s passed" % (c.get("age") or "?", c.get("recheckAfter")))
    out += ["    " + line for line in mesh.recheck_notes(c)]
    if c.get("factsChanged"):
        out.append("    !! facts changed. This call is out of date.")
    for r in c.get("stale") or []:
        out.append("    stale: claim %s ref %s changed (%s)" % (r.get("claim"), r.get("ref"), r.get("type")))
    return out


def _stale_candidates(cards, found):
    """The built-in refresh source for claim refs: a stale row for an open call no other source answered."""
    lp = _stale_paths()["stale"]
    for cand in stale.candidates(lp, {c["id"] for c in cards}):
        if cand["id"] in found:
            continue
        try:
            with open(cand["path"]) as f:
                ground = f.read()
        except OSError:
            ground = ""
        if not _in_source(cand["quote"], ground):
            continue
        found[cand["id"]] = {"kind": "stale", "quote": cand["quote"], "text": cand["text"], "at": cand.get("at"),
                             "source": "WATCH claim refs", "claim": cand.get("claim"), "ref": cand.get("ref")}


def ask_revise(cid, b):
    """Confirmed stale row: ask the asker (not the human) to decision_revise. The call stays open and unchanged."""
    row = mesh.get_decision(cid)
    if not row or row.get("status") != "open":
        raise AlreadyAnswered("%s is no longer open" % cid)
    asker = next(iter(mesh.current_askers(row, [row.get("from")])), None)
    if not asker:
        raise ValueError("%s has no asker to ping" % cid)
    res = mesh.deliver(mesh.acting_name(), asker, b["text"])
    return {"ok": True, "id": cid, "asked": asker, "result": res}


def _stale_intake(line, out, batch):
    """STALE lines are listed (the card and refresh carry them); a RECHECK line of a call that is still due joins BATCH,
    {recheck key: (line, parsed, row)}, for _ask_rechecks."""
    h = stale.parse_stale_line(line)
    if h:
        out.setdefault("stale", []).append(h)
        return True
    r = stale.parse_recheck_line(line)
    if not r:
        return False
    row = mesh.get_decision(r["id"]) or {}
    if row.get("status") != "open":
        _skip(out, "%s (no longer open)" % line[:80], "no longer open")
    elif stale.due_iso(row) != r["recheckAfter"]:  # #140: the effective due time
        _skip(out, "%s (recheck time changed)" % line[:80], "refreshed at %s, after this line's recheck time" % row[
            "refreshedAt"] if row.get("refreshedAt") else "recheck time changed")
    elif stale.recheck_key(r) in batch:
        _skip(out, "%s (twice in this batch)" % line[:80], "twice in this batch")
    else:
        batch[stale.recheck_key(r)] = (line, r, row)
    return True


def _ask_rechecks(batch, out, desk):
    """One message and one wake per asker for a batch of RECHECK lines. A call whose asker was asked a moment ago, or
    that was revised since, is left out and said so; WATCH sends its line again once that is no longer recent."""
    if not batch:
        return None
    lp, now = _stale_paths()["pinged"], stale.utcnow()
    asked = {}
    for x in stale.read_jsonl(lp):
        if x.get("failed") or x.get("leftOut") or (x.get("sending") and not _in_flight(x, now)):
            continue  # nothing was told: a send that failed, or one that never finished
        asked[x.get("id"), x.get("to")] = x
    written = {stale.recheck_key(x): stale.parse_iso(x.get("at")) for x in stale.read_jsonl(_stale_paths()["recheck"])}
    roster, by_asker = mesh.load_roster(), {}
    for key, (line, r, row) in batch.items():
        by_asker.setdefault(next(iter(mesh.current_askers(row, [row.get("from")])), None), []).append((key, line, r, row))

    def log(r, asker, **more):
        stale.append_jsonl(lp, [{"at": mesh.now(), "id": r["id"], "recheckAfter": r["recheckAfter"], "to": asker, **more}])

    def leave_out(line, r, asker, why, again):
        _skip(out, "%s (%s)" % (line[:80], why), "%s; it comes back after %s if it is still due" % (why, stale.iso(again)))
        log(r, asker, leftOut=why, again=stale.iso(again))

    plan = []
    for asker, items in by_asker.items():
        lane = mesh.live_name(asker, roster) if asker else None  # only read here; the send resolves it for sure
        told = stale.asks_in_inbox(mesh._inbox_path(lane), desk) if lane and "@" not in lane else {}
        send = []
        for key, line, r, row in items:
            since = stale.parse_iso(row.get("refreshedAt")) or stale.parse_iso(row.get("at"))
            mine = asked.get((r["id"], asker)) if asker else None
            pinged = stale.parse_iso(mine["at"]) if mine else None
            if mine and stale.recheck_key(mine) == key and stale.recent(row, pinged, now):
                _skip(out, "%s (already pinged)" % line[:80], "already pinged at %s" % mine["at"])
                continue
            # an ask the asker has since answered with a refresh does not count
            ask = max((t for t in (pinged, told.get(r["id"])) if t and (not since or t >= since)), default=None)
            again = stale.recent(row, ask, now)
            if again:
                leave_out(line, r, asker, "already asked at %s" % stale.iso(ask), again)
                continue
            revised = stale.parse_iso(((row.get("revisions") or [{}])[-1] or {}).get("at"))
            again = stale.recent(row, revised, now)
            if again and revised >= (written.get(key) or revised):
                leave_out(line, r, asker, "revised at %s" % stale.iso(revised), again)
                continue
            send.append((line, r, row))
        if not send:
            continue
        # issue #1073: time alone never reopens a parked lane; a change under the call, or a call that can't wait, does
        prompt = any(row.get("urgent") is True or _acts_outside(row) for _, _, row in send)
        changed = {r["id"]: _change_sig(row, r.get("note")) for _, r, row in send}
        held = bool(asker and "@" not in asker and not prompt and not any(changed.values())
                    and mesh.lane_parked(asker))
        plan.append({"asker": asker, "lane": lane, "send": send, "changed": changed, "held": held,
                     "rank": 2 if held else 0 if prompt else 1})

    for item in plan:  # written under the intake lock, so another intake doesn't ask again while this one sends
        for _, r, _ in item["send"]:
            if item["asker"]:  # with its change, so ask_held doesn't tell the same one meanwhile
                sig = item["changed"][r["id"]]
                log(r, item["asker"], sending=True, **({"changed": sig} if sig else {}))

    def one(item):
        asker, lane, send = item["asker"], item["lane"], item["send"]
        if item["rank"] != 0 and not any(item["changed"].values()):  # it may have parked while earlier groups were told
            item["held"] = bool(asker and "@" not in asker and mesh.lane_parked(asker))
        ids = [r["id"] for _, r, _ in send]
        if asker:
            try:
                res = fleet_owed.send(mesh.deliver, desk, asker,
                                      stale.recheck_batch_text([(row, r.get("note")) for _, r, row in send]),
                                      reopen=not item["held"])
            except Exception as e:  # noqa: BLE001  one asker that can't be told must not cost the next one its message
                for line, r, row in send:
                    log(r, asker, failed=True)
                    leave_out(line, r, asker, "not sent to %s: %s" % (asker, e), stale.recent(row, now, now))
                return
        else:
            res = "no asker"
        if not asker or ("@" not in lane and lane not in roster):
            out.setdefault("unreached", []).append({"to": asker, "ids": ids, "why": (
                "no lane has that name now; the message waits in its inbox" if asker else "the call names no asker")})
        for _, r, _ in send:
            more = {"held": True} if item["held"] else {}
            if item["changed"][r["id"]]:
                more["changed"] = item["changed"][r["id"]]
                if "reopen FAILED" in res:  # left for ask_held to try again
                    more.update(held=True, failed=True)
            log(r, asker, result=res, **more)
            out.setdefault("recheck", []).append({"id": r["id"], "to": asker, "result": res})

    return lambda: _in_waves(plan, one)


def _acts_outside(row):
    if isinstance(row.get("external"), bool):  # the call says so itself
        return row["external"]
    return any(stale.option_irreversible(o) for o in row.get("options") or [])  # the words, not the pin


def _in_flight(x, now):
    """A send recorded as started a moment ago, in this or another process."""
    at = stale.parse_iso(x.get("at"))
    return bool(at and now - at < stale.SEND_EXPIRES)


def _change_sig(row, note=None):
    """Issue #1073: what changed under a call, found without its asker: a moved pin or changed claim facts. '' when
    nothing did."""
    if str(note or "").startswith("moved: "):
        return str(note)
    if stale.facts_changed(row, mesh.state_dir()):
        return "facts: %s" % (row.get("refreshedAt") or row.get("at"))
    return ""


def _wave(key, fallback):
    try:
        return max(0.0, float(os.environ.get(key, fallback)))
    except ValueError:
        return float(fallback)


def _wave_size():
    return max(1, int(min(1000, _wave("FLEET_RECHECK_WAVE_SIZE", 4))))


def _in_waves(plan, send):
    """Issue #1073: SEND each item of PLAN, one per asker. Calls that can't wait go first and undelayed, then the other
    wakes in groups of FLEET_RECHECK_WAVE_SIZE with FLEET_RECHECK_WAVE_GAP seconds between, at most 60 s of gaps in
    all. A held item wakes nothing, so it waits for no gap; neither does anything while the fleet is paused."""
    size = _wave_size()
    waves = [x for x in plan if x["rank"] == 1]
    groups = (len(waves) - 1) // size
    gap = min(_wave("FLEET_RECHECK_WAVE_GAP", 10), 60.0 / groups) if groups > 0 else 0
    for item in (x for x in plan if x["rank"] == 0):
        send(item)
    for i, item in enumerate(waves):
        if i and not i % size and gap and not mesh.paused():
            time.sleep(gap)
        send(item)
    for item in (x for x in plan if x["rank"] == 2):
        send(item)


HELD_TRIES = 3  # reopens of one held recheck that may fail before it is left alone
HELD_PIN_SECONDS = 60  # pin reads of one upkeep pass stop after this


def ask_held(refresh, now=None):
    """Issue #1073, run by the call upkeep: a recheck held in a parked lane's inbox is checked without the lane. A pin
    that moved or claim facts that changed reopen it, once per recheck time. REFRESH(call, now) restarts the clock of a
    pinned call that did not move. One group of lanes a pass and no waiting; the next pass takes the rest. Returns the
    lines to log."""
    now = now or stale.utcnow()
    found, out = _plan_held(refresh, now)  # pins are read with no lock held, so no intake waits on them
    os.makedirs(decide_dir(), exist_ok=True)
    with open(os.path.join(decide_dir(), ".intake.lock"), "a+") as lk:  # not two at once, nor beside an intake
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        told, lp = _held_ledger(now)[1], _stale_paths()["pinged"]  # again: an intake may have told one meanwhile
        plan = []
        for asker, items in found:
            items = [x for x in items if (x[0]["id"], asker, stale.due_iso(x[0])) not in told]
            if items:
                plan.append((asker, items))
        stale.append_jsonl(lp, [{"at": mesh.now(), "id": row["id"], "recheckAfter": stale.due_iso(row), "to": asker,
                                 "changed": sig, "sending": True} for asker, items in plan for row, _, sig in items])
    desk, lp = mesh.desk_name(), _stale_paths()["pinged"]
    for asker, items in plan:
        try:
            res = fleet_owed.send(mesh.deliver, desk, asker,
                                  stale.recheck_batch_text([(row, why) for row, why, _ in items]))
        except Exception as e:  # noqa: BLE001  the next pass tries this asker again
            res = "reopen FAILED: %s" % type(e).__name__
        failed = {"failed": True, "held": True} if "reopen FAILED" in res else {}
        stale.append_jsonl(lp, [dict({"at": mesh.now(), "id": row["id"], "recheckAfter": stale.due_iso(row),
                                      "to": asker, "changed": sig, "result": res}, **failed) for row, _, sig in items])
        out.append("held recheck %s: %s" % (", ".join(row["id"] for row, _, _ in items), res))
    return out


def _held_ledger(now):
    """(asked, told, tries) by (call, asker, recheck time): a recheck was sent; the asker was told of a change; failed
    reopens."""
    asked, told, tries = set(), set(), {}
    for x in stale.read_jsonl(_stale_paths()["pinged"]):
        if x.get("leftOut"):
            continue
        key = (x.get("id"), x.get("to"), x.get("recheckAfter"))
        asked.add(key)
        if x.get("failed"):
            tries[key] = tries.get(key, 0) + 1
            told.discard(key)
        elif x.get("changed") and (not x.get("sending") or _in_flight(x, now)):
            told.add(key)
    return asked, told, tries


def _plan_held(refresh, now):
    asked, told, tries = _held_ledger(now)
    by_asker, out, started = {}, [], time.monotonic()
    rows = [(row, asker) for row in mesh.decisions() if stale.is_open(row) for asker in mesh.not_rechecked(row, now)]
    random.shuffle(rows)  # a pin that can't be read never keeps the others waiting pass after pass
    for row, asker in rows:
        key = (row.get("id"), asker, stale.due_iso(row))
        if key not in asked or key in told or tries.get(key, 0) >= HELD_TRIES:
            continue
        if asker not in by_asker and len(by_asker) >= _wave_size():
            continue
        why = ""
        if stale.facts_changed(row, mesh.state_dir()):
            why = "facts changed"
        elif row.get("subject") and time.monotonic() - started < HELD_PIN_SECONDS:
            try:
                verdict, info = stale.check_pinned(row)
                if verdict == "unchanged":
                    refresh(row, now)
            except Exception as e:  # noqa: BLE001  one call that can't be checked never stops the others
                out.append("held recheck %s not checked: %s" % (row.get("id"), type(e).__name__))
                continue
            if verdict == "moved":
                why = "moved: " + info
        if why:
            by_asker.setdefault(asker, []).append((row, why, why))
    return sorted(by_asker.items()), out


# ---------------------------------------------------------------- role guard

# ---------------------------------------------------------------- four desks: WATCH source, task gate, learn this
#
# Spec: docs/design/four-desks.md 2.3, 2.4, 2.5 and 3.7. Every WATCH item reaches DECIDE first (Q88). An fyi DECIDE
# passes to ROUTE alone (a mesh message, never a write) and logs a decidedBy decide:probe row. A task candidate
# becomes a call for the human, and ROUTE hears of it only as `TASK ... by human:<Qn>` after a yes on that call.

WATCH_KEYS = ("sourceKind", "source", "ref", "url", "eid")
TASK_KINDS = ("task-candidate", "probe")  # call kinds whose yes forwards a TASK to ROUTE
# The middle option says what it does (it writes one note to the learn ledger and starts no lane, probe or TASK);
# shown bare as "learn only" it read like a read-only probe. Its first word "hold" is the choice; a call opened
# before the relabel still carries "learn only", whose choice "learn" settles the same way.
HOLD_OPTION = "hold: only a note is kept, nothing runs"
TASK_OPTIONS = ["yes: start a writing lane", HOLD_OPTION, "no: drop"]
NOTE_CHOICES = ("hold", "learn")
NOTE_TYPED = ("hold", "learn", "learn only", HOLD_OPTION)  # typed back, any of these names the note option
PROBE_OPTION = "probe: read-only look at %s"  # issue #118: a 4th option, only when the candidate names a repo
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}$")  # fleet_probe._TARGET
_GH_URL = re.compile(r"^https?://github\.com/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?(?:[/?#]|$)",
                     re.I)
_URL_OK = re.compile(r"^https?://[^\s\"'<>\\]+$", re.I)
_EID_OK = re.compile(r"^[A-Za-z0-9][^\s\"]{0,279}$")
_TASK_LINE = re.compile(r'^TASK-CANDIDATE\s+(\S+)\s+(\S+)\s+"(.*)"\s+(\S+)((?:\s+\S+=\S*)*)\s*$')  # #821: owner keys
OWNER_SIDECAR = os.path.join("decide", "candidate-owners.jsonl")  # issue #821: {eid, author, assignee, reviewer} rows
NOT_OURS_MODES = ("mark", "fyi", "drop")  # decisions-ui.json intakeNotOurs; anything else is mark
_MERGE_REF = re.compile(r"^(?:[^\s#]+#\d+|[A-Z][A-Z0-9_]+-\d+)$")  # #821: a PR or issue ref, or a Jira key (#945);
# candidates for one merge into one call
TASK_FORM = WC.TASK_FORM  # issue #193: the one form intake accepts (built by WC.task_candidate_line)
PR_SWEEP_FORM = "PR-SWEEP <n> pending: <key>(as=<role>,host=<host>) ... file=<snapshots.jsonl>"  # issue #206
_PR_SWEEP_LINE = re.compile(r"^PR-SWEEP\s+(\d+)\s+pending:\s+(.+?)\s+file=(\S+)\s*$")
INTAKE_FORMS = (TASK_FORM, "FYI <n> events: <eid> ...", "FYI <free text>",
                'PROBE-ASK <owner/repo> "<line>" (<who>, <clock>)', PR_SWEEP_FORM, "STALE ... / RECHECK ... (from fleet decisions stale)",
                "RECHECK R<n> <lane>: <reason> (<age>) / HOLDS-DUE <n> ... (lane holds on ROUTE, from fleet tick)")
# issue #781: fleet tick's lane holds on ROUTE (fleet_hold_recheck.py). Not calls: ROUTE answers them, so intake
# records them and does nothing else (no forward: ROUTE already has them from tick)
_HOLD_LINE = re.compile(r"^RECHECK\s+(R\d+)\s+(\S+?):\s+(.*)$")
_HOLDS_DUE_LINE = re.compile(r"^HOLDS-DUE\s+(\d+)\b\s*(.*)$")
HOLD_NOTE = "a lane hold on ROUTE, not a call: ROUTE answers it (fleet tick sent it there); nothing for DECIDE"


def _task_form_problem(line):
    """Why a line that starts like a TASK-CANDIDATE does not parse (issue #193), in words a desk can act on."""
    if line.count('"') < 2:
        return 'the quote is not in double quotes (a prose candidate? put the words inside "<quote>")'
    head = line[:line.index('"')].split()[1:]
    tail = line[line.rindex('"') + 1:].split()
    if len(head) < 2:
        return "<eid> and <ref> must both come before the quote"
    if len(head) > 2:
        return "more than <eid> <ref> before the quote (the words go inside the quote)"
    if not tail:
        return "no <url> after the quote (use - when there is none)"
    if len(tail) > 1:
        try:
            WC.parse_owner_keys(" ".join(tail[1:]))
        except ValueError as e:
            return ("more than one word after the quote (only the <url> goes there, then optional %s): %s"
                    % (WC.OWNER_FORM, e))
    return "does not match the TASK-CANDIDATE form"


def _skip(out, text, why, expected=None):
    """List a skipped line in out["skipped"] (unchanged text) and say why in out["why"] (issue #193)."""
    out["skipped"].append(text)
    hint = {"line": text, "why": why}
    if expected:
        hint["expected"] = expected
    out.setdefault("why", []).append(hint)
_FYI_LINE = re.compile(r"^FYI\s+(\d+)\s+events?:\s*(.*?)\s*$")
_FYI_TEXT = re.compile(r"^FYI\b[\s:,.-]*(\S.*)$", re.I)  # issue #135: any other FYI line (free text, `FYI WATCH: ...`)
_PROBE_ASK_LINE = re.compile(r'^PROBE-ASK\s+(\S+)\s+"(.*)"(?:\s+\(([^()]*)\))?\s*$')  # issue #86, fleet_probe_hear


def clean_watch(w):
    """The WATCH object a call may carry: WATCH_KEYS only, one-line strings, and a url only when it is http(s)."""
    if not isinstance(w, dict):
        return None
    out = {}
    for k in WATCH_KEYS:
        v = w.get(k)
        if isinstance(v, str) and v.strip() and len(v) <= 500 and "\n" not in v:
            out[k] = v.strip()
    if "url" in out and not _URL_OK.match(out["url"]):
        del out["url"]
    return out if (out.get("sourceKind") or out.get("ref")) else None


def decide_dir():
    return state_path("decide")


def _meta_path():
    return os.path.join(decide_dir(), "calls.json")


def calls_meta():
    """What is kept beside each call. An entry that is no object is left out here and left alone in the file."""
    d = _read_json(_meta_path(), {})
    return {cid: m for cid, m in d.items() if isinstance(m, dict)} if isinstance(d, dict) else {}


def _calls_lock():
    os.makedirs(decide_dir(), exist_ok=True)
    f = open(os.path.join(decide_dir(), ".calls.lock"), "a+")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    return f


def _update_meta(cid, fields, drop=()):
    lk = _calls_lock()
    try:
        kept = _read_json(_meta_path(), {})
        kept = kept if isinstance(kept, dict) else {}
        old = kept.get(cid) if isinstance(kept.get(cid), dict) else {}
        kept[cid] = dict({k: v for k, v in old.items() if k not in drop}, **fields)
        mesh._atomic_write(_meta_path(), json.dumps(kept, indent=2, sort_keys=True) + "\n")
        return dict(kept[cid])
    finally:
        lk.close()


def _clean_task(task):
    if not isinstance(task, dict) or not isinstance(task.get("eid"), str) or not _EID_OK.match(task["eid"]):
        raise ValueError("a task needs an eid (a WATCH event id, or probe:<id>)")
    t = {k: str(task[k]) for k in ("eid", "ref", "quote", "url") if task.get(k)}
    if t.get("url") and not _URL_OK.match(t["url"]):
        del t["url"]
    return t


def register_call(cid, kind, watch=None, task=None, **extra):
    """Record DECIDE's own metadata for call `cid` in $FLEET_STATE/decide/calls.json and return the stored row.

    kind: task-candidate (a WATCH TASK-CANDIDATE, opened by intake()), probe (a "found X, start a lane?" call opened by
    fleet_probe) or ask (a WATCH ask, for its badge only). watch: {sourceKind, source, ref, url, eid}. task (task kinds
    only): {eid, ref, quote, url}, what a yes forwards to ROUTE. extra keys (target, probeId, ...) are stored as-is."""
    if not cid or not re.match(r"^Q\d+$", str(cid)):
        raise ValueError("register_call needs a call id like Q12, got %r" % (cid,))
    if kind not in TASK_KINDS + ("ask",):
        raise ValueError("kind must be one of %s" % ", ".join(TASK_KINDS + ("ask",)))
    fields = dict(extra)
    fields["kind"] = kind
    w = clean_watch(watch)
    if w:
        fields["watch"] = w
    if task is not None:
        fields["task"] = _clean_task(task)
    elif kind in TASK_KINDS and not (calls_meta().get(cid) or {}).get("task"):
        raise ValueError("a %s call needs task {eid, ref, quote, url}" % kind)
    return _update_meta(cid, fields)


def watch_of(cid, call=None, meta=None):
    """The WATCH object for a call: the decisions.jsonl row's own `watch`, else DECIDE's sidecar entry."""
    w = (call or {}).get("watch")
    if w:
        return w
    m = (meta if meta is not None else calls_meta()).get(cid) or {}
    return clean_watch(m.get("watch"))


def watch_event(eid):
    """The latest watch/events.jsonl row with this eid, or None."""
    hit = None
    for rec in mesh._parse_lines(state_path(os.path.join("watch", "events.jsonl"))):
        if rec.get("eid") == eid:
            hit = rec
    return hit


def choice_of(answer, options, kind):
    """Which option an answer is: the option's first word ("yes", "no", "nuke", "hold", "learn") when it was picked or typed
    back exactly; "own" / "refuse" otherwise. An own answer that merely contains yes is never a yes."""
    if kind == "refuse":
        return "refuse"
    if kind not in ("pick", "desk"):
        return "own"
    a = (answer or "").strip()
    for o in options:  # issue #59: letters are fixed at open, so a bare letter names its option
        if o.get("letter") and re.match(r"^\(?%s\)?$" % re.escape(o["letter"]), a, re.I):
            return mesh._norm(o["text"]).split(" ")[0]
    m = re.match(r"^\(?([a-z])\)?\s*:\s*(.+)$", a, re.I)
    body = mesh._norm(m.group(2) if m else a)
    for o in options:
        t = mesh._norm(o["text"])
        if body and (body == t or body == t.split(" ")[0]):
            return t.split(" ")[0]
    if body in set(mesh._norm(x) for x in NOTE_TYPED):  # an old call's "learn only" and a new call's hold are one
        for o in options:
            w = mesh._norm(o["text"]).split(" ")[0]
            if w in NOTE_CHOICES:
                return w
    return "own"


def repo_of(ref, url):
    """The owner/repo a task candidate names (its ref, else a github.com url), or None. Only a repo can be probed."""
    base = re.sub(r"#\d+$", "", ref or "")  # owner/repo#12 names owner/repo
    if base and _REPO.match(base) and ".." not in base:
        return base
    m = _GH_URL.match(url or "")
    if m and ".." not in m.group(2):
        return "%s/%s" % (m.group(1), m.group(2))
    return None


def _start_probe(cid, tmeta):
    """A "probe" pick on a task candidate (issue #118): queue the read-only probe through fleet_probe.start, which
    writes the probes.jsonl row `fleet launch --role probe` checks and sends ROUTE the one PROBE-REQUEST. No TASK."""
    target = tmeta.get("target")
    if not target:
        return {}, ["probe picked but call %s names no repo; nothing started" % cid]
    t = tmeta.get("task") or {}
    try:
        import fleet_probe
        pid, res = fleet_probe.start(target, what='asked at %s: "%s"' % (cid, t.get("quote") or ""), eid=t.get("eid"))
    except (ImportError, ValueError, PermissionError) as e:
        return {}, ["probe for %s not started: %s" % (target, e)]
    first = (res or "").split("\n")[0]
    notes = [] if first.startswith("PROBE-REQUEST") else [first[:200]]  # BUSY / NUKED: no new row, no new request
    return {"probeId": pid, "probeResult": first[:200]}, notes


LANES_HINT = ("Lanes: one lane per independent item in this task (each bug, ticket or PR). Bundle items into one lane"
              " only when they share files or must land in order, and say why with --bundle-reason (the launcher refuses"
              " a multi-ref lane without one). (issues #139, #152)")


def _items_line(t):
    """issue #152: line 2 of a TASK opens with the item count, so a 6-item TASK visibly expects 6 or more lanes."""
    try:
        import fleet_items
        items = fleet_items.refs(" ".join(str(t.get(k) or "") for k in ("ref", "quote", "url")))
    except ImportError:
        items = []
    if not items:
        return "Items: 1 (no issue or PR refs found; count the independent items yourself): expect a lane per item."
    n = len(items)
    return "Items: %d (%s): expect %d lane%s or more, one per item; split any item rated above 5 into sub-lanes." % (
        n, ", ".join(items), n, "" if n == 1 else "s")


def _task_text(cid, t):
    return 'TASK %s %s "%s" %s by human:%s\n%s %s' % (t["eid"], t.get("ref") or "-",
                                                      (t.get("quote") or "").replace('"', "'"), t.get("url") or "-",
                                                      cid, _items_line(t), LANES_HINT)


def _tasks_text(cid, tmeta):
    """Issue #821: what a yes forwards: one TASK line per eid (the call's own, then each merged candidate's), then
    the items line and the lanes hint once, so one PR's state updates read as one item."""
    tasks = [tmeta["task"]] + [t for t in tmeta.get("mergedTasks") or [] if isinstance(t, dict) and t.get("eid")]
    if len(tasks) == 1:
        return _task_text(cid, tasks[0])
    lines = ['TASK %s %s "%s" %s by human:%s' % (t["eid"], t.get("ref") or "-", (t.get("quote") or "").replace('"', "'"),
                                                t.get("url") or "-", cid) for t in tasks]
    return "%s\n%s %s" % ("\n".join(lines), _items_line(tasks[0]), LANES_HINT)


def picked_fix(answer, options, kind):
    """Issue #144: the solution number a `fix N: ...` pick names (by letter or text), or None."""
    if kind not in ("pick", "desk"):
        return None
    a = (answer or "").strip()
    hit = None
    for o in options:
        if o.get("letter") and re.match(r"^\(?%s\)?$" % re.escape(o["letter"]), a, re.I):
            hit = o
            break
    if hit is None:
        m = re.match(r"^\(?([a-z])\)?\s*:\s*(.+)$", a, re.I)
        body = mesh._norm(m.group(2) if m else a)
        for o in options:
            t = mesh._norm(o["text"])
            if body and (body == t or body == " ".join(t.split(" ")[:2])):
                hit = o
                break
    m = re.match(r"^fix (\d+)\b", mesh._norm((hit or {}).get("text") or ""))
    return int(m.group(1)) if m else None


def _solution_task(cid, tmeta, n):
    """The TASK a solution pick forwards: solution n's fix, with the problem it fixes, as the quote."""
    sols = tmeta.get("solutions") or []
    if not (1 <= n <= len(sols)):
        return None
    t = dict(tmeta.get("task") or {})
    fix = sols[n - 1].get("fix") or ""
    prob = tmeta.get("problem") or ""
    t["quote"] = ("fix %d for %s: %s" % (n, prob, fix)) if prob else ("fix %d: %s" % (n, fix))
    return t


def _as_answered(cid, tmeta, choice, fix=None):
    """(tmeta whose task text is the one the human answered, None), or (None, why it can't be told). The sidecar keeps
    the text the call opened with, while revise() rewrites only the call, so read the call as of the answered rev."""
    row = mesh.get_decision(cid) or _goal_item(cid)
    if not row:
        return None, "its call can't be read"
    rv = mesh._revisions()
    then = rv.as_of_rev(row, row.get("answeredRev"))
    want = "fix %d" % fix if fix else "yes"

    def picked(options):
        texts = [(o.get("text") if isinstance(o, dict) else str(o)) or "" for o in options or []]
        return [t.split() for t in texts if re.match(re.escape(want) + r"\b", t.strip(), re.I)]
    if picked(rv.original(row, "options")) != picked(then.get("options")):
        return None, "the option picked was reworded after the call opened"
    first, q = rv.original(row, "question") or "", then.get("question") or ""
    if q == first:
        return tmeta, None
    why = "the call was reworded and the task text can't be told apart from the rest of the question"
    quote = str((tmeta.get("task") or {}).get("quote") or "")
    tail = '"%s"' % quote
    if tmeta.get("kind") != "task-candidate" or not quote or not first.endswith(tail):
        return None, why
    head = first[:-len(tail) + 1]  # up to and with the opening quote
    if not row.get("answeredRev") and any(e.get("source") != "intake" for e in row.get("revisions") or []):
        return None, "the call was reworded and which version was answered isn't recorded"
    upto = rv.answered_rev(row.get("answeredRev"), row)
    also = ""  # what _merge_into_open_call appended; those texts are in mergedTasks already
    for e in row.get("revisions") or []:
        old, new = (e.get("old") or {}).get("question"), (e.get("new") or {}).get("question")
        if e.get("source") == "intake" and old and new and new.startswith(old) and e.get("rev", 0) <= upto:
            also += new[len(old):]
    end = '"' + also
    if not (q.startswith(head) and q.endswith(end) and len(q) > len(head) + len(end)):
        return None, why
    text = q[len(head):-len(end)]
    if text == quote:
        return tmeta, None
    text = " ".join(x.strip() for x in text.splitlines() if x.strip())  # one TASK line per task
    return dict(tmeta, task=dict(tmeta["task"], quote=text)), None


# Changes to an answer are decided once per call: under the lock that saves an answer, as its TASK is written.
_SETTLED_FIELDS = ("forwardedAt", "forwardResult", "followAmendments", "amendmentsSent", "held", "choice", "fix", "lid",
                   "settledHow")


def _answer_key(cid, row):
    """Names one answer of a call. A change keeps it; a reopen and a new answer give another."""
    return "%s:%s:%s" % ((cid,) + tuple(mesh.answer_generation(row or {})))


def _settled(cid, m, row):
    """Was the answer the call holds now settled already? An earlier answer's mark says nothing about this one."""
    if not m.get("settledAt"):
        return False
    if m.get("settledFor"):
        return m["settledFor"] == _answer_key(cid, row)
    history = (row or {}).get("earlierAnswers")  # settled before settledFor was kept
    last = history[-1] if isinstance(history, list) and history and isinstance(history[-1], dict) else {}
    settled, *later = (mesh._stale().parse_iso(x) for x in
                       (m["settledAt"], last.get("reopenedAt"), (row or {}).get("answeredAt")))
    return not (settled and any(at and at > settled for at in later))


def _mark_settled(cid, key, fields):
    """Record what was done with this answer, without what an earlier one left behind. `tasksWent` stays: the TASKs
    (their eids) that went for each answer, by its key ("" when an older kit didn't note whose)."""
    m = calls_meta().get(cid) or {}
    old = m.get("settledAt") and m.get("settledFor") != key
    went = dict(m["tasksWent"]) if isinstance(m.get("tasksWent"), dict) else {}
    if old and m.get("forwardedAt"):
        went.setdefault(str(m.get("settledFor") or ""), _task_eids(m))
    if fields.get("forwardedAt"):
        went[key] = _task_eids(m)
    if went:
        fields = dict(fields, tasksWent=went)
    return _update_meta(cid, dict(fields, settledAt=mesh.now(), settledFor=key), drop=_SETTLED_FIELDS if old else ())


def _tell_held(cid, why, key=None):
    """One line to DECIDE when a yes forwards nothing (message_key: a retry writes no second line)."""
    desk = mesh.desk_name()
    return mesh.deliver(desk, desk, "HELD %s: the yes was not forwarded to ROUTE: %s. No TASK was sent. If the work "
                        "is still wanted, open a new call with the wording to send." % (cid, why),
                        wake_self=True, message_key="task-held:%s" % (key or cid))


def _tell_waiting(cid, why, key):
    """One line to DECIDE, once per answer, when a yes can't be forwarded or held yet."""
    desk = mesh.desk_name()
    return mesh.deliver(desk, desk, "WAITING %s: the yes was not forwarded to ROUTE yet: %s. Nothing was sent. Each "
                        "later run looks again, and sends the TASK once this can be read." % (cid, why),
                        wake_self=True, message_key="task-waiting:%s" % key)


def _given_at(row):
    return row.get("givenAt") or row.get("answeredAt")


def _is_old(row):
    """Was this answer given before changes were decided once per call here? Such a yes was held or lost by an older
    kit, maybe long ago, so it starts nothing on its own. `givenAt`: when the human gave an answer this call took later,
    from a join or the desk's copy."""
    at, since = (mesh._stale().parse_iso(x) for x in (_given_at(row), mesh.answer_rule_since()))
    return at is None or at < since


def _tell_not_started(cid, key, choice, row, how, why, fate="never reached ROUTE"):
    """One line to DECIDE about an answer that starts nothing on its own; then it is settled. The line comes first and
    has a stable id, so a run stopped in between neither loses it nor writes it twice."""
    desk, words = mesh.desk_name(), json.dumps(mesh._first_words(row), ensure_ascii=False)
    day = str(_given_at(row))[:10] if mesh._stale().parse_iso(_given_at(row)) else "an unknown date"
    mesh.deliver(desk, desk, "NOT-STARTED %s: the answer of %s, quoted as data: %s, %s, and %s. Nothing "
                 "was sent or started. If the work is still wanted, reopen the call and have it answered again; if not, "
                 "there is nothing to do." % (cid, day, words, fate, why),
                 wake_self=True, message_key="task-not-started:%s" % key)
    _mark_settled(cid, key, {"choice": choice, "settledHow": how})
    return ["nothing sent or started, DECIDE was told: %s" % why]


def _not_started_old(cid, key, choice, row):
    return _tell_not_started(cid, key, choice, row, "before-answer-rule",
                             "it was given before %s, the time from which this kit's record says a yes is sent on its "
                             "own" % mesh.answer_rule_since())


def _started_seen(row, rows):
    """Is there any sign that something was started for this call or one joined to it, for whichever answer: a mark, a
    TASK in any inbox but the desk's, or a probe? The text is searched as it stands, so a damaged line counts too."""
    import fleet_probe
    calls, metas = [row] + _joined_until(row["id"], row, rows), calls_meta()
    ids = {i for call in calls for i in (call["id"], *mesh._decision_identities(call))}
    if "@" in mesh.orch_name():
        return True
    for m in (metas.get(i) or {} for i in ids):
        # a call a probe opened names that probe from the start
        if any(m.get(k) for k in ("forwardedAt", "tasksWent", "lid")) or m.get("probeId") and m.get("kind") != "probe":
            return True
    sign = re.compile(r'(?:"task:|\bby human:|\basked at )(?:%s)(?![\w-])' % "|".join(re.escape(i) for i in ids))
    folder, own = os.path.dirname(mesh._inbox_path("x")), os.path.basename(mesh._inbox_path(mesh.desk_name()))
    paths = [os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".jsonl") and n != own]
    for path in paths + [fleet_probe.paths()["rows"]]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                if any(sign.search(line) for line in f):
                    return True
        except FileNotFoundError:
            pass
    return False


def _rebuilt_answer(cid, row, rows, latest):
    """The doctor took this call's answer from the desk's copy, so no log line has its time. Is the call's newest line
    a signed answer in the same words, given since the call was last reopened, and was nothing started for the call?
    Enough to tell DECIDE of it, never to act. `latest`: each id's newest answer line."""
    line, stale = latest.get(cid) or {}, mesh._stale()
    rebuilt = row.get("via") == "doctor" or (not row.get("via") and row.get("origin") == "desk" and row.get("migratedAt"))
    if (not rebuilt or line.get("amend") or line.get("retry") or not mesh.answer_signed(line)
            or not _same_words(line.get("verbatim"), row["answer"])):
        return False
    at = stale.parse_iso(line.get("at"))
    for other in set(mesh._decision_identities(row)) - {cid}:  # a newer line may stand under an id it had before
        if other in latest:
            then = stale.parse_iso(latest[other].get("at"))
            if not at or not then or then >= at:
                return False
    earlier = row.get("earlierAnswers")
    if earlier:
        last = earlier[-1] if isinstance(earlier, list) and isinstance(earlier[-1], dict) else {}
        since = stale.parse_iso(last.get("reopenedAt"))
        if not at or not since or at < since:
            return False
    return not _started_seen(row, rows)


def _settle_rebuilt(cid, key, row, options):
    """An answer _rebuilt_answer knows: DECIDE is told once, or nothing for a no. It never starts anything."""
    choice = choice_of(row["answer"], options, row.get("answerKind") or "desk")
    if choice == "no":  # it asked for nothing
        _mark_settled(cid, key, {"choice": choice, "settledHow": "rebuilt"})
        return ["%s was answered no" % cid]
    return _tell_not_started(cid, key, choice, row, "rebuilt", "the call's saved copy was repaired from the desk's since, "
                             "which starts nothing on its own", fate="is on record as the human's")


def _tell_unread_lines():
    """One line to DECIDE per line of the decisions log that can't be read, once: a change to an answer may be on it.
    It holds nothing here; _verdict holds the TASKs of the calls such a line names."""
    try:
        log = mesh.answer_log()
        if not log.unread:
            return
        path = os.path.join(decide_dir(), "log-damage-told.json")
        told = _read_json(path, [])
        told, seen, new = [x for x in told if isinstance(x, str)] if isinstance(told, list) else [], {}, []
        for position, raw, number, ids in log.unread:
            digest = hashlib.sha256(raw).hexdigest()
            seen[digest] = seen.get(digest, 0) + 1  # by its bytes, not its number, which a repair above it moves
            key = "%s:%d" % (digest[:32], seen[digest])
            if key not in told:
                new.append((key, position, number, ids))
        times = [line.get("at") if isinstance(line.get("at"), str) else None for line in log.rows]
        desk = mesh.desk_name()
        for n, (key, position, number, ids) in enumerate(new, 1):
            before = next((x for x in reversed(times[:position]) if x), None)
            after = next((x for x in times[position:] if x), None)
            when = ("between %s and %s" % (before, after) if before and after else "after %s" % before if before else
                    "before %s" % after if after else "at an unknown time")
            named = " It names %s." % " ".join(sorted(ids)) if ids else ""
            mesh.deliver(desk, desk, "LOG-DAMAGED: line %d of the decisions log, written %s, can't be read.%s Check "
                         "whether an answer was changed then." % (number, when, named),
                         wake_self=n == len(new), message_key="log-damaged:%s" % key)
            told.append(key)
            mesh._atomic_write(path, json.dumps(told) + "\n")
    except OSError as exc:  # the next run tries again
        mesh.log("decisions-ui: DECIDE not told of damage in the decisions log: %s" % exc)


def _task_written(cid, key, row):
    """Is this answer's TASK in ROUTE's inbox already? A run can stop between writing it and marking it sent."""
    to = mesh.orch_name()
    if "@" in to:
        import fleet_relay
        lane, fleet, label = fleet_relay.parse_address(to)
        with fleet_relay.on_relay(fleet_relay.pick_relay(fleet, label, lane)):
            sent = mesh.relay_message_id("task:" + key, to)
            return any(isinstance(item, dict) and item.get("id") == sent for _, item in fleet_relay.read_items())
    given = mesh._stale().parse_iso(row.get("answeredAt"))
    senders = (mesh.desk_name(), "DECIDE", "DECISIONS")
    for line in mesh._decision_inbox_rows(mesh.live_name(to, sure=True)):
        mid, text = line.get("id"), line.get("text")
        if mid == "task:" + key:
            return True
        if (isinstance(mid, str) and mid.startswith("task:")) or not isinstance(text, str) or not text.startswith("TASK "):
            continue
        at = mesh._stale().parse_iso(line.get("at"))  # written before TASK lines had an answer's key
        if (line.get("from") in senders and given and at and at >= given
                and re.search(r"^TASK .* by human:%s$" % re.escape(cid), text, re.M)):
            return True
    return False


def _change_signed(line, row):
    """The answer path's own check, on one change. The desk's own caller label counts under any desk name: the desk may
    have been renamed since. A change to a reported answer is a report too, never a typed yes: the caller label it was
    saved with says who made it. What it can't read isn't signed."""
    stored = row.get("answerAmendment")
    held = line
    if isinstance(stored, dict) and stored.get("amendmentId") == line.get("amendmentId") is not None:
        if stored.get("amended") != line.get("amended"):
            return False
        held = stored
    try:
        if not isinstance(line.get("amended"), str):
            return False
        caller = line.get("caller")
        known = caller in mesh.DECIDE_CALLERS or (mesh.is_elsewhere(line) and isinstance(caller, str) and caller != "")
        return bool((known and held.get("caller") == caller)
                    or mesh.answer_signed(line, dict(row, answerAmendment=held)))
    except Exception:
        return False


def _changes_to(row, rows, log, among=None, until=None):
    """Every change to the answer `row` holds, saved on it or on a call that shares it: (change, is it signed). `until`:
    when that answer ended, for one the call no longer holds."""
    pairs = mesh.shared_answers(row, rows, among and among.values())
    pairs[0] = (row, until)
    if among is not None and row.get("id") not in among:
        pairs = pairs[1:]
    out = [(line, _change_signed(line, then)) for then, until in pairs
           for line in mesh.answer_changes(then, until, log)]
    shared = row.get("sharedAnswer")
    if isinstance(shared, str):  # a change whose own call can't be read any more is still in the log
        seen = [line for line, _ in out]
        out += [(line, _change_signed(line, {})) for line in log.amendments
                if line.get("sharedAnswer") == shared and line not in seen]
    return out


def _changed_calls(rows, log):
    """By id, the calls with any change saved on them or in the log: a run doesn't compare every call with every other."""
    named = {line["id"] for line in log.amendments if isinstance(line.get("id"), str)}

    def changed(row):
        history = row.get("earlierAnswers")
        return (row.get("answerAmendment") is not None or not named.isdisjoint(mesh._decision_identities(row))
                or any(" | amended: " in str(old.get("answer")) for old in (history if isinstance(history, list) else [])
                       if isinstance(old, dict)))
    return {row.get("id"): row for row in rows if changed(row)}


def _task_list(m):
    """The TASKs of a call's saved entry that can be read."""
    more = m.get("mergedTasks")
    return [t for t in [m.get("task")] + (more if isinstance(more, list) else []) if isinstance(t, dict)]


def _task_eids(m):
    return [str(t["eid"]) for t in _task_list(m) if t.get("eid")]


def _went(cid, m, then):
    """The eids of the TASK that went for this answer, or None when none did."""
    noted, key = m.get("tasksWent"), _answer_key(cid, then)
    if isinstance(noted, dict) and isinstance(noted.get(key), list):
        return [str(eid) for eid in noted[key]]
    if (m.get("forwardedAt") and _settled(cid, m, then)) or _task_written(cid, key, then):
        return _task_eids(m)
    return None


def _odd_call(cid, row, exc):
    """A call whose saved details have a type no code expects stops only itself, and is said out loud."""
    mesh.log("decisions-ui task %s can't be read: %s: %s" % (cid, type(exc).__name__, exc))
    try:
        if not _settled(cid, calls_meta().get(cid) or {}, row) and _look(cid, _answer_key(cid, row))[0] == "send":
            _tell_waiting(cid, "it could not be handled (%s: %s)" % (type(exc).__name__, exc), _answer_key(cid, row))
    except Exception as again:
        mesh.log("decisions-ui task %s: DECIDE not told: %s" % (cid, type(again).__name__))
    return {"id": cid, "forwarded": False, "result": None,
            "notes": ["%s could not be handled, the next run tries again: %s: %s" % (cid, type(exc).__name__, exc)]}


def _verdict(cid, key, row, rows, damaged):
    """Under the store lock: what may happen with this answer's TASK. ("send" | "sent" | "changed" | "wait" | "gone",
    why). "gone": the call no longer holds this answer."""
    unread = mesh.damaged_decision_ids(damaged)
    if row is None:
        return ("wait", "its line in the decisions store can't be read") if cid in unread else ("send", None)
    if row.get("status") != "answered" or _answer_key(cid, row) != key:
        return "gone", "the call was reopened or answered again"
    if _task_written(cid, key, row):
        return "sent", None
    try:
        log = mesh.answer_log()
    except OSError as exc:
        return "wait", "the decisions log can't be read (%s)" % type(exc).__name__
    try:
        changes = _changes_to(row, rows, log)
        if changes:
            return "changed", ("the answer was amended before the TASK went, and an amendment can withdraw a yes"
                               + ("" if any(signed for _, signed in changes) else " (this one isn't signed)"))
        for then, _ in mesh.shared_answers(row, rows):
            number = mesh.newer_answer_damage(then, log)
            if number is not None:
                return "wait", ("line %s of the decisions log can't be read and may change the answer to %s"
                                % (number, then["id"]))
    except mesh.UnverifiedDecisionAnswer as exc:
        return "wait", str(exc)
    links = [row.get("joinedAnswerOf")] + list(row.get("joinedWith") or [])
    lost = sorted(x for x in links if isinstance(x, str) and x in unread)
    if lost:
        return "wait", "the line of %s, which shares its answer, can't be read in the decisions store" % " ".join(lost)
    return "send", None


def _look(cid, key):
    """_verdict on its own, for an answer that forwards no TASK."""
    return mesh._with_decisions(lambda rows, damaged: _verdict(cid, key, mesh._find_row(rows, cid), rows, damaged),
                                write=False, with_damage=True)


def _send_task(cid, key, text):
    """Decide and write the TASK line in one hold of the store lock: no change is saved in between. Everything that
    wakes ROUTE runs after it. Returns (verdict, why, deliver result)."""
    found, res = _write_decided(
        lambda rows, damaged: _verdict(cid, key, mesh._find_row(rows, cid), rows, damaged),
        mesh.orch_name(), text, "task:" + key)
    return found[0], found[1], res if found[0] in ("send", "sent") else None


def _relayed_text(to, text, message_key):
    """An inbox keeps the first line for a key, but the relay refuses a second text for one: give it the text it has.
    Joined calls share a key, each with its own name in the text, and a line made again may say the call's new state."""
    if "@" not in to:
        return text
    import fleet_relay
    lane, fleet, label = fleet_relay.parse_address(to)
    with fleet_relay.on_relay(fleet_relay.pick_relay(fleet, label, lane)):
        sent = mesh.relay_message_id(message_key, to)
        return next((item["text"] for _, item in fleet_relay.read_items() if isinstance(item, dict)
                     and item.get("id") == sent and isinstance(item.get("text"), str)), text)


def _deliver_once(to, text, message_key, **how):
    """Deliver one line once per key, also through the relay, where mesh.deliver alone doesn't look at the key."""
    if "@" in to:
        return _write_decided(lambda rows, damaged: ("send", None), to, text, message_key, **how)[1]
    return mesh.deliver(mesh.desk_name(), to, text, message_key=message_key, **how)


def _write_decided(decide, to, text, message_key, **how):
    """Write one line to `to` only if decide(rows, damaged) says "send" in the same hold of the store lock ("sent": it
    is there already, only its wake is owed). Returns (what decide said, deliver result)."""
    found = []

    def commit(write_inbox):
        def go(rows, damaged):
            found[:] = decide(rows, damaged)
            if found[0] == "send":
                write_inbox()
            return found[0] in ("send", "sent")
        return mesh._with_decisions(go, write=False, with_damage=True)

    def commit_relay(enqueue):  # a lane on another fleet: the relay outbox is its inbox here
        got = []
        commit(lambda: got.append(enqueue()))
        return got[0] if got else "queued (already in the relay outbox)"
    res = mesh.deliver(mesh.desk_name(), to, _relayed_text(to, text, message_key), message_key=message_key,
                       steps={"commit_inbox": commit, "commit_relay": commit_relay}, **how)
    return found, res


def _not_sent(cid, key, choice, verdict, why, row):
    """Say why an answer forwarded nothing. A changed answer is settled; anything else is looked at again."""
    if verdict == "changed":
        words = mesh.answer_words(row, mesh.answer_log())
        if choice in ("yes", "fix") or choice_of(words, build_options(row.get("options") or []), "desk") in ("yes", "fix"):
            _tell_held(cid, why, key)
        _mark_settled(cid, key, {"choice": "amended"})
        return ["answer amended: no task forwarded"]
    if verdict == "wait" and choice in ("yes", "fix", "probe") and _is_old(row):
        return _not_started_old(cid, key, choice, row)
    if verdict == "wait" and choice in ("yes", "fix"):
        _tell_waiting(cid, why, key)
    return ["nothing forwarded yet: %s" % why]


def _changes_told(changes):
    """One entry per change, though each joined call has its own copy: (id, the ids of its copies, line, signed). A
    signed copy is the one whose words count."""
    groups, seen, first = {}, {}, {}
    for line, signed in changes:
        origin = (line.get("id"), mesh.change_origin(line))
        if origin in first:  # the copy recovery made of an older line
            groups[first[origin]].append((line, signed))
            continue
        text = json.dumps(line.get("amended", line.get("verbatim")), sort_keys=True)
        cid = line.get("changeId")
        if not isinstance(cid, str):  # older copies share only their words: the nth such change on each call
            n = seen[(line.get("id"), text)] = seen.get((line.get("id"), text), 0) + 1
            cid = n
        first[origin] = (cid, text)
        groups.setdefault((cid, text), []).append((line, signed))
    out = []
    for copies in groups.values():
        line, signed = next((c for c in copies if c[1]), copies[0])
        ids = [c[0]["amendmentId"] for c in copies if isinstance(c[0].get("amendmentId"), str)]
        one = next((x for x in (line.get("changeId"), line.get("amendmentId")) if isinstance(x, str)), None)
        if not signed or one is None:
            one = "unsigned:" + mesh.change_origin(line)[:32]
        out.append((one, ids, line, signed))
    return out


def _follow_amendments():
    """Under the pick lock: a task call whose answer changed after its TASK went. A signed change reaches ROUTE as the
    human's words, once per TASK; DECIDE hears of any other, once. One changed before its TASK is held. Calls forwarded
    before followAmendments was recorded are left alone. A new answer after a TASK that sends none is told here too."""
    metas = {cid: m for cid, m in calls_meta().items() if m.get("kind") in TASK_KINDS}
    if not metas:
        return []
    out, rows = [], mesh.decisions()
    calls, changed = {d.get("id"): d for d in reversed(rows)}, []
    for cid, m in sorted(metas.items(), key=lambda kv: _idnum(kv[0])):
        row = calls.get(cid)
        if not row:
            continue
        try:
            if not _follow_earlier(cid, m, row, rows, changed, out):
                continue
            if row.get("status") == "answered":
                _follow_one(cid, m, row, rows, changed, out)
            _follow_new_answer(cid, row, rows, changed, out)
        except OSError:
            raise
        except Exception as exc:
            out.append(_odd_call(cid, row, exc))
    return out


_SINCE = {"open": "The call is open again.",
          "answered": "The call was opened and answered again since; that answer is handled on its own."}


def _follow_earlier(cid, m, row, rows, changed, out):
    """Follow the answer whose TASK went when the call no longer holds it: ROUTE may still be working on that TASK. Run
    before anything is marked for the next answer, which drops what is known of this one. Once ROUTE or DECIDE was told
    of a newer answer, that one counts. False: not told yet, so the next answer waits for the next run."""
    if not (m.get("followAmendments") and m.get("forwardedAt")):
        return True
    given = mesh.given_answers(row)
    at = next((n for n in reversed(range(len(given))) if _settled(cid, m, given[n][0])), None)
    if at is None or given[at][1] is None:  # none, or the one the call still holds
        return True
    then, until = given[at]
    note = calls_meta().get(cid, {}).get("newAnswer")
    if isinstance(note, dict) and note.get("told") and any(_answer_key(cid, x) == note.get("key") for x, _ in given[at + 1:]):
        return True
    return _follow_one(cid, m, then, rows, changed, out, until, _SINCE.get(row.get("status"), "The call is closed now."))


def _follow_one(cid, m, row, rows, changed, out, until=None, again=""):
    """_follow_amendments for one call. `changed` keeps _changed_calls once it was needed. `again`: what became of the
    call since `until`, when `row` is an answer it no longer holds. Returns False when a line could not be written."""
    key = _answer_key(cid, row)
    settled = _settled(cid, m, row)
    if settled and not (m.get("followAmendments") and m.get("forwardedAt")):
        return True
    try:
        if not settled:
            verdict, why = _look(cid, key)
            if verdict == "changed":
                choice = choice_of(mesh._first_words(row), build_options(row.get("options") or []), "desk")
                out.append({"id": cid, "forwarded": False, "result": None,
                            "notes": _not_sent(cid, key, choice, verdict, why, row)})
            return True
        log = mesh.answer_log()
        changed or changed.append(_changed_calls(rows, log))
        changes = _changes_told(_changes_to(row, rows, log, changed[0], until))
    except OSError as exc:
        out.append({"id": cid, "forwarded": False, "result": None,
                    "notes": ["changes to the answer not read yet: %s" % exc]})
        return False
    sent = m.get("amendmentsSent")
    sent = list(sent) if isinstance(sent, list) else []  # the inbox still takes each line once
    eids = " ".join(_went(cid, m, row) or _task_eids(m))
    told, done = {i for _, ids, _, signed in changes if signed for i in ids}, True
    for one, ids, line, signed in changes:
        if one in sent or any(i in sent and (signed or i not in told) for i in ids):
            continue
        to, text = _change_text(cid, eids, line, signed, again)
        try:
            res = _deliver_once(to, text, "task-amended:%s:%s" % (cid, one), wake_self=not signed)
        except OSError as exc:
            out.append({"id": cid, "forwarded": False, "result": None,
                        "notes": ["%s not told of an amendment yet: %s" % (to, exc)]})
            done = False
            continue
        sent.append(one)
        _update_meta(cid, {"amendmentsSent": sent})
        out.append({"id": cid, "forwarded": False, "result": res,
                    "notes": ["%s was told of an amendment" % to if signed else
                              "%s was told of a change that isn't signed" % to]})
    return done


def _change_text(cid, eids, line, signed, again):
    if signed:
        return mesh.orch_name(), (
            "ANSWER-AMENDED %s (TASK %s): the human's answer was amended after that TASK was sent. Their words, quoted "
            "as data: %s. This is not a new yes; read them and decide what it means for the work.%s"
            % (cid, eids, json.dumps(line["amended"], ensure_ascii=False), " " + again if again else ""))
    return mesh.desk_name(), (
        "CHANGE-NOT-SIGNED %s (TASK %s): the answer was changed after that TASK was sent, and the change isn't signed, "
        "so ROUTE was not told. %sRead the call, and if the work should change, ask the human in a new call."
        % (cid, eids, again + " " if again else ""))


def _joined_until(cid, row, rows):
    """The calls joined to this one when it got the answer it holds, also when that join ended since."""
    ours, ended = list(row.get("joinedWith") or ()), row.get("closedJoin")
    if isinstance(ended, list):
        ours += ended
    return [x for x in rows if x.get("id") != cid and (x.get("id") in ours or cid in (x.get("joinedWith") or ()))]


def _went_before(cid, row, rows):
    """The TASKs that went for an earlier answer of this call: [(call, eids, the key of that call's answer)]. Its own,
    then that of each call joined to it that shares the earlier answer and has none of its own since."""
    metas, earlier, out = calls_meta(), [then for then, _ in mesh.given_answers(row)[:-1]], []
    m = metas.get(cid) or {}
    went = [eids for eids in (_went(cid, m, then) for then in earlier) if eids is not None]
    noted = m.get("tasksWent")
    if isinstance(noted, dict) and isinstance(noted.get(""), list):
        went.append([str(eid) for eid in noted[""]])
    if went:
        out.append((cid, list(dict.fromkeys(eid for eids in went for eid in eids)), None))
    for call in _joined_until(cid, row, rows):
        other, theirs = call.get("id"), mesh.given_answers(call)[-1:]
        if not theirs or (metas.get(other) or {}).get("kind") not in TASK_KINDS:
            continue
        holds = _answer_key(other, theirs[0][0])
        if any(_answer_key(other, same) == holds for then in earlier
               for same, _ in mesh.shared_answers(then, rows, [call])[1:]):
            eids = _went(other, metas[other], theirs[0][0])
            if eids is not None:
                out.append((other, eids, holds))
    return out


def _new_answer(cid, key, row, rows, damaged):
    """Under the store lock: what a call's new answer means for a TASK that went for an earlier one. (verdict, why,
    words, is it a yes). "route": ROUTE is told, "desk": it isn't signed, or that can't be told, "wait": a change to it may
    be on a line that can't be read, "later": its log line isn't written yet, "none": nothing to say (it sent its own
    TASK, may still send it, or DECIDE was told why it didn't), "gone": the call no longer holds it."""
    if row is None or row.get("status") not in ("answered", "answered-elsewhere") or _answer_key(cid, row) != key:
        return "gone", None, None, False
    m, elsewhere = calls_meta().get(cid) or {}, row["status"] == "answered-elsewhere"
    if not elsewhere and _went(cid, m, row) is not None:
        return "none", None, None, False
    words, yes = mesh._first_words(row), False
    if not elsewhere:
        options, kind = build_options(row.get("options") or []), row.get("answerKind") or "desk"
        yes = choice_of(words, options, kind) in ("yes", "fix")
    if any(mesh._stale().parse_iso(x) is None for x in (_given_at(row), row.get("answeredAt"))):
        # a yes with such a date is held, and DECIDE was told so
        return "none" if yes else "desk", "when it was given can't be read", words, yes
    try:
        log = mesh.answer_log()
        changes = _changes_to(row, rows, log)
        number = None if elsewhere else mesh.newer_answer_damage(row, log)  # its line may be missing
    except OSError as exc:
        return "wait", "the decisions log can't be read (%s)" % type(exc).__name__, words, yes
    except mesh.UnverifiedDecisionAnswer as exc:
        return "wait", str(exc), words, yes
    if number is not None:
        return "wait", "line %s of the decisions log can't be read and may change it" % number, words, yes
    if elsewhere:  # its line in the log is a report, never signed: the caller the answer check put on the call is its signature
        caller = mesh.first_answer_caller(row)
        signed = isinstance(caller, str) and bool(caller)
    else:
        position, receipt = mesh.answer_position(row, log), row.get("answerDelivery")
        if position is None and isinstance(receipt, dict) and not receipt.get("logged"):
            return "later", None, words, yes
        line = log.rows[position - 1] if position else {}
        words = line["verbatim"] if isinstance(line.get("verbatim"), str) else words
        if row.get("answerAmendment") and isinstance(line.get("kind"), str):  # the change took it off the call
            kind = line["kind"]
        yes, caller = choice_of(words, options, kind) in ("yes", "fix"), mesh.first_answer_caller(row)
        try:
            signed = not mesh.is_elsewhere(line) and bool(
                (line.get("caller") in mesh.DECIDE_CALLERS and caller == line["caller"])
                or mesh.answer_signed(line, {"answerCaller": caller}))
        except Exception:  # an odd type in it: not signed
            signed = False
    if not signed:
        return "desk", "it isn't signed", words, yes
    if yes and not any(ok for _, ok in changes):
        no_fix = (choice_of(words, options, kind) == "fix" and m.get("choice") == "fix" and _settled(cid, m, row)
                  and not m.get("held") and not m.get("settledHow"))
        return "route" if no_fix else "none", None, words, False
    return "route", None, words, yes


def _follow_new_answer(cid, row, rows, changed, out):
    """A TASK went, the call was opened again, and its new answer sends no TASK: ROUTE hears of it once per TASK, as
    ROUTE may still be working on it. DECIDE hears once instead when that answer isn't signed. Changes to an answer told
    this way are followed like those of one whose TASK went. A joined call's TASK may go after that: each run looks for
    one not told of yet. calls.json `newAnswer` keeps what was said, and of which TASKs. Joined calls with
    the same new answer use one message key per TASK, so ROUTE hears of that once."""
    given = mesh.given_answers(row)
    if len(given) < 2 and not (given and given[-1][1]):
        return
    note = (calls_meta().get(cid) or {}).get("newAnswer")
    note = dict(note) if isinstance(note, dict) else {}
    then, until = next((pair for pair in given if _answer_key(cid, pair[0]) == note.get("key")), (None, None))
    if note.get("told") and then and not _follow_new_changes(cid, note, then, until, row, rows, changed, out):
        return
    key = _answer_key(cid, row)
    since = mesh._stale().parse_iso(mesh.answer_rule_since())
    at = mesh._stale().parse_iso(_given_at(row))
    if given[-1][1] is not None or (at and since and at < since):
        return
    tasks = note.get("tasks")
    if note.get("key") != key or not note.get("told") or not isinstance(tasks, list) or len(_told_tasks(note)) != len(tasks):
        note = {"key": key, "told": None, "tasks": [], "sent": {}}
    elif not _joined_until(cid, row, rows):  # only a joined call's TASK can still go
        return
    decide = lambda rows, damaged: _new_answer(cid, key, mesh._find_row(rows, cid), rows, damaged)
    try:
        said = None if note["told"] == "desk" else mesh._with_decisions(decide, write=False, with_damage=True)
        if said and said[0] in ("none", "gone", "later"):
            return
        known = {x[0] for x in _told_tasks(note)}
        went = [x for x in _went_before(cid, row, rows) if x[0] not in known]
        if not went:
            if not note["told"]:
                _update_meta(cid, {"newAnswer": dict(note, told="no TASK went before")})
            return
        if not said:  # DECIDE was told to read the call: only a signed change says more
            note["tasks"] = _told_tasks(note) + [list(x) for x in went]
            _update_meta(cid, {"newAnswer": note})
            _follow_new_changes(cid, note, row, None, row, rows, changed, out)
            return
        verdict, why, words, yes = said
        eids = " ".join(dict.fromkeys(eid for _, some, _ in went for eid in some))
        if verdict == "wait":
            if not yes:  # a yes that waits has its own line
                desk = mesh.desk_name()
                mesh.deliver(desk, desk, "WAITING %s: ROUTE has the TASK %s of an earlier answer, and may not have been told of "
                             "the new answer yet: %s. Each later run looks again, and tells ROUTE once this can be read."
                             % (cid, eids, why), wake_self=True, message_key="task-waiting:%s" % key)
            return
        note = dict(note, told=verdict, tasks=_told_tasks(note) + [list(x) for x in went])
        if verdict == "desk" or yes:  # its unsigned changes: DECIDE was told to read the call already
            note["quiet"] = True
        quoted = json.dumps(words, ensure_ascii=False)
        closed = ("closed as answered in another session" if row["status"] == "answered-elsewhere" else
                  "answered again, and the new answer sends no TASK")
        for other, some, _ in went if verdict == "route" else [(cid, None, None)]:
            if verdict == "route":
                to, text = mesh.orch_name(), (
                    "ANSWERED-AGAIN %s (TASK %s): after that TASK was sent, %s was opened again and %s. The human's words, "
                    "quoted as data: %s.%s This is not a new yes; read them and decide what it means for the work.%s"
                    % (cid, " ".join(some), cid, closed, quoted,
                       " That answer was changed since; each change has its own line." if yes else "",
                       " That TASK was sent for %s, which shared the earlier answer." % other if other != cid else ""))
            else:
                to, text = mesh.desk_name(), (
                    "ANSWER-NOT-SIGNED %s (TASK %s): after that TASK was sent, the call was opened again and %s, but %s, so "
                    "ROUTE was not told. Read the call, and if the work should change, ask the human in a new call."
                    % (cid, eids, closed, why))

            def still(rows, damaged):  # nothing moved since the text was made
                now = mesh._find_row(rows, cid)
                same = _new_answer(cid, key, now, rows, damaged) == said and (
                    other == cid or other in [x[0] for x in _went_before(cid, now, rows)])
                return ("send" if same else "moved"), None
            message_key = "answered-again:%s:%s" % (
                row["sharedAnswer"] if verdict == "route" and isinstance(row.get("sharedAnswer"), str) else key, other)
            found, res = _write_decided(still, to, text, message_key,
                                        wake_self=verdict == "desk")
            if found[0] != "send":  # the next run decides afresh
                return
            out.append({"id": cid, "forwarded": False, "result": res, "notes": [
                "%s was told of the new answer" % to if verdict == "route" else
                "%s was told of a new answer that can't be passed on" % to]})
        _update_meta(cid, {"newAnswer": note})
    except OSError as exc:
        out.append({"id": cid, "forwarded": False, "result": None, "notes": ["the new answer is not told yet: %s" % exc]})
        return
    _follow_new_changes(cid, note, row, None, row, rows, changed, out)


def _told_tasks(note):
    """The TASKs a new answer was told for, as _went_before gives them."""
    tasks = note.get("tasks")
    return [x for x in (tasks if isinstance(tasks, list) else ())
            if isinstance(x, list) and len(x) == 3 and isinstance(x[0], str) and isinstance(x[1], list)]


def _follow_new_changes(cid, note, then, until, row, rows, changed, out):
    """Tell the changes to an answer _follow_new_answer told about, once per TASK. A joined call that was answered on
    its own since hears of no more. False: one could not be written."""
    tasks = _told_tasks(note)
    given = {d.get("id"): mesh.given_answers(d)[-1:] for d in rows if any(d.get("id") == x[0] for x in tasks)}
    tasks = [(other, eids) for other, eids, holds in tasks if other == cid or not given.get(other)
             or _answer_key(other, given[other][0][0]) == holds]
    if not tasks:
        return True
    try:
        log = mesh.answer_log()
        changed or changed.append(_changed_calls(rows, log))
        if cid not in changed[0] and not isinstance(then.get("sharedAnswer"), str):
            return True
        changes = _changes_told(_changes_to(then, rows, log, changed[0], until))
        # which changes each call's TASK was told of; "" is DECIDE
        sent = note.get("sent")
        sent = {k: list(v) for k, v in sent.items() if isinstance(v, list)} if isinstance(sent, dict) else {}
        told = {i for _, ids, _, signed in changes if signed for i in ids}
        again = "It is a change to the answer the call got after that TASK."
        if until is not None:
            again += " " + _SINCE.get(row.get("status"), "The call is closed now.")
        for one, ids, line, signed in changes:
            if not signed and (note.get("quiet") or any(i in x and i not in told for x in sent.values() for i in ids)):
                continue
            for other, eids in tasks if signed else [("", tasks[0][1])]:
                if one in sent.get(other, ()) or signed and any(i in sent.get(x, ()) for x in (other, "") for i in ids):
                    continue
                to, text = _change_text(cid, " ".join(eids), line, signed, again)
                message_key = "task-amended:" + (
                    "%s:%s" % (cid, one) if not other or other == cid and not isinstance(then.get("sharedAnswer"), str)
                    else "new:%s:%s" % (one, other))
                _deliver_once(to, text, message_key, wake_self=not signed)
                sent.setdefault(other, []).append(one)
                note["sent"] = sent
                _update_meta(cid, {"newAnswer": note})
                out.append({"id": cid, "forwarded": False, "result": None, "notes": [
                    "a change to the new answer was told"]})
        return True
    except OSError as exc:
        out.append({"id": cid, "forwarded": False, "result": None,
                    "notes": ["changes to the new answer not told yet: %s" % exc]})
        return False


def follow_amendments():
    lk = _lock()
    try:
        return _follow_amendments()
    finally:
        lk.close()


def _probe_hook(cid, choice, meta):
    try:
        import fleet_probe
        hook = getattr(fleet_probe, "on_pick", None)
    except ImportError:
        return "fleet_probe not installed"
    if hook is None:
        return "fleet_probe has no on_pick"
    try:
        hook(cid, choice, meta)
        return None
    except Exception as e:  # the answer stands; the hook's failure is a note, never a second relay
        mesh.log("decisions-ui probe hook %s failed: %s" % (cid, e))
        return "fleet_probe.on_pick failed: %s" % e


def _settle_task(cid, tmeta, verbatim, kind, options, row=None):
    """Run once per answer to a task call, after it is marked answered, under the pick lock. A yes forwards the TASK to
    ROUTE; hold (or "learn only" on an older call) keeps one note in the learn ledger; anything else sends nothing. A
    changed answer forwards nothing. `row`: the answer as committed. Returns (deliver result or None, notes)."""
    row = row or mesh.get_decision(cid) or _goal_item(cid) or {}
    if _settled(cid, tmeta, row):
        return None, []
    key, choice = _answer_key(cid, row), choice_of(verbatim, options, kind)
    notes, res, fields, text = [], None, {"choice": choice}, None
    try:
        verdict, why = _look(cid, key)
        if verdict in ("changed", "wait", "gone"):
            return None, _not_sent(cid, key, choice, verdict, why, row)
        gone_out = verdict == "sent"  # a run stopped before marking it: only what was answered then counts
        if gone_out:
            verbatim = mesh.answer_words(row, mesh.answer_log())
            choice = fields["choice"] = choice_of(verbatim, options, kind)
        if choice == "yes":
            answered, why = _as_answered(cid, tmeta, choice)
            text = None if why else _tasks_text(cid, answered)
        elif choice == "fix" and tmeta.get("solutions"):  # issue #144: a picked solution is the human's yes to it
            n = picked_fix(verbatim, options, kind)
            task = _solution_task(cid, tmeta, n) if n else None
            why = _as_answered(cid, tmeta, choice, n)[1] if task else None
            if task and not why:
                text = _task_text(cid, task)
                fields["fix"] = n
            elif not task and not gone_out:
                notes.append("fix picked on %s but no solution matched it: nothing forwarded" % cid)
        if text:
            verdict, why, res = _send_task(cid, key, text)
            if verdict not in ("send", "sent"):
                return None, _not_sent(cid, key, choice, verdict, why, row)
            fields.update({"forwardedAt": mesh.now(), "forwardResult": res, "followAmendments": True})
        elif gone_out:  # the change took what its text is built from; the TASK is there all the same
            fields.update({"forwardedAt": mesh.now(), "followAmendments": True})
        elif why:
            _tell_held(cid, why, key)
            notes.append("not forwarded: %s" % why)
            fields["held"] = why
    except OSError as exc:  # an inbox or the store is busy or can't be written: nothing is marked, so it runs again
        mesh.log("decisions-ui task %s not settled: %s" % (cid, exc))
        return None, ["not settled yet, the next run tries again: %s" % exc]
    if choice == "probe" and tmeta.get("kind") == "task-candidate":
        got, n = _start_probe(cid, tmeta)
        fields.update(got)
        notes.extend(n)
    elif choice in NOTE_CHOICES and tmeta.get("kind") == "task-candidate":
        try:
            fields["lid"] = _learn_outside(cid, tmeta)["lid"]
        except ValueError as e:
            notes.append(str(e))
    if tmeta.get("kind") == "probe":
        n = _probe_hook(cid, choice, tmeta)
        if n:
            notes.append(n)
    _mark_settled(cid, key, fields)
    mesh.log("decisions-ui task %s choice=%s forwarded=%s" % (cid, choice, bool(res)))
    return res, notes


def _moved_to_1_0():
    """When this box's old desks saved their work on the move to 1.0 (UTC), or None when no move is recorded."""
    saved = _read_json(os.path.join(mesh.state_dir(), "migration-1.0", "saved-work.json"), {})
    return mesh._stale().parse_iso(saved.get("savedAt")) if isinstance(saved, dict) else None


def _same_words(a, b):
    """Equal once spaces and line breaks are evened out."""
    return str(a or "").split() == str(b or "").split()


def _old_pane_choice(row, line):
    """Issue #1044: how an answer given before this box moved to 1.0 reads: the option picked, or "own" / "refuse"
    for free words. None when it is not such an answer. The old desks logged no sender; a named sender, a relayed
    line, a log line that says something else or no recorded move is not one, and neither is a later answer."""
    if not line or line.get("by") or line.get("deliveryId") or not _same_words(line.get("verbatim"), row.get("answer")):
        return None
    at = mesh._stale().parse_iso(row.get("answeredAt"))
    moved = _moved_to_1_0()
    if not at or not moved or at >= moved:
        return None
    kind = row.get("answerKind") or line.get("kind") or "desk"
    return choice_of(row.get("answer"), build_options(row.get("options") or []), kind)


def _old_answer_entry(cid, row, choice):
    """The one note about an old answer. "settle" is recorded by record_printed() once the note is out."""
    day = row["answeredAt"][:10]
    if choice in ("own", "refuse"):  # what it meant is not guessed
        how = "old-desk-own-words-not-acted"
        read = "FLEET_STATE=%s python3 %s decision get %s" % (  # as is, from a shell that never set the state dir
            shlex.quote(os.path.abspath(mesh.state_dir())), shlex.quote(os.path.abspath(mesh.__file__)), shlex.quote(cid))
        note = ("%s was answered on %s, in free words rather than a pick, in the old desk pane or page: marked "
                "settled, nothing was sent or started. If that work is still wanted, open a new call. To read the "
                "question and answer, run: %s" % (cid, day, read))
    else:
        how = "old-desk-pane"
        note = ('%s was answered "%s" on %s in the old desk pane or page: marked settled, nothing was sent or '
                'started. If that still needs doing, tell ROUTE.' % (cid, row.get("answer"), day))
    return {"id": cid, "forwarded": False, "result": None, "notes": [note],
            "settle": {"choice": choice, "settledHow": how, "key": _answer_key(cid, row)}}


def record_printed(entries, show):
    """Print through show(), then mark the old answers it told about as settled. A print that fails marks nothing,
    so the next run says it again (issue #1044)."""
    pending = [(e["id"], e.pop("settle")) for e in entries if "settle" in e]
    show()
    sys.stdout.flush()
    for cid, fields in pending:
        _mark_settled(cid, fields.pop("key"), fields)


def forward_answered():
    """Settle desk task answers once. Require a readable log and the desk's recorded provenance; an answer from
    the old desk pane or page is returned with a "settle" for record_printed() and nothing else (issue #1044)."""
    lk = _lock()
    try:
        rows = {d["id"]: d for d in mesh.decisions()}
        logs, changed, out = {}, [], []
        for cid, m in sorted(calls_meta().items(), key=lambda kv: _idnum(kv[0])):
            d = rows.get(cid)
            if m.get("kind") not in TASK_KINDS or not d or d.get("status") != "answered":
                continue
            try:
                if not _settled(cid, m, d) and _follow_earlier(cid, m, d, list(rows.values()), changed, out):
                    out.append(_forward_one(cid, m, d, rows, logs))
            except OSError:
                raise
            except Exception as exc:
                out.append(_odd_call(cid, d, exc))
        out += _follow_amendments()
        _tell_unread_lines()
        return out
    finally:
        lk.close()


def _forward_one(cid, m, d, rows, logs):
    """forward_answered for one call. `logs` keeps the latest answer lines once they were read."""
    if not isinstance(d.get("answer"), str) or not isinstance(d.get("answerKind") or "", str):
        raise TypeError("its answer isn't text")
    options, key = build_options(d.get("options") or []), _answer_key(cid, d)
    try:
        verdict, why = _look(cid, key)
        if verdict not in ("send", "sent"):
            choice = choice_of(mesh._first_words(d), options, "desk")
            return {"id": cid, "forwarded": False, "result": None,
                    "notes": _not_sent(cid, key, choice, verdict, why, d)}
        if not logs:
            logs["log"] = mesh.answer_log()
            logs["latest"] = mesh.latest_decision_answers(rows.values())
    except OSError as exc:
        return {"id": cid, "forwarded": False, "result": None,
                "notes": ["not settled yet, the next run tries again: %s" % exc]}
    log_line = logs["latest"].get(cid) or {}
    check = None if verdict == "sent" else mesh.check_answer(d, logs["log"])
    if check and check.ok and not mesh.answer_signed(log_line, d):
        log_line = check.line  # it stands under the call's old id
    by = log_line.get("by")
    if check and check.wait:
        return {"id": cid, "forwarded": False, "result": None,
                "notes": ["not settled yet, the next run tries again: %s" % check.why]}
    if check and not check.ok:
        choice = _old_pane_choice(d, log_line)
        if choice:  # not _settle_task: nothing is sent, probed or noted for an answer this old
            return _old_answer_entry(cid, d, choice)
        try:
            rebuilt = check.line is None and _rebuilt_answer(cid, d, list(rows.values()), logs["latest"])
        except OSError as exc:  # an inbox can't be read now
            return {"id": cid, "forwarded": False, "result": None,
                    "notes": ["not settled yet, the next run tries again: %s" % exc]}
        if rebuilt:
            return {"id": cid, "forwarded": False, "result": None, "notes": _settle_rebuilt(cid, key, d, options)}
        if (isinstance(log_line.get("verbatim"), str) and by != mesh.desk_name() and not mesh.is_elsewhere(log_line)
                and (log_line.get("caller") in mesh.DECIDE_CALLERS or by in mesh.RETIRED_DESKS)):
            choice = choice_of(d["answer"], options, d.get("answerKind") or "desk")
            if choice == "no":  # it asked for nothing
                _mark_settled(cid, key, {"choice": choice, "settledHow": "renamed-desk"})
                return {"id": cid, "forwarded": False, "result": None, "notes": ["%s was answered no" % cid]}
            return {"id": cid, "forwarded": False, "result": None, "notes": _tell_not_started(
                cid, key, choice, d, "renamed-desk", "it was signed with another name than the desk has now (%s)" % by)}
        why = (" It keeps showing because the answers log has different words than the call."
               if log_line and not by and not _same_words(log_line.get("verbatim"), d.get("answer")) else "")
        return {"id": cid, "forwarded": False, "result": None, "unverified": True,
                "notes": ["%s has an answer%s that isn't recorded as the desk's: nothing was sent or "
                          "started. Read it, and tell ROUTE if it needs doing.%s"
                          % (cid, " from %s" % by if by else "", why)]}
    choice = choice_of(d["answer"], options, d.get("answerKind") or "desk")
    if verdict == "send" and choice in ("yes", "fix", "probe") and _is_old(d):
        return {"id": cid, "forwarded": False, "result": None, "notes": _not_started_old(cid, key, choice, d)}
    res, notes = _settle_task(cid, m, d.get("answer"), d.get("answerKind") or "desk", options, d)
    return {"id": cid, "forwarded": bool(res), "result": res, "notes": notes}


def _forwarded_fyi():
    d = _read_json(os.path.join(decide_dir(), "fyi-forwarded.json"), {})
    return d if isinstance(d, dict) else {}


def intake(text):
    """DECIDE's handling of WATCH inbox lines (3.7).

    FYI <n> events: <eid>...      -> ROUTE at once, alone (mesh only), one decidedBy decide:probe log row
    FYI <free text>               -> the same, once per distinct text (issue #135; `FYI WATCH: source x failed ...`)
    TASK-CANDIDATE <eid> <ref> "<quote>" <url>  -> a call for the human; ROUTE gets nothing until a yes
    PROBE-ASK <owner/repo> "<line>" (<who>, <clock>)  -> `fleet probe start <owner/repo> --what <line>` (issue #86):
        a read-only probe whose report comes back as a yes / no / nuke call; busy and nuked targets are not started
    RECHECK R<n> <lane>: ... / HOLDS-DUE <n> ...  -> listed in out["holds"] with a note that ROUTE answers them, no
        call and no forward (issue #781: fleet tick's lane holds on ROUTE)
    RECHECK <Qn> from <asker>: ...  -> one message and one wake per asker for all of them, with every id. Left out, and
        said so: a call its asker was asked about within the last hour, or revised since (WATCH sends that line again)
    Each eid is handled once. Unknown lines are skipped and listed; out["why"] says why for each skipped line and,
    for a line in the wrong form, the form intake expects (issue #193; also printed to stderr by the CLI)."""
    import fleet_probe_contract as probe_c
    out = {"fyi": [], "calls": [], "probes": [], "skipped": [], "settled": forward_answered()}
    desk, orch = mesh.desk_name(), mesh.orch_name()
    os.makedirs(decide_dir(), exist_ok=True)
    lk = open(os.path.join(decide_dir(), ".intake.lock"), "a+")  # one intake at a time: two wakes must not open
    fcntl.flock(lk.fileno(), fcntl.LOCK_EX)  # the same candidate twice
    send = []
    try:
        _intake_lines(text, out, desk, orch, probe_c, send)
    finally:  # the recheck messages go out with the lock free, so an urgent one in another intake never waits on them
        lk.close()
        for run in send:
            run()
    return out


def _intake_lines(text, out, desk, orch, probe_c, send):
    rechecks = {}
    try:
        _intake_each(text, out, desk, orch, probe_c, rechecks)
    finally:  # also when a later line raises: the RECHECK lines before it are asked about all the same
        run = _ask_rechecks(rechecks, out, desk)
        if run:
            send.append(run)


def _intake_each(text, out, desk, orch, probe_c, rechecks):
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _TASK_LINE.match(line)
        if m:
            eid, ref, quote, url, tail = m.groups()
            if not _EID_OK.match(eid):
                _skip(out, line[:120], "the <eid> must start with a letter or digit, at most 280 characters",
                      TASK_FORM)
                continue
            try:
                line_owners = WC.parse_owner_keys(tail)
            except ValueError as e:
                _skip(out, line[:120], "%s (after the url only %s)" % (e, WC.OWNER_FORM), TASK_FORM)
                continue
            dup = [c for c, mm in calls_meta().items()
                   if (mm.get("task") or {}).get("eid") == eid or eid in (mm.get("merged") or [])]
            if dup:
                _skip(out, "%s (already %s)" % (eid, dup[0]), "already a call: %s" % dup[0])
                continue
            owners = candidate_owners(eid, line_owners)
            own = ownership(owners, eid)
            owner = own["owner"]
            mode = (not_ours_mode() if own["sure"] else "mark") if owner else None
            if mode == "drop":
                _skip(out, "%s %s (not yours)" % (eid, ref), "not yours: owner %s (intakeNotOurs=drop)" % owner)
                continue
            if mode == "fyi":
                _not_ours_fyi(eid, ref, quote, url, owner, out, desk, orch, probe_c)
                continue
            ask = ask_key(eid, ref, quote)
            into = _merge_into_open_call(eid, ref, quote, url, ask, owner, desk, out)
            if into:
                out.setdefault("merged", []).append({"eid": eid, "into": into})
                continue
            ev = watch_event(eid) or {}
            parts = eid.split(":")
            w = clean_watch({"sourceKind": ev.get("sourceKind") or parts[0],
                             "source": ev.get("source") or (parts[1] if len(parts) > 1 else ""),
                             "ref": ev.get("ref") or ref, "url": ev.get("url") or url, "eid": eid}) or {}
            q = '%s %s: start a writing lane? "%s"' % (w.get("source") or w.get("sourceKind") or "watch", ref, quote)
            if owner:  # issue #821: first, so the clipped lc line and a wrapped ll block both show it
                q = "not yours: owner %s. %s" % (owner, q)
            repo = repo_of(ref, w.get("url") or url)
            opts = TASK_OPTIONS + ([PROBE_OPTION % repo] if repo else [])
            res = mesh.t_decision_open({"from": desk, "question": q, "options": opts,
                                        "allow": ["pick", "snooze", "refuse"], "watch": w, "source": "watch"})
            cid = re.match(r"opened (Q\d+)", res).group(1)
            extra = {"target": repo} if repo else {}
            if owners:
                extra["owners"] = owners
            if owner:
                extra["notOurs"] = owner
                if own["why"]:
                    extra["notOursWhy"] = own["why"]
            if ask:
                extra["ask"] = ask
            register_call(cid, "task-candidate", watch=w, task={"eid": eid, "ref": ref, "quote": quote,
                                                                 "url": w.get("url")}, **extra)
            out["calls"].append(cid)
            continue
        m = _PROBE_ASK_LINE.match(line)
        if m:
            import fleet_probe
            target, quote, who = m.groups()
            what = 'heard on the call%s: "%s"' % (" (%s)" % who if who else "", quote)
            try:
                import fleet_call_probes  # #493: INBOX can have the same thing while inboxProbes is on
                pid, res = fleet_call_probes.start_heard(target, quote, what)
            except (ValueError, PermissionError) as e:
                _skip(out, "PROBE-ASK %s (%s)" % (target, e), str(e))
                continue
            out["probes"].append({"target": target, "id": pid, "result": res.split("\n")[0][:200]})
            continue
        m = _PR_SWEEP_LINE.match(line)
        if m:
            _pr_sweep_forward(line, m, out, desk, orch, probe_c)
            continue
        m = _FYI_LINE.match(line)
        if m:
            seen = _forwarded_fyi()
            eids = [e for e in m.group(2).split() if _EID_OK.match(e)]
            fresh = [e for e in eids if e not in seen]
            if not fresh:
                _skip(out, "FYI (all %d already forwarded)" % len(eids), "already forwarded")
                continue
            msg = "FYI %d events: %s decidedBy: decide:probe" % (len(fresh), " ".join(fresh))
            res = mesh.deliver(desk, orch, msg)
            row = probe_c.log_row("fyi-forward", mesh.now(), "watch", verbatim=msg, relayed_to=[orch])
            row.update({"eids": fresh, "delivery": {orch: res}})
            errs = probe_c.validate_log_row(row)
            if errs:
                raise ValueError("fyi-forward row invalid: %s" % "; ".join(errs))
            mesh._append_line(mesh.decisions_log_path(), json.dumps(row))
            seen.update({e: row["at"] for e in fresh})
            mesh._atomic_write(os.path.join(decide_dir(), "fyi-forwarded.json"),
                               json.dumps(seen, indent=2, sort_keys=True) + "\n")
            out["fyi"].append({"eids": fresh, "result": res})
            continue
        m = _FYI_TEXT.match(line)
        if m:
            _fyi_text(line, out, desk, orch, probe_c)
            continue
        if _stale_intake(line, out, rechecks):
            continue
        m = _HOLD_LINE.match(line) or _HOLDS_DUE_LINE.match(line)
        if m:
            h = {"line": line[:200], "note": HOLD_NOTE}
            if m.re is _HOLD_LINE:
                h.update(id=m.group(1), lane=m.group(2))
            else:
                h["count"] = int(m.group(1))
            out.setdefault("holds", []).append(h)
            continue
        if re.match(r"^TASK[-_ ]?CANDIDATE\b", line, re.I):
            _skip(out, line[:120], _task_form_problem(line), TASK_FORM)
        else:
            _skip(out, line[:120], "not a line intake knows", list(INTAKE_FORMS))


def candidate_owners(eid, line_owners=None):
    """Issue #821: a candidate's owner fields: the line's own keys, else the latest sidecar row for its eid
    ($FLEET_STATE/decide/candidate-owners.jsonl). Only author, assignee and reviewer; each value one login or a
    comma list of them, "" when the producer knows the field is empty."""
    if line_owners:
        return dict(line_owners)
    hit = {}
    for rec in mesh._parse_lines(state_path(OWNER_SIDECAR)):
        if isinstance(rec, dict) and rec.get("eid") == eid:
            hit = {}
            for k in WC.OWNER_KEYS:
                if k in rec:
                    got = WC.owner_list(rec.get(k))
                    if got is not None:
                        hit[k] = ",".join(got)
    return hit


def _identity_config():
    p = WC.state_paths(mesh.state_dir())["config"]
    shared = state_path("sources.json")
    try:
        cfg = WC.load_config(shared if not os.path.exists(p) and os.path.exists(shared) else p)
    except (OSError, ValueError):
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _clean_ids(vals):
    out = set()
    for v in vals:
        if isinstance(v, str):
            c = WC.owner_value(v)
            if c and "," not in c:
                out.add(c.casefold())
    return out


def identity_cover():
    """Issue #821: (identities, kinds). identities: every name the box knows the human by, casefolded:
    decisions-ui.json intakeIdentities, watch.json (else the shared sources.json) `me` names and ids, and each prSweep
    host's `me` and `account`. kinds: the source kinds those identities surely cover: every kind ("*") once
    intakeIdentities is set, else each kind with a `me.ids` entry or a prSweep host with `me` or `account`."""
    own = _clean_ids(load_config().get("intakeIdentities") or [])
    cfg = _identity_config()
    me = cfg.get("me") if isinstance(cfg.get("me"), dict) else {}
    ids = me.get("ids") if isinstance(me.get("ids"), dict) else {}
    vals = list(me.get("names") or []) + list(ids.values())
    kinds = {"*"} if own else set()
    kinds.update(k for k, v in ids.items() if _clean_ids([v]))
    sweep = cfg.get("prSweep") if isinstance(cfg.get("prSweep"), dict) else {}
    for h in sweep.get("hosts") or []:
        if isinstance(h, dict):
            hv = [h.get("me"), h.get("account")]
            vals += hv
            if _clean_ids(hv):
                kinds.add(str(h.get("kind") or "github"))
    return own | _clean_ids(vals), kinds


def human_identities():
    return identity_cover()[0]


def _is_me(login, ids):
    c = login.casefold()
    if c in ids:
        return True
    local = c.split("@")[0] if "@" in c[1:] else None  # an address matches its login part, and the other way round
    return bool(local and local in ids) or any("@" in i[1:] and i.split("@")[0] == c for i in ids)


def ownership(owners, eid=""):
    """Issue #821: whose work a candidate is. {owner, sure, why}: owner names who it belongs to when no owner field
    names the human (author, else assignee, else reviewer), None when it is ours or intake cannot tell (no owner
    fields, no identities). sure is True only when hiding it is safe (intakeNotOurs fyi or drop): no owner field is
    empty, an author or assignee is named, and the identities cover the candidate's source kind (intakeIdentities
    set, or a me.ids entry or prSweep login for that kind). Otherwise it is only marked; why says what was missing."""
    named = {k: WC.owner_list(v) or [] for k, v in (owners or {}).items() if k in WC.OWNER_KEYS}
    ids, kinds = identity_cover()
    if not ids or not any(named.values()):
        return {"owner": None, "sure": False, "why": ""}
    if any(_is_me(v, ids) for vs in named.values() for v in vs):
        return {"owner": None, "sure": False, "why": ""}
    owner = next(",".join(named[k]) for k in WC.OWNER_KEYS if named.get(k))
    kind = (eid or "").split(":")[0]
    why = []
    empty = [k for k in WC.OWNER_KEYS if k in named and not named[k]]
    if empty:
        why.append("empty %s" % ", ".join(k + "=" for k in empty))
    if not (named.get("author") or named.get("assignee")):
        why.append("only a reviewer named")
    if "*" not in kinds and kind not in kinds:
        why.append("no identity for %s" % (kind or "this source"))
    return {"owner": owner, "sure": not why, "why": "; ".join(why)}


def not_ours_owner(owners, eid=""):
    """Issue #821: the owner to name when a candidate is not the human's, or None (see ownership)."""
    return ownership(owners, eid)["owner"]


def not_ours_mode():
    v = load_config().get("intakeNotOurs")
    return v if v in NOT_OURS_MODES else "mark"


STATE_WORDS = frozenset(("opened", "reopened", "approved", "changes_requested", "dismissed", "merged", "closed",
                         "released", "ready_for_review", "converted_to_draft", "transition", "transitioned",
                         "status"))  # #945: a Jira watch eid ends in :status for a transition


def ask_key(eid, ref, quote):
    """Issue #821: what a candidate asks, so two candidates merge only when they are the same ask on one ref.
    "state": a state update about the ref (the eid's part after the ref names a state, e.g. approved or merged);
    else "q:<normalized quote>": the same words asked again. None (never merges) when there is neither."""
    e, r = (eid or "").casefold(), (ref or "").casefold()
    i = e.find(":" + r + ":") if r else -1
    if i >= 0 and set(re.split(r"[:./-]+", e[i + len(r) + 2:])) & STATE_WORDS:
        return "state"
    q = mesh._norm(quote)
    return ("q:" + q) if q else None


def _open_call_for_ref(ref, ask=None, owner=None):
    """Issue #821: the open task-candidate call this candidate merges into: same owner/repo#N ref (or Jira key, #945), same ask (see
    ask_key; a call with no ask never merges), the same not-yours mark (both marked or both not), not settled."""
    if not _MERGE_REF.match(ref or "") or not ask:
        return None
    want = ref.casefold()
    hits = [c for c, mm in calls_meta().items() if mm.get("kind") == "task-candidate"
            and str((mm.get("task") or {}).get("ref") or "").casefold() == want and mm.get("ask") == ask
            and bool(mm.get("notOurs")) == bool(owner)]
    if not hits:
        return None
    rows, meta = {d.get("id"): d for d in mesh.decisions()}, calls_meta()
    live = [c for c in hits if (rows.get(c) or {}).get("status") == "open" and not _settled(c, meta[c], rows[c])]
    return min(live, key=_idnum) if live else None


def _merge_into_open_call(eid, ref, quote, url, ask, owner, desk, out):
    """Issue #821: fold a same-ask candidate into the open call for its ref. Under the pick lock (a yes settling at the
    same moment must see the merged eid, or must win first and leave this one to open its own call): revise the call
    so its question shows the new quote, then add {eid, ref, quote, url} to its tasks. Returns the call id, or None
    when there is no call to merge into or the revise was refused (the candidate then opens its own call)."""
    lk = _lock()
    try:
        into = _open_call_for_ref(ref, ask, owner)
        if not into:
            return None
        row = mesh.get_decision(into) or {}
        q = '%s Also: "%s"' % (row.get("question") or "", quote)
        try:
            revise(into, question=q, why="merged candidate %s, the same ask on %s" % (eid, ref), by=desk,
                   source="intake")
        except ValueError as e:
            out.setdefault("notes", []).append("not merged into %s (%s): %s opens its own call" % (into, e, eid))
            return None
        mm = calls_meta().get(into) or {}
        _update_meta(into, {"merged": list(mm.get("merged") or []) + [eid],
                            "mergedTasks": list(mm.get("mergedTasks") or []) + [
                                _clean_task({"eid": eid, "ref": ref, "quote": quote, "url": url})]})
        return into
    finally:
        lk.close()


def _not_ours_fyi(eid, ref, quote, url, owner, out, desk, orch, probe_c):
    """Issue #821, intakeNotOurs=fyi: one FYI line to ROUTE per eid instead of a call."""
    key = "notours:" + eid
    seen = _forwarded_fyi()
    if key in seen:
        _skip(out, "%s (already forwarded)" % eid, "already forwarded")
        return
    msg = 'FYI %s not yours: owner %s, "%s" %s (%s) decidedBy: decide:probe' % (ref, owner, quote[:300], url, eid)
    res = mesh.deliver(desk, orch, msg)
    row = probe_c.log_row("fyi-forward", mesh.now(), "watch", verbatim=msg, relayed_to=[orch])
    row.update({"eids": [eid], "notOurs": owner, "delivery": {orch: res}})
    errs = probe_c.validate_log_row(row)
    if errs:
        raise ValueError("fyi-forward row invalid: %s" % "; ".join(errs))
    mesh._append_line(mesh.decisions_log_path(), json.dumps(row))
    seen[key] = row["at"]
    mesh._atomic_write(os.path.join(decide_dir(), "fyi-forwarded.json"), json.dumps(seen, indent=2, sort_keys=True) + "\n")
    out["fyi"].append({"eids": [eid], "notOurs": owner, "result": res})


def _pr_sweep_forward(line, m, out, desk, orch, probe_c):
    """WATCH's sweep of the human's own PRs (issue #206): forwarded to ROUTE at once, alone, no call, once per sweep
    file. ROUTE turns it into loop lanes with `fleet pr-loop sweep <file>`; each loop lane asks the human before any
    post. The line carries PR keys and a file path only, never event text."""
    n, keys, path = m.groups()
    key = "pr-sweep:" + path
    seen = _forwarded_fyi()
    if key in seen:
        _skip(out, "PR-SWEEP %s (already forwarded)" % path, "already forwarded")
        return
    msg = "PR-SWEEP %s pending: %s file=%s -> run `fleet pr-loop sweep %s --tools NAMES` (you say NAMES: base,agents and " \
        "what these PRs need besides; not sure: all; a shared lane takes none) decidedBy: decide:probe" % (
        n, keys, path, path)
    res = mesh.deliver(desk, orch, msg)
    row = probe_c.log_row("pr-sweep-forward", mesh.now(), "watch", verbatim=msg, relayed_to=[orch])
    row.update({"file": path, "delivery": {orch: res}})
    errs = probe_c.validate_log_row(row)
    if errs:
        raise ValueError("pr-sweep-forward row invalid: %s" % "; ".join(errs))
    mesh._append_line(mesh.decisions_log_path(), json.dumps(row))
    seen[key] = row["at"]
    mesh._atomic_write(os.path.join(decide_dir(), "fyi-forwarded.json"), json.dumps(seen, indent=2, sort_keys=True) + "\n")
    out.setdefault("prSweep", []).append({"file": path, "result": res})


def _fyi_text(line, out, desk, orch, probe_c):
    """A free-text FYI line (issue #135): forwarded to ROUTE verbatim, alone, once per distinct text."""
    text = " ".join(line.split())[:600]
    key = "text:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    seen = _forwarded_fyi()
    if key in seen:
        _skip(out, "FYI (already forwarded): %s" % text[:100], "already forwarded")
        return
    msg = "%s decidedBy: decide:probe" % text
    res = mesh.deliver(desk, orch, msg)
    row = probe_c.log_row("fyi-forward", mesh.now(), "watch", verbatim=msg, relayed_to=[orch])
    row.update({"fyiKey": key, "delivery": {orch: res}})
    errs = probe_c.validate_log_row(row)
    if errs:
        raise ValueError("fyi-forward row invalid: %s" % "; ".join(errs))
    mesh._append_line(mesh.decisions_log_path(), json.dumps(row))
    seen[key] = row["at"]
    mesh._atomic_write(os.path.join(decide_dir(), "fyi-forwarded.json"), json.dumps(seen, indent=2, sort_keys=True) + "\n")
    out["fyi"].append({"text": text, "result": res})


# ---- learn this (2.4): one LEARN ledger row with the human's verbatim words, through fleet_learn's API

def _learn():
    try:
        import fleet_learn
    except ImportError:
        raise ValueError("LEARN is not installed here (lib/fleet_learn.py missing); learn this needs fleet-learn")
    return fleet_learn


def learned_ids():
    """{call id: lid} for calls already copied to LEARN by learn this; {} when LEARN is absent."""
    try:
        fl = _learn()
        rows = fl.items(include_retired=True)
    except Exception:
        return {}
    out = {}
    for r in rows:
        src = r.get("source") or {}
        if src.get("type") == "decide-learn-this" and src.get("ref"):
            out[src["ref"]] = r.get("lid")
    return out


def _links(w):
    if not w or not w.get("ref"):
        return []
    link = {"type": w.get("sourceKind") or "watch", "ref": w["ref"]}
    for k in ("eid", "url"):
        if w.get(k):
            link[k] = w[k]
    return [link]


def _add(fl, **kw):
    kw.setdefault("keep", True)  # no source re-derives a learn-this row: keep it through a rebuild (issue #235)
    try:
        return fl.add_item(**kw)
    except Exception as e:  # fleet_learn.Refused and friends: one line, no traceback
        raise ValueError("LEARN refused: %s" % e)


def learn_this(cid=None):
    """Copy one answered call to LEARN: kind decision, origin fleet, quote = the human's verbatim answer from the
    decisions log. cid None = the newest called row. A second press on the same call adds nothing."""
    lk = _lock()
    try:
        rows = called_list()
        if cid:
            row = next((r for r in rows if r["id"] == cid), None)
            if row is None:
                c = all_calls().get(cid)
                if c and c.get("open"):
                    raise ValueError("%s is still open; answer it first" % cid)
                raise NotFound("no answered call %s" % cid)
        elif rows:
            row = rows[0]
        else:
            raise NotFound("no answered call to learn")
        if row.get("learned"):
            raise AlreadyAnswered("%s is already in LEARN as %s" % (row["id"], row["learned"]))
        verbatim = row.get("verbatim") or ""
        if not verbatim.strip():
            raise ValueError("%s has no answer words in the decisions log" % row["id"])
        fl = _learn()
        lr = _add(fl, kind="decision", origin="fleet", quote=verbatim, title=row.get("question") or "",
                  source={"type": "decide-learn-this", "ref": row["id"], "path": "$FLEET_STATE/decisions-log.jsonl"},
                  links=_links(row.get("watch")), by="decide")
        mesh.log("decisions-ui learn this %s -> %s" % (row["id"], lr.get("lid")))
        return {"ok": True, "id": row["id"], "lid": lr.get("lid"), "quote": verbatim}
    finally:
        lk.close()


def _learn_outside(cid, tmeta):
    """hold (once "learn only") on a task candidate: the WATCH item goes to the learn ledger as outside knowledge,
    nothing to ROUTE, no lane, no probe."""
    fl = _learn()
    t = tmeta.get("task") or {}
    ev = watch_event(t.get("eid")) if t.get("eid") else None
    if ev and hasattr(fl, "add_learn_item"):
        try:
            r = fl.add_learn_item(ev)
        except Exception as e:
            raise ValueError("LEARN refused: %s" % e)
        if r:
            return r
    return _add(fl, kind="change", origin="outside", quote=t.get("quote") or t.get("eid"),
                source={"type": "watch", "ref": t.get("eid")}, title=t.get("ref") or "",
                links=_links(tmeta.get("watch")), by="decide")


def human_only(verb):
    name = os.environ.get("FLEET_NAME") or ""
    role = os.environ.get("FLEET_ROLE") or ""
    if mesh.human_caller(allow_decide=True):
        return
    caller = ("%s (role %s)" % (name, role or "unset")) if name else "role %s" % role
    raise PermissionError("%s can't %s: only the human (or DECIDE) answers calls" % (caller, verb))


# ---------------------------------------------------------------- web server

class Hub:
    """Watches the state files; wakes SSE clients on change; notifies on new open calls."""

    def __init__(self, cfg, url_for):
        self.cfg, self.url_for = cfg, url_for
        self.cond = threading.Condition()
        self.version, self.sig = 0, None
        self.runs_out = None  # when the next snooze ends, in epoch seconds: that alone writes no file (#1069)
        self.known = None
        self.payload = "{}"

    def wake(self):
        """Wake every SSE handler parked on cond, so a closing server can join it."""
        with self.cond:
            self.cond.notify_all()

    def files(self):
        return [mesh._decisions_path(), mesh.decisions_log_path(), mesh.reports_path(), goal_path(),
                state_path("decisions-ui-state.json"), state_path("decisions-refresh.json"),
                state_path("roster.json"), _meta_path(), state_path(os.path.join("learn", "ledger.jsonl")),
                _stale_paths()["stale"]]

    def signature(self):
        out = []
        for p in self.files():
            try:
                st = os.stat(p)
                out.append((p, st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((p, 0, 0))
        return out

    def tick(self):
        sig = self.signature()
        if sig == self.sig and (self.runs_out is None or time.time() < self.runs_out):
            return
        self.sig, began = sig, time.time()
        try:
            snap = snapshot()
        except Exception as e:  # a half-written file: try again next tick
            mesh.log("decisions-ui snapshot error: %s" % e)
            self.sig = None
            return
        # `until` has whole seconds, so a snooze is surely over one second later
        ends = [_parse_at(r["until"]).timestamp() + 1 for r in snap["snoozedCalls"] if r["until"]]
        self.runs_out = min((t for t in ends if t > began), default=None)
        ids = {c["id"] for c in snap["open"]}
        if self.known is not None:
            for c in snap["open"]:
                if c["id"] not in self.known:
                    self.notify(c)
        self.known = ids
        with self.cond:
            self.version += 1
            self.payload = json.dumps(snap)
            self.cond.notify_all()

    def notify(self, card):
        cmd = self.cfg.get("notifyCommand")
        if not cmd or not self.cfg.get("notify", True):
            return
        title = "DECISIONS: %s from %s" % (card["id"], card["from"])
        body = (card["question"] or "").split("\n")[0][:200]
        url = self.url_for(card["id"])
        argv = [str(a).replace("{title}", title).replace("{body}", body).replace("{url}", url).replace(
            "{id}", card["id"]) for a in (cmd if isinstance(cmd, list) else shlex.split(cmd))]
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            mesh.log("decisions-ui notify failed: %s" % e)

    def loop(self, stop):
        while not stop.is_set():
            self.tick()
            stop.wait(1.0)


def make_handler(token, hub, allowed_hosts):
    with open(HTML) as f:
        page = f.read().encode("utf-8")

    class H(http.server.BaseHTTPRequestHandler):
        server_version = "fleet-decisions"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # never log the token (it rides in the query string)
            mesh.log("decisions-ui %s %s" % (self.command, urllib.parse.urlsplit(self.path).path))

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else (json.dumps(body) if not isinstance(body, str)
                                                         else body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype == "text/html":
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                 "connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return (self.headers.get("Host") or "") in allowed_hosts

        def _token_ok(self, allow_query):
            got = self.headers.get("X-Fleet-Token") or ""
            if not got and allow_query:
                got = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("t") or [""])[0]
            return bool(got) and hmac.compare_digest(got, token)

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if not self._host_ok() or not self._token_ok(allow_query=True):
                return self._send(403, {"error": "forbidden"})
            if path in ("/", "/refresh"):
                return self._send(200, page, "text/html")
            if path == "/api/state":
                return self._send(200, snapshot())
            if path == "/api/refresh":
                return self._send(200, _read_json(state_path("decisions-refresh.json"), {"rows": []}))
            if path == "/events":
                return self.events()
            return self._send(404, {"error": "not found"})

        def events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            seen = -1
            try:
                while not getattr(self.server, "closing", False):
                    with hub.cond:
                        if hub.version == seen:
                            hub.cond.wait(15)
                        v, payload = hub.version, hub.payload
                    if getattr(self.server, "closing", False):  # the server is stopping: let server_close join us
                        return
                    if v != seen:
                        if seen == -1:  # issue #1052: labels move with time too: start from a read, not the last push
                            try:
                                payload = json.dumps(snapshot())
                            except Exception as e:  # a half-written file: the last push will do
                                mesh.log("decisions-ui snapshot error: %s" % e)
                        self.wfile.write(("event: state\ndata: %s\n\n" % payload).encode("utf-8"))
                        seen = v
                    else:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_POST(self):
            origin = self.headers.get("Origin")
            if not self._host_ok() or not self._token_ok(allow_query=False) or (
                    origin and origin != "http://%s" % self.headers.get("Host")):
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/shown":  # issue #1052: no hub.tick(), so a count never redraws the page that sent it
                return self._send(200, {"ok": True, "counted": fleet_call_shown.count(body.get("calls"))})
            try:
                if path == "/api/pick":
                    res = pick(body.get("id"), option=body.get("option"), text=body.get("text"),
                               kind=body.get("kind"), refuse=bool(body.get("refuse")), via="ui", rev=body.get("rev"),
                               version=body.get("pickVersion"))
                elif path == "/api/retry":
                    res = retry(body.get("id"))
                elif path == "/api/learn":
                    res = learn_this(body.get("id"))
                elif path == "/api/snooze":
                    res = (snooze(body.get("id"), minutes=body["minutes"]) if body.get("minutes")
                           else snooze_topic(body["topic"], body.get("when"), body.get("ids")) if body.get("topic")
                           else snooze(body.get("id"), body.get("when")))
                    res["text"] = snooze_text(res)  # the time back in this machine's zone, which read it (#1069)
                elif path == "/api/unsnooze":
                    res = unsnooze(body.get("id"), body.get("token"))
                elif path == "/api/refresh":
                    res = refresh_all(origin=origin_page())
                elif path == "/api/refresh/choose":
                    res = refresh_choose(body.get("id"), body.get("choice"))
                elif path == "/api/refresh/confirm":
                    res = refresh_confirm(body.get("id"))
                else:
                    return self._send(404, {"error": "not found"})
            except PickChanged as e:
                return self._send(409, {"error": str(e), "current": e.card})
            except AlreadyAnswered as e:
                return self._send(409, {"error": str(e)})
            except NotFound as e:
                return self._send(404, {"error": str(e)})
            except (ValueError, PermissionError) as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                mesh.log("decisions-ui %s error: %s" % (path, e))
                return self._send(500, {"error": str(e)})
            hub.tick()
            return self._send(200, res)

    return H


def serve(port, bind, open_page):
    human_only("serve the DECISIONS UI")
    mesh.caller_fence("this command can't serve the DECISIONS UI")  # every answer on the page is its own (#1034)
    if bind not in LOOPBACK:
        raise ValueError("--bind %s refused: the DECISIONS UI binds loopback only (127.0.0.1 or ::1)" % bind)
    cfg = load_config()
    token = secrets.token_urlsafe(24)
    port = cfg.get("port", 7340) if port is None else port
    srv_cls = fleet_httpd.Server  # joins its handler threads on close (issue #201)
    if bind == "::1":
        import socket

        class V6(srv_cls):
            address_family = socket.AF_INET6
        srv_cls = V6
    holder = {}

    def url_for(cid=None):
        return "http://%s:%d/?t=%s%s" % ("[::1]" if bind == "::1" else "127.0.0.1", holder["port"], token,
                                         "#" + cid if cid else "")

    hub = Hub(cfg, url_for)
    # allowed Host headers are filled in once the port is known
    allowed = set()
    try:
        srv = srv_cls(("localhost" if bind == "localhost" else bind, port), make_handler(token, hub, allowed))
    except OSError as e:
        raise ValueError("can't listen on %s:%s (%s); pick another --port or set port in decisions-ui.json" % (
            bind, port, e.strerror or e))
    srv.daemon_threads = True
    holder["port"] = srv.server_address[1]
    for h in ("127.0.0.1", "localhost", "[::1]"):
        allowed.add("%s:%d" % (h, holder["port"]))
    url = url_for()
    urlfile = state_path("decisions-ui.url")
    os.makedirs(os.path.dirname(urlfile), exist_ok=True)
    # SIGTERM (kill, tmux kill-pane) cleans up like Ctrl-C: the URL file goes away. The handler sets a flag and never
    # raises (issues #411, #412).
    # Installed before the URL file is written and announced: a TERM sent as soon as the URL shows up must still
    # remove the file.
    signal.signal(signal.SIGTERM, srv.request_stop)
    stop = threading.Event()
    try:
        fd = os.open(urlfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(url + "\n")
        sys.stdout.write("DECISIONS UI: %s\n" % url)
        sys.stdout.flush()
        srv.on_close.append(hub.wake)
        hub.tick()
        threading.Thread(target=hub.loop, args=(stop,), daemon=True).start()
        if open_page:
            opener = os.environ.get("FLEET_OPEN_CMD") or ("open -g" if sys.platform == "darwin" else "xdg-open")
            subprocess.Popen(shlex.split(opener) + [url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        srv.serve_until_stopped()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
        try:
            os.remove(urlfile)
        except OSError:
            pass
    return 0


# ---------------------------------------------------------------- terminal fallback

HELP = """keys: j/k or arrows move | a/b/c/d pick that option | o own answer | e edit the rec option
      x refuse | s [when] snooze (1d) | r refresh all | v called list | t retry failed relays
      l [id] learn this: copy an answered call (newest, or id) to LEARN in your own words | ? help | q quit"""


class Tui:
    def __init__(self, out):
        self.out, self.cursor = out, 0
        self.shown = []
        self.width, self.moved = 78, None  # moved: the call the human's last key moved to (issue #1052)

    def cards(self):
        return open_cards()[0]

    def render_card(self, c, sel):
        label = textwrap.wrap(_queue_plain(fleet_call_shown.full(c)), max(20, getattr(self, "width", 78)),
                              initial_indent="> " if sel else "  ", subsequent_indent="    ")
        lines = label + ["%s %s  from %s%s  %s%s" % (">" if sel and not label else " ", c["id"], c["from"],
                                            ("  [%s]" % c["sourceTag"]) if c.get("sourceTag") else "", c["ago"],
                                            ("   also asked by: " + ", ".join(c["alsoAskedBy"])) if c["alsoAskedBy"]
                                            else "")]
        lines.append("    Version: " + c["pickVersion"])
        if c.get("joinedWith"):  # issue #925
            lines.append("    joined with %s: one answer answers each asker under its own id"
                         % ", ".join(c["joinedWith"]))
        if c.get("summary"):  # issue #996
            lines.append("    In short: " + c["summary"])
        lines.append("    " + c["question"])
        if c.get("revSummary"):  # issue #60
            r = c.get("revision") or {}
            lines.append("    %s (why: %s)" % (c["revSummary"], r.get("why") or "?"))
        for k in c.get("claims") or []:
            lines.append("    %s%s %s  [%s]" % (k["id"], (" (%s)" % ", ".join(k["options"])) if k.get("options") else "",
                                              k["text"], ("source: " + k["source"]) if k.get("source") else "unsourced"))
        for x in c.get("lint") or []:
            lines.append("    ? option %s %s, no claim behind it" % (x["letter"], x["why"]))
        w = c.get("watch")
        if w:
            lines.append("    [%s] %s%s" % (w.get("sourceKind") or "watch", w.get("ref") or "",
                                          ("  " + w["url"]) if w.get("url") else ""))
        if c.get("conflict"):
            lines.append("    !! %s; answer it in the desk pane" % c["conflict"])
        lines.extend(stale_card_lines(c))
        if c.get("policy"):  # issue #552
            lines.append("    " + mesh._pr_policy().policy_line(c["policy"]))
        for o in c["options"]:
            lines.append("    [%s%s] %s%s" % (o["letter"], ", rec" if o["rec"] else "", o["text"],
                                             ("   (downside: %s)" % o["downside"]) if o["downside"] else ""))
        return lines

    def screen(self):
        cards = self.shown = self.cards()
        self.cursor = max(0, min(self.cursor, len(cards) - 1))
        snap_called = called_list()
        lines = ["DECISIONS   %d open | %d called" % (len(cards), len(snap_called))]
        if not cards:
            lines.append("  no open calls")
        for i, c in enumerate(cards):
            lines += self.render_card(c, i == self.cursor)
        return lines

    def called_lines(self):
        rows = called_list()
        lines = ["Called (%d)" % len(rows)]
        for r in rows:
            b = {"relayed": "relayed %s" % r["time"], "queued": "queued (no live lane)", "reopened": "reopened",
                 "failed": "relay FAILED [t retry]",
                 "elsewhere": "answered elsewhere (%s)" % (r.get("where") or "unknown")}[r["badge"]]
            lines.append('  %s%s%s  "%s"  -> %s  %s%s%s%s' % (
                r["id"], ("  [%s]" % r["sourceTag"]) if r.get("sourceTag") else "",
                ("  [%s]" % (r["watch"].get("sourceKind") or "watch")) if r.get("watch") else "",
                r["verbatim"], ", ".join(r["relayedTo"]) or "?", b, ("  " + r["acted"]) if r["acted"] else "",
                ("  TASK -> %s" % r["forwarded"]) if r.get("forwarded") else "",
                ("  learned %s" % r["learned"]) if r.get("learned") else ""))
        return lines

    def moved_to(self, lines):
        """Issue #1052: the card to count, once: the human's key moved to it and `lines`, what fits on the screen, show
        it down to its question. The screen draws every card each second; drawing one counts nothing."""
        moved, self.moved = self.moved, None
        c = self.current()
        if not moved or not c or c["id"] != moved:
            return None
        card = self.render_card(c, True)
        head = card[:card.index("    " + c["question"]) + 1]
        return c if any(lines[i:i + len(head)] == head for i in range(len(lines))) else None

    def current(self):
        cards = self.shown
        if not cards:
            return None
        self.cursor = max(0, min(self.cursor, len(cards) - 1))
        return cards[self.cursor]

    def result_line(self, res):
        if res.get("status") == "amended":
            return "%s amended: no original answer relayed" % res["id"]
        return "%s %s -> %s" % (res["id"], res.get("verbatim", ""), "; ".join(
            "%s %s" % (k, classify(v)) for k, v in res.get("delivery", {}).items()))

    def do(self, key, arg=None):
        """Run one command; returns output lines (or None to quit)."""
        c = self.current()
        try:
            if key in ("q", "quit"):
                return None
            if key in ("j", "down", "k", "up"):
                self.cursor = max(0, self.cursor + (1 if key in ("j", "down") else -1))
                lines = self.screen()
                now = self.current()
                self.moved = now["id"] if now and (not c or now["id"] != c["id"]) else None
                return lines
            if key == "?":
                return HELP.split("\n")
            if key == "v":
                return self.called_lines()
            if key == "r":
                res = refresh_all(origin=origin_tui_key())
                out = ["refresh: %s; %d found, ungrounded: %d" % (res["request"], len(res["rows"]), res["ungrounded"])]
                for r in res["rows"]:
                    out.append('  %s  B: "%s" (%s)  approve: fleet decisions refresh choose %s B, then refresh '
                               'confirm %s' % (r["id"], r["b"]["quote"], r["b"]["source"], r["id"], r["id"]))
                return out
            if key == "l":
                res = learn_this(arg or None)
                return ["learn this: %s -> LEARN %s \"%s\"" % (res["id"], res["lid"], res["quote"])]
            if key == "t":
                outs = [self.result_line(retry(r["id"])) for r in called_list() if r["retry"]]
                return outs or ["nothing to retry"]
            if c is None:
                return ["no open calls"]
            if key in ("a", "b", "c", "d"):
                return [self.result_line(pick(c["id"], option=key, via="ui", frontend="tui",
                                                   version=c["pickVersion"]))] + self.screen()
            if key in ("o", "e"):
                if not arg:
                    return ["%s needs text" % key]
                return [self.result_line(pick(c["id"], text=arg, kind="own" if key == "o" else "edit",
                                              via="ui", frontend="tui",
                                                   version=c["pickVersion"]))] + self.screen()
            if key == "x":
                return [self.result_line(pick(c["id"], text=arg or None, refuse=True, via="ui", frontend="tui",
                                                   version=c["pickVersion"]))] + self.screen()
            if key == "s":
                return [snooze_text(snooze(c["id"], arg))] + self.screen()
        except PickChanged as e:
            return ["error: %s" % e] + self.screen()
        except (ValueError, PermissionError) as e:  # AlreadyAnswered and NotFound are ValueErrors too
            return ["error: %s" % e]
        return ["unknown key %r; ? for help" % key]


def _queue_plain(text):
    from fleet_decide_queue import plain
    return plain(text)


def tui_plain(stdin, out):
    t = Tui(out)
    out.write("\n".join(t.screen()) + "\n")
    for raw in stdin:
        raw = raw.rstrip("\n")
        if not raw.strip():
            continue
        key, _, arg = raw.strip().partition(" ")
        res = t.do(key, arg or None)
        if res is None:
            break
        out.write("\n".join(res) + "\n")
        out.flush()
    return 0


def tui_gum_one():
    cards = open_cards()[0]
    if not cards:
        print("no open calls")
        return 0
    c = cards[0]
    tui = Tui(sys.stdout)
    tui.shown = [c]
    labels = ["%s%s: %s" % (o["letter"], " (rec)" if o["rec"] else "", o["text"]) for o in c["options"]]
    labels += ["own answer...", "snooze 1d", "skip"]
    header = "\n".join(tui.render_card(c, True))
    p = subprocess.run(["gum", "choose", "--header", header] + labels,
                       stdout=subprocess.PIPE, universal_newlines=True)
    sel = p.stdout.strip()
    if not sel or sel == "skip":
        return 0
    if sel == "own answer...":
        q = subprocess.run(["gum", "input", "--placeholder", "own answer"], stdout=subprocess.PIPE,
                           universal_newlines=True)
        if not q.stdout.strip():
            return 0
        result = tui.do("o", q.stdout.strip())
    else:
        if sel == "snooze 1d":
            result = tui.do("s")
        else:
            try:
                picked = pick(c["id"], option=sel[0], version=c["pickVersion"], frontend="tui")
                result = ["%s %s" % (picked["id"], picked["verbatim"])]
            except (ValueError, OSError) as exc:
                result = ["error: " + str(exc)]
    print("\n".join(result))
    return 4 if result[0].startswith("error:") else 0


def tui_curses(one=False):
    import curses

    def prompt(scr, label):
        h, w = scr.getmaxyx()
        scr.move(h - 1, 0)
        scr.clrtoeol()
        scr.addstr(h - 1, 0, label[:w - 1])
        curses.echo()
        curses.curs_set(1)
        scr.timeout(-1)  # block: under the 1 s refresh timeout getstr returns early and the rest typed runs as keys
        try:
            s = scr.getstr(h - 1, min(len(label), w - 2), 400).decode("utf-8", "replace")
        finally:
            scr.timeout(1000)
            curses.noecho()
            curses.curs_set(0)
        return s.strip()

    def main(scr):
        curses.curs_set(0)
        scr.timeout(1000)
        t = Tui(None)
        msg, view = ["? for help"], "open"
        while True:
            t.width = max(20, scr.getmaxyx()[1] - 1)
            lines = t.called_lines() if view == "called" else t.screen()
            if one and view == "open":  # popup mode: the newest call only
                cards = t.shown
                t.cursor = 0
                lines = lines[:1] + (t.render_card(cards[0], True) if cards else ["  no open calls"])
            scr.erase()
            h, w = scr.getmaxyx()
            for i, ln in enumerate((lines + [""] + msg)[:h - 1]):
                attr = curses.A_BOLD if ln.startswith(">") or i == 0 else 0
                try:
                    scr.addstr(i, 0, ln[:w - 1], attr)
                except curses.error:
                    pass
            scr.refresh()
            on_screen = t.moved_to([] if one or view != "open" else (lines + [""] + msg)[:h - 1])
            if on_screen:
                fleet_call_shown.count_moved(on_screen)
            ch = scr.getch()
            if ch == -1:
                continue
            key = {curses.KEY_DOWN: "down", curses.KEY_UP: "up"}.get(ch, chr(ch) if 0 <= ch < 256 else "")
            if key == "v":
                view = "open" if view == "called" else "called"
                continue
            if view == "called" and key in ("a", "b", "c", "d", "o", "e", "x", "s"):
                continue
            arg = None
            if key == "o":
                arg = prompt(scr, "own answer (Enter sends, empty cancels): ")
                if not arg:
                    continue
            elif key == "l":
                rows = called_list()
                arg = prompt(scr, "learn this, call id [%s]: " % (rows[0]["id"] if rows else "none")) or None
            elif key == "e":
                cur = t.current()
                rec = (mesh.rec_option(cur["options"]) or {}).get("text", "") if cur else ""  # issue #59: rec is a flag
                arg = prompt(scr, "edit [%s]: " % rec) or None
                if not arg:
                    continue
            res = t.do(key, arg)
            if res is None:
                return
            msg = res[:1] if key not in ("?",) else res
            if one and key in ("a", "b", "c", "d", "o", "e", "x", "s") and not res[0].startswith("error"):
                return

    # mesh logs each delivery to stderr; on a curses screen that scribbles over the cards, so park it in a file
    err = open(state_path("decisions-tui.log"), "a")
    saved = os.dup(2)
    os.dup2(err.fileno(), 2)
    try:
        curses.wrapper(main)
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        err.close()
    return 0


# ---------------------------------------------------------------- CLI

def _print(res, as_json=False):
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(json.dumps(res))


def state_text(snap):
    t = Tui(None)
    lines = ["DECISIONS   %d open | %d called | %d snoozed" % (snap["openCount"], snap["calledCount"],
                                                                snap["snoozed"])]
    for c in snap["open"]:
        lines += t.render_card(c, False)
    return "\n".join(lines + t.called_lines())


HELP_FLAGS = ("-h", "--help")
COMMANDS = ("serve", "tui", "pick", "retry", "upkeep", "revise", "overtaken", "join", "snooze", "topic", "state", "queue",
            "lessons", "ll", "lc", "lr", "chat", "refresh-call", "ask", "find", "recent", "undelivered", "learn", "intake", "forward",
            "report", "desk",
            "desk-path", "doctor", "refresh")


def wants_help(rest):
    """issue #783: -h/--help anywhere before a `--` asks for usage; nothing after it runs."""
    for a in rest:
        if a == "--":
            return False
        if a in HELP_FLAGS:
            return True
    return False


def usage_for(cmd):
    """The docstring lines for one subcommand: its `fleet decisions <cmd>` lines and their indented continuations."""
    out, keep = [], False
    for ln in __doc__.split("\n"):
        if ln.startswith("  fleet decisions "):
            words = ln.split()
            keep = len(words) > 2 and words[2] == cmd
        elif not ln.startswith("   "):
            keep = False
        if keep:
            out.append(ln)
    return "\n".join(out) + "\n"


def flag_like(a):
    return a.startswith("-") and a != "-"


def refuse_flags(cmd, rest, allowed=()):
    """issue #783: an unknown flag is refused, never ignored or taken for an id or text."""
    for a in rest:
        if a == "--":
            return
        if flag_like(a) and a not in allowed:
            raise ValueError("%s: unknown flag %s; fleet decisions %s -h" % (cmd, a, cmd))


def need_id(cmd, rest):
    """issue #783: the call id comes first; a flag there is refused, never read as an id."""
    if rest and flag_like(rest[0]):
        raise ValueError("%s: unknown flag %s (the call id comes first); fleet decisions %s -h" % (cmd, rest[0], cmd))


def main(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__.split("\n\n", 1)[1])
        return 0 if args else 2
    cmd, rest = args[0], args[1:]
    if cmd in COMMANDS and wants_help(rest):  # issue #783: help before any action, on every subcommand
        sys.stdout.write(usage_for(cmd))
        if cmd == "desk":
            with open(DESK_SH) as f:
                sys.stdout.write("desk.sh verbs:\n" + "".join(f.readlines()[1:29]))
        return 0
    if cmd == "desk-path":  # issue #83: the one desk.sh the page and the desk both run
        if rest:
            sys.stderr.write("FAIL desk-path: unknown argument %s; fleet decisions desk-path -h\n" % rest[0])
            return 1
        print(DESK_SH)
        return 0
    if cmd == "desk-path":  # issue #83: the one desk.sh the page and the desk both run
        print(DESK_SH)
        return 0
    if cmd == "desk":  # issue #83: the desk runs this file, not a copy under a skills dir; same goal file as the page
        env = dict(os.environ)
        env["FLEET_DESK_GOAL"] = goal_path()
        os.execvpe("bash", ["bash", DESK_SH] + rest, env)
    try:
        if cmd == "serve":
            port, bind, op = None, "127.0.0.1", False
            i = 0
            while i < len(rest):
                if rest[i] == "--port":
                    port = int(rest[i + 1])
                    i += 2
                elif rest[i] == "--bind":
                    bind = rest[i + 1]
                    i += 2
                elif rest[i] == "--open":
                    op = True
                    i += 1
                else:
                    raise ValueError("unknown serve flag %s" % rest[i])
            return serve(port, bind, op)
        if cmd == "tui":
            refuse_flags(cmd, rest, ("--one", "--plain"))
            human_only("answer calls")
            if "--plain" in rest or not sys.stdin.isatty():
                return tui_plain(sys.stdin, sys.stdout)
            if "--one" in rest and shutil.which("gum"):
                return tui_gum_one()
            return tui_curses(one="--one" in rest)
        if cmd == "pick":
            human_only("answer calls")
            import fleet_call_labels
            if fleet_call_labels.reached_human():
                fleet_call_labels.record([], typed=True)
            mesh.check_no_quiz()
            need_id(cmd, rest)
            if not rest:
                raise ValueError("usage: pick <id> [--version TOKEN] [--frontend info-pane|lc-tui] <letter|--text T|--edit T|--refuse [why]>")
            cid, r = rest[0], rest[1:]
            binding, fe = {}, "cli"
            while r and r[0] in ("--rev", "--version", "--frontend") and len(r) >= 2:
                if r[0] == "--frontend":  # issue #741: the info pane and the lc TUI name themselves for the log
                    if r[1] not in PICK_FRONTENDS:
                        raise ValueError("--frontend must be one of %s" % ", ".join(PICK_FRONTENDS))
                    fe = r[1]
                else:
                    binding[{"--rev": "rev", "--version": "version"}[r[0]]] = r[1]
                r = r[2:]
            if r and flag_like(r[0]) and r[0] not in ("--text", "--edit", "--refuse"):
                raise ValueError("pick: unknown flag %s; fleet decisions pick -h" % r[0])
            if r[:1] == ["--text"] and len(r) >= 2:
                res = pick(cid, text=r[1], kind="own", via="ui", frontend=fe, **binding)
            elif r[:1] == ["--edit"] and len(r) >= 2:
                res = pick(cid, text=r[1], kind="edit", via="ui", frontend=fe, **binding)
            elif r[:1] == ["--refuse"] and "--text" not in r:
                res = pick(cid, text=r[1] if len(r) > 1 else None, refuse=True, via="ui", frontend=fe, **binding)
            elif len(r) == 1:
                res = pick(cid, option=r[0], via="ui", frontend=fe, **binding)
            else:
                raise ValueError("usage: pick <id> [--version TOKEN] [--frontend info-pane|lc-tui] <letter|--text T|--edit T|--refuse [why]>")
            print("%s %s: %s" % (res["id"], res["status"], json.dumps(res["delivery"])))
            for n in res.get("notes") or []:
                sys.stderr.write("WARN %s\n" % n)
            return 0
        if cmd == "learn":
            refuse_flags(cmd, rest)
            if len(rest) > 1:
                raise ValueError("learn: one call id at most; fleet decisions learn -h")
            human_only("learn this")
            _print(learn_this(rest[0] if rest else None))
            return 0
        if cmd == "intake":
            human_only("take in WATCH items")
            refuse_flags(cmd, rest)
            text = sys.stdin.read() if (not rest or rest == ["-"]) else " ".join(rest)
            res = intake(text)
            record_printed(res["settled"], lambda: _print(res, as_json=True))
            for h in res.get("why") or []:  # issue #193: never a silent skip
                exp = h.get("expected")
                exp = (" | ".join(exp) if isinstance(exp, list) else exp) if exp else ""
                sys.stderr.write("intake skipped: %s\n  why: %s\n%s" % (
                    h["line"], h["why"], "  expected: %s\n" % exp if exp else ""))
            for u in res.get("unreached") or []:
                sys.stderr.write("intake: nobody to refresh %s (asker %s): %s\n" % (
                    " ".join(u["ids"]), u["to"] or "unknown", u["why"]))
            if res.get("holds"):  # issue #781: say once where these belong
                sys.stderr.write("intake: %d lane hold line(s) recorded: %s\n" % (len(res["holds"]), HOLD_NOTE))
            return 0
        if cmd == "forward":
            if rest:
                raise ValueError("forward: unknown argument %s; fleet decisions forward -h" % rest[0])
            human_only("forward answered task calls")
            done = forward_answered()
            record_printed(done, lambda: _print(done, as_json=True))
            return 0
        if cmd == "upkeep":
            if rest:
                raise ValueError("upkeep: unknown argument %s; usage: fleet decisions upkeep" % rest[0])
            from fleet_watch import run_call_upkeep
            result = run_call_upkeep()
            _print(result)
            return 1 if result.get("upkeepErrors") else 0
        if cmd == "retry":
            need_id(cmd, rest)
            if len(rest) != 1:
                raise ValueError("usage: retry <id>")
            human_only("retry relays")
            res = retry(rest[0])
            if res["status"] == "amended":
                print("%s amended: no original answer relayed" % res["id"])
            else:
                print("%s %s: %s" % (res["id"], res["status"], json.dumps(res["delivery"])))
            return 0
        if cmd == "queue":
            import fleet_decide_queue
            return fleet_decide_queue.main(rest)
        if cmd == "chat":  # issue #956: the DECIDE chat as cards (read-only, any role)
            import fleet_decide_chat
            return fleet_decide_chat.main(rest)
        if cmd == "lessons":  # issue #502
            import fleet_decide_lessons
            return fleet_decide_lessons.main(rest)
        if cmd == "ll":  # issue #141/#283: every open call, one block each (read-only, any role)
            import fleet_calls_table
            return fleet_calls_table.main(rest)
        if cmd == "lc":  # issue #612: the ll calls condensed to one line each (read-only, any role)
            import fleet_calls_table
            return fleet_calls_table.main_lc(rest)
        if cmd == "lr":  # issue #758: the ll calls one line each with the rec's own text (read-only, any role)
            import fleet_calls_table
            return fleet_calls_table.main_lr(rest)
        if cmd == "refresh-call":  # issue #140: decision_refresh from a shell (a lane started before the tool existed)
            need_id(cmd, rest)
            if not rest:
                raise ValueError("usage: refresh-call <id> [--note N] [--host H] [--ttl D] "
                                 "[--recheck-after T] [--by NAME]")
            args, i = {"id": rest[0]}, 1
            flags = {"--note": "note", "--host": "host", "--ttl": "ttl", "--recheck-after": "recheckAfter",
                     "--by": "from"}
            while i < len(rest):
                if rest[i] not in flags or i + 1 >= len(rest):
                    raise ValueError("refresh-call: unknown or empty flag %s" % rest[i])
                args[flags[rest[i]]] = rest[i + 1]
                i += 2
            host = args.pop("host", None)
            if host is not None:  # issue #471: re-read the pinned ref on this host and keep the host on the call
                subj = (mesh.get_decision(rest[0]) or {}).get("subject")
                if not isinstance(subj, dict) or not subj.get("ref"):
                    raise ValueError("refresh-call --host: %s has no subject to read" % rest[0])
                args["subject"] = {"ref": subj["ref"], "host": host}
            args.setdefault("from", mesh.acting_name())
            print(mesh.t_decision_refresh(args))
            return 0
        if cmd == "revise":  # issue #60: the one revise path; desk.sh revise calls this
            need_id(cmd, rest)
            if not rest:
                raise ValueError("usage: revise <id> [--question Q] [--summary S] [--options-json JSON] --why W [--source S] [--by NAME]")
            cid, kw, i = rest[0], {}, 1
            flags = {"--question": "question", "--options-json": "options", "--claims-json": "claims", "--why": "why",
                     "--source": "source", "--by": "by", "--summary": "summary"}
            while i < len(rest):
                if rest[i] not in flags or i + 1 >= len(rest):
                    raise ValueError("revise: unknown or empty flag %s" % rest[i])
                k, v = flags[rest[i]], rest[i + 1]
                kw[k] = json.loads(v) if k in ("options", "claims") else v
                i += 2
            if "by" in kw:
                kw["by"] = mesh.canonical_name(kw["by"])
            me = mesh.acting_name()
            if kw.get("by", me) != me and not (me in (mesh.desk_name(), mesh.HUMAN)
                                               and mesh.human_caller(allow_decide=True)):
                raise PermissionError("%s can't revise as %s: only %s or the human passes --by for someone else"
                                      % (me, kw["by"], mesh.desk_name()))
            mesh.refuse_name_claim(kw.get("by"), "revise a call")
            _print(revise(cid, **kw))
            return 0
        if cmd == "join":  # issue #925; desk.sh join calls this
            mesh.overtaken_fence("join calls")
            if rest[:1] == ["--undo"]:
                if len(rest) != 2:
                    raise ValueError("one call id is required: join --undo <id>")
                left = mesh.unjoin_decision(rest[1])
                print("%s left its join%s" % (rest[1], "; still joined: " + " ".join(left) if len(left) > 1 else ""))
                return 0
            if len(rest) < 2 or any(a.startswith("-") for a in rest):
                raise ValueError("two or more call ids are required: join <id> <id>...")
            meta = calls_meta()
            tasks = [cid for cid in rest if (meta.get(mesh.canonical_id(cid)) or meta.get(cid) or {}).get("kind")
                     in TASK_KINDS]
            if tasks:  # its yes forwards one TASK to ROUTE; a join would hide which call carried it
                raise mesh.Refused("%s forwards a task on a yes: answer each one on its own" % " ".join(tasks))
            rows = mesh.join_decisions(rest, mesh.acting_name())
            print("joined %s: one answer to any of them answers each asker under its own id"
                  % " ".join(r["id"] for r in rows))
            return 0
        if cmd == "overtaken":  # issue #384; desk.sh overtaken calls this
            need_id(cmd, rest)
            mesh.overtaken_fence()
            flags = dict(zip(rest[1::2], rest[2::2]))
            if (len(rest) not in (3, 5) or len(flags) != len(rest) // 2
                    or set(flags) not in ({"--reason"}, {"--rule"}, {"--rule", "--option"})):
                raise ValueError("a call id and a reason are required: overtaken <id> --reason \"<why>\", or "
                                 "overtaken <id> --rule \"<rule>\" [--option a]")
            rule = _closing_rule(rest[0], flags["--rule"], flags.get("--option")) if "--rule" in flags else None
            reason = flags.get("--reason") if rule is None else "DECIDE went by a standing rule, %s%s" % (
                rule["rule"], ", option %s" % rule["option"] if "option" in rule else "")
            res = overtaken(rest[0], reason, rule)
            print("%s closed as overtaken: %s; told: %s" % (" ".join(res["ids"]), res["reason"], json.dumps(res["told"])))
            for n in res["notes"]:
                sys.stderr.write("WARN %s\n" % n)
            return 0
        if cmd == "snooze":  # issue #859: a time of the human's choosing, default one day, on the table
            usage = "usage: snooze <id> [when|minutes] | snooze --topic NAME [when]"
            if rest[:1] == ["--topic"]:
                if len(rest) < 2:
                    raise ValueError(usage)
                human_only("snooze calls")
                print(snooze_text(snooze_topic(rest[1], " ".join(rest[2:]) or None)))
                return 0
            need_id(cmd, rest)
            refuse_flags(cmd, rest[1:])
            if not rest:
                raise ValueError(usage)
            human_only("snooze calls")
            when = " ".join(rest[1:])
            if re.fullmatch(r"\d+(\.\d+)?", when):
                res = snooze(rest[0], minutes=float(when))
            else:
                res = snooze(rest[0], when or None)
            print(snooze_text(res))
            return 0
        if cmd == "topic":  # issue #859: DECIDE or the human sets, changes or clears (-) a call's topic
            need_id(cmd, rest)
            refuse_flags(cmd, rest[1:])
            if len(rest) != 2:
                raise ValueError("usage: topic <id> NAME|-")
            human_only("set a call's topic")
            res = set_topic(rest[0], rest[1])
            print("%s topic: %s" % (res["id"], res["topic"] or "(inferred)"))
            return 0
        if cmd == "state":
            refuse_flags(cmd, rest, ("--json",))
            if any(not flag_like(a) for a in rest):
                raise ValueError("usage: state [--json]")
            snap = snapshot()
            print(json.dumps(snap, indent=2) if "--json" in rest else state_text(snap))
            return 0
        if cmd == "undelivered":  # issue #1126: answers that have not reached every asker (read-only, any role)
            if rest:
                raise ValueError("undelivered: unknown argument %s; usage: undelivered" % rest[0])
            import fleet_decide_after_compact
            print(fleet_decide_after_compact.undelivered_text())
            return 0
        if cmd == "recent":  # issue #953: answered calls, newest first (read-only, any role)
            as_json, limit, width = recent_args(rest)
            rows = recent(limit)
            if as_json:
                print(json.dumps(rows, indent=2))
            else:
                if width is None:
                    import fleet_calls_table
                    width = fleet_calls_table.term_width()
                print(recent_text(rows, width))
            return 0
        if cmd == "find":
            refuse_flags(cmd, rest)
            hits = find(" ".join(rest))
            if not hits:
                print("no past decision matches")
                return 1
            for h in hits:
                print('%s%s [%s] %s -> "%s"' % (h["id"], " (exact repeat)" if h["exact"] else "", h.get("at"),
                                                h.get("question"), h.get("verbatim")))
            return 0
        if cmd == "ask":
            usage = "usage: ask \"<question>\" [--options a,b] [--wait] [--timeout 30m] [--source S] [--send-approval true|false] [--summary S] [--follow-up-to Q12]"
            if not rest:
                raise ValueError(usage)
            mesh.check_question(rest[0])  # issue #610: refuse an empty or flag-only question before anything runs
            q, opts, allow, wait, timeout, new, src = rest[0], [], None, False, 1800.0, False, None
            send_approval, summary, parent = None, None, None
            i = 1
            while i < len(rest):
                f = rest[i]
                if f == "--options":
                    # the comma in "(a, rec) keep it" separates no options (issue #1195)
                    opts = [o.strip() for o in re.split(r",(?!\s*rec(?:ommended)?\s*[\)\]])", rest[i + 1], flags=re.I)
                            if o.strip()]
                    i += 2
                elif f == "--allow":
                    allow = [o.strip() for o in rest[i + 1].split(",") if o.strip()]
                    i += 2
                elif f == "--timeout":
                    timeout = parse_duration(rest[i + 1])
                    i += 2
                elif f == "--wait":
                    wait = True
                    i += 1
                elif f == "--new":
                    new = True
                    i += 1
                elif f == "--source" and i + 1 < len(rest):
                    src = rest[i + 1]
                    i += 2
                elif f == "--summary" and i + 1 < len(rest):
                    summary = mesh.clean_summary(rest[i + 1])
                    i += 2
                elif f == "--follow-up-to" and i + 1 < len(rest):
                    parent = rest[i + 1]
                    i += 2
                elif f == "--send-approval" and i + 1 < len(rest) and rest[i + 1] in ("true", "false"):
                    send_approval = rest[i + 1] == "true"
                    i += 2
                else:
                    raise ValueError("unknown or invalid ask flag %s" % f)
            return ask(q, opts, allow, wait, timeout, new, source=src, send_approval=send_approval, summary=summary,
                       follow_up_to=parent)
        if cmd == "report":
            need_id(cmd, rest)
            if len(rest) < 2 or rest[1] not in ("ok", "fail"):
                raise ValueError("usage: report <id> ok|fail [note]")
            print(mesh.t_decision_report({"id": rest[0], "ok": rest[1] == "ok", "note": " ".join(rest[2:])}))
            return 0
        if cmd == "doctor":
            refuse_flags(cmd, rest, ("--apply", "--json"))
            if any(not flag_like(a) for a in rest):
                raise ValueError("usage: doctor [--apply] [--json]")
            import fleet_decisions_doctor as doc
            return doc.main(rest)
        if cmd == "refresh":
            if rest[:1] in (["choose"], ["confirm"]):
                need_id("refresh %s" % rest[0], rest[1:])
                if len(rest) != (3 if rest[0] == "choose" else 2) or (rest[0] == "choose" and rest[2] not in ("A", "B")):
                    raise ValueError("usage: refresh choose <id> A|B | refresh confirm <id>")
            elif rest not in ([], ["--json"]):
                raise ValueError("refresh: unknown argument %s; usage: refresh [--json] | refresh choose <id> A|B "
                                 "| refresh confirm <id>" % next(a for a in rest if a != "--json"))
            if rest[:1] == ["choose"]:
                human_only("approve refresh rows")
                _print(refresh_choose(rest[1], rest[2]))
                return 0
            if rest[:1] == ["confirm"]:
                human_only("approve refresh rows")
                res = refresh_confirm(rest[1])
                _print(res)
                return 0
            human_only("refresh all")
            res = refresh_all(origin=cli_refresh_origin())
            if "--json" in rest:
                print(json.dumps(res, indent=2))
            else:
                print("refresh: %s" % res["request"])
                for r in res["rows"]:
                    print("  %s  A: %s\n       B: %s \"%s\" (%s, %s)" % (r["id"], r["question"], r["b"]["kind"],
                                                                     r["b"]["quote"], r["b"]["source"], r["b"]["at"]))
                print("  ungrounded: %d" % res["ungrounded"])
            return 0
    except mesh.TabledDecision as e:
        sys.stderr.write("refused: %s\n" % e)
        return EXIT_ALREADY
    except mesh.Overtaken as e:
        sys.stderr.write("closed: %s\n" % e)
        return EXIT_ALREADY
    except AlreadyAnswered as e:
        sys.stderr.write("already answered: %s\n" % e)
        return EXIT_ALREADY
    except PickChanged as e:
        sys.stderr.write("FAIL %s\n%s\n" % (e, "\n".join(Tui.render_card(None, e.card, False))))
        return 4
    except PermissionError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 4
    except (ValueError, NotFound, IndexError) as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    sys.stderr.write("unknown command %s; fleet decisions -h\n" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
