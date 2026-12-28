#!/usr/bin/env python3
"""Rank the human's repos by how much lands through merged PRs (issue #369).

The PR sweep's own suggestion (prSweep.suggestedRepos, #354) only sees repos holding one of the human's open PRs right
now. This ranking looks wider: every repo on the sweep's GitHub accounts that was pushed inside the window, scored by
how many of its recent default-branch commits came from a merged PR.

  fleet pr-loop repos suggest [--days N] [--sample N] [--min-share P] [--min-commits N] [--max-repos N]
                              [--owner LOGIN]... [--deadline SEC] [--json] [--no-write]

Per github entry in prSweep.hosts: the logins it names (`account` or `me`, then `owners`; none = gh's own login via
viewer) are listed with one GraphQL read per page (repositoryOwner.repositories by pushed date, forks and archived
left out, stopping at the window start or --max-repos). Then one GraphQL read per repo: the default branch's commit
count since the window start, how many of its last --sample commits belong to a merged PR, and the open PR count. A
repo qualifies when share >= --min-share and commits >= --min-commits. Rows sort by share, then commits.

Read-only on GitHub; calls go through fleet_pr_hosts._gh (the sweep's call spacing, a per-call timeout, rate limits
raised as HostLimited). Bounded: --deadline for the whole run; a rate limit stops that login's listing and every
later read on that token; a per-repo or per-login error is reported in `errors` and never stops the others.
Non-GitHub hosts are reported in `skipped`. Nothing here writes watch.json or accepts a repo.

An account in the sweep's rate-limit backoff (#281, pr-sweep/backoff.json) gets no call, and a limit hit here goes into
that ledger. Cache: $FLEET_STATE/pr-sweep/repos-rank.json (the last result; a run that only failed, --owner, --config
and --no-write leave it alone). WATCH refreshes it in its pass when older than
prSweep.rankEveryHours (default 24, 0 = off; refresh_if_due), and fleet_pr_repos.reconcile reads it (ranked(), no
network) so the sweep's repo call is ordered by rank and shows the numbers. A cache older than MAX_AGE_DAYS is ignored.
Python 3.9+ stdlib only.
"""
import datetime
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

DAYS = 30
SAMPLE = 40
MIN_SHARE = 0.5
MIN_COMMITS = 3
MAX_REPOS = 60
DEADLINE_SEC = 300
CALL_TIMEOUT = 60
EVERY_HOURS = 24
RETRY_HOURS = 1  # a failed automatic run waits this long before the next try
SAVED = "repos rank: saved "
MAX_AGE_DAYS = 7
OFFER_CAP = 10  # ranked repos one sweep call offers at most
PAGE = 50

Q_VIEWER = "query{viewer{login}}"
Q_OWNER = ("query($login:String!,$first:Int!,$after:String){repositoryOwner(login:$login){login "
           "repositories(first:$first,after:$after,orderBy:{field:PUSHED_AT,direction:DESC}){"
           "pageInfo{hasNextPage endCursor} nodes{nameWithOwner pushedAt isFork isArchived}}}}")
Q_REPO = ("query($owner:String!,$name:String!,$n:Int!,$since:GitTimestamp!){repository(owner:$owner,name:$name){"
          "defaultBranchRef{name target{... on Commit{history(first:$n,since:$since){totalCount "
          "nodes{associatedPullRequests(first:1){nodes{merged}}}}}}} pullRequests(states:OPEN){totalCount}}}")
FMT = "%Y-%m-%dT%H:%M:%SZ"


def _hosts():
    import fleet_pr_hosts
    return fleet_pr_hosts


def state_dir(state=None):
    return state or os.environ.get("FLEET_STATE") or os.path.expanduser("~/.local/state/fleet")


def path(state=None):
    return os.path.join(state_dir(state), "pr-sweep", "repos-rank.json")


def attempt_path(state=None):
    return os.path.join(state_dir(state), "pr-sweep", "repos-rank-attempt.json")


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _parse(v):
    try:
        return datetime.datetime.strptime(str(v), FMT).replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


class Deadline(Exception):
    pass


def _gql(query, fields, token, stop):
    """One read-only GraphQL call through the sweep's gh wrapper. FIELDS: {name: value}; ints go as -F, the rest -f."""
    if time.monotonic() >= stop:
        raise Deadline("deadline reached")
    args = ["api", "graphql", "-f", "query=%s" % query]
    for k, v in fields.items():
        if v is None:
            continue
        args += ["-F" if isinstance(v, int) else "-f", "%s=%s" % (k, v)]
    body = _hosts()._gh(args, timeout=CALL_TIMEOUT, token=token)
    d = json.loads(body or "{}")
    if d.get("errors") and not d.get("data"):
        raise _hosts().HostError("graphql: %s" % str((d["errors"][0] or {}).get("message"))[:160])
    return d.get("data") or {}


def targets(cfg, owners=None):
    """[(login or None, entry)] for every github entry; None = gh's own login (viewer). OWNERS narrows to those."""
    H = _hosts()
    out, seen = [], set()
    for e in H.github_entries(cfg):
        names = [e.get("account") or e.get("me")] + [o for o in (e.get("owners") or []) if isinstance(o, str)]
        names = [n for n in names if isinstance(n, str) and n]
        for n in names or [None]:
            k = (n or "").casefold()
            if k not in seen:
                seen.add(k)
                out.append((n, e))
    if owners:
        want = {o.casefold() for o in owners}
        got = [(n, e) for n, e in out if n and n.casefold() in want]
        have = {n.casefold() for n, _ in got}
        first = (H.github_entries(cfg) or [{}])[0]
        got += [(o, first) for o in owners if o.casefold() not in have]
        out = got
    return out


def rank(cfg, state=None, env=None, days=DAYS, sample=SAMPLE, min_share=MIN_SHARE, min_commits=MIN_COMMITS,
         max_repos=MAX_REPOS, owners=None, deadline=DEADLINE_SEC, now=None):
    """One ranking pass. Returns {at, since, params, rows, errors, skipped}; never raises on a host error."""
    H = _hosts()
    cfg = cfg or {}
    now = now or _now()
    since = now - datetime.timedelta(days=days)
    stop = time.monotonic() + max(0, deadline)
    listed = {r.casefold() for r in (cfg.get("repos") or []) if isinstance(r, str)}
    res = {"at": now.strftime(FMT), "since": since.strftime(FMT),
           "params": {"days": days, "sample": sample, "minShare": min_share, "minCommits": min_commits,
                      "maxRepos": max_repos},
           "rows": [], "errors": [], "skipped": []}
    for h in cfg.get("hosts") or []:
        if isinstance(h, dict) and h.get("kind") != "github":
            res["skipped"].append({"host": h.get("name") or h.get("kind"), "why": "not GitHub; ranking reads GitHub only"})
    tokens = {}
    limited = set()
    gate = _Backoff(state, env, now)
    repos = []  # (repo, token key)
    done = set()
    try:
        for login, e in targets(cfg, owners):
            scope = login or e.get("name") or "github"
            try:
                key = id(e)
                if key not in tokens:
                    tokens[key] = None if H.github_env_token(env) else H.github_token(e, env)
                tok = tokens[key]
                held = gate.held(e, tok)
                if held:  # issue #281's backoff: an account the sweep is resting gets no call from the ranking either
                    limited.add(key)
                    res["errors"].append({"scope": scope, "error": "skipped: rate-limit backoff until %s" % held})
                    continue
                if key in limited:
                    res["errors"].append({"scope": scope, "error": "skipped: rate limit on this account"})
                    continue
                if not login:
                    login = (_gql(Q_VIEWER, {}, tok, stop).get("viewer") or {}).get("login")
                    if not login:
                        raise H.HostError("no viewer login")
                after, n_got, more = None, 0, True
                while more and n_got < max_repos:
                    d = _gql(Q_OWNER, {"login": login, "first": PAGE, "after": after}, tok, stop)
                    rs = ((d.get("repositoryOwner") or {}).get("repositories") or {})
                    for node in rs.get("nodes") or []:
                        pushed = _parse(node.get("pushedAt"))
                        if not pushed or pushed < since:
                            more = False
                            break
                        name = node.get("nameWithOwner") or ""
                        if node.get("isFork") or node.get("isArchived") or name.casefold() in done:
                            continue
                        done.add(name.casefold())
                        repos.append((name, key))
                        n_got += 1
                        if n_got >= max_repos:
                            break
                    pi = rs.get("pageInfo") or {}
                    more = more and bool(pi.get("hasNextPage"))
                    after = pi.get("endCursor")
            except Deadline:
                raise
            except H.HostLimited as x:
                limited.add(id(e))
                gate.hit(e, tokens.get(id(e)), x)
                res["errors"].append({"scope": scope, "error": str(x)})
            except Exception as x:  # noqa: BLE001  one login's failure never stops the others
                res["errors"].append({"scope": scope, "error": _short(x)})
        entry_of = {id(e): e for _n, e in targets(cfg, owners)}
        for name, key in repos:
            if key in limited:
                res["errors"].append({"scope": name, "error": "skipped: rate limit on this account"})
                continue
            own, _, nm = name.partition("/")
            try:
                d = _gql(Q_REPO, {"owner": own, "name": nm, "n": sample, "since": res["since"]}, tokens[key], stop)
                r = d.get("repository") or {}
                br = r.get("defaultBranchRef")
                if not br:
                    res["skipped"].append({"repo": name, "why": "no default branch"})
                    continue
                hist = ((br.get("target") or {}).get("history") or {})
                nodes = hist.get("nodes") or []
                via = sum(1 for x in nodes if any(p.get("merged") for p in
                                                  ((x.get("associatedPullRequests") or {}).get("nodes") or [])))
                total = int(hist.get("totalCount") or 0)
                share = (via / len(nodes)) if nodes else 0.0
                res["rows"].append({"repo": name, "commits": total, "viaPR": via, "sampled": len(nodes),
                                    "share": round(share, 4), "openPRs": int((r.get("pullRequests") or {})
                                                                             .get("totalCount") or 0),
                                    "trunk": br.get("name"), "listed": name.casefold() in listed,
                                    "qualifies": share >= min_share and total >= min_commits})
            except Deadline:
                raise
            except H.HostLimited as x:
                limited.add(key)
                gate.hit(entry_of.get(key) or {}, tokens.get(key), x)
                res["errors"].append({"scope": name, "error": str(x)})
            except Exception as x:  # noqa: BLE001
                res["errors"].append({"scope": name, "error": _short(x)})
    except Deadline:
        res["errors"].append({"scope": "run", "error": "deadline of %ss reached; the ranking is partial" % deadline})
    res["rows"].sort(key=lambda r: (-r["share"], -r["commits"], r["repo"].casefold()))
    return res


class _Backoff:
    """The sweep's rate-limit ledger (issue #281, fleet_pr_hosts: pr-sweep/backoff.json and identity.json): an entry
    whose account key, its learned token key or its token's key is resting gets no call; a limit hit here is written
    to the same ledger, so the next sweep pass rests that account too."""

    def __init__(self, state, env, now):
        self.H = _hosts()
        self.env, self.now = env, now
        _d, self.bpath, _c = self.H._paths(state)
        self.boff = self.H._load(self.bpath)
        self.ident = self.H._load(self.H._ident_path(state))

    def keys(self, e, tok):
        k = self.H.account_key(e, self.env)
        out = [k] + ([self.ident[k]] if self.ident.get(k) else [])
        return out + ([self.H.token_key(tok)] if tok else [])

    def held(self, e, tok):
        for k in self.keys(e, tok):
            until = self.H._parse((self.boff.get(k) or {}).get("until"))
            if until and until > self.now:
                return self.boff[k]["until"]
        return None

    def hit(self, e, tok, x):
        try:
            ks = self.keys(e, tok)
            prev = max((self.boff.get(k) or {} for k in ks), key=lambda v: int(v.get("streak") or 0))
            rec = {"until": self.H._iso(self.H.backoff_until(x, prev, self.now)), "at": self.H._iso(self.now),
                   "streak": int(prev.get("streak") or 0) + 1, "kind": getattr(x, "kind", "secondary")}
            for k in ks:
                self.boff[k] = dict(rec)
            self.H._save(self.bpath, self.boff)
        except Exception:  # noqa: BLE001  the ledger is best effort here; the error row still reports the limit
            pass


def usable(res):
    """A result worth caching: it ranked something, or it hit no error. A run that only failed keeps the old cache."""
    return bool(res.get("rows")) or not res.get("errors")


def _short(x):
    return ("%s: %s" % (type(x).__name__, x))[:200]


def save(state, res):
    p = path(state)
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rank.", dir=os.path.dirname(p))
    with os.fdopen(fd, "w") as f:
        json.dump(res, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def load(state=None):
    try:
        with open(path(state)) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def every_hours(cfg):
    v = (cfg or {}).get("rankEveryHours", EVERY_HOURS)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else EVERY_HOURS


def due(state, every, now=None):
    """True when the cache is missing or at least EVERY hours old, and no attempt ran in the last RETRY_HOURS (a
    failed run keeps the old cache, so without this it would retry every pass). EVERY 0 = the refresh is off."""
    if not every:
        return False
    now = now or _now()
    d = load(state)
    at = _parse((d or {}).get("at"))
    if at is not None and now - at < datetime.timedelta(hours=every):
        return False
    try:
        with open(attempt_path(state)) as f:
            tried = _parse((json.load(f) or {}).get("at"))
    except (OSError, ValueError, AttributeError):
        tried = None
    return tried is None or now - tried >= datetime.timedelta(hours=min(every, RETRY_HOURS))


def _mark_attempt(state, now):
    p = attempt_path(state)
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with open(p, "w") as f:
        json.dump({"at": now.strftime(FMT)}, f)


def ranked(state, cfg, now=None, cap=OFFER_CAP):
    """The qualifying rows of a fresh cache that are not on cfg's list, in rank order (at most CAP). No network."""
    d = load(state)
    at = _parse((d or {}).get("at"))
    if not d or at is None or (now or _now()) - at > datetime.timedelta(days=MAX_AGE_DAYS):
        return []
    listed = {r.casefold() for r in ((cfg or {}).get("repos") or []) if isinstance(r, str)}
    days = (d.get("params") or {}).get("days") or DAYS
    rows = [dict(r, days=days) for r in d.get("rows") or [] if isinstance(r, dict) and r.get("qualifies")
            and isinstance(r.get("repo"), str) and r["repo"].casefold() not in listed]
    return rows[:cap]


def refresh_if_due(cfg, state=None, env=None, now=None):
    """WATCH's pass: re-rank when the cache is due (prSweep.rankEveryHours). Returns a log line or None."""
    if not _hosts().github_entries(cfg) or not due(state, every_hours(cfg), now):
        return None
    _mark_attempt(state, now or _now())
    res = rank(cfg, state=state, env=env, now=now)
    if not usable(res):
        return "repos rank: nothing ranked, %d errors; kept the previous ranking" % len(res["errors"])
    save(state, res)
    return SAVED + "%d repos, %d qualify, %d errors" % (
        len(res["rows"]), sum(1 for r in res["rows"] if r["qualifies"]), len(res["errors"]))


def describe(row):
    """The numbers one row adds to the sweep's question."""
    return "%d commits, %d/%d via merged PRs, %d open" % (row.get("commits") or 0, row.get("viaPR") or 0,
                                                         row.get("sampled") or 0, row.get("openPRs") or 0)


def main(argv):
    import argparse
    import fleet_pr_repos as R
    ap = argparse.ArgumentParser(prog="fleet pr-loop repos suggest",
                                 description="rank repos by how much lands through merged PRs (read-only on GitHub)")
    ap.add_argument("--days", type=int, default=DAYS, help="window in days (default %d)" % DAYS)
    ap.add_argument("--sample", type=int, default=SAMPLE, help="recent commits checked per repo (default %d)" % SAMPLE)
    ap.add_argument("--min-share", type=float, default=MIN_SHARE, help="share via merged PRs to qualify (0..1)")
    ap.add_argument("--min-commits", type=int, default=MIN_COMMITS, help="commits in the window to qualify")
    ap.add_argument("--max-repos", type=int, default=MAX_REPOS, help="repos listed per login (default %d)" % MAX_REPOS)
    ap.add_argument("--owner", action="append", default=[], help="rank only this login's repos (repeatable)")
    ap.add_argument("--deadline", type=int, default=DEADLINE_SEC, help="seconds for the whole run")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-write", action="store_true", help="do not update the cache the sweep's call reads")
    ap.add_argument("--config", help="watch.json or a bare prSweep block (default $FLEET_STATE/watch.json)")
    a = ap.parse_args(argv)
    if a.days < 1 or a.sample < 1 or a.sample > 100 or a.max_repos < 1 or not 0 <= a.min_share <= 1:
        sys.stderr.write("FAIL --days, --max-repos >= 1; --sample 1..100; --min-share 0..1\n")
        return 2
    if a.config:
        try:
            with open(a.config) as f:
                d = json.loads(R._strip(f.read()))
            cfg = d.get("prSweep") if isinstance(d, dict) and "prSweep" in d else d
        except (OSError, ValueError) as e:
            sys.stderr.write("FAIL %s\n" % e)
            return 2
    else:
        cfg = R.sweep_block()
    if not isinstance(cfg, dict):
        sys.stderr.write("FAIL no prSweep block in watch.json\n")
        return 2
    res = rank(cfg, days=a.days, sample=a.sample, min_share=a.min_share, min_commits=a.min_commits,
               max_repos=a.max_repos, owners=a.owner or None, deadline=a.deadline)
    write = not (a.no_write or a.config or a.owner) and usable(res)  # --owner is a narrowed view: never the cache
    if write:
        save(None, res)
    if a.json:
        print(json.dumps(res, indent=1))
        return 0
    print("since %s, last %d commits per repo; qualifies at >= %d%% via merged PRs and >= %d commits" % (
        res["since"], a.sample, round(a.min_share * 100), a.min_commits))
    print("%-48s %7s %7s %5s %4s %-10s %s" % ("REPO", "COMMITS", "VIA-PR", "SHARE", "OPEN", "TRUNK", "QUALIFIES"))
    for r in res["rows"]:
        q = "listed" if r["listed"] else ("yes" if r["qualifies"] else "no")
        print("%-48s %7d %7s %4d%% %4d %-10s %s" % (r["repo"], r["commits"], "%d/%d" % (r["viaPR"], r["sampled"]),
                                                   round(r["share"] * 100), r["openPRs"], r["trunk"] or "-", q))
    for s in res["skipped"]:
        print("SKIP %s: %s" % (s.get("repo") or s.get("host"), s["why"]))
    for e in res["errors"]:
        print("ERROR %s: %s" % (e["scope"], e["error"]))
    new = [r["repo"] for r in res["rows"] if r["qualifies"] and not r["listed"]]
    print("OK %d repos ranked, %d qualify and are not on prSweep.repos%s" % (
        len(res["rows"]), len(new), "; the sweep's next repo call offers them" if write else "; not cached"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
