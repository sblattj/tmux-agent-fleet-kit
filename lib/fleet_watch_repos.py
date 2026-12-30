"""WATCH repo lists (issue #166): a SUGGESTED list that keeps changing with git activity, and an ACCEPTED list that
only the human writes. WATCH polls and maps webhooks for accepted repos only.

  fleet watch repos suggested [--all] [--json]           the suggestion (#149's ranking); a private account's names
                                                           are withheld unless --all
  fleet watch repos accepted [--json]                    what WATCH polls, plus the problem-probe repos (#181: a
                                                         subset of the accepted repos)
  fleet watch repos accept <owner/repo...> [--account L]  the human accepts repos (refused for agent roles)
  fleet watch repos drop <owner/repo...> [--account L]    the human drops repos (refused for agent roles)
  fleet watch repos ask                                  one reconcile pass now: apply an answered call, or open one

Suggested: $FLEET_STATE/watch/suggested.json, written by `fleet watch active refresh` and the scheduled refresh
(#149's gates: WATCH auto on, cost mode off). A kit upgraded from #149 reads its old watch/active-repos.json as the
first suggestion. A suggestion has no effect on its own.
Accepted: $FLEET_STATE/watch/accepted-repos.json (0600) {"default": LOGIN, "accounts": {LOGIN: ["owner/repo", ...]},
"at", "by"}. A github source with "repos": "accepted" (or "active", kept as an alias) polls exactly this list for its
account ("account", else the default); with none accepted it makes no HTTP call and maps no webhook. A literal
"repos": [...] list in watch.json was typed by the human, so it counts as accepted as written.

The ask (reconcile, run by the scheduled `fleet watch run` loop after the refresh): when the suggestion differs from
the accepted list for an account a sentinel source uses (new repos in the top N, accepted repos gone cold), WATCH
opens one DECIDE call "Update the watched repos? +A +B -C" with (a) accept all, (b) pick (type the repos), (c) keep as
is. One call at a time; a difference already answered is not asked again until the suggestion changes. The answer
counts only when the human gave it (a `fleet decisions pick`, or the desk's decision_answer, whose log row names the
desk); it copies the offered repos it names into the accepted list and appends watch/repos-log.jsonl with who decided.
A private account's repo names never go into the call: it shows counts, and only accept all or keep apply to it.
State: watch/repos-ask.json {"pending": {callId, sig, changes}, "lastSig", "lastCallId", "lastOutcome"}.
"""
import argparse
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_watch_active as A  # noqa: E402

SENTINELS = ("accepted", "active")
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}$")
_TOKEN = re.compile(r"(?<![\w./-])([+-]?)([A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100})(?![\w/])")
OPTIONS = ["accept all: watch the suggested list", "pick: type the repos to take, like +owner/repo -owner/repo",
           "keep as is: change nothing"]


def paths(state=None):
    w = os.path.join(A.state_dir(state), "watch")
    return {"accepted": os.path.join(w, "accepted-repos.json"), "ask": os.path.join(w, "repos-ask.json"),
            "log": os.path.join(w, "repos-log.jsonl")}


def valid_repo(r):
    return isinstance(r, str) and bool(_REPO.match(r)) and ".." not in r


# --- the two lists ---------------------------------------------------------------------------------------------
def load_accepted(state=None):
    d = A._read_json(paths(state)["accepted"]) or {}
    accts = d.get("accounts") if isinstance(d.get("accounts"), dict) else {}
    return {"default": d.get("default"), "accounts": {k: [r for r in v if valid_repo(r)] for k, v in accts.items()
                                                      if isinstance(v, list)}}


def _login(state, account):
    """The account a source means: its own "account", else the accepted list's default, else the suggestion's."""
    if account:
        return str(account)
    acc = load_accepted(state)
    if acc.get("default"):
        return acc["default"]
    sug = A.load_list(state) or {}
    return sug.get("default")


def _get(accounts, login):
    for k, v in accounts.items():
        if login and k.lower() == str(login).lower():
            return k, v
    return login, None


def accepted_for(state=None, account=None):
    """The accepted repos for `account` (default: the default account), [] when none."""
    _, v = _get(load_accepted(state)["accounts"], _login(state, account))
    return list(v or [])


def suggested_for(state=None, account=None):
    """The suggested repos for `account`, or None with no suggestion for it."""
    return A.repos_for(state, _login(state, account) if account else None)


def _private(state, login):
    sug = A.load_list(state) or {}
    _, a = _get(sug.get("accounts") or {}, login)
    return bool((a or {}).get("private"))


def _log(state, row):
    p = paths(state)["log"]
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _write_accepted(state, login, repos, by):
    acc = load_accepted(state)
    key, _ = _get(acc["accounts"], login)
    acc["accounts"][key or login] = repos
    if not acc.get("default"):
        acc["default"] = _login(state, None) or login
    acc.update({"at": A._iso(A.now()), "by": by})
    A._write_private(paths(state)["accepted"], acc)


def change(state, login, add=(), drop=(), by="human", how="cli", call_id=None, answer=None):
    """Apply one change to the accepted list and log who decided. Returns the new list."""
    cur = accepted_for(state, login)
    new = [r for r in cur if r not in set(drop)] + [r for r in add if r not in cur]
    _write_accepted(state, login, new, by)
    row = {"at": A._iso(A.now()), "by": by, "how": how, "account": login, "added": [r for r in add if r not in cur],
           "dropped": [r for r in drop if r in cur]}
    if _private(state, login):
        row.update(account="private account", added=len(row["added"]), dropped=len(row["dropped"]))
    if call_id:
        row["callId"] = call_id
    if answer is not None:
        row["answer"] = answer if not _private(state, login) else "(private account)"
    _log(state, row)
    return new


def guard(verb):
    """Only the human (their own shell) or DECIDE relaying the human's answer writes the accepted list."""
    role = os.environ.get("FLEET_ROLE") or ""
    if role not in ("", "decide"):
        raise PermissionError("role %s can't %s: only the human accepts watched repos (answer WATCH's call in DECIDE,"
                              " or run it in your own shell)" % (role, verb))


def accept(repos, by=None, account=None, state=None):
    guard("accept repos")
    bad = [r for r in repos if not valid_repo(r)]
    if bad:
        raise ValueError("not owner/repo: %s" % ", ".join(bad))
    login = _login(state, account)
    if not login:
        raise ValueError("no account: pass --account LOGIN (no suggestion or accepted list names a default)")
    out = change(state, login, add=list(repos), by=by or _who(), how="cli")
    _settle_cli(state)
    return out


def drop(repos, by=None, account=None, state=None):
    guard("drop repos")
    login = _login(state, account)
    out = change(state, login, drop=list(repos), by=by or _who(), how="cli")
    _settle_cli(state)
    return out


def _who():
    return "human:" + (os.environ.get("USER") or "shell")


def _settle_cli(state):
    """A curated list from the shell is the human's answer to the current difference: don't ask about it again."""
    cfg = _watch_cfg(state)
    if cfg is None:
        return
    ask = _load_ask(state)
    if not ask.get("pending"):
        ask["lastSig"] = signature(differences(state, cfg))
        ask["lastOutcome"] = "curated in the shell"
        A._write_private(paths(state)["ask"], ask)


# --- the difference and the ask --------------------------------------------------------------------------------
def sentinel_accounts(state, cfg):
    """The logins the configured sentinel github sources resolve to (in order, deduped)."""
    out = []
    for s in (cfg or {}).get("sources") or []:
        if isinstance(s, dict) and s.get("kind") == "github" and s.get("repos") in SENTINELS:
            login = _login(state, s.get("account"))
            if login and login.lower() not in [x.lower() for x in out]:
                out.append(login)
    return out


def differences(state, cfg):
    """[{"account", "private", "add": [...], "drop": [...]}] for accounts whose suggestion differs from the accepted
    list. An account with no suggestion yet, or an empty one (#288: a scan that found nothing, see the account's
    "empty" record in suggested.json), has no difference: never offer to drop everything."""
    out = []
    for login in sentinel_accounts(state, cfg):
        sug = A.repos_for(state, login)
        if not sug:
            continue
        acc = accepted_for(state, login)
        add = [r for r in sug if r not in acc]
        drp = [r for r in acc if r not in sug]
        if add or drp:
            out.append({"account": login, "private": _private(state, login), "add": add, "drop": drp})
    return out


def signature(diffs):
    """Repo-name sets per account only (scores and times change on every refresh)."""
    if not diffs:
        return None
    key = sorted((d["account"].lower(), sorted(d["add"]), sorted(d["drop"])) for d in diffs)
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]


def question(diffs):
    parts = []
    for d in diffs:
        if d["private"]:
            bits = ["+%d" % len(d["add"])] if d["add"] else []
            bits += ["-%d" % len(d["drop"])] if d["drop"] else []
            parts.append("private account: %s" % " ".join(bits))
        else:
            parts.append("%s: %s" % (d["account"], " ".join(["+" + r for r in d["add"]] + ["-" + r for r in d["drop"]])))
    return ("Update the watched repos? %s. WATCH polls a repo once you accept it (+ adds, - drops); the suggestion "
            "comes from recent commits, PRs and reviews." % "; ".join(parts))


def _load_ask(state):
    return A._read_json(paths(state)["ask"]) or {}


def _authentic(row):
    """(ok, by): the human gave this answer: a `fleet decisions pick` or the UI (human_only-gated; its row carries
    `via` such as "ui"), or the desk's own decision_answer (its log row's `by` is the desk, or `human`
    with the caller label the call holds). `via: "desk"` alone proves nothing: `fleet mesh mark` stamps it for any
    caller, so that case needs the log row, which can stand under the call's old id. Only a call that is `answered`
    counts: `answered-elsewhere` is a report of what the human said, whatever an earlier answer to the same call left
    in the log."""
    import fleet_mesh as mesh
    typed = row.get("status") == "answered"
    if typed and row.get("via") and row.get("via") != "desk" and row.get("answerKind") in mesh.ANSWER_KINDS:
        return True, "human via %s" % row["via"]
    by, signed = None, False
    for rec in mesh.decision_log_rows():
        if rec.get("id") == row.get("id") and not rec.get("action"):
            by, signed = rec.get("by"), mesh.answer_signed(rec, row)
    if signed and typed:
        return True, by
    renamed = mesh.old_id_answer_line(row) if typed else None
    if renamed:
        return True, renamed["by"]
    return False, by


def _choice(row):
    import fleet_decisions as D
    opts = D.build_options(row.get("options") or [])
    return D.choice_of(row.get("answer"), opts, row.get("answerKind") or "desk")


def apply_answer(state, pending, row):
    """Copy what the answer names into the accepted list. Returns (by, outcome, left): `by` is None when the answer
    was not the human's; `left` is the offered difference the answer did not take (a pick of 2 of 10 leaves 8),
    which counts as answered too, so WATCH does not re-ask it until the suggestion moves."""
    if row.get("status") == "overtaken":  # issue #384: DECIDE closed it, nobody answered
        return None, "closed as overtaken, no answer: nothing written", None
    import fleet_mesh as mesh
    row = mesh.effective_answer_row(row)
    if row.get("answerAmendment"):
        return None, "answer amended: nothing written, asked again", None
    ok, by = _authentic(row)
    if not ok:
        return None, "answered by %s, not the human: nothing written" % (by or "an unrecorded sender"), None
    choice = _choice(row)
    answer = row.get("answer") or ""
    applied, left = 0, []
    for d in pending.get("changes") or []:
        add = drp = []
        if choice == "accept":
            add, drp = d["add"], d["drop"]
        elif choice == "own" and not d.get("private"):
            named = {m.group(2): m.group(1) for m in _TOKEN.finditer(answer)}
            add = [r for r in d["add"] if r in named and named[r] != "-"]
            drp = [r for r in d["drop"] if r in named and named[r] != "+"]
        if add or drp:
            change(state, d["account"], add=add, drop=drp, by=by, how="call", call_id=row.get("id"), answer=answer)
            applied += 1
        rest = dict(d, add=[r for r in d["add"] if r not in add], drop=[r for r in d["drop"] if r not in drp])
        if rest["add"] or rest["drop"]:
            left.append(rest)
    return by, "%s (%s): %s" % (choice, by, "applied" if applied else "nothing changed"), left


def reconcile(state=None, cfg=None, may_ask=True):
    """One pass: settle an answered call, then open one when the suggestion differs from the accepted list and that
    difference was not asked before. Returns a short line, or None when nothing happened. Never raises."""
    import fleet_mesh as mesh
    try:
        cfg = cfg if cfg is not None else _watch_cfg(state)
        ask = _load_ask(state)
        p = paths(state)["ask"]
        said = None
        pend = ask.get("pending")
        if pend:
            row = mesh.get_decision(pend.get("callId"))
            if row is None:
                ask.pop("pending")
                said = "call %s is gone; will ask again" % pend.get("callId")
            elif row.get("status") == "open":
                return None  # one call at a time
            else:
                by, said, left = apply_answer(state, pend, row)
                ask.pop("pending")
                ask.update(lastCallId=pend.get("callId"), lastOutcome=said)
                if by:  # only the human's answer settles it: what he saw and did not take is not asked again
                    ask["lastSig"] = signature(left)
                said = "%s %s" % (pend.get("callId"), said)
            A._write_private(p, ask)
        diffs = differences(state, cfg)
        sig = signature(diffs)
        if not sig or sig == ask.get("lastSig") or not may_ask:
            return said
        frm = os.environ.get("FLEET_NAME") or "WATCH"
        res = mesh.t_decision_open({"from": frm, "question": question(diffs), "options": OPTIONS,
                                    "allow": ["pick", "own", "snooze", "refuse"], "source": "watch"})
        m = re.match(r"opened (Q\d+)", res or "")
        if not m:
            return "ask not opened: %s" % (res or "")[:160]
        ask["pending"] = {"callId": m.group(1), "sig": sig, "at": A._iso(A.now()), "changes": diffs}
        A._write_private(p, ask)
        return ((said + "; ") if said else "") + "asked DECIDE %s: update the watched repos" % m.group(1)
    except Exception as e:  # the poll loop must never die on the ask
        return "repo ask failed: %s: %s" % (type(e).__name__, str(e)[:160])


def _watch_cfg(state=None):
    p = os.path.join(A.state_dir(state), "watch.json")
    try:
        with open(p) as f:
            text = "\n".join(ln for ln in f.read().split("\n") if not ln.lstrip().startswith("//"))
        d = json.loads(text)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


# --- output ----------------------------------------------------------------------------------------------------
def all_accepted(state=None, private=False):
    """Every repo the human accepted (#181): each account's list in accepted-repos.json (the default account first),
    plus the literal "repos" lists of watch.json github sources (typed by the human, so accepted as written). A
    private account's repos are left out unless `private`: their names would go into probe lines, rows and briefs,
    and #166 keeps them out of calls and logs. Deduped, case kept."""
    acc = load_accepted(state)
    dflt = str(acc.get("default") or "").lower()
    out = []
    for login, repos in sorted(acc["accounts"].items(), key=lambda kv: (kv[0].lower() != dflt, kv[0].lower())):
        if private or not _private(state, login):
            out += repos
    for s in (_watch_cfg(state) or {}).get("sources") or []:
        if isinstance(s, dict) and s.get("kind") == "github" and isinstance(s.get("repos"), list):
            out += [r for r in s["repos"] if valid_repo(r)]
    seen, res = set(), []
    for r in out:
        if r.lower() not in seen:
            seen.add(r.lower())
            res.append(r)
    return res


def problem_repos(state=None):
    """The problem-probe candidates (#181): the accepted repos, narrowed to listener.json probe.problemRepos when set
    (it never adds an unaccepted repo; aliases.default adds none). The same rule fleet probe hear applies."""
    p = os.path.join(A.state_dir(state), "listener.json")
    try:
        with open(p) as f:
            raw = json.loads("\n".join(ln for ln in f.read().split("\n") if not ln.lstrip().startswith("//")) or "{}")
    except (OSError, ValueError):
        raw = {}
    pr = (raw.get("probe") or {}) if isinstance(raw, dict) else {}
    narrow = [r for r in list(pr.get("problemRepos") or []) if valid_repo(r)]
    acc = {}
    for r in all_accepted(state):
        acc.setdefault(r.lower(), r)
    keys = list(dict.fromkeys(r.lower() for r in narrow)) if narrow else list(acc)
    found = [acc[k] for k in keys if k in acc]
    try:  # #327: a work call probes only work owners' repos (fleet_probe_hear.work_filter), the same rule
        import importlib.util
        spec = importlib.util.spec_from_file_location("fleet_probe_hear", os.path.join(HERE, "fleet_probe_hear.py"))
        H = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(H)
        return H.work_filter(pr, found, state=state)
    except Exception:
        return []


def problem_line(state=None):
    rs = problem_repos(state)
    if rs:
        return "problem probes: %d accepted repo(s), during a live whosaid call only" % len(rs)
    if all_accepted(state):
        return ("problem probes: idle, no accepted work repo (a work call probes only repos of probe.workOwners or "
                "a prSweep github entry marked \"work\": true; probe.callScope \"personal\" lifts that)")
    return ("problem probes: idle, no accepted repo to search (accept repos with `fleet watch repos accept`; "
            "probe.problemRepos in listener.json only narrows that list)")


def render_accepted(state=None):
    acc = load_accepted(state)
    out = []
    for login, repos in sorted(acc["accounts"].items()):
        if _private(state, login):
            out.append("  private account: %d repos" % len(repos))
        else:
            out.append("  %s%s: %s" % (login, " (default)" if login == acc.get("default") else "",
                                        ", ".join(repos) or "(none)"))
    head = "accepted repos (WATCH polls these):" if out else "accepted repos: none, so WATCH polls no derived repos"
    ask = _load_ask(state)
    tail = []
    if ask.get("pending"):
        tail.append("waiting on DECIDE call %s" % ask["pending"].get("callId"))
    elif ask.get("lastOutcome"):
        tail.append("last ask %s: %s" % (ask.get("lastCallId") or "-", ask["lastOutcome"]))
    return [head] + out + tail + [problem_line(state)]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fleet watch repos", description=__doc__.split("\n\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("suggested")
    s.add_argument("--all", action="store_true")
    s.add_argument("--json", action="store_true")
    a_ = sp.add_parser("accepted")
    a_.add_argument("--json", action="store_true")
    for verb in ("accept", "drop"):
        x = sp.add_parser(verb)
        x.add_argument("repos", nargs="+")
        x.add_argument("--account")
    sp.add_parser("ask")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "suggested":
            doc = A.load_list()
            if a.json:
                print(json.dumps(doc if (a.all or not doc) else A._public_doc(doc), sort_keys=True))
            else:
                print("\n".join(A.render(doc, a.all)))
        elif a.cmd == "accepted":
            if a.json:
                print(json.dumps({"accepted": load_accepted(), "problemRepos": problem_repos()}, sort_keys=True))
            else:
                print("\n".join(render_accepted()))
        elif a.cmd == "accept":
            print("accepted: %s" % ", ".join(accept(a.repos, account=a.account)))
        elif a.cmd == "drop":
            print("accepted: %s" % (", ".join(drop(a.repos, account=a.account)) or "(none)"))
        else:
            print(reconcile() or "nothing to ask")
    except PermissionError as e:
        sys.stderr.write("fleet watch repos: %s\n" % e)
        return 3
    except ValueError as e:
        sys.stderr.write("fleet watch repos: %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
