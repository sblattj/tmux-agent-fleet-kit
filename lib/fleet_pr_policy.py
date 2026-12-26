#!/usr/bin/env python3
"""fleet pr-policy: the PR action policy that prefills a PR call's suggested action (issue #552).

  check [FILE]         validate the policy file (default: the one in the fleet config dir); exit 1 when it is broken
  show [--json]        print the rows in match order
  dry-run [--json]     for each open call with PR facts: the pick the current file prefills and the row that matched,
                       or "no row fits: asked as today". Read-only: no store write, no subject read, no message
  path                 print where the policy file lives
  example              print the shipped example (docs/pr-policy.example.json)

File: ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/pr-policy.json, {"rows": [...]} (FLEET_PR_POLICY
overrides the path). A row: {"id", "when": {fact: value}, "action", "body"?, "note"?}. The first row whose `when`
facts all match wins; a fact the call does not carry never matches. A value is a scalar (equal), a list (any of), or
for a count {"min": n, "max": n}.

A lane passes the facts with decision_open `pr` and tags each option with an `action`. On open (and on a revise that
changes the options) the matched row moves the call's rec to the option with that action and records
`policy: {row, action, letter, rule, note, body?, askerRec}` on the row; the letters and their order never change
(#59). That is only the suggestion: nothing posts until the human picks in DECIDE, and the #140 STALE and
subject-moved refusals apply to the pick as to any other. No file, a broken file or no matching row: the call is asked
as today, and decision_open never fails over the policy file.
"""
import json
import os
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EXAMPLE = os.path.join(ROOT, "docs", "pr-policy.example.json")

LOCAL_ACTIONS = ("close-overtaken", "refresh")  # picks that post nothing: the lane refreshes or closes its own call
ACTIONS = ("approve", "request-changes", "comment", "merge", "reply-resolve", "close-overtaken", "refresh")
SEVERITY = ("none", "low", "medium", "high")
# fact -> type: "bool", "int" (a count) or a tuple of allowed strings. Words follow the PR loop snapshot (INTERFACES.md
# "PR loops"): role author|reviewer, state, build, reviewState.
FACTS = {
    "ask": ("review", "merge", "threads"),           # what the call asks the human to post
    "role": ("author", "reviewer"),                  # our side of the PR (the loop's `as`)
    "draft": "bool",
    "state": ("open", "merged", "declined", "closed"),
    "headMoved": "bool",                             # the head moved since the reviewed sha
    "build": ("passing", "failing", "unknown"),
    "reviewState": ("approved", "needs-work", "pending"),
    "openThreads": "int",
    "botThreads": "int",                             # unresolved review-bot threads
    "findings": SEVERITY,                            # the highest finding severity in the review
    "severe": "bool",                                # a finding loses data, gives wrong results or side effects,
                                                     # or opens a security or cross-tenant hole (verified)
    "processOnly": "bool",                           # the only concern is process (a missing design sign-off)
}
ROW_KEYS = ("id", "when", "action", "body", "note")


def config_dir():
    return os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet")


def policy_path():
    return os.environ.get("FLEET_PR_POLICY") or os.path.join(config_dir(), "pr-policy.json")


def _value_ok(kind, v):
    if kind == "bool":
        return isinstance(v, bool)
    if kind == "int":
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return isinstance(v, str) and v in kind


def _kind_text(kind):
    return {"bool": "true or false", "int": "a count (0 or more)"}.get(kind) if isinstance(kind, str) \
        else "one of " + ", ".join(kind)


def _clean_when(when, label):
    if not isinstance(when, dict):
        raise ValueError("%s: when must be an object of facts" % label)
    for fact, cond in when.items():
        kind = FACTS.get(fact)
        if kind is None:
            raise ValueError("%s: unknown fact %r (facts: %s)" % (label, fact, ", ".join(FACTS)))
        if isinstance(cond, list):
            ok = bool(cond) and all(_value_ok(kind, v) for v in cond)
        elif isinstance(cond, dict):
            ok = kind == "int" and cond and set(cond) <= {"min", "max"} and all(_value_ok("int", v)
                                                                                for v in cond.values())
        else:
            ok = _value_ok(kind, cond)
        if not ok:
            raise ValueError("%s: %s must be %s%s" % (label, fact, _kind_text(kind),
                                                      ", a list of them, or {min, max}" if kind == "int"
                                                      else " or a list of them"))
    return when


def validate(doc):
    """{"rows": [...]} -> the rows, in file order. Raises ValueError naming the first bad row."""
    if not isinstance(doc, dict) or not isinstance(doc.get("rows"), list):
        raise ValueError('the policy must be an object {"rows": [...]}')
    seen, rows = set(), []
    for i, row in enumerate(doc["rows"], 1):
        label = "row %d" % i
        if not isinstance(row, dict):
            raise ValueError("%s: not an object" % label)
        rid = row.get("id")
        if not isinstance(rid, str) or not rid.strip() or len(rid) > 60 or any(c.isspace() for c in rid):
            raise ValueError("%s: id must be one short word" % label)
        label = "row %s" % rid
        if rid in seen:
            raise ValueError("%s: duplicate id" % label)
        seen.add(rid)
        extra = set(row) - set(ROW_KEYS)
        if extra:
            raise ValueError("%s: unknown key(s) %s" % (label, ", ".join(sorted(extra))))
        if row.get("action") not in ACTIONS:
            raise ValueError("%s: action must be one of %s" % (label, ", ".join(ACTIONS)))
        _clean_when(row.get("when"), label)
        for k in ("body", "note"):
            if row.get(k) is not None and not isinstance(row[k], str):
                raise ValueError("%s: %s must be text" % (label, k))
        rows.append({k: row[k] for k in ROW_KEYS if row.get(k) is not None})
    return rows


def load(path=None):
    """(rows, error). No file: ([], None), asked as today. A broken file: ([], "<why>"), never an exception."""
    path = path or policy_path()
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return [], None
    except OSError as e:
        return [], "%s: %s" % (path, e.strerror or e)
    except UnicodeError as e:
        return [], "%s: not UTF-8 text (%s)" % (path, e)
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as e:
        return [], "%s: not valid JSON (%s)" % (path, e)
    try:
        return validate(doc), None
    except ValueError as e:
        return [], "%s: %s" % (path, e)


def clean_facts(v):
    """decision_open `pr` -> the facts dict (None when absent). Raises ValueError on a bad fact."""
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError("`pr` must be an object of PR facts (%s)" % ", ".join(FACTS))
    out = {}
    for fact, val in v.items():
        kind = FACTS.get(fact)
        if kind is None:
            raise ValueError("`pr`: unknown fact %r (facts: %s)" % (fact, ", ".join(FACTS)))
        if val is None:
            continue
        if not _value_ok(kind, val):
            raise ValueError("`pr.%s` must be %s" % (fact, _kind_text(kind)))
        out[fact] = val
    return out or None


def clean_action(v):
    if v is None:
        return None
    if v not in ACTIONS:
        raise ValueError("an option's `action` must be one of %s (got %r)" % (", ".join(ACTIONS), v))
    return v


def _cond_ok(cond, have):
    if isinstance(cond, list):
        return have in cond
    if isinstance(cond, dict):
        return isinstance(have, int) and have >= cond.get("min", have) and have <= cond.get("max", have)
    return have == cond


def match(rows, facts):
    """The first row whose `when` facts all match `facts`, else None. A fact the call lacks never matches."""
    facts = facts or {}
    for row in rows or []:
        when = row.get("when") or {}
        if all(fact in facts and _cond_ok(cond, facts[fact]) for fact, cond in when.items()):
            return row
    return None


def _cond_text(fact, cond):
    """'draft=true', 'findings=low|medium', 'botThreads>=1', 'openThreads>=1 openThreads<=3'."""
    if isinstance(cond, list):
        return "%s=%s" % (fact, "|".join(json.dumps(c) if isinstance(c, bool) else str(c) for c in cond))
    if isinstance(cond, dict):
        return " ".join("%s%s%s" % (fact, op, cond[k]) for k, op in (("min", ">="), ("max", "<=")) if k in cond)
    return "%s=%s" % (fact, json.dumps(cond) if isinstance(cond, bool) else cond)


def rule_text(row):
    """'draft=true severe=true -> request-changes' (what the card shows as the matched row)."""
    when = " ".join(_cond_text(k, v) for k, v in (row.get("when") or {}).items()) or "any PR call"
    return "%s -> %s" % (when, row["action"])


def prefill(options, facts, rows):
    """(options, policy) for a call. The matched row's action moves rec to the first option with that action; letters
    and order are kept. policy is None when no row fits; letter is None when no option offers the row's action."""
    row = match(rows, facts)
    if row is None:
        return options, None
    asker = next((o.get("letter") for o in options if o.get("rec")), None)
    pick = next((o for o in options if o.get("action") == row["action"]), None)
    pol = {"row": row["id"], "action": row["action"], "letter": pick.get("letter") if pick else None,
           "rule": rule_text(row), "askerRec": asker}
    for k in ("note", "body"):
        if row.get(k):
            pol[k] = row[k]
    if pick is None:
        return options, pol
    return [dict(o, rec=o is pick) for o in options], pol


def apply(rec):
    """Prefill a decisions row in place from its `pr` facts and the policy file (open and revise). A broken or missing
    file leaves the call as the asker sent it."""
    rec.pop("policy", None)
    if not rec.get("pr"):
        return rec
    try:
        rows, err = load()
        if err or not rows:
            return rec
        opts, pol = prefill(list(rec.get("options") or []), rec["pr"], rows)
    except Exception:  # noqa: BLE001 - a policy problem never fails a call: it is asked as today
        return rec
    if pol:
        rec["options"] = opts
        rec["policy"] = pol
    return rec


def asker_options(options, pol):
    """The options as the asker sent them: the rec moved back to the asker's own letter (before a re-prefill)."""
    if not pol or not pol.get("letter"):
        return list(options or [])
    mine = pol.get("askerRec")
    return [dict(o, rec=o.get("letter") == mine) for o in options or []]


def same_but_rec(a, b):
    """Two option lists that differ only in where the rec flag sits."""
    strip = lambda opts: [{k: v for k, v in o.items() if k != "rec"} for o in opts or []]  # noqa: E731
    return strip(a) == strip(b)


def policy_line(pol):
    """The card line: 'policy: row draft-default (draft=true -> comment) -> b; nothing posts until you pick'."""
    if not pol:
        return ""
    pick = ("prefilled %s" % pol["letter"]) if pol.get("letter") else ("no option offers %s" % pol["action"])
    if pol.get("letter") and pol.get("askerRec") and pol["askerRec"] != pol["letter"]:
        pick += " (asker rec %s)" % pol["askerRec"]
    return "policy: row %s (%s), %s%s; nothing posts until you pick" % (
        pol["row"], pol.get("rule") or pol["action"], pick, (", body: " + pol["body"]) if pol.get("body") else "")


def notice_segment(pol):
    """The desk notice segment: ' policy: row draft-default -> comment (b)'."""
    if not pol:
        return ""
    return " policy: row %s -> %s (%s)" % (pol["row"], pol["action"], pol.get("letter") or "no option offers it")


# ---------------------------------------------------------------- CLI

def _mesh():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_mesh
    return fleet_mesh


def open_rows():
    mesh = _mesh()
    latest = {}
    for row in mesh.decisions(repair=False):  # read-only: never finish a journal or move a damaged store
        if isinstance(row, dict) and row.get("id"):
            latest[row["id"]] = row
    return sorted((r for r in latest.values() if r.get("status") == "open"), key=lambda r: r.get("at") or "")


def dry_run(rows):
    """One entry per open call with PR facts: {id, question, row, rule, action, letter, text, cardRec}. Read-only:
    a subject the store already saw move (subjectChangedAt) counts as headMoved; nothing is re-read."""
    mesh = _mesh()
    out, bare = [], 0
    for r in open_rows():
        facts = r.get("pr")
        if not facts:
            bare += 1
            continue
        facts = dict(facts)
        if r.get("subjectChangedAt"):
            facts["headMoved"] = True
        opts = mesh.option_list(r)
        card = next((o["letter"] for o in opts if o.get("rec")), None)
        new, pol = prefill(opts, facts, rows)
        pick = next((o for o in new if pol and o.get("letter") == pol.get("letter")), None)
        out.append({"id": r["id"], "question": r.get("question"), "row": pol["row"] if pol else None,
                    "rule": pol["rule"] if pol else None, "action": pol["action"] if pol else None,
                    "letter": pol.get("letter") if pol else None, "text": pick["text"] if pick else None,
                    "cardRec": card})
    return out, bare


def _dry_text(entries, bare, path):
    lines = ["PR action policy dry run (%s); nothing is posted or changed" % path]
    for e in entries:
        if not e["row"]:
            lines.append("%s  no row fits: asked as today" % e["id"])
            continue
        pick = ("pick %s: %s" % (e["letter"], e["text"])) if e["letter"] else "no option offers %s" % e["action"]
        diff = "" if not e["letter"] or e["letter"] == e["cardRec"] else "; card shows %s" % (e["cardRec"] or "no rec")
        lines.append("%s  %s  (row %s: %s)%s" % (e["id"], pick, e["row"], e["rule"], diff))
    if not entries:
        lines.append("no open call carries PR facts")
    if bare:
        lines.append("%d open call%s without PR facts (not a PR call, or opened without `pr`)" % (bare, "" if bare == 1
                                                                                                  else "s"))
    return "\n".join(lines)


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__.split("\n\n", 1)[1])
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    as_json = "--json" in rest
    if cmd == "path":
        print(policy_path())
        return 0
    if cmd == "example":
        with open(EXAMPLE) as f:
            sys.stdout.write(f.read())
        return 0
    if cmd == "check":
        files = [a for a in rest if not a.startswith("--")]
        path = files[0] if files else policy_path()
        if not os.path.exists(path):
            print("no policy file at %s: every PR call is asked as today (start from `fleet pr-policy example`)" % path)
            return 1 if files else 0
        rows, err = load(path)
        if err:
            print("BROKEN: " + err)
            return 1
        print("OK: %d rows in %s" % (len(rows), path))
        return 0
    if cmd in ("show", "dry-run"):
        path = policy_path()
        rows, err = load(path)
        if err:
            print("BROKEN: " + err, file=sys.stderr)
            return 1
        if cmd == "show":
            if as_json:
                print(json.dumps({"path": path, "rows": rows}, indent=2))
            else:
                print("%s (%d rows, first match wins)" % (path, len(rows)))
                for r in rows:
                    print("  %s: %s%s" % (r["id"], rule_text(r), ("  # " + r["note"]) if r.get("note") else ""))
            return 0
        entries, bare = dry_run(rows)
        if as_json:
            print(json.dumps({"path": path, "calls": entries, "withoutFacts": bare}, indent=2))
        else:
            print(_dry_text(entries, bare, path))
        return 0
    print("fleet pr-policy: unknown command %r (check, show, dry-run, path, example)" % cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
