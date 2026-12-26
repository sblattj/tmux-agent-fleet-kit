#!/usr/bin/env python3
"""PR sweep repo allowlist (issue #354): the PR sweep and every pr-loop act only on repos the human listed.

watch.json:
  "prSweep": {"repos": ["owner/repo", ...],            the actual list: exact names, matched case-insensitively
                                                       against the repo part of a pr-loop key (github owner/repo,
                                                       bitbucket workspace/slug, gitlab group/sub/project, ado
                                                       org/project/repo). Missing or [] = nothing is babysat.
              "suggestedRepos": ["owner/repo", ...],   written by the sweep: repos where discovery saw the human's
                                                       open PRs that are not on the list. A suggestion does nothing
                                                       on its own.
              ...}

The ask: when the suggestion holds a repo that was not offered before, the sweep opens one DECIDE call "Babysit PRs
in these repos? +A +B" with (a) accept all, (b) pick (type +owner/repo), (c) keep as is. One call at a time. Only the
human's own answer (fleet_watch_repos._authentic: a `fleet decisions pick`/UI row, or the desk's own decision_answer)
copies repos into prSweep.repos; every change is appended to $FLEET_STATE/pr-sweep/repos-log.jsonl with who decided.
The human can also run, in their own shell (agent roles but DECIDE are refused):

  fleet pr-loop repos ls [--json]              the list, the suggestion and the pending call
  fleet pr-loop repos accept <repo>...         add to prSweep.repos (and drop from suggestedRepos). The first accept
                                               on a fleet with no watch.json (#505) makes the file and turns PR lanes
                                               on, as an accept of the DECIDE call does
  fleet pr-loop repos drop <repo>...           remove from prSweep.repos
  fleet pr-loop repos suggest [--json] ...     issue #369: rank repos by how much lands through merged PRs (read-only
                                               on GitHub; any role). The ranking (pr-sweep/repos-rank.json) joins the
                                               suggestion: qualifying repos not on the list are offered first, with
                                               their numbers (fleet_pr_repos_rank).

State: $FLEET_STATE/pr-sweep/repos-ask.json {"pending": {callId, offered, at}, "offered": [...], "lastCallId",
"lastOutcome"}. watch.json is rewritten in place (tmp + rename, mode kept); a file with comments is never
rewritten: the suggestion still shows in `repos ls` and the call, and accept says to edit the file by hand.
Python 3.9+ stdlib only.
"""
import datetime
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

NO_LIST = ("no prSweep.repos in watch.json: the PR sweep babysits no PR until the human lists repos "
           "(answer the sweep's DECIDE call, or run `fleet pr-loop repos accept owner/repo` in your own shell)")
OPTIONS = ["accept all: babysit PRs in every suggested repo",
           "pick: type the repos to take, like +owner/repo",
           "keep as is: change nothing"]
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}(/[A-Za-z0-9._ -]{1,100}){1,3}")


def state_dir(state=None):
    return state or os.environ.get("FLEET_STATE") or os.path.expanduser("~/.local/state/fleet")


def watch_path(state=None):
    return os.path.join(state_dir(state), "watch.json")


def paths(state=None):
    d = os.path.join(state_dir(state), "pr-sweep")
    return {"ask": os.path.join(d, "repos-ask.json"), "log": os.path.join(d, "repos-log.jsonl")}


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def valid_repo(r):
    return isinstance(r, str) and bool(_REPO.fullmatch(r)) and not r.endswith(" ")


def repo_of(key):
    """The repo part of a pr-loop key: everything before the last '#'."""
    s = str(key or "")
    return s.rsplit("#", 1)[0] if "#" in s else s


def allow_list(cfg):
    """The actual list (prSweep.repos) of a prSweep block; [] when missing, empty or malformed."""
    v = (cfg or {}).get("repos") if isinstance(cfg, dict) else None
    return [r for r in v if valid_repo(r)] if isinstance(v, list) else []


def is_allowed(cfg, key_or_repo):
    allow = {r.casefold() for r in allow_list(cfg)}
    return repo_of(key_or_repo).casefold() in allow


def _read_text(p):
    with open(p) as f:
        return f.read()


def _strip(text):
    try:
        import fleet_watch_contract as C
        return C.strip_jsonc(text)
    except ImportError:
        return "\n".join(ln for ln in text.split("\n") if not ln.lstrip().startswith("//"))


def load_watch(state=None):
    """The whole watch.json as a dict, or None (missing or unreadable)."""
    try:
        d = json.loads(_strip(_read_text(watch_path(state))))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def sweep_block(state=None):
    """The prSweep block of the box's watch.json, or None."""
    d = load_watch(state)
    ps = (d or {}).get("prSweep")
    return ps if isinstance(ps, dict) else None


def refusal(key, cfg=None, state=None):
    """None when KEY's repo is on the list; else the reason it is refused. CFG None reads the box's watch.json."""
    cfg = cfg if cfg is not None else sweep_block(state)
    if not allow_list(cfg):
        return NO_LIST
    if not is_allowed(cfg, key):
        return "%s is not on prSweep.repos (the PR sweep babysits only listed repos)" % repo_of(key)
    return None


def edit_block(state, fn):
    """Rewrite watch.json's prSweep block through FN(block) -> None. Refuses a file with // comment lines (they
    would be lost) and a file with no prSweep block. Returns the new block."""
    p = watch_path(state)
    text = _read_text(p)
    if _strip(text) != text:
        raise ValueError("%s has comments; edit prSweep.repos there by hand" % p)
    d = json.loads(text)
    if not isinstance(d, dict) or not isinstance(d.get("prSweep"), dict):
        raise ValueError("%s has no prSweep block" % p)
    fn(d["prSweep"])
    mode = os.stat(p).st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix=".watch.", dir=os.path.dirname(p))
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=2)
        f.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, p)
    return d["prSweep"]


def _log(state, row):
    p = paths(state)["log"]
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def guard(verb):
    """Only the human (their own shell) or DECIDE relaying the human's answer changes the list."""
    role = os.environ.get("FLEET_ROLE") or ""
    if role not in ("", "decide"):
        raise PermissionError("role %s can't %s: only the human lists the repos the PR sweep babysits (answer the "
                              "sweep's call in DECIDE, or run it in your own shell)" % (role, verb))


def change(state=None, add=(), drop=(), by="human", how="cli", call_id=None, answer=None):
    """Add/drop repos on prSweep.repos (an added repo leaves suggestedRepos). Logs who decided. Returns the list."""
    bad = [r for r in list(add) + list(drop) if not valid_repo(r)]
    if bad:
        raise ValueError("not a repo path (owner/repo): %s" % ", ".join(bad))
    done = {}
    made = bool(add) and not os.path.exists(watch_path(state)) and new_watch(state)  # #505

    def f(ps):
        cur = allow_list(ps)
        low = {r.casefold() for r in cur}
        gone = {r.casefold() for r in drop}
        added = [r for r in dict.fromkeys(add) if r.casefold() not in low]
        new = [r for r in cur if r.casefold() not in gone] + added
        ps["repos"] = new
        took = {r.casefold() for r in add}
        sug = [r for r in ps.get("suggestedRepos") or [] if valid_repo(r) and r.casefold() not in took]
        if "suggestedRepos" in ps or sug:
            ps["suggestedRepos"] = sug
        done.update(added=added, dropped=[r for r in cur if r.casefold() in gone], repos=new)

    try:
        edit_block(state, f)
        if made:  # the accept said "babysit PRs": turn PR lanes on as the 1.0 update does for a box that had watch.json
            import fleet_pr_lanes
            fleet_pr_lanes.turn_on()
    except BaseException:
        if made:  # leave no file without repos or lanes: the answered call is settled again on the next run
            try:
                os.unlink(watch_path(state))
            except OSError:
                pass  # the error above is the one to report
        raise
    row = {"at": now_iso(), "by": by, "how": how, "added": done["added"], "dropped": done["dropped"]}
    if call_id:
        row["callId"] = call_id
    if answer is not None:
        row["answer"] = answer
    _log(state, row)
    return done["repos"]


def new_watch(state=None):
    """Issue #505: a 1.0 fleet may have no watch.json. The human's first accept makes the smallest one: gh's own
    account and an empty list, which change() then fills and then turns PR lanes on (fleet_pr_lanes.turn_on, the
    `fleet pr-lanes on` path). Not on a fleet that used PR lanes (pr-loops.json lanesUsed): its watch.json is lost, not
    missing, and a new one would end the owner checks that fleet_pr_lanes.setup() keeps while it is gone. True when it
    made the file."""
    import fleet_pr_lanes
    if fleet_pr_lanes._used():
        return False
    p = watch_path(state)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        json.dump({"prSweep": {"hosts": [{"kind": "github"}], "repos": []}}, f, indent=2)
        f.write("\n")
    return True


def _lanes_note(state, first):
    """Said after an accept that made watch.json: new_watch's file comes with PR lanes on."""
    return "; watch.json made and PR lanes turned on" if first and os.path.exists(watch_path(state)) else ""


def accept(repos, state=None, by="human"):
    guard("accept repos")
    return change(state, add=repos, by=by)


def drop(repos, state=None, by="human"):
    guard("drop repos")
    return change(state, drop=repos, by=by)


# --- the suggestion and the ask --------------------------------------------------------------------------------

def suggest(cfg, seen):
    """Repos in SEEN (repo paths discovery found the human's PRs in) that are not on CFG's list, sorted, deduped."""
    allow = {r.casefold() for r in allow_list(cfg)}
    out = {}
    for r in seen:
        if valid_repo(r) and r.casefold() not in allow:
            out.setdefault(r.casefold(), r)
    return [out[k] for k in sorted(out)]


def _load_ask(state):
    try:
        with open(paths(state)["ask"]) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_ask(state, d):
    p = paths(state)["ask"]
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ask.", dir=os.path.dirname(p))
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _rank():
    import fleet_pr_repos_rank
    return fleet_pr_repos_rank


def question(offer, rows=()):
    """The call text. ROWS (issue #369): ranked repos from `fleet pr-loop repos suggest`; those in OFFER come first in
    rank order with their numbers, then the rest (repos holding the human's open PRs), sorted."""
    by = {r["repo"].casefold(): r for r in rows}
    first = [r for r in (x["repo"] for x in rows) if r.casefold() in {o.casefold() for o in offer}]
    rest = [r for r in offer if r.casefold() not in by]
    parts = ["+%s (%s)" % (r, _rank().describe(by[r.casefold()])) for r in first] + ["+" + r for r in rest]
    why = ("these hold your open PRs (authored or reviewing) and are not on it." if not first else
           "none is on it. Ranked first: repos where most recent commits landed through merged PRs (fleet pr-loop "
           "repos suggest, last %d days)%s." % (rows[0].get("days") or _rank().DAYS, "; the rest hold your open PRs" if rest else ""))
    return "Babysit PRs in these repos? %s. The PR sweep acts only on prSweep.repos; %s" % (" ".join(parts), why)


def _choice(row):
    import fleet_decisions as D
    opts = D.build_options(row.get("options") or [])
    return D.choice_of(row.get("answer"), opts, row.get("answerKind") or "desk")


def _authentic(row):
    import fleet_watch_repos as W
    return W._authentic(row)


def _named(repo, answer):
    """REPO is typed in ANSWER as a whole repo path (`+repo` or bare). Matching the offered repos one by one keeps an
    ado project name with spaces whole and never fuses two typed repos into one."""
    return re.search(r"(?<![\w./-])\+?%s(?![\w/-])" % re.escape(repo), answer or "", re.I) is not None


def apply_answer(state, pending, row):
    """Copy what the human's answer names into prSweep.repos. Returns (by, outcome); by None = not the human's."""
    if row.get("status") == "overtaken":  # issue #384: DECIDE closed it, nobody answered
        return None, "closed as overtaken, no answer: nothing written"
    import fleet_mesh as mesh
    row = mesh.effective_answer_row(row)
    if row.get("answerAmendment"):
        return mesh.desk_name(), "answer amended: nothing written"
    ok, by = _authentic(row)
    if not ok:
        return None, "answered by %s, not the human: nothing written" % (by or "an unrecorded sender")
    choice = _choice(row)
    answer = row.get("answer") or ""
    offered = pending.get("offered") or []
    take = []
    if choice == "accept":
        take = list(offered)
    elif choice == "own":
        take = [r for r in offered if _named(r, answer)]
    if not take:
        return by, "%s (%s): nothing changed" % (choice, by)
    first = not os.path.exists(watch_path(state))
    change(state, add=take, by=by, how="call", call_id=row.get("id"), answer=answer)
    return by, "%s (%s): added %s%s" % (choice, by, " ".join(take), _lanes_note(state, first))


def reconcile(state=None, cfg=None, seen=(), may_ask=True, asker=None):
    """One pass, run by discover: write the suggestion, settle an answered call, then open one when the suggestion
    holds a repo never offered before. ASKER opens the call (default $FLEET_NAME, else WATCH). Returns a short line or
    None. Never raises."""
    try:
        import fleet_mesh as mesh
        cfg = cfg if cfg is not None else (sweep_block(state) or {})
        try:  # issue #369: the cached ranking (no network); missing or stale = the open-PR suggestion alone
            rows = _rank().ranked(state, cfg)
        except Exception:  # noqa: BLE001
            rows = []
        seen = list(seen) + [r["repo"] for r in rows]
        sug = suggest(cfg, seen)
        said = []
        ps = sweep_block(state)
        if ps is not None and sorted(ps.get("suggestedRepos") or []) != sug and \
                (sug or "suggestedRepos" in ps):
            try:
                edit_block(state, lambda b: b.__setitem__("suggestedRepos", sug))
            except (OSError, ValueError) as e:
                said.append("suggestion not written: %s" % e)
        ask = _load_ask(state)
        pend = ask.get("pending")
        if pend:
            row = mesh.get_decision(pend.get("callId"))
            if row is None:
                ask.pop("pending")
                said.append("call %s is gone; will ask again" % pend.get("callId"))
            elif row.get("status") == "open":
                _save_ask(state, ask)
                return "; ".join(said) or None  # one call at a time
            else:
                by, out = apply_answer(state, pend, row)
                ask.pop("pending")
                ask.update(lastCallId=pend.get("callId"), lastOutcome=out)
                if by:  # only the human's answer settles it: what was offered is not asked again
                    ask["offered"] = sorted(set(ask.get("offered") or []) | set(pend.get("offered") or []))
                said.append("%s %s" % (pend.get("callId"), out))
                cfg = sweep_block(state) or cfg
                sug = suggest(cfg, seen)
            _save_ask(state, ask)
        new = [r for r in sug if r.casefold() not in {o.casefold() for o in ask.get("offered") or []}]
        if not new or not may_ask:
            return "; ".join(said) or None
        frm = asker or os.environ.get("FLEET_NAME") or "WATCH"
        res = mesh.t_decision_open({"from": frm, "question": question(sug, rows), "options": OPTIONS,
                                    "allow": ["pick", "own", "snooze", "refuse"], "source": "watch"})
        m = re.match(r"opened (Q\d+)", res or "")
        if not m:
            said.append("ask not opened: %s" % (res or "")[:160])
            return "; ".join(said)
        ask["pending"] = {"callId": m.group(1), "offered": sug, "at": now_iso()}
        _save_ask(state, ask)
        said.append("asked DECIDE %s: babysit PRs in %d more repo(s)" % (m.group(1), len(sug)))
        return "; ".join(said)
    except Exception as e:  # noqa: BLE001  the sweep must never die on the ask
        return "repo ask failed: %s: %s" % (type(e).__name__, str(e)[:160])


# --- CLI -------------------------------------------------------------------------------------------------------

def status(state=None):
    ps = sweep_block(state) or {}
    ask = _load_ask(state)
    return {"repos": allow_list(ps), "suggestedRepos": [r for r in ps.get("suggestedRepos") or [] if valid_repo(r)],
            "pending": ask.get("pending"), "lastOutcome": ask.get("lastOutcome")}


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="fleet pr-loop repos")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ls")
    p.add_argument("--json", action="store_true")
    for verb in ("accept", "drop"):
        p = sub.add_parser(verb)
        p.add_argument("repos", nargs="+")
    sub.add_parser("suggest", add_help=False)
    if argv[:1] == ["suggest"]:  # issue #369: rank repos by merged-PR share (lib/fleet_pr_repos_rank.py)
        return _rank().main(argv[1:])
    a = ap.parse_args(argv)
    try:
        if a.cmd == "ls":
            s = status()
            if a.json:
                print(json.dumps(s, indent=1))
                return 0
            print("repos: %s" % (" ".join(s["repos"]) or "(none: %s)" % NO_LIST))
            print("suggested: %s" % (" ".join(s["suggestedRepos"]) or "(none)"))
            if s["pending"]:
                print("pending: %s offers %s" % (s["pending"].get("callId"), " ".join(s["pending"].get("offered") or [])))
            if s["lastOutcome"]:
                print("last: %s" % s["lastOutcome"])
            return 0
        first = not os.path.exists(watch_path(None))
        new = (accept if a.cmd == "accept" else drop)(a.repos)
        print("OK prSweep.repos: %s%s" % (" ".join(new) or "(none: the sweep babysits nothing)",
                                          _lanes_note(None, first)))
        return 0
    except PermissionError as e:
        sys.stderr.write("REFUSED %s\n" % e)
        return 3
    except (OSError, ValueError) as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
