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
  github     through `gh` (its own auth; GH_HOST for Enterprise). Search: is:pr is:open with author:@me,
             review-requested:@me and reviewed-by:@me. Snapshot: fleet_pr_loop.snapshot_github. The github entries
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

Ticket kinds (sweep_tickets): github (is:issue is:open assignee:@me through gh) and jira (JQL
assignee = currentUser() AND resolution = Unresolved over REST, same auth block shape).

Python 3.8+ stdlib only.
"""
import base64
import json
import os
import re
import subprocess
import sys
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


def _gh(args, timeout=120, token=None):
    env = dict(os.environ, GH_TOKEN=token) if token else None
    r = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                       env=env)
    if r.returncode != 0:
        raise HostError("gh %s: %s" % (" ".join(args[:2]), (r.stderr.strip() or r.stdout.strip())[-300:]))
    return r.stdout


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


class GithubHost:
    kind = "github"

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg
        self.token = github_token(cfg, env)

    def me(self):
        who = self.cfg.get("me") or _gh(["api", "user", "--jq", ".login"], token=self.token).strip()
        if not who:
            raise HostError("gh api user: no login")
        return [who]

    def discover(self, ids):
        keys = []
        for q in ("is:pr is:open author:@me", "is:pr is:open review-requested:@me", "is:pr is:open reviewed-by:@me"):
            d = json.loads(_gh(["api", "-X", "GET", "search/issues", "-f", "q=" + q, "-f", "per_page=100"],
                               token=self.token) or "{}")
            for it in d.get("items") or []:
                m = re.search(r"/repos/([^/]+/[^/]+)$", it.get("repository_url") or "")
                if m and it.get("number"):
                    k = "%s#%d" % (m.group(1), int(it["number"]))
                    if k not in keys:
                        keys.append(k)
        return keys

    def snapshot(self, key, ids):
        try:
            s = _prl().snapshot_github(key, ids[0], token=self.token, cfg=getattr(self, "sweep_cfg", None))
        except RuntimeError as e:
            raise HostError(str(e))
        s["pr"]["host"] = self.kind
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


def tickets_github(cfg, env=None, state=None):
    d = json.loads(_gh(["api", "-X", "GET", "search/issues", "-f", "q=is:issue is:open assignee:@me",
                        "-f", "per_page=100"], token=github_token(cfg, env)) or "{}")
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


# ---------------------------------------------------------------- one sweep

def sweep(cfg, env=None, state=None, regex=None):
    """cfg = the prSweep block: {"hosts": [...], "tickets": [...]}. Returns
    {"snaps": [...], "evals": [...], "tickets": [...], "errors": [(host, msg)]}. One host's failure never stops the
    others."""
    prl = _prl()
    out = {"snaps": [], "evals": [], "tickets": [], "errors": []}
    for h in cfg.get("hosts") or []:
        if not isinstance(h, dict):
            continue
        name = host_name(h)
        try:
            host = host_for(h, env, state)
            host.sweep_cfg = cfg  # the per-owner mapping and the logins that all mean us (issue #258)
            ids = host.me()
            for key in host.discover(ids):
                try:
                    s = host.snapshot(key, ids)
                except HostError as e:
                    out["errors"].append((name, "%s: %s" % (key, e)))
                    continue
                s = prl.with_acks(s)  # issue #265: a thread the loop acked stays quiet in the sweep too
                out["snaps"].append(s)
                ev = prl.evaluate(s, None, regex)
                ev["host"] = host.kind
                out["evals"].append(ev)
        except (HostError, subprocess.SubprocessError, OSError, ValueError) as e:
            out["errors"].append((name, str(e) or type(e).__name__))
    for t in cfg.get("tickets") or []:
        if not isinstance(t, dict):
            continue
        name = t.get("name") or t.get("kind") or "?"
        fn = TICKETS.get(t.get("kind"))
        if not fn:
            out["errors"].append((name, "no ticket kind %r (github, jira)" % t.get("kind")))
            continue
        try:
            out["tickets"].extend(dict(x, source=name) for x in fn(t, env, state))
        except (HostError, subprocess.SubprocessError, OSError, ValueError) as e:
            out["errors"].append((name, str(e) or type(e).__name__))
    return out
