#!/usr/bin/env python3
"""PR and ticket hosts for WATCH's sweep (issue #206).

WATCH's job is the human's own work: the PRs where they are a requested reviewer, the PRs they authored, and the
tickets assigned to them. This module finds them on each configured host and turns each PR into the host-neutral
pr-loop snapshot (INTERFACES.md, "PR loops"), so `fleet pr-loop sweep` can start a loop lane for every PR that waits
on us. Everything here is read-only: GET requests and `gh api` reads, never a post, approval, resolve or merge.

Host adapter shape (one class per kind, same three methods):
  me()              -> the ids that mean "the human" on this host (login, uuid, account id ...)
  discover(ids)     -> [key, ...]   open PRs where the human is the author or a reviewer (requested or reviewed)
  snapshot(key,ids) -> one pr-loop snapshot dict (pr.host = the kind)

Kinds:
  github     through `gh` (its own auth; GH_HOST for Enterprise). Search (issue #281): ONE GraphQL request per
             account per pass, three aliased searches (is:pr is:open author:LOGIN, review-requested:LOGIN,
             reviewed-by:LOGIN) plus the account's github ticket search when a ticket entry runs as the same
             token. Snapshot: fleet_pr_loop.snapshot_github, skipped while a PR's fingerprint (updatedAt, head,
             check rollup, thread states) is unchanged and the cached snapshot is under CACHE_MAX_AGE_MIN old. The github entries
             are also the per-owner account mapping (`owners`, `repos`; issue #258, github_auth_for_repo).
  bitbucket  Bitbucket Cloud REST 2.0 (api default https://api.bitbucket.org/2.0). Needs `repos` (a list of
             workspace/slug, or "accepted" for the human-accepted list) and an `auth` block of credential refs
             (env:, keychain:, cmd:, resolved by fleet_watch_creds; values only ever go into the Authorization header).
             Per repo one list call: q=state="OPEN" AND (author.uuid="U" OR reviewers.uuid="U").
  gitlab     GitLab REST v4 (api default https://gitlab.com/api/v4; self-managed: https://<host>/api/v4). No repo
             list: one global call each for scope=all&state=opened&author_id=U and &reviewer_id=U, U from GET /user.
             Snapshot: the MR, /discussions (system notes skipped; resolvable discussions are threads, general
             comments one "conversation" thread once we spoke there), /approvals, the head pipeline. Auth: a bearer
             token reference (a personal or project access token with read_api).

Rate limits (issue #281): gh api calls run with -i, one at a time, FLEET_PR_SWEEP_GAP_SEC apart (default 1). A
secondary-limit / abuse answer, a 429, or a 403 with Retry-After or no quota left raises HostLimited: the host
stops for the pass and its account (a hashed key, never the login) backs off until Retry-After, else the quota
reset, else 30, 60, 120 ... minutes in a row (cap 6 h), in $FLEET_STATE/pr-sweep/backoff.json. While it lasts, no
entry on that account makes any call: an entry with no `account`/`auth` (gh's own account) is keyed by its
token's hash, and each account learns its token hash in identity.json, so both spellings of one account share the
backoff. The only text a limit reports is limit_text(): "secondary rate limit, backing off until HH:MMZ" (or
"rate limit (hourly quota spent), ..." when the quota ran out, "rate limit, ..." for a bare 429).

Ticket kinds (sweep_tickets): github (is:issue is:open assignee:LOGIN, folded into the same account's PR search
request; an entry no host shares a token with runs its own REST assignee:@me search) and jira (JQL
assignee = currentUser() AND resolution = Unresolved over REST, same auth block shape).

Python 3.8+ stdlib only.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import fleet_watch_creds as creds_mod  # noqa: E402

HTTP_TIMEOUT = 30
MAX_PAGES = 10
PAGELEN = 50
USER_AGENT = "fleet-pr-sweep"
PR_KINDS = ("github", "bitbucket", "gitlab")
TICKET_KINDS = ("github", "jira")


class HostError(Exception):
    """A host could not be read. The message never carries a credential."""


# ---------------------------------------------------------------- shared helpers

def _prl():
    import fleet_pr_loop
    return fleet_pr_loop


# Issue #281: GitHub's secondary rate limit (abuse detection, the anti-scraping 403) and plain 429s. Matched on the
# FULL gh output: the limit words sit at the head of GitHub's long message, which a tail cut loses.
LIMIT_RE = re.compile(r"secondary rate limit|abuse detection|scraping github|api rate limit exceeded|\bRATE_LIMITED\b"
                      r"|too many requests|\(HTTP 429\)", re.I)
SECONDARY_RE = re.compile(r"secondary rate limit|abuse detection|scraping github", re.I)
GAP_SEC = 1.0  # spacing between two GitHub API calls in one sweep (FLEET_PR_SWEEP_GAP_SEC overrides)
_last_call = [0.0]


class HostLimited(HostError):
    """A host said slow down. retry_after = seconds GitHub asked for (Retry-After), reset = epoch the quota comes back
    (X-RateLimit-Reset with Remaining 0); both None = back off on our own schedule. Never carries raw host text."""

    def __init__(self, retry_after=None, reset=None, kind="secondary"):
        super().__init__("%s rate limit" % kind if kind != "rate" else "rate limit")
        self.retry_after = retry_after
        self.reset = reset
        self.kind = kind  # secondary (anti-abuse), primary (hourly quota spent) or rate (a bare 429)


def _split_include(text):
    """`gh api -i` output -> (status, {header: value}, body). Output without a status line is all body."""
    if not text.startswith("HTTP/"):
        return None, {}, text
    norm = text.replace("\r\n", "\n")
    head, _, body = norm.partition("\n\n")
    lines = head.split("\n")
    m = re.match(r"HTTP/\S+\s+(\d{3})", lines[0])
    hdrs = {}
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if sep:
            hdrs[k.strip().lower()] = v.strip()
    return (int(m.group(1)) if m else None), hdrs, body


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _gap():
    try:
        gap = float(os.environ.get("FLEET_PR_SWEEP_GAP_SEC", GAP_SEC))
    except ValueError:
        gap = GAP_SEC
    wait = _last_call[0] + gap - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.monotonic()


def _gh(args, timeout=120, token=None):
    """One gh call. `gh api` calls run with -i (headers on stdout, also on an error), are spaced GAP_SEC apart and
    raise HostLimited on a rate limit (issue #281); the body is returned without the headers."""
    api = bool(args) and args[0] == "api"
    argv = ["gh"] + list(args) + (["-i"] if api else [])  # -i last: argv routers and stubs match the head
    if api:
        _gap()
    env = dict(os.environ, GH_TOKEN=token) if token else None
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    status, hdrs, body = _split_include(r.stdout or "") if api else (None, {}, r.stdout)
    full = "%s\n%s" % (r.stderr or "", body or "")
    limited = (status == 429 or LIMIT_RE.search(full) is not None
               or (status == 403 and (hdrs.get("retry-after") or hdrs.get("x-ratelimit-remaining") == "0")))
    if api and (r.returncode != 0 or status == 429) and limited:
        spent = hdrs.get("x-ratelimit-remaining") == "0"
        reset = _int(hdrs.get("x-ratelimit-reset")) if spent else None
        kind = ("secondary" if SECONDARY_RE.search(full) or (status == 403 and hdrs.get("retry-after") and not spent)
                else "primary" if spent or re.search(r"api rate limit exceeded|RATE_LIMITED", full, re.I) else "rate")
        raise HostLimited(_int(hdrs.get("retry-after")), reset, kind)
    if api and r.returncode == 0 and '"RATE_LIMITED"' in (body or ""):
        raise HostLimited(_int(hdrs.get("retry-after")), None, "primary")  # GraphQL says its quota in a 200 body
    if r.returncode != 0:
        raise HostError("gh %s: %s" % (" ".join(args[:2]), (r.stderr.strip() or (body or "").strip())[-300:]))
    return body


def _auth_header(auth, creds):
    if not creds or not creds.get("token"):
        return {}
    if (auth or {}).get("type", "bearer") == "basic":
        raw = ("%s:%s" % (creds.get("user") or "", creds["token"])).encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    return {"Authorization": "Bearer " + creds["token"]}


class _Http:
    """GET-only JSON client pinned to one API origin: a `next` link to any other origin is refused, so the token
    never leaves the configured host."""

    def __init__(self, api, auth, env=None):
        self.api = api.rstrip("/")
        self.origin = urllib.parse.urlsplit(self.api)[:2]
        self.auth = auth or {}
        try:
            self.creds = creds_mod.resolve_auth(self.auth, env)
        except creds_mod.Refused as e:
            raise HostError("auth: %s" % e)

    def get(self, path_or_url, params=None):
        url = path_or_url if path_or_url.startswith(("http://", "https://")) else self.api + path_or_url
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        if urllib.parse.urlsplit(url)[:2] != self.origin:
            raise HostError("refused a link to another origin")
        req = urllib.request.Request(url, headers=dict({"Accept": "application/json", "User-Agent": USER_AGENT},
                                                       **_auth_header(self.auth, self.creds)))
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            if e.code == 429:  # issue #281: the host asked us to slow down
                raise HostLimited(_int((e.headers or {}).get("Retry-After")), None, "rate")
            raise HostError("GET %s: HTTP %d" % (urllib.parse.urlsplit(url).path, e.code))
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise HostError("GET %s: %s" % (urllib.parse.urlsplit(url).path, type(e).__name__))

    def pages(self, path, params=None):
        out, nxt, n = [], None, 0
        while n < MAX_PAGES:
            d = self.get(nxt or path, None if nxt else params) or {}
            out.extend(v for v in d.get("values") or [] if isinstance(v, dict))
            nxt = d.get("next")
            n += 1
            if not nxt:
                break
        return out


def _repos(cfg, state=None):
    repos = cfg.get("repos")
    if repos in ("accepted", "active"):
        import fleet_watch_repos
        repos = fleet_watch_repos.accepted_for(state, cfg.get("account"))
    return [r for r in (repos or []) if isinstance(r, str) and r.count("/") == 1]


# ---------------------------------------------------------------- GitHub (gh)

def github_token(cfg, env=None):
    """Issue #247: the token one github host or ticket entry runs gh with. `auth` (a reference block) wins, then
    `account` (a gh login: `gh auth token --user LOGIN`); neither -> None, and gh picks its own account."""
    if cfg.get("auth"):
        try:
            tok = creds_mod.resolve_auth(cfg["auth"], env).get("token")
        except creds_mod.Refused as e:
            raise HostError("auth: %s" % e)
        if not tok:
            raise HostError("auth: no token")
        return tok
    acct = cfg.get("account")
    if acct:
        tok = _gh(["auth", "token", "--user", str(acct)]).strip()
        if not tok:
            raise HostError("gh auth token: nothing for the configured account")
        return tok
    return None


def github_entries(cfg):
    """The github entries of a prSweep block (hosts only): the one per-owner account mapping (issue #258)."""
    return [h for h in ((cfg or {}).get("hosts") or []) if isinstance(h, dict) and h.get("kind") == "github"]


def github_entry_for(cfg, repo):
    """Issue #258: the github entry that reads REPO (owner/name): the first entry whose `repos` list names it, else
    the first whose `owners` list names its owner (both case-insensitive). None = no mapping, gh picks."""
    repo = str(repo or "").casefold()
    owner = repo.split("/", 1)[0]
    es = github_entries(cfg)
    for h in es:
        if isinstance(h.get("repos"), list) and repo in {str(r).casefold() for r in h["repos"]}:
            return h
    for h in es:
        if isinstance(h.get("owners"), list) and owner in {str(o).casefold() for o in h["owners"]}:
            return h
    return None


def github_logins(cfg):
    """Every login the github entries name (`me`, `account`), deduped: all of them are the human (issue #258)."""
    out = []
    for h in github_entries(cfg):
        for k in ("me", "account"):
            v = h.get(k)
            if isinstance(v, str) and v and v.casefold() not in {x.casefold() for x in out}:
                out.append(v)
    return out


def github_env_token(env=None):
    e = os.environ if env is None else env
    return bool(e.get("GH_TOKEN") or e.get("GITHUB_TOKEN"))


def github_auth_for_repo(cfg, repo, env=None):
    """Issue #258: (token, me) for every GitHub read of REPO, from the one per-owner mapping. An explicit GH_TOKEN or
    GITHUB_TOKEN in the environment wins (gh's own rule): (None, None). No matching entry: (None, None), gh picks.
    me = the entry's `me`, else its `account`, else None (the caller asks GitHub who the token is)."""
    if github_env_token(env):
        return None, None
    h = github_entry_for(cfg, repo)
    if not h:
        return None, None
    return github_token(h, env), (h.get("me") or h.get("account") or None)


_PR_NODE = ("... on PullRequest{number updatedAt headRefOid repository{nameWithOwner} "
            "commits(last:1){nodes{commit{statusCheckRollup{state}}}} reviewThreads(first:100){nodes{isResolved}}}")
_ISSUE_NODE = "... on Issue{number title url updatedAt repository{nameWithOwner}}"
PR_ROLES = (("qa", "author"), ("qr", "review-requested"), ("qv", "reviewed-by"))


def _search_gql(aliases):
    """One GraphQL request carrying every search of one pass for one account (issue #281): aliases = [(alias, node)]
    with the query string in variable $<alias>."""
    return "query(%s){%s}" % (",".join("$%s:String!" % k for k, _ in aliases),
                              " ".join("%s:search(query:$%s,type:ISSUE,first:100){nodes{%s}}" % (k, k, node)
                                       for k, node in aliases))


def _pr_fingerprint(n, ids):
    """What a snapshot depends on that a search node can show: a match means the last snapshot still holds."""
    commits = (n.get("commits") or {}).get("nodes") or []
    roll = (((commits[-1] or {}).get("commit") or {}).get("statusCheckRollup") or {}).get("state") if commits else None
    res = "".join("1" if (t or {}).get("isResolved") else "0" for t in (n.get("reviewThreads") or {}).get("nodes") or [])
    raw = "|".join([str(n.get("updatedAt")), str(n.get("headRefOid")), str(roll), res, ",".join(sorted(ids))])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _ticket_row(it):
    repo = ((it.get("repository") or {}).get("nameWithOwner") or "")
    if repo.count("/") != 1 or not it.get("number"):
        return None
    return {"ref": "%s#%d" % (repo, int(it["number"])), "title": it.get("title") or "", "url": it.get("url") or "-",
            "updated": it.get("updatedAt") or ""}


class GithubHost:
    kind = "github"

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg
        self.token = github_token(cfg, env)
        self.want_tickets = False  # set by sweep(): fold a same-account ticket search into discover's one request
        self.tickets = None
        self.fps = {}
        self.cache = None

    def me(self):
        """`me`, else the gh `account` (a gh login is the GitHub login), else one `gh api user` (issue #281)."""
        who = self.cfg.get("me") or self.cfg.get("account")
        if not who:
            out = _gh(["api", "user"], token=self.token).strip()
            try:
                who = (json.loads(out) or {}).get("login") if out.startswith("{") else out
            except ValueError:
                who = None
        if not who:
            raise HostError("gh api user: no login")
        return [who]

    def discover(self, ids):
        """Issue #281: the three PR searches (and the ticket search, when a ticket entry runs as this account) go out
        as ONE GraphQL request, where there were three or four REST searches. Each PR's fingerprint is kept so an
        unchanged PR reuses its last snapshot."""
        login = ids[0]
        aliases = [(k, _PR_NODE) for k, _ in PR_ROLES] + ([("qt", _ISSUE_NODE)] if self.want_tickets else [])
        args = ["api", "graphql", "-f", "query=" + _search_gql(aliases)]
        for k, role in PR_ROLES:
            args += ["-f", "%s=is:pr is:open %s:%s" % (k, role, login)]
        if self.want_tickets:
            args += ["-f", "qt=is:issue is:open assignee:%s" % login]
        d = json.loads(_gh(args, token=self.token) or "{}")
        if d.get("errors") and not d.get("data"):
            raise HostError("gh api graphql: search failed")
        data = d.get("data") or {}
        keys = []
        for k, _ in PR_ROLES:
            for n in (data.get(k) or {}).get("nodes") or []:
                repo = ((n or {}).get("repository") or {}).get("nameWithOwner") or ""
                if repo.count("/") == 1 and n.get("number"):
                    key = "%s#%d" % (repo, int(n["number"]))
                    if key not in keys:
                        keys.append(key)
                        self.fps[key] = _pr_fingerprint(n, ids + github_logins(getattr(self, "sweep_cfg", None)))
        if self.want_tickets:
            self.tickets = [t for t in (_ticket_row(n or {}) for n in (data.get("qt") or {}).get("nodes") or []) if t]
        return keys

    def _gh_for_snapshot(self, args, token=None):
        try:
            return _gh(args, token=token)
        except HostLimited:
            raise
        except HostError as e:
            raise RuntimeError(str(e))

    def snapshot(self, key, ids):
        fp = self.fps.get(key)
        hit = (self.cache or {}).get(key) if fp else None
        if hit and hit.get("fp") == fp and _fresh(hit.get("at")):
            return json.loads(json.dumps(hit["snap"]))
        try:
            s = _prl().snapshot_github(key, ids[0], token=self.token, cfg=getattr(self, "sweep_cfg", None),
                                       gh=self._gh_for_snapshot)
        except RuntimeError as e:
            raise HostError(str(e))
        s["pr"]["host"] = self.kind
        if fp and self.cache is not None:
            self.cache[key] = {"fp": fp, "at": _iso(_now()), "snap": json.loads(json.dumps(s))}
        return s


# ---------------------------------------------------------------- Bitbucket Cloud (REST 2.0)

def _bb_user(u):
    return (u or {}).get("uuid") or (u or {}).get("account_id") or (u or {}).get("nickname") or ""


class BitbucketHost:
    kind = "bitbucket"
    API = "https://api.bitbucket.org/2.0"

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg
        self.state = state
        self.http = _Http(cfg.get("api") or self.API, cfg.get("auth"), env)

    def me(self):
        u = self.http.get("/user") or {}
        ids = [x for x in (u.get("uuid"), u.get("account_id"), u.get("nickname")) if x]
        if not ids:
            raise HostError("GET /user: no uuid")
        return ids

    def discover(self, ids):
        uuid = ids[0]
        q = 'state="OPEN" AND (author.uuid="%s" OR reviewers.uuid="%s")' % (uuid, uuid)
        keys = []
        for repo in _repos(self.cfg, self.state):
            for v in self.http.pages("/repositories/%s/pullrequests" % repo, {"q": q, "pagelen": PAGELEN}):
                if v.get("id") is not None:
                    keys.append("%s#%d" % (repo, int(v["id"])))
        return keys

    def snapshot(self, key, ids):
        prl = _prl()
        repo, n = prl.parse_key(key)
        base = "/repositories/%s/pullrequests/%d" % (repo, n)
        p = self.http.get(base) or {}
        idset = {i.casefold() for i in ids}
        st = (p.get("state") or "OPEN").upper()
        state = {"OPEN": "open", "MERGED": "merged"}.get(st, "declined")
        head = ((p.get("source") or {}).get("commit") or {}).get("hash") or ""
        author = _bb_user(p.get("author"))
        parts = [x for x in p.get("participants") or [] if isinstance(x, dict)]
        reviewers = []
        for r in (p.get("reviewers") or []) + [x.get("user") for x in parts if x.get("role") == "REVIEWER"]:
            who = _bb_user(r)
            if who and who not in reviewers and who != author:
                reviewers.append(who)
        pstates = {(x.get("state") or ("approved" if x.get("approved") else "")) for x in parts}
        review_state = "needs-work" if "changes_requested" in pstates else (
            "approved" if "approved" in pstates else "pending")
        mine = [x for x in parts if _bb_user(x.get("user")).casefold() in idset]
        my_stamp, last_rev = None, None
        for x in mine:
            v = x.get("state") or ("approved" if x.get("approved") else None)
            if v in ("approved", "changes_requested"):
                # Bitbucket keeps no commit on a participant's vote; a vote it still shows is on the current head
                my_stamp = {"value": "approved" if v == "approved" else "needs-work", "sha": head}
            if x.get("participated_on"):
                last_rev = head
        comments = [c for c in self.http.pages(base + "/comments", {"pagelen": 100}) if not c.get("deleted")]
        by_id = {c.get("id"): c for c in comments}

        def root(c):
            seen = set()
            while (c.get("parent") or {}).get("id") in by_id and c.get("id") not in seen:
                seen.add(c.get("id"))
                c = by_id[c["parent"]["id"]]
            return c
        threads = {}
        for c in sorted(comments, key=lambda c: str(c.get("created_on") or "")):
            r = root(c)
            th = threads.setdefault(str(r.get("id")), {"id": str(r.get("id")), "resolved": bool(r.get("resolution")),
                                                       "comments": []})
            item = {"id": str(c.get("id")), "author": _bb_user(c.get("user")), "at": c.get("created_on"),
                    "body": (c.get("content") or {}).get("raw") or ""}
            if (c.get("user") or {}).get("type") == "app_user":
                item["bot"] = True  # an app's account (a CI or deploy integration), never a person
            if not r.get("inline"):
                th["general"] = True  # a general comment thread, not one on a line of the diff
            if (c.get("parent") or {}).get("id") is not None:
                item["replyTo"] = str(c["parent"]["id"])  # the evaluator matches it against our comment ids
            th["comments"].append(item)
        statuses = self.http.pages(base + "/statuses", {"pagelen": 100})
        sv = {(s.get("state") or "").upper() for s in statuses}
        build = "failing" if sv & {"FAILED", "STOPPED"} else ("passing" if sv == {"SUCCESSFUL"} else "unknown")
        tasks = [{"open": (t.get("state") or "").upper() != "RESOLVED", "text": (t.get("content") or {}).get("raw")
                  or ""} for t in self.http.pages(base + "/tasks", {"pagelen": 100})]
        return {"pr": {"key": key, "host": self.kind, "url": ((p.get("links") or {}).get("html") or {}).get("href")
                       or "", "state": state, "author": author, "title": p.get("title") or "",
                       "branch": ((p.get("source") or {}).get("branch") or {}).get("name") or "",
                       "reviewers": reviewers, "build": build, "reviewState": review_state, "headSha": head},
                "me": {"ids": list(ids)}, "threads": list(threads.values()), "tasks": tasks,
                "lastReviewedSha": last_rev, "myStamp": my_stamp}


# ---------------------------------------------------------------- GitLab (REST v4)

_TASK_BOX = re.compile(r"^\s*[-*] \[( |x|X)\] (.*)$", re.M)


class GitlabHost:
    kind = "gitlab"
    API = "https://gitlab.com/api/v4"

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg
        self.http = _Http(cfg.get("api") or self.API, cfg.get("auth"), env)
        self.uid = None

    def _list(self, path, params=None):
        """GitLab pages by ?page=N (no next link in the body): stop at a short page or MAX_PAGES."""
        out = []
        for page in range(1, MAX_PAGES + 1):
            d = self.http.get(path, dict(params or {}, per_page=100, page=page))
            rows = [v for v in d if isinstance(v, dict)] if isinstance(d, list) else []
            out.extend(rows)
            if len(rows) < 100:
                break
        return out

    def me(self):
        u = self.http.get("/user") or {}
        if not u.get("username") or u.get("id") is None:
            raise HostError("GET /user: no username")
        self.uid = u["id"]
        return [u["username"], str(u["id"])]

    def discover(self, ids):
        uid = self.uid if self.uid is not None else (ids[1] if len(ids) > 1 else None)
        if uid is None:
            raise HostError("gitlab: no user id")
        keys = []
        for who in ("author_id", "reviewer_id"):
            for mr in self._list("/merge_requests", {"state": "opened", "scope": "all", who: uid}):
                full = (mr.get("references") or {}).get("full") or ""
                path, _, iid = full.rpartition("!")
                if path and iid.isdigit():
                    k = "%s#%d" % (path, int(iid))
                    if k not in keys:
                        keys.append(k)
        return keys

    def snapshot(self, key, ids):
        prl = _prl()
        repo, n = prl.parse_key(key)
        base = "/projects/%s/merge_requests/%d" % (urllib.parse.quote(repo, safe=""), n)
        p = self.http.get(base) or {}
        idset = {str(i).casefold() for i in ids}
        state = {"opened": "open", "merged": "merged"}.get(p.get("state") or "opened", "declined")
        head = p.get("sha") or ""
        author = (p.get("author") or {}).get("username") or ""
        reviewers = []
        for r in p.get("reviewers") or []:
            who = (r or {}).get("username")
            if who and who not in reviewers and who != author:
                reviewers.append(who)
        try:
            ap = self.http.get(base + "/approvals") or {}
        except HostError:
            ap = {}  # approvals can be off on a plan or project; the MR still evaluates
        approvers = [((a or {}).get("user") or {}).get("username") or "" for a in ap.get("approved_by") or []]
        for who in approvers:
            if who and who not in reviewers and who != author:
                reviewers.append(who)
        changes = (p.get("detailed_merge_status") == "requested_changes")
        review_state = "needs-work" if changes else ("approved" if approvers else "pending")
        my_stamp = {"value": "approved", "sha": head} if any(a.casefold() in idset for a in approvers if a) else None
        threads, conv, spoke = [], [], False
        for d in self._list(base + "/discussions"):
            notes = [x for x in d.get("notes") or [] if isinstance(x, dict) and not x.get("system")]
            if not notes:
                continue
            items = []
            for i, x in enumerate(notes):
                who = (x.get("author") or {}).get("username") or ""
                spoke = spoke or who.casefold() in idset
                item = {"id": str(x.get("id")), "author": who, "at": x.get("created_at"), "body": x.get("body") or ""}
                if i and not d.get("individual_note"):
                    item["replyTo"] = str(notes[0].get("id"))  # a discussion is one thread under its first note
                items.append(item)
            if d.get("individual_note") or not notes[0].get("resolvable"):
                conv.extend(items)
            else:
                threads.append({"id": str(d.get("id")), "resolved": all(x.get("resolved") for x in notes
                                                                         if x.get("resolvable")),
                                "comments": items})
        if conv and any(c["author"].casefold() in idset for c in conv):
            threads.append({"id": "conversation", "resolved": False,
                            "comments": sorted(conv, key=lambda c: str(c.get("at") or ""))})
        pipe = ((p.get("head_pipeline") or {}).get("status") or "").lower()
        build = "passing" if pipe == "success" else ("failing" if pipe in ("failed", "canceled") else "unknown")
        tasks = [{"open": m.group(1) == " ", "text": m.group(2).strip()}
                 for m in _TASK_BOX.finditer(p.get("description") or "")]
        return {"pr": {"key": key, "host": self.kind, "url": p.get("web_url") or "", "state": state,
                       "author": author, "title": p.get("title") or "", "branch": p.get("source_branch") or "",
                       "reviewers": reviewers, "build": build, "reviewState": review_state, "headSha": head},
                "me": {"ids": list(ids)}, "threads": threads, "tasks": tasks,
                "lastReviewedSha": head if (spoke or my_stamp) else None, "myStamp": my_stamp}


HOSTS = {"github": GithubHost, "bitbucket": BitbucketHost, "gitlab": GitlabHost}


def host_for(cfg, env=None, state=None):
    kind = (cfg or {}).get("kind")
    if kind not in HOSTS:
        raise HostError("no PR host kind %r (github, bitbucket, gitlab)" % kind)
    return HOSTS[kind](cfg, env, state)


def host_name(cfg):
    return cfg.get("name") or cfg.get("kind") or "?"


# ---------------------------------------------------------------- tickets

def _one_word(s):
    return re.sub(r"\s+", "-", str(s or "").strip()) or "-"


def _quote(s, cap=160):
    s = re.sub(r"\s+", " ", str(s or "").replace('"', "'")).strip()
    return s[:cap - 3] + "..." if len(s) > cap else s


def tickets_github(cfg, env=None, state=None, token=None):
    d = json.loads(_gh(["api", "-X", "GET", "search/issues", "-f", "q=is:issue is:open assignee:@me",
                        "-f", "per_page=100"], token=token or github_token(cfg, env)) or "{}")
    out = []
    for it in d.get("items") or []:
        m = re.search(r"/repos/([^/]+/[^/]+)$", it.get("repository_url") or "")
        if m and it.get("number"):
            ref = "%s#%d" % (m.group(1), int(it["number"]))
            out.append({"ref": ref, "title": it.get("title") or "", "url": it.get("html_url") or "-",
                        "updated": it.get("updated_at") or ""})
    return out


def tickets_jira(cfg, env=None, state=None):
    api = (cfg.get("api") or "").rstrip("/")
    if not api:
        raise HostError("jira ticket host needs api (https://<site>.atlassian.net)")
    http = _Http(api, cfg.get("auth"), env)
    jql = cfg.get("jql") or "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"
    d = http.get("/rest/api/2/search", {"jql": jql, "fields": "summary,updated", "maxResults": 100}) or {}
    web = (cfg.get("web") or api).rstrip("/")
    return [{"ref": i["key"], "title": (i.get("fields") or {}).get("summary") or "",
             "url": "%s/browse/%s" % (web, i["key"]), "updated": (i.get("fields") or {}).get("updated") or ""}
            for i in d.get("issues") or [] if isinstance(i, dict) and i.get("key")]


TICKETS = {"github": tickets_github, "jira": tickets_jira}


def task_candidate(t):
    """The one-line TASK-CANDIDATE form DECIDE's intake reads (#193)."""
    import fleet_watch_contract as C
    ref = _one_word(t["ref"])
    return C.task_candidate_line("ticket:" + ref, ref, _quote(t.get("title")) or "(no title)", t.get("url"))


# ---------------------------------------------------------------- backoff and snapshot cache (issue #281)

BACKOFF_BASE_MIN = 30  # a limit with no Retry-After: 30 min, doubling per hit in a row, capped
BACKOFF_CAP_MIN = 360
CACHE_MAX_AGE_MIN = 60  # an unchanged PR is snapshotted again at least this often


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(v):
    try:
        return datetime.datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def _fresh(at, now=None):
    t = _parse(at)
    return bool(t) and (now or _now()) - t < datetime.timedelta(minutes=CACHE_MAX_AGE_MIN)


def hhmm(until):
    t = _parse(until)
    return t.strftime("%H:%MZ") if t else "?"


LIMIT_LABEL = {"secondary": "secondary rate limit", "primary": "rate limit (hourly quota spent)", "rate": "rate limit"}


def limit_text(until, kind="secondary"):
    """The one fixed text a limited host reports (DECIDE, the run log, `discover`): never the host's own words."""
    return "%s, backing off until %s" % (LIMIT_LABEL.get(kind, "rate limit"), hhmm(until))


def account_key(cfg, env=None):
    """Who a rate limit is charged to: the gh account, the auth reference, an env token, or gh's own account.
    Hashed, so the state file never names an account."""
    kind = (cfg or {}).get("kind")
    if kind == "github":
        if github_env_token(env):
            raw = "github:env"
        elif cfg.get("auth"):
            raw = "github:auth:" + json.dumps(cfg["auth"], sort_keys=True)
        elif cfg.get("account"):
            raw = "github:account:" + str(cfg["account"]).casefold()
        else:
            raw = "github:default"
    else:
        raw = "%s:%s:%s" % (kind, (cfg or {}).get("api") or "", (cfg or {}).get("name") or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _paths(state):
    d = os.path.join(state or os.environ.get("FLEET_STATE") or os.path.expanduser("~/.local/state/fleet"), "pr-sweep")
    return d, os.path.join(d, "backoff.json"), os.path.join(d, "snapshot-cache.json")


def _ident_path(state):
    return os.path.join(_paths(state)[0], "identity.json")


def _load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, d):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(d, f, sort_keys=True)
    os.replace(tmp, path)


def backoff_until(e, prev, now):
    """Retry-After wins, then the quota reset, else BASE doubling per hit in a row (capped). Never under a minute."""
    if e.retry_after is not None:
        secs = e.retry_after
    elif e.reset:
        secs = e.reset - now.timestamp()
    else:
        streak = int((prev or {}).get("streak") or 0) + 1
        secs = min(BACKOFF_BASE_MIN * 2 ** (streak - 1), BACKOFF_CAP_MIN) * 60
    return now + datetime.timedelta(seconds=max(60, int(secs)))


# ---------------------------------------------------------------- one sweep

def token_key(tok):
    """A token's identity as a backoff key: a salted, truncated hash, never the token or its login."""
    return hashlib.sha256(("fleet-pr-sweep:" + tok).encode("utf-8")).hexdigest()[:16]


def sweep(cfg, env=None, state=None, regex=None, now=None):
    """cfg = the prSweep block: {"hosts": [...], "tickets": [...]}. Returns
    {"snaps", "evals", "tickets", "errors": [(host, msg)], "limited": [{host, until}], "backoff": [{host, until}]}.
    One host's failure never stops the others.

    Issue #281: a host (or ticket source) whose account is in a rate-limit backoff gets no call at all this pass
    (`backoff`); one that hits the limit now stops for the pass and starts or extends that account's backoff
    (`limited`, plus a fixed-text error). An entry with `account` or `auth` is keyed without any gh call; one with
    neither (gh's own account) is keyed by its token's hash (`gh auth token`, a local read), and each account key
    learns its token hash when its host runs (identity.json), so a limit on either spelling of the same
    account holds both. Backoff and the snapshot cache persist in $FLEET_STATE/pr-sweep."""
    prl = _prl()
    now = now or _now()
    _d, bpath, cpath = _paths(state)
    boff = _load(bpath)
    ident = _load(_ident_path(state))  # account key -> token key, hashes only
    cache_in = _load(cpath)
    cache_out = {}
    out = {"snaps": [], "evals": [], "tickets": [], "errors": [], "limited": [], "backoff": []}
    hit_now = set()
    ok_keys = set()
    default_tok = []  # [token or None], resolved at most once a pass

    def default_token():
        if not default_tok:
            try:
                default_tok.append(_gh(["auth", "token"]).strip() or None)
            except (HostError, subprocess.SubprocessError, OSError):
                default_tok.append(None)
        return default_tok[0]

    def plain_github(e):
        return e.get("kind") == "github" and not e.get("auth") and not e.get("account") and not github_env_token(env)

    def keys_of(e):
        if plain_github(e):
            t = default_token()
            return [token_key(t)] if t else [account_key(e, env)]
        k = account_key(e, env)
        return [k] + ([ident[k]] if ident.get(k) else [])

    def in_backoff(ks):
        for k in ks:
            until = _parse((boff.get(k) or {}).get("until"))
            if k in hit_now or (until and until > now):
                return boff.get(k) or {}
        return None

    def gated(name, ks):
        b = in_backoff(ks)
        if b is not None:
            out["backoff"].append({"host": name, "until": b.get("until"), "kind": b.get("kind") or "secondary"})
            return True
        return False

    def limited(name, ks, e):
        if not any(k in hit_now for k in ks):
            prev = max((boff.get(k) or {} for k in ks), key=lambda v: int(v.get("streak") or 0))
            rec = {"until": _iso(backoff_until(e, prev, now)), "at": _iso(now),
                   "streak": int(prev.get("streak") or 0) + 1, "kind": getattr(e, "kind", "secondary")}
            for k in ks:
                boff[k] = dict(rec)
                hit_now.add(k)
        rec = next(boff[k] for k in ks if k in boff)
        out["limited"].append({"host": name, "until": rec["until"], "kind": rec.get("kind") or "secondary"})
        out["errors"].append((name, limit_text(rec["until"], rec.get("kind") or "secondary")))

    # github ticket entries that run as the same token as a github PR host ride in that host's one search request
    tix = [t for t in cfg.get("tickets") or [] if isinstance(t, dict)]
    tix_keys = {}
    tix_tok = {}
    fold = {}
    for i, t in enumerate(tix):
        if t.get("kind") != "github":
            continue
        tix_keys[i] = keys_of(t)
        if in_backoff(tix_keys[i]) is not None:
            continue
        try:
            tok = default_token() if plain_github(t) else github_token(t, env)
        except (HostError, subprocess.SubprocessError, OSError):
            continue  # the ticket loop below reports it
        tix_tok[i] = tok
        fold.setdefault(tok, []).append(i)
    folded = {}
    for h in cfg.get("hosts") or []:
        if not isinstance(h, dict):
            continue
        name = host_name(h)
        ks = keys_of(h)
        if gated(name, ks):
            continue
        mine = []
        try:
            host = host_for(h, env, state)
            host.sweep_cfg = cfg  # the per-owner mapping and the logins that all mean us (issue #258)
            if isinstance(host, GithubHost):
                if host.token is None and plain_github(h):
                    host.token = default_token()  # the same identity the key and the fold use
                if host.token and not plain_github(h):
                    ident[ks[0]] = token_key(host.token)
                    ks = [ks[0], ident[ks[0]]]
                    if gated(name, ks):
                        continue
                host.cache = cache_in
                mine = [i for i in fold.get(host.token, []) if i not in folded]
                host.want_tickets = bool(mine)
            ids = host.me()
            for key in host.discover(ids):
                try:
                    s = host.snapshot(key, ids)
                except HostLimited:
                    raise
                except HostError as e:
                    out["errors"].append((name, "%s: %s" % (key, e)))
                    continue
                if isinstance(host, GithubHost) and key in host.cache:
                    cache_out[key] = host.cache[key]
                s = prl.with_acks(s)  # issue #265: a thread the loop acked stays quiet in the sweep too
                out["snaps"].append(s)
                ev = prl.evaluate(s, None, regex)
                ev["host"] = host.kind
                out["evals"].append(ev)
            if isinstance(host, GithubHost) and host.want_tickets and host.tickets is not None:
                for i in mine:
                    folded[i] = host.tickets
            ok_keys.update(ks)
        except HostLimited as e:
            limited(name, ks, e)
        except (HostError, subprocess.SubprocessError, OSError, ValueError) as e:
            out["errors"].append((name, str(e) or type(e).__name__))
    for i, t in enumerate(tix):
        name = t.get("name") or t.get("kind") or "?"
        fn = TICKETS.get(t.get("kind"))
        if not fn:
            out["errors"].append((name, "no ticket kind %r (github, jira)" % t.get("kind")))
            continue
        ks = tix_keys.get(i) or keys_of(t)
        if i not in folded and gated(name, ks):
            continue
        try:
            if i in folded:
                rows = folded[i]
            elif t.get("kind") == "github" and i in tix_tok:
                rows = tickets_github(t, env, state, token=tix_tok[i])
            else:
                rows = fn(t, env, state)
            out["tickets"].extend(dict(x, source=name) for x in rows)
            ok_keys.update(ks)
        except HostLimited as e:
            limited(name, ks, e)
        except (HostError, subprocess.SubprocessError, OSError, ValueError) as e:
            out["errors"].append((name, str(e) or type(e).__name__))
    for k in ok_keys - hit_now:  # a clean pass ends the streak
        boff.pop(k, None)
    try:
        if boff or os.path.exists(bpath):
            _save(bpath, boff)
        if ident:
            _save(_ident_path(state), ident)
        # keep the entries of hosts that did not run this pass, so a backoff does not cost their cache
        keep = {k: v for k, v in cache_in.items() if k not in cache_out and _fresh(v.get("at"), now)
                and (out["backoff"] or out["limited"])}
        _save(cpath, dict(keep, **cache_out))
    except OSError:
        pass
    return out
