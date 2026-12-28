"""WATCH suggested repos (issues #149, #166): GitHub repos ranked by where the developer is active. WATCH polls one
only after the human accepts it (fleet_watch_repos.py).

  fleet watch active refresh [--json]        derive the ranked list now (always runs, auto off or cost mode on too)
  fleet watch active show [--all] [--json]   print it; a private account's repo names are withheld unless --all
  fleet watch active init [--force]          write a starter watch.json (GitHub per account + whosaid), then refresh
  fleet watch active status                  identities, list age, when the next scheduled refresh is due

Identities: the gh accounts signed in on this host (`gh auth status --json hosts`). The active account is always
used; another signed-in account is used only when the local config lists it. Emails: `git config --global
--get-all user.email` plus the local config's "emails".
Local config (untracked, optional): $FLEET_STATE/watch/active-config.json
  {"accounts": [{"login": "...", "private": true}], "emails": ["..."], "windowDays": 30, "cap": 10,
   "refreshHours": 24, "exclude": ["owner/repo"], "weights": {"commits": 1, "prs": 3, "reviews": 2}}
A private account is watched like any other, but `show`, `status` and the log print only its repo count.

Ranking, per account: one GraphQL contributionsCollection call over the window (commits, PRs opened and PRs
reviewed per repo, private repos included where the token can see them), plus, when GraphQL reports restricted contributions
(it does for private repos, even to the owner's own token), REST searches by login for commits, PRs and reviews,
plus a REST commit search per email (at most PAGES pages each; it is attributed to the active account, and a repo's commit count is the larger of the two
numbers, so a verified email is not counted twice). score = commits*w.commits + prs*w.prs + reviews*w.reviews.
Archived and excluded repos are dropped; the top `cap` per account are kept (ties by name).

The list is the SUGGESTION (#166): $FLEET_STATE/watch/suggested.json (0600), never a tracked file; a kit upgraded from
#149 reads its old watch/active-repos.json until the next refresh writes suggested.json:
  {"at", "windowDays", "cap", "default": LOGIN, "accounts": {LOGIN: {"private", "restricted", "repos": [
   {"repo", "score", "commits", "prs", "reviews"}]}}}
An account whose list came back empty also carries "empty": {"seen", "excluded", "archived", "restricted",
"searched", "incomplete"} (#288, counts only), and the refresh summary says why; WATCH never offers to drop the
accepted repos of an account with an empty suggestion.
It is never polled as is. A github source with "repos": "accepted" (alias "active", plus "account": LOGIN for a
non-default account) polls the ACCEPTED list (fleet_watch_repos.py), which only the human writes;
fleet_watch_contract.source_cfg_with_me resolves it for WATCH, LEARN and the webhook receiver alike.

Refresh schedule: `fleet watch run` (the scheduled loop) calls scheduled_refresh() before each poll. It refreshes
when the list is missing or older than refreshHours, and never while WATCH auto is off (#142) or cost mode is on
(#147) with its auto part (#267): checked on its own, since FLEET_COST_MODE=on leaves auto alone. Tokens come from
`gh auth token --user LOGIN` on stdout and travel only in request headers, never in argv or the list.
Clock: $FLEET_ACTIVE_NOW (ISO) overrides now, for tests. $FLEET_GH names the gh binary (default gh).
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

API = "https://api.github.com"
WINDOW_DAYS = 30
CAP = 10
REFRESH_HOURS = 24
WEIGHTS = {"commits": 1, "prs": 3, "reviews": 2}
PAGES = 3
RUN_TIMEOUT_SEC = 20
HTTP_TIMEOUT_SEC = 30
SENTINEL = "active"

QUERY = """query($from: DateTime!, $to: DateTime!) { viewer { login contributionsCollection(from: $from, to: $to) {
  commitContributionsByRepository(maxRepositories: 100) { repository { nameWithOwner isArchived }
    contributions { totalCount } }
  pullRequestContributionsByRepository(maxRepositories: 100) { repository { nameWithOwner isArchived }
    contributions { totalCount } }
  pullRequestReviewContributionsByRepository(maxRepositories: 100) { repository { nameWithOwner isArchived }
    contributions { totalCount } }
  restrictedContributionsCount } } }"""


class ActiveError(Exception):
    pass


# --- clock, paths, files ---------------------------------------------------------------------------------------
def now():
    v = os.environ.get("FLEET_ACTIVE_NOW")
    if v:
        t = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(t):
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s):
    try:
        t = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def state_dir(state=None):
    if state:
        return state
    import fleet_mesh as mesh
    return mesh.state_dir()


def paths(state=None):
    w = os.path.join(state_dir(state), "watch")
    return {"dir": w, "config": os.path.join(w, "active-config.json"), "list": os.path.join(w, "suggested.json"),
            "legacy": os.path.join(w, "active-repos.json")}  # #166: the #149 file, read as the first suggestion


def _read_json(p):
    try:
        with open(p) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write_private(p, obj):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = p + ".tmp.%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def local_config(state=None):
    """The untracked local config with defaults filled in. A wrong-shaped file reads as empty."""
    c = _read_json(paths(state)["config"]) or {}
    w = dict(WEIGHTS)
    if isinstance(c.get("weights"), dict):
        w.update({k: v for k, v in c["weights"].items() if k in WEIGHTS and isinstance(v, (int, float))})

    def pos(k, d):
        v = c.get(k)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else d

    accts = [a for a in (c.get("accounts") or []) if isinstance(a, dict) and isinstance(a.get("login"), str)]
    return {"accounts": accts, "emails": [e for e in (c.get("emails") or []) if isinstance(e, str) and "@" in e],
            "windowDays": pos("windowDays", WINDOW_DAYS), "cap": int(pos("cap", CAP)),
            "refreshHours": pos("refreshHours", REFRESH_HOURS),
            "exclude": {x.lower() for x in (c.get("exclude") or []) if isinstance(x, str)}, "weights": w}


# --- identities ------------------------------------------------------------------------------------------------
def _gh():
    return os.environ.get("FLEET_GH") or "gh"


def run_cmd(argv):
    """(rc, stdout) without a shell, stdin closed, bounded. A missing binary is rc 127."""
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=RUN_TIMEOUT_SEC, text=True)
        return p.returncode, p.stdout
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""


def identities(state=None, run=None):
    """{"accounts": [{"login", "active", "private"}], "emails": [...], "present": n}. The active gh account comes
    first; another signed-in account only when the local config lists it. Raises ActiveError with no gh account."""
    run = run or run_cmd
    cfg = local_config(state)
    rc, out = run([_gh(), "auth", "status", "--json", "hosts"])
    try:
        hosts = json.loads(out).get("hosts") or {} if rc == 0 else {}
    except ValueError:
        hosts = {}
    present = [a for a in hosts.get("github.com") or [] if isinstance(a, dict) and a.get("login")
               and a.get("state", "success") == "success"]
    if not present:
        raise ActiveError("no signed-in gh account for github.com (gh auth status)")
    wanted = {a["login"].lower(): a for a in cfg["accounts"]}
    accts = []
    for a in sorted(present, key=lambda a: not a.get("active")):
        lw = a["login"].lower()
        if a.get("active") or lw in wanted:
            accts.append({"login": a["login"], "active": bool(a.get("active")),
                          "private": bool((wanted.get(lw) or {}).get("private"))})
    if accts and not accts[0]["active"]:  # no active account flagged: the first listed one stands in
        accts[0]["active"] = True
    rc, out = run(["git", "config", "--global", "--get-all", "user.email"])
    emails = [e.strip() for e in (out or "").splitlines() if rc == 0 and "@" in e]
    for e in cfg["emails"]:
        if e.lower() not in {x.lower() for x in emails}:
            emails.append(e)
    return {"accounts": accts, "emails": emails, "present": len(present)}


def token_for(login, run=None):
    """The account's token from `gh auth token --user LOGIN` (stdout only; never logged or put in argv)."""
    rc, out = (run or run_cmd)([_gh(), "auth", "token", "--user", login])
    tok = (out or "").strip()
    if rc != 0 or not tok:
        raise ActiveError("gh has no token for one of the accounts (gh auth token failed)")
    return tok


# --- GitHub calls ----------------------------------------------------------------------------------------------
def urllib_http(method, url, headers, body, timeout):
    import urllib.error
    import urllib.request
    import fleet_http  # noqa: F401  a request with a credential stays on its host
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read() if e.fp else b""
        finally:
            e.close()


def _headers(token):
    return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
            "User-Agent": "fleet-watch-active", "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json"}


def _call(http, method, url, token, body=None):
    try:
        status, raw = http(method, url, _headers(token), body, HTTP_TIMEOUT_SEC)
    except OSError as e:
        raise ActiveError("github: %s: %s" % (urllib.parse.urlsplit(url).path, type(e).__name__))
    if status != 200:
        raise ActiveError("github: %s: HTTP %s" % (urllib.parse.urlsplit(url).path, status))
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        raise ActiveError("github: %s: not JSON" % urllib.parse.urlsplit(url).path)


def contributions(token, since, until, http=None, api=API):
    """{"login", "commits": {repo: n}, "prs": {...}, "reviews": {...}, "archived": set, "restricted": n}."""
    body = json.dumps({"query": QUERY, "variables": {"from": _iso(since), "to": _iso(until)}}).encode()
    d = _call(http or urllib_http, "POST", api.rstrip("/") + "/graphql", token, body)
    if d.get("errors") or not (d.get("data") or {}).get("viewer"):
        raise ActiveError("github graphql: %s" % "; ".join(str(e.get("message", "?"))[:120]
                                                            for e in d.get("errors") or [{"message": "no viewer"}]))
    v = d["data"]["viewer"]
    c = v.get("contributionsCollection") or {}
    out = {"login": v.get("login"), "archived": set(), "restricted": int(c.get("restrictedContributionsCount") or 0)}
    for key, field in (("commits", "commitContributionsByRepository"), ("prs", "pullRequestContributionsByRepository"),
                       ("reviews", "pullRequestReviewContributionsByRepository")):
        m = {}
        for row in c.get(field) or []:
            r = row.get("repository") or {}
            name = r.get("nameWithOwner")
            if not name:
                continue
            m[name] = m.get(name, 0) + int((row.get("contributions") or {}).get("totalCount") or 0)
            if r.get("isArchived"):
                out["archived"].add(name)
        out[key] = m
    return out


def _search(path, q, token, http, sort=None, notes=None):
    """{repo: n} over at most PAGES pages of GET /search/<path>. Sets notes["incomplete"] when GitHub reports
    incomplete_results (the search timed out on its side and the counts may be short)."""
    counts = {}
    for page in range(1, PAGES + 1):
        params = {"q": q, "per_page": 100, "page": page}
        if sort:
            params.update(sort=sort, order="desc")
        url = "%s/search/%s?%s" % (API, path, urllib.parse.urlencode(params))
        d = _call(http or urllib_http, "GET", url, token)
        items = d.get("items") or []
        if notes is not None and d.get("incomplete_results"):
            notes["incomplete"] = True
        for it in items:
            name = (it.get("repository") or {}).get("full_name")
            if not name and it.get("repository_url"):
                name = "/".join(it["repository_url"].rstrip("/").split("/")[-2:])
            if name:
                counts[name] = counts.get(name, 0) + 1
        if len(items) < 100:
            break
    return counts


def email_commits(email, token, since, http=None, notes=None):
    """{repo: n}: commits authored with EMAIL since the window start."""
    return _search("commits", "author-email:%s committer-date:>=%s" % (email, since.strftime("%Y-%m-%d")), token,
                   http, sort="committer-date", notes=notes)


def search_activity(login, token, since, http=None, notes=None):
    """REST search counts for one login: {"commits", "prs", "reviews"}. Used when GraphQL reports restricted
    contributions, which it does for private repos even to their owner's own token."""
    day = since.strftime("%Y-%m-%d")
    return {"commits": _search("commits", "author:%s committer-date:>=%s" % (login, day), token, http,
                               sort="committer-date", notes=notes),
            "prs": _search("issues", "type:pr author:%s created:>=%s" % (login, day), token, http, notes=notes),
            "reviews": _search("issues", "type:pr reviewed-by:%s -author:%s updated:>=%s" % (login, login, day),
                               token, http, notes=notes)}


def merge_max(data, extra):
    """Each kind's per-repo count becomes the larger of the two sources (never the sum)."""
    for k in ("commits", "prs", "reviews"):
        m = data.setdefault(k, {})
        for repo, n in (extra.get(k) or {}).items():
            m[repo] = max(m.get(repo, 0), n)
    return data


# --- ranking ---------------------------------------------------------------------------------------------------
def rank(data, weights=None, cap=CAP, exclude=()):
    """Ranked rows for one account's contributions (plus "emailCommits"); top `cap`, ties by name."""
    w = weights or WEIGHTS
    ex = {x.lower() for x in exclude}
    commits = dict(data.get("commits") or {})
    for repo, n in (data.get("emailCommits") or {}).items():
        commits[repo] = max(commits.get(repo, 0), n)
    repos = set(commits) | set(data.get("prs") or {}) | set(data.get("reviews") or {})
    rows = []
    for repo in repos:
        if repo.lower() in ex or repo in (data.get("archived") or ()):
            continue
        c, p, r = commits.get(repo, 0), (data.get("prs") or {}).get(repo, 0), (data.get("reviews") or {}).get(repo, 0)
        score = c * w["commits"] + p * w["prs"] + r * w["reviews"]
        if score > 0:
            rows.append({"repo": repo, "score": score, "commits": c, "prs": p, "reviews": r})
    rows.sort(key=lambda x: (-x["score"], x["repo"].lower()))
    return rows[:max(0, int(cap))]


def empty_why(data, searched, notes, exclude=()):
    """Why an account's ranked list is empty (#288), counts only (no repo names, so a private account's entry leaks
    nothing): "seen" repos with any activity, how many were "excluded" or "archived" (the rest scored 0),
    "restricted" contributions GraphQL would not name, whether a REST search "searched", and whether GitHub said
    a search was "incomplete"."""
    ex = {x.lower() for x in exclude}
    seen = set(data.get("commits") or {}) | set(data.get("emailCommits") or {}) | set(data.get("prs") or {}) \
        | set(data.get("reviews") or {})
    excluded = {r for r in seen if r.lower() in ex}
    archived = {r for r in seen - excluded if r in (data.get("archived") or ())}
    return {"seen": len(seen), "excluded": len(excluded), "archived": len(archived),
            "restricted": int(data.get("restricted") or 0), "searched": bool(searched),
            "incomplete": bool(notes.get("incomplete"))}


def empty_reason(why):
    """One short phrase for an empty list's "empty" record."""
    if not isinstance(why, dict):
        return ""
    bits = []
    if why.get("seen"):
        parts = ["%d %s" % (why[k], k) for k in ("excluded", "archived") if why.get(k)]
        bits.append("%d seen%s" % (why["seen"], (": " + ", ".join(parts)) if parts else ""))
    else:
        bits.append("no activity in the window")
    if why.get("restricted"):
        bits.append("%d restricted" % why["restricted"])
    if why.get("incomplete"):
        bits.append("search incomplete")
    return "; ".join(bits)


def refresh(state=None, run=None, http=None, at=None):
    """Derive the list now and write it (0600). Returns the document. Raises ActiveError; the old list stays."""
    cfg = local_config(state)
    at = at or now()
    since = at - datetime.timedelta(days=cfg["windowDays"])
    ids = identities(state, run)
    doc = {"at": _iso(at), "windowDays": cfg["windowDays"], "cap": cfg["cap"], "weights": cfg["weights"],
           "default": ids["accounts"][0]["login"], "present": ids["present"], "accounts": {}}
    for i, a in enumerate(ids["accounts"]):
        tok = token_for(a["login"], run)
        notes, searched = {}, False
        try:
            data = contributions(tok, since, at, http)
            if data["restricted"]:
                searched = True
                merge_max(data, search_activity(a["login"], tok, since, http, notes))
            if i == 0 and ids["emails"]:
                searched = True
                data["emailCommits"] = {}
                for e in ids["emails"]:
                    for repo, n in email_commits(e, tok, since, http, notes).items():
                        data["emailCommits"][repo] = data["emailCommits"].get(repo, 0) + n
        finally:
            tok = None  # noqa: F841
        entry = {"private": a["private"], "restricted": data["restricted"],
                 "repos": rank(data, cfg["weights"], cfg["cap"], cfg["exclude"])}
        if not entry["repos"]:  # #288: say why, so an empty scan is never mistaken for "drop everything"
            entry["empty"] = empty_why(data, searched, notes, cfg["exclude"])
        doc["accounts"][a["login"]] = entry
    _write_private(paths(state)["list"], doc)
    return doc


def load_list(state=None):
    """The suggested list (#166), else a kit upgraded from #149's watch/active-repos.json, else None."""
    p = paths(state)
    for f in (p["list"], p["legacy"]):
        d = _read_json(f)
        if d and isinstance(d.get("accounts"), dict):
            return d
    return None


def repos_for(state=None, account=None):
    """The ranked repo names for `account` (default: the list's default account), or None with no list or no
    entry for that account."""
    d = load_list(state)
    if not d:
        return None
    login = account or d.get("default")
    for k, v in d["accounts"].items():
        if login and k.lower() == str(login).lower() and isinstance(v, dict):
            return [r["repo"] for r in v.get("repos") or [] if isinstance(r, dict) and r.get("repo")]
    return None


def resolve_source_cfg(src, state=None):
    """A github source entry with "repos": "accepted" (or "active", the #149 alias) -> a copy whose repos is the
    ACCEPTED list for its account (#166), never the suggestion. With none accepted, repos is [] and "noneAccepted"
    is set: the source makes no HTTP call and maps no webhook until the human accepts a repo."""
    import fleet_watch_repos
    if not (isinstance(src, dict) and src.get("kind") == "github" and src.get("repos") in fleet_watch_repos.SENTINELS):
        return src
    out = dict(src)
    out["repos"] = fleet_watch_repos.accepted_for(state, src.get("account"))
    out["acceptedOnly"] = True  # notifications too: only accepted repos (#166)
    if not out["repos"]:
        out["noneAccepted"] = True
    return out


# --- schedule --------------------------------------------------------------------------------------------------
def refresh_due(state=None, at=None):
    """(due, why) by age alone."""
    at = at or now()
    d = load_list(state)
    if not d:
        return True, "no active repo list yet"
    t = _parse(d.get("at"))
    hours = local_config(state)["refreshHours"]
    if not t or (at - t).total_seconds() >= hours * 3600:
        return True, "list older than %gh" % hours
    return False, "list is fresh (next refresh after %s)" % _iso(t + datetime.timedelta(hours=hours))


def scheduled_refresh(state=None, run=None, http=None, at=None):
    """The scheduled path: (ran, why). Skips while WATCH auto is off or cost mode is on; never raises."""
    import fleet_auto
    import fleet_cost_mode
    if not fleet_auto.is_on("watch"):
        return False, "skipped: WATCH auto is off"
    try:
        if fleet_cost_mode.auto_part_on():  # #267: the auto part, not the whole mode
            return False, "skipped: cost mode is on"
    except Exception:
        pass
    due, why = refresh_due(state, at)
    if not due:
        return False, why
    try:
        doc = refresh(state, run, http, at)
    except ActiveError as e:
        return False, "refresh failed: %s" % e
    return True, "refreshed (%s): %s" % (why, summary(doc))


# --- init ------------------------------------------------------------------------------------------------------
def starter_config(ids, workspace=None):
    """A watch.json dict: one github source per account (repos: active), plus whosaid when a workspace is known."""
    srcs = []
    for i, a in enumerate(ids["accounts"]):
        s = {"name": "github" if i == 0 else "github-%d" % (i + 1), "kind": "github", "repos": SENTINEL,
             "auth": {"type": "bearer", "token": "cmd:%s auth token --user %s" % (_gh(), a["login"])}}
        if i:
            s["account"] = a["login"]
        srcs.append(s)
    if workspace:
        srcs.append({"name": "whosaid", "kind": "whosaid", "workspace": workspace})
    return {"me": {"names": [a["login"] for a in ids["accounts"]], "ids": {s["name"]: a["login"] for s, a in
                                                                          zip(srcs, ids["accounts"])}},
            "sources": srcs}


def _newest_meeting(ws):
    try:
        names = sorted(n for n in os.listdir(ws) if not n.startswith(("_", ".")) and os.path.isdir(os.path.join(ws, n)))
    except OSError:
        return None
    return names[-1] if names else None


def init(state=None, run=None, http=None, force=False, workspace=None):
    """Write $FLEET_STATE/watch.json (refuses to overwrite without force), seed the whosaid cursor at the newest
    meeting so the backlog is not routed, then refresh. Returns lines to print."""
    st = state_dir(state)
    wj = os.path.join(st, "watch.json")
    if os.path.exists(wj) and not force:
        raise ActiveError("%s exists; pass --force to replace it" % wj)
    ws = workspace if workspace is not None else os.environ.get("WHOSAID_WORKSPACE") or ""
    ws = os.path.expanduser(ws) if ws else ""
    ids = identities(st, run)
    cfg = starter_config(ids, ws if ws and os.path.isdir(ws) else None)
    _write_private(wj, cfg)
    lines = ["wrote %s: %d source(s): %s" % (wj, len(cfg["sources"]), ", ".join(s["name"] for s in cfg["sources"]))]
    if not any(s["kind"] == "whosaid" for s in cfg["sources"]):
        lines.append("no whosaid source: set WHOSAID_WORKSPACE to a whosaid workspace folder and run init --force")
    else:
        newest = _newest_meeting(ws)
        if newest:
            cp = os.path.join(st, "watch", "cursors.json")
            cur = _read_json(cp) or {}
            cur.setdefault("whosaid", {})["cursor"] = newest
            _write_private(cp, cur)
            lines.append("whosaid: cursor seeded at the newest meeting, so only new meetings are routed")
    doc = refresh(st, run, http)
    lines.append("suggested repos (no effect until accepted): " + summary(doc))
    return lines


# --- output ----------------------------------------------------------------------------------------------------
def summary(doc):
    parts = []
    for login, a in (doc.get("accounts") or {}).items():
        n = len(a.get("repos") or [])
        line = "private account: %d repos" % n if a.get("private") else "%s: %d repos" % (login, n)
        why = empty_reason(a.get("empty")) if not n else ""
        parts.append("%s (%s)" % (line, why) if why else line)
    return "; ".join(parts) or "no accounts"


def render(doc, show_private=False):
    if not doc:
        return ["no active repo list yet: run `fleet watch active refresh`"]
    out = ["suggested repos, polled once accepted (window %sd, cap %s, at %s)" % (doc.get("windowDays"), doc.get("cap"), doc.get("at"))]
    accts = sorted((doc.get("accounts") or {}).items(), key=lambda kv: kv[0] != doc.get("default"))
    for login, a in accts:
        repos = a.get("repos") or []
        if a.get("private") and not show_private:
            out.append("  private account: %d repos (names withheld; --all shows them)" % len(repos))
            continue
        out.append("  %s%s:" % (login, " (default)" if login == doc.get("default") else ""))
        for i, r in enumerate(repos, 1):
            out.append("    %2d. %-45s score %-4s commits %-4s prs %-3s reviews %s"
                       % (i, r["repo"], r["score"], r["commits"], r["prs"], r["reviews"]))
        if a.get("restricted"):
            out.append("    (%d private contributions GraphQL would not name; counted from REST search)" % a["restricted"])
    return out


def _public_doc(doc):
    d = json.loads(json.dumps(doc))
    for a in (d.get("accounts") or {}).values():
        if a.get("private"):
            a["repos"] = len(a.get("repos") or [])
    return d


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fleet watch active", description=__doc__.split("\n\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("refresh")
    r.add_argument("--json", action="store_true")
    s = sp.add_parser("show")
    s.add_argument("--all", action="store_true", help="include a private account's repo names")
    s.add_argument("--json", action="store_true")
    i = sp.add_parser("init")
    i.add_argument("--force", action="store_true")
    i.add_argument("--workspace", help="whosaid workspace (default $WHOSAID_WORKSPACE)")
    sp.add_parser("status")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "refresh":
            doc = refresh()
            print(json.dumps(_public_doc(doc), sort_keys=True) if a.json else "\n".join(render(doc)))
        elif a.cmd == "show":
            doc = load_list()
            if a.json:
                print(json.dumps(doc if (a.all or not doc) else _public_doc(doc), sort_keys=True))
            else:
                print("\n".join(render(doc, a.all)))
        elif a.cmd == "init":
            print("\n".join(init(force=a.force, workspace=a.workspace)))
        else:
            ids = identities()
            print("gh accounts signed in: %d; used: %d (%s)" % (
                ids["present"], len(ids["accounts"]),
                ", ".join("private account" if x["private"] else x["login"] for x in ids["accounts"])))
            print("git emails: %d" % len(ids["emails"]))
            print(refresh_due()[1])
    except ActiveError as e:
        sys.stderr.write("fleet watch active: %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
