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
  subject(key)      -> {headSha, state, updatedAt} from one GET, for a decision call's pinned PR (issue #405; not on
                       github, which fleet_stale.read_subject reads with gh)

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
  ado        Azure DevOps REST 7.1 (issue #262). Needs `org` and `project`; `base` defaults to https://dev.azure.com/<org>
             (Azure DevOps Server: https://<host>/tfs/<collection>), `repos` (repo names) narrows the sweep, default every
             repo in the project. me() = GET {base}/_apis/connectionData (authenticatedUser.id, a GUID). discover = one
             project-wide list each for searchCriteria.creatorId and .reviewerId (status active), deduped. Key:
             <org>/<project>/<repo>#<id>, a project or repo name that does not fit a key goes in as its GUID. Snapshot:
             the PR, /threads (system comments and deleted threads skipped; active/pending = unresolved), reviewer votes
             (10/5 approved, -5/-10 needs work), the build from /statuses, else the latest Build API run on
             refs/pull/<id>/merge. Auth: {"type": "pat", "token": <ref>}, sent as Basic ":" + PAT, header only.

Rate limits (issue #281): gh api calls run with -i, one at a time, FLEET_PR_SWEEP_GAP_SEC apart (default 1). A
secondary-limit / abuse answer, a 429, or a 403 with Retry-After or no quota left raises HostLimited: the host
stops for the pass and its account (a hashed key, never the login) backs off until Retry-After, else the quota
reset, else 30, 60, 120 ... minutes in a row (cap 6 h), in $FLEET_STATE/pr-sweep/backoff.json. While it lasts, no
entry on that account makes any call: an entry with no `account`/`auth` (gh's own account) is keyed by its
token's hash, and each account learns its token hash in identity.json, so both spellings of one account share the
backoff. The only text a limit reports is limit_text(): "secondary rate limit, backing off until HH:MMZ" (or
"rate limit (hourly quota spent), ..." when the quota ran out, "rate limit, ..." for a bare 429).

Ticket kinds (sweep_tickets): github (is:issue is:open assignee:LOGIN, folded into the same account's PR search
request; an entry no host shares a token with runs its own REST assignee:@me search), jira (JQL
assignee = currentUser() AND resolution = Unresolved over REST, same auth block shape) and ado (issue #262: WIQL
[System.AssignedTo] = @me AND state not Closed/Done/Removed in the project, ANDed with the entry's `query`, then
workitemsbatch for the fields; the two-step pattern and UTC dates of watch_sources/ado.py). Every ado call is a GET,
or a POST that only reads (WIQL, batch): no votes, comments or completes.

Python 3.9+ stdlib only.
"""
import base64
import contextlib
import datetime
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import threading
import urllib.error
import urllib.parse
import urllib.request

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import fleet_http  # noqa: E402  a request with a credential stays on its host
import fleet_watch_creds as creds_mod  # noqa: E402

HTTP_TIMEOUT = 30
MAX_PAGES = 10
PAGELEN = 50
USER_AGENT = "fleet-pr-sweep"
NO_CREDENTIAL = "its credential could not be read"
PR_KINDS = ("github", "bitbucket", "gitlab", "ado")
TICKET_KINDS = ("github", "jira", "ado")


class HostError(Exception):
    """A host could not be read. The message never carries a credential. WHY is the reason in fixed words, for a log or
    message that must not show the host's own text (failure_reason)."""

    def __init__(self, message, status=None, why=None):
        super().__init__(message)
        self.status = status
        self.why = why


class HostDropped(HostError):
    """The connection broke before the answer was complete. Reads are tried once more (_twice)."""

    def __init__(self, message):
        super().__init__(message, why="connection dropped")


_request_deadline = threading.local()


def request_timeout(default):
    remaining = getattr(_request_deadline, "at", float("inf")) - time.monotonic()
    if remaining <= 0:
        raise HostError("host read deadline expired")
    return min(default, remaining)


RETRY_PAUSE = 1.0


def _twice(read):
    """READ(), and once more after a short pause when the connection dropped (Q1489) and the deadline leaves time for
    it. Only for reads: a refused login, a rate limit or an HTTP error is an answer, so it is never asked again."""
    try:
        return read()
    except HostDropped:
        if getattr(_request_deadline, "at", float("inf")) - time.monotonic() <= RETRY_PAUSE:
            raise
    time.sleep(RETRY_PAUSE)
    return read()


# Our own messages that a log may show. Everything else in an exception can hold a path, a name or the host's text.
PLAIN_REASONS = ("host read deadline expired", "host poll deadline", "previous host read has not finished",
                 "no pull request", "incomplete pull request", "GraphQL connection missing", "GraphQL viewer missing",
                 "snapshot does not match the tracked PR", "snapshot lacks an explicit PR state or head",
                 "ambiguous PR server", "configured PR server does not match",
                 "invalid host configuration for registered PR", "refused a link to another origin",
                 "invalid registry entry", "missing prSweep configuration", "invalid poller checkpoints",
                 "invalid PR checkpoint")


def failure_reason(error):
    """Why a read failed, in fixed words (Q1489): a status, a known reason or the exception's type, never its text."""
    chain = []
    while error is not None and error not in chain:
        chain.append(error)
        error = error.__cause__
    for e in chain:
        if isinstance(e, HostLimited):
            return "rate limit"
        if getattr(e, "why", None):
            return e.why
        if isinstance(e, HostError) and e.status:
            return "HTTP %d" % e.status
        if isinstance(e, subprocess.TimeoutExpired):
            return "gh gave no answer in time"
    said = "\n".join(str(e) for e in chain)
    return next((words for words in PLAIN_REASONS if words in said), type(chain[-1]).__name__)


NOT_ASKED = "not asked, two reads before it hung"
GONE = "no such pull request, or no access to it"


def only_gone(reasons):
    """Did the host answer each of these reads that there is no such PR? Beside a rate limit that is no host that is down."""
    return set(reasons) <= {"HTTP 404", "HTTP 410", "no pull request", GONE}


_partial_reads = threading.local()


def mark_partial():
    _partial_reads.value = True


def vote_commit(vote):
    """Read an explicit vote commit, never substitute the PR's current head."""
    commit = vote.get("commit")
    if isinstance(commit, dict):
        return commit.get("hash") or commit.get("sha") or commit.get("commitId")
    return (vote.get("commit_sha") or vote.get("commitId") or vote.get("lastReviewedCommit")
            or (commit if isinstance(commit, str) else None))


def checked_rows(value, label):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise HostError("malformed " + label)
    return value


class HostRedirected(HostError):
    """The host answered with a redirect that was not followed. An optional read must not treat it as empty."""


# ---------------------------------------------------------------- shared helpers

def _prl():
    import fleet_pr_loop
    return fleet_pr_loop


# Issue #281: GitHub's secondary rate limit (abuse detection, the anti-scraping 403) and plain 429s. Matched on the
# FULL gh output: the limit words sit at the head of GitHub's long message, which a tail cut loses.
LIMIT_RE = re.compile(r"secondary rate limit|abuse detection|scraping github|api rate limit exceeded|\bRATE_LIMITED\b"
                      r"|too many requests|\(HTTP 429\)", re.I)
SECONDARY_RE = re.compile(r"secondary rate limit|abuse detection|scraping github", re.I)
GAP_SEC = 1.0  # spacing between two GitHub API calls in one sweep (FLEET_PR_SWEEP_GAP_SEC overrides; the poller's
# reader threads set a shorter one in _request_deadline.gap)
TOKEN_TIMEOUT = 20  # seconds for `gh auth token`, which asks no server; a locked keychain can hang it
DROPPED_RE = re.compile(r"\bEOF\b|connection reset|broken pipe|i/o timeout|TLS handshake timeout|deadline exceeded"
                        r"|Client\.Timeout|closed network connection|client connection lost", re.I)
UNREACHED_RE = re.compile(r"connection refused|no such host|network is unreachable|no route to host"
                          r"|error connecting to", re.I)
LOW_QUOTA = 0.1  # below this share of the hourly GitHub quota the poller reads no more PRs until it resets
_low_quota = {}  # token hash -> {left, limit, reset}
_last_call = [0.0]
_gap_lock = threading.Lock()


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
    usual = getattr(_request_deadline, "gap", GAP_SEC)
    try:
        gap = float(os.environ.get("FLEET_PR_SWEEP_GAP_SEC", usual))
    except ValueError:
        gap = usual
    with _gap_lock:
        wait = _last_call[0] + gap - time.monotonic()
        if wait > 0:
            time.sleep(request_timeout(wait))
            request_timeout(1)
        _last_call[0] = time.monotonic()


def _quota_id(token=None):
    return token_key(token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "")


def _note_quota(token, hdrs):
    """Remember that an account's hourly GraphQL quota runs low. It stays low until that window's reset, as answers of
    parallel reads arrive in any order."""
    left, limit, reset = (_int(hdrs.get("x-ratelimit-" + k)) for k in ("remaining", "limit", "reset"))
    if (hdrs.get("x-ratelimit-resource") == "graphql" and None not in (left, limit, reset)
            and left < limit * LOW_QUOTA and reset > time.time()):
        _low_quota[_quota_id(token)] = {"left": left, "limit": limit, "reset": reset}


def low_quota(token=None):
    row = _low_quota.get(_quota_id(token))
    return row if row and row["reset"] > time.time() else None


def _gh(args, timeout=120, token=None, partial=False):
    """A gh read; one whose connection dropped is tried once more. PARTIAL: a GraphQL answer that has data as well as
    errors, which gh ends with exit 1, is an answer."""
    return _twice(lambda: _gh_once(args, timeout, token, partial))


def _has_data(body):
    try:
        return bool(json.loads(body).get("data"))
    except (ValueError, AttributeError):
        return False


def _gh_once(args, timeout, token, partial=False):
    """One gh call. `gh api` calls run with -i (headers on stdout, also on an error), are spaced GAP_SEC apart and
    raise HostLimited on a rate limit (issue #281); the body is returned without the headers."""
    api = bool(args) and args[0] == "api"
    argv = ["gh"] + list(args) + (["-i"] if api else [])  # -i last: argv routers and stubs match the head
    if api:
        _gap()
    env = dict(os.environ, GH_TOKEN=token) if token else None
    r = subprocess.run(argv, capture_output=True, text=True, timeout=request_timeout(timeout), stdin=subprocess.DEVNULL, env=env)
    status, hdrs, body = _split_include(r.stdout or "") if api else (None, {}, r.stdout)
    if partial and r.returncode == 1 and status == 200 and _has_data(body):
        _note_quota(token, hdrs)
        return body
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
        said, err = "gh %s: %s" % (" ".join(args[:2]), (r.stderr.strip() or (body or "").strip())[-300:]), r.stderr or ""
        if status and status >= 400:
            raise HostError(said, status=status)
        if r.returncode == 4 or "gh auth login" in err:
            raise HostError(said, why="not signed in")
        if "Could not resolve to a" in err:
            raise HostError(said, why=GONE)
        if api and DROPPED_RE.search(err):
            raise HostDropped(said)
        raise HostError(said, why="could not reach the host" if UNREACHED_RE.search(err) else "gh exit %d" % r.returncode)
    if api:
        _note_quota(token, hdrs)
    return body


def _broke_off(error):
    return isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, socket.timeout,
                              http.client.IncompleteRead, ssl.SSLEOFError, ssl.SSLZeroReturnError))


def _auth_header(auth, creds):
    if not creds or not creds.get("token"):
        return {}
    typ = (auth or {}).get("type", "bearer")
    if typ in ("basic", "pat"):  # pat (Azure DevOps): Basic with an empty user and the PAT as the password
        raw = ("%s:%s" % (creds.get("user") or "" if typ == "basic" else "", creds["token"])).encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    return {"Authorization": "Bearer " + creds["token"]}


class _Http:
    """GET-only JSON client pinned to one API origin: a `next` link to any other origin is refused, so the token
    never leaves the configured host."""

    qsafe = ""  # characters urlencode leaves alone in a query (ADO: "$" for $top/$skip)

    def __init__(self, api, auth, env=None):
        self.api = api.rstrip("/")
        self.origin = urllib.parse.urlsplit(self.api)[:2]
        self.auth = auth or {}
        try:
            self.creds = creds_mod.resolve_auth(self.auth, env)
        except creds_mod.Refused as e:
            raise HostError("auth: %s" % e, why=NO_CREDENTIAL)

    def get(self, path_or_url, params=None):
        return _twice(lambda: self._call("GET", path_or_url, params))

    def post(self, path, payload, params=None):
        """A POST that only reads (ADO WIQL and workitemsbatch): a JSON body, a JSON answer."""
        return _twice(lambda: self._call("POST", path, params, payload))

    def _call(self, method, path_or_url, params=None, payload=None):
        url = path_or_url if path_or_url.startswith(("http://", "https://")) else self.api + path_or_url
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True, safe=self.qsafe)
        if urllib.parse.urlsplit(url)[:2] != self.origin:
            raise HostError("refused a link to another origin")
        hdrs = dict({"Accept": "application/json", "User-Agent": USER_AGENT}, **_auth_header(self.auth, self.creds))
        data = None
        if payload is not None:
            data = json.dumps(payload, sort_keys=True).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        where = "%s %s" % (method, urllib.parse.urlsplit(url).path)
        try:
            req.redirect_deadline = getattr(_request_deadline, "at", None)
            with urllib.request.urlopen(req, timeout=request_timeout(HTTP_TIMEOUT)) as r:
                raw = r.read()
                # a bad or expired credential can come back as a 203 (or 200) HTML sign-in page (Azure DevOps)
                if r.status == 203 or raw[:1] == b"<" or "html" in (r.headers.get("Content-Type") or ""):
                    raise HostError("%s: HTTP %d sign-in page, not JSON (bad or expired credential)"
                                    % (where, r.status), why="a sign-in page instead of an answer")
                return json.loads(raw.decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            if e.code == 429:  # issue #281: the host asked us to slow down
                raise HostLimited(_int((e.headers or {}).get("Retry-After")), None, "rate")
            raise (HostRedirected if 300 <= e.code < 400 else HostError)("%s: HTTP %d" % (where, e.code), status=e.code)
        except fleet_http.RedirectRefused as e:
            raise HostRedirected("%s: %s" % (where, type(e).__name__))
        except (http.client.HTTPException, OSError, ValueError) as e:
            cause = e.reason if isinstance(getattr(e, "reason", None), Exception) else e
            said = "%s: %s" % (where, type(e).__name__)
            if _broke_off(cause):
                raise HostDropped(said)
            raise HostError(said, why="could not reach the host" if isinstance(cause, (ConnectionRefusedError, socket.gaierror))
                            else type(cause).__name__)

    def pages(self, path, params=None, tracked=False):
        out, nxt, n = [], None, 0
        seen_urls, seen_pages = set(), set()
        while n < MAX_PAGES:
            if tracked and nxt in seen_urls:
                break
            seen_urls.add(nxt)
            d = self.get(nxt or path, None if nxt else params) or {}
            if tracked:
                rows = checked_rows(d.get("values"), "paginated response")
                page = json.dumps(rows, sort_keys=True)
                if page in seen_pages:
                    break
                seen_pages.add(page)
                out.extend(rows)
            else:
                out.extend(v for v in d.get("values") or [] if isinstance(v, dict))
            nxt = d.get("next")
            n += 1
            if not nxt:
                break
        if tracked and nxt:
            mark_partial()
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
            raise HostError("auth: %s" % e, why=NO_CREDENTIAL)
        if not tok:
            raise HostError("auth: no token", why=NO_CREDENTIAL)
        return tok
    acct = cfg.get("account")
    if acct:
        tok = _gh(["auth", "token", "--user", str(acct)], timeout=TOKEN_TIMEOUT).strip()
        if not tok:
            raise HostError("gh auth token: nothing for the configured account", why=NO_CREDENTIAL)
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


_PR_NODE = ("... on PullRequest{number updatedAt headRefOid isDraft repository{nameWithOwner} "
            "commits(last:1){nodes{commit{statusCheckRollup{state} checks:statusCheckRollup{contexts(first:100){nodes{"
            "... on CheckRun{name status conclusion} ... on StatusContext{context state}}}}}}} "
            "reviewThreads(first:100){nodes{isResolved}}}")
# issue #350: contexts sit in their own alias; asked for in the same selection, GitHub's statusCheckRollup.state counts
# superseded runs (a cancelled-then-passed check reads FAILURE), which would change the rollup the fingerprint carries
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
    # issue #350: which check is red matters (a required one going red under an already red optional one), not only
    # the rollup state; with no contexts the fingerprint is the one it was before
    ctx = ((((commits[-1] or {}).get("commit") or {}).get("checks") or {}).get("contexts") or {}).get(
        "nodes") if commits else None
    parts = [str(n.get("updatedAt")), str(n.get("headRefOid")), str(roll), res, ",".join(sorted(ids))]
    if n.get("isDraft"):  # issue #842: the flip to ready re-reads the PR; a ready PR keeps its old fingerprint
        parts.append("draft")
    if ctx:
        parts.append(",".join(sorted("%s=%s/%s" % (c.get("name") or c.get("context"), c.get("status") or "",
                                                   c.get("conclusion") or c.get("state") or "")
                                     for c in ctx if isinstance(c, dict))))
    raw = "|".join(parts)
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
            raise RuntimeError(str(e)) from e

    def snapshot(self, key, ids):
        fp = self.fps.get(key)
        hit = (self.cache or {}).get(key) if fp else None
        if hit and hit.get("fp") == fp and _fresh(hit.get("at")):
            return json.loads(json.dumps(hit["snap"]))
        try:
            s = _prl().snapshot_github(key, ids[0], token=self.token, cfg=getattr(self, "sweep_cfg", None),
                                       gh=self._gh_for_snapshot)
        except RuntimeError as e:
            raise HostError(str(e)) from e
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
    STATES = {"open": "open", "merged": "merged", "declined": "declined", "superseded": "declined"}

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

    def subject(self, key):
        repo, n = _prl().parse_key(key)
        p = self.http.get("/repositories/%s/pullrequests/%d" % (repo, n)) or {}
        return {"headSha": ((p.get("source") or {}).get("commit") or {}).get("hash") or "",
                "state": host_state(self.STATES, p.get("state")), "updatedAt": p.get("updated_on") or ""}

    def snapshot(self, key, ids, tracked=False):
        prl = _prl()
        repo, n = prl.parse_key(key)
        base = "/repositories/%s/pullrequests/%d" % (repo, n)
        p = self.http.get(base) or {}
        idset = {i.casefold() for i in ids}
        state = host_state(self.STATES, p.get("state") or "open")
        head = ((p.get("source") or {}).get("commit") or {}).get("hash") or ""
        if tracked:
            if str(p.get("state") or "").lower() not in self.STATES:
                raise HostError("incomplete pull request state")
            if state in ("merged", "declined"):
                return {"pr": {"key": key, "host": self.kind, "state": state, "headSha": head}}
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
        legacy_last_review = last_rev
        revisions, vote_revision, reviewed_commit = {}, None, None
        if tracked:
            # Bitbucket Cloud REST pagination documents 10–100; use the minimum for activity.
            votes = self.http.pages(base + "/activity", {"pagelen": 10}, tracked=True)
            for activity in reversed(votes):  # most recent first on the wire
                for action in ("approval", "changes_requested", "request_changes"):
                    event = activity.get(action)
                    if isinstance(event, dict):
                        who = _bb_user(event.get("user"))
                        revision = event.get("date") or event.get("id")
                        if action != "approval" and revision:
                            revisions[who] = revision
                        if who.casefold() in idset:
                            vote_revision = revision
                            reviewed_commit = vote_commit(event)
            if my_stamp:
                reviewed_commit = reviewed_commit or next((vote_commit(x) for x in mine if vote_commit(x)), None)
                if reviewed_commit:
                    my_stamp["sha"], last_rev = reviewed_commit, reviewed_commit
        comments = [c for c in self.http.pages(base + "/comments", {"pagelen": 100}, tracked=tracked) if not c.get("deleted")]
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
        statuses = self.http.pages(base + "/statuses", {"pagelen": 100}, tracked=tracked)
        sv = {(s.get("state") or "").upper() for s in statuses}
        build = "failing" if sv & {"FAILED", "STOPPED"} else ("passing" if sv == {"SUCCESSFUL"} else "unknown")
        merge_blocked = None
        if tracked and build == "passing" and review_state == "approved":
            try:
                data = self.http.get(base + "/mergeability/checks")
                checks = checked_rows(data.get("values"), "Bitbucket mergeability checks")
                if (_int(data.get("size")) or 0) > len(checks):
                    mark_partial()
                elif all(isinstance(check.get("blocking"), bool) for check in checks):
                    if any(check["blocking"] for check in checks):
                        merge_blocked = True
                    elif {"pullrequest_state_check", "git_mergeability_check"} <= {check.get("type") for check in checks}:
                        merge_blocked = False
            except HostError as error:
                if error.status not in (404, 405, 501):
                    raise
        tasks = [{"open": (t.get("state") or "").upper() != "RESOLVED", "text": (t.get("content") or {}).get("raw")
                  or ""} for t in self.http.pages(base + "/tasks", {"pagelen": 100}, tracked=tracked)]
        return {"pr": {"key": key, "host": self.kind, "url": ((p.get("links") or {}).get("html") or {}).get("href")
                       or "", "state": state, "author": author, "title": p.get("title") or "",
                       "branch": ((p.get("source") or {}).get("branch") or {}).get("name") or "",
                       "reviewers": reviewers, "build": build, "reviewState": review_state, "headSha": head,
                       **({"reviewRevision": revisions, "draft": bool(p.get("draft")),
                           "checksPending": "INPROGRESS" in sv and build == "unknown",
                           "mergeBlocked": merge_blocked}
                          if tracked else {"draft": True} if p.get("draft") else {})},
                "me": {"ids": list(ids)}, "threads": list(threads.values()), "tasks": tasks,
                "lastReviewedSha": last_rev, "myStamp": my_stamp,
                **({"sweepLastReviewedSha": legacy_last_review} if tracked else {}),
                **({"myVoteRevision": vote_revision} if tracked and not reviewed_commit else {})}


# ---------------------------------------------------------------- GitLab (REST v4)

_TASK_BOX = re.compile(r"^\s*[-*] \[( |x|X)\] (.*)$", re.M)


class GitlabHost:
    kind = "gitlab"
    API = "https://gitlab.com/api/v4"
    STATES = {"opened": "open", "merged": "merged", "closed": "declined"}

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg
        self.http = _Http(cfg.get("api") or self.API, cfg.get("auth"), env)
        self.uid = None

    def _list(self, path, params=None, tracked=False):
        """GitLab pages by ?page=N (no next link in the body): stop at a short page or MAX_PAGES."""
        out, seen = [], set()
        for page in range(1, MAX_PAGES + 1):
            d = self.http.get(path, dict(params or {}, per_page=100, page=page))
            rows = checked_rows(d, "GitLab page") if tracked else (
                [v for v in d if isinstance(v, dict)] if isinstance(d, list) else [])
            if tracked:
                encoded = json.dumps(rows, sort_keys=True)
                if encoded in seen:
                    break
                seen.add(encoded)
            out.extend(rows)
            if len(rows) < 100:
                return out
        if tracked:
            mark_partial()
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

    def subject(self, key):
        repo, n = _prl().parse_key(key)
        p = self.http.get("/projects/%s/merge_requests/%d" % (urllib.parse.quote(repo, safe=""), n)) or {}
        return {"headSha": p.get("sha") or "", "state": host_state(self.STATES, p.get("state")),
                "updatedAt": p.get("updated_at") or ""}

    def snapshot(self, key, ids, tracked=False):
        prl = _prl()
        repo, n = prl.parse_key(key)
        base = "/projects/%s/merge_requests/%d" % (urllib.parse.quote(repo, safe=""), n)
        p = self.http.get(base) or {}
        idset = {str(i).casefold() for i in ids}
        state = host_state(self.STATES, p.get("state") or "opened")
        head = p.get("sha") or ""
        if tracked:
            if str(p.get("state") or "").lower() not in self.STATES:
                raise HostError("incomplete pull request state")
            if state in ("merged", "declined"):
                return {"pr": {"key": key, "host": self.kind, "state": state, "headSha": head}}
        author = (p.get("author") or {}).get("username") or ""
        reviewers = []
        for r in p.get("reviewers") or []:
            who = (r or {}).get("username")
            if who and who not in reviewers and who != author:
                reviewers.append(who)
        try:
            ap = self.http.get(base + "/approvals")
            if tracked:
                checked_rows(ap.get("approved_by"), "GitLab approvals")
            ap = ap or {}
        except (HostLimited, HostRedirected):
            raise
        except HostError as e:
            if tracked and e.status not in (404, 405, 501):
                raise
            ap = {}  # the endpoint can be unavailable on a plan or project
        approvers = [((a or {}).get("user") or {}).get("username") or "" for a in ap.get("approved_by") or []]
        for who in approvers:
            if who and who not in reviewers and who != author:
                reviewers.append(who)
        changes = (p.get("detailed_merge_status") == "requested_changes")
        review_state = "needs-work" if changes else ("approved" if approvers else "pending")
        my_vote = next((a for a in ap.get("approved_by") or [] if
                        ((a.get("user") or {}).get("username") or "").casefold() in idset), None)
        reviewed_commit = vote_commit(my_vote) if tracked and my_vote else None
        my_stamp = {"value": "approved", "sha": reviewed_commit or head} if my_vote else None
        threads, conv, spoke = [], [], False
        revisions, vote_evidence = {}, []
        for d in self._list(base + "/discussions", tracked=tracked):
            if tracked:
                for note in checked_rows(d.get("notes"), "GitLab discussion notes"):
                    if not note.get("system"):
                        continue
                    body = (note.get("body") or "").casefold()
                    who = (note.get("author") or {}).get("username") or ""
                    order = [str(note.get("created_at") or ""), _int(note.get("id")) or 0]
                    if "requested changes" in body:
                        revisions[who] = max(order, revisions.get(who, order))
                    if who.casefold() in idset and body.startswith(("approved", "requested changes")):
                        vote_evidence.append(order)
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
        if conv and (tracked or any(c["author"].casefold() in idset for c in conv)):
            threads.append({"id": "conversation", "resolved": False,
                            "comments": sorted(conv, key=lambda c: str(c.get("at") or ""))})
        pipe = ((p.get("head_pipeline") or {}).get("status") or "").lower()
        build = "passing" if pipe == "success" else ("failing" if pipe in ("failed", "canceled") else "unknown")
        tasks = [{"open": m.group(1) == " ", "text": m.group(2).strip()}
                 for m in _TASK_BOX.finditer(p.get("description") or "")]
        return {"pr": {"key": key, "host": self.kind, "url": p.get("web_url") or "", "state": state,
                       "author": author, "title": p.get("title") or "", "branch": p.get("source_branch") or "",
                       "reviewers": reviewers, "build": build, "reviewState": review_state, "headSha": head,
                       **({"reviewRevision": revisions, "draft": bool(p.get("draft")),
                           "checksPending": pipe in {"pending", "running", "preparing", "waiting_for_resource"},
                           "mergeBlocked": None if p.get("detailed_merge_status") in (None, "unchecked", "checking")
                           else p["detailed_merge_status"] != "mergeable"}
                          if tracked else {"draft": True} if p.get("draft") else {})},
                "me": {"ids": list(ids)}, "threads": threads, "tasks": tasks,
                "lastReviewedSha": reviewed_commit or (head if (spoke or my_stamp) else None), "myStamp": my_stamp,
                **({"myVoteRevision": max(vote_evidence, default=None)} if tracked and not reviewed_commit else {})}


# ---------------------------------------------------------------- Azure DevOps (REST 7.1, issue #262)

ADO_API_VERSION = "7.1"
ADO_PAGE = 100
ADO_BATCH_MAX = 200  # workitemsbatch takes at most 200 ids
_KEY_SEG = re.compile(r"^[A-Za-z0-9_.-]+$")


def _ado_q(seg):
    return urllib.parse.quote(str(seg), safe="")


def _ado_base(cfg):
    return (cfg.get("base") or "https://dev.azure.com/%s" % _ado_q(cfg.get("org") or "")).rstrip("/")


def _ado_http(cfg, env):
    auth = dict(cfg.get("auth") or {})
    if auth:
        auth.setdefault("type", "pat")
    http = _Http(_ado_base(cfg), auth, env)
    http.qsafe = "$"
    return http


def _seg(name, gid):
    """One key segment: the name when it fits a PR key, else the GUID (ADO takes either in a URL)."""
    return name if name and _KEY_SEG.match(name) else (gid or "")


def ado_entry_for(hosts, repo):
    """The ado host entry for an org/project/repo key path: org and project match (case-insensitive), else the org,
    else the first entry."""
    parts = str(repo or "").split("/")
    org, proj = (parts[0].casefold(), parts[1].casefold()) if len(parts) == 3 else ("", "")
    for want in ((org, proj), (org, None)):
        for h in hosts:
            if str(h.get("org") or "").casefold() == want[0] and (
                    want[1] is None or str(h.get("project") or "").casefold() == want[1]):
                return h
    return hosts[0]


class AdoHost:
    kind = "ado"
    STATES = {"active": "open", "completed": "merged", "abandoned": "declined"}

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg
        self.state = state
        self.org = cfg.get("org") or ""
        self.project = cfg.get("project") or ""
        if not self.org or not self.project:
            raise HostError("ado host needs org and project")
        self.base = _ado_base(cfg)
        self.http = _ado_http(cfg, env)

    def _v(self, params=None):
        return dict(params or {}, **{"api-version": ADO_API_VERSION})

    def _list(self, path, params=None):
        """ADO discovery pages by $top/$skip: stop at a short page or MAX_PAGES."""
        out = []
        for page in range(MAX_PAGES):
            d = self.http.get(path, self._v(dict(params or {}, **{"$top": ADO_PAGE, "$skip": page * ADO_PAGE}))) or {}
            rows = [v for v in d.get("value") or [] if isinstance(v, dict)]
            out.extend(rows)
            if len(rows) < ADO_PAGE:
                return out
        return out

    def me(self):
        d = self.http.get("/_apis/connectionData") or {}
        u = d.get("authenticatedUser") or {}
        if not u.get("id"):
            raise HostError("GET /_apis/connectionData: no user id")
        acct = ((u.get("properties") or {}).get("Account") or {}).get("$value")
        return [u["id"]] + ([acct] if isinstance(acct, str) and acct else [])

    def _repo_filter(self):
        repos = self.cfg.get("repos")
        if repos in ("accepted", "active"):
            import fleet_watch_repos
            proj = self.project.casefold()
            repos = [r.split("/", 1)[1] for r in fleet_watch_repos.accepted_for(self.state) or []
                     if isinstance(r, str) and r.count("/") == 1 and r.split("/", 1)[0].casefold() == proj]
        if not isinstance(repos, list):
            return None
        return {str(r).casefold() for r in repos}

    def discover(self, ids):
        want = self._repo_filter()
        keys = []
        for crit in ("creatorId", "reviewerId"):
            rows = self._list("/%s/_apis/git/pullrequests" % _ado_q(self.project),
                              {"searchCriteria.status": "active", "searchCriteria.%s" % crit: ids[0]})
            for pr in rows:
                repo = pr.get("repository") or {}
                proj = repo.get("project") or {}
                if want is not None and str(repo.get("name") or "").casefold() not in want:
                    continue
                if pr.get("pullRequestId") is None:
                    continue
                path = "/".join([self.org, _seg(proj.get("name") or self.project, proj.get("id")),
                                 _seg(repo.get("name"), repo.get("id"))])
                if not all(path.split("/")):
                    continue
                k = "%s#%d" % (path, int(pr["pullRequestId"]))
                if k not in keys:
                    keys.append(k)
        return keys

    def _build(self, base, p, proj, n, tracked=False):
        try:
            if tracked:
                data = self.http.get(base + "/statuses", self._v()) or {}
                statuses = checked_rows(data.get("value"), "Azure DevOps statuses")
                if (_int(data.get("count")) or 0) > len(statuses):
                    mark_partial()
            else:
                statuses = self._list(base + "/statuses")
        except (HostLimited, HostRedirected):
            raise
        except HostError as e:
            if tracked and e.status not in (404, 405, 501):
                raise
            statuses = []
        sv = {str(x.get("state") or "").lower() for x in statuses} - {"notapplicable", "notset", ""}
        if sv:
            if sv & {"failed", "error"}:
                return "failing"
            if tracked and "pending" in sv:
                return "pending"
            return "passing" if sv == {"succeeded"} else "unknown"
        rid = (p.get("repository") or {}).get("id")
        try:
            d = self.http.get("/%s/_apis/build/builds" % _ado_q(proj), self._v(dict(
                {"branchName": "refs/pull/%d/merge" % n, "$top": 1, "queryOrder": "queueTimeDescending"},
                **({"repositoryId": rid, "repositoryType": "TfsGit"} if rid else {})))) or {}
        except HostLimited:
            raise
        except HostRedirected:
            return "unknown"
        except HostError as e:
            if tracked and e.status not in (403, 404, 405, 501):
                raise
            return "unknown"  # no Build read scope, or no pipeline: the PR still evaluates
        if tracked:
            checked_rows(d.get("value"), "Azure DevOps builds")
        b = next((x for x in d.get("value") or [] if isinstance(x, dict)), None) or {}
        res = str(b.get("result") or "").lower()
        return "passing" if res == "succeeded" else ("failing" if res in ("failed", "canceled", "partiallysucceeded")
                                                     else "unknown")

    def subject(self, key):
        repo, n = _prl().parse_key(key)
        parts = repo.split("/")
        if len(parts) != 3:
            raise HostError("an ado PR key is <org>/<project>/<repo>#<id>")
        p = self.http.get("/%s/_apis/git/repositories/%s/pullRequests/%d" % (_ado_q(parts[1]), _ado_q(parts[2]), n),
                          self._v()) or {}
        return {"headSha": (p.get("lastMergeSourceCommit") or {}).get("commitId") or "",
                "state": host_state(self.STATES, p.get("status")), "updatedAt": ""}

    def snapshot(self, key, ids, tracked=False):
        prl = _prl()
        repo_path, n = prl.parse_key(key)
        parts = repo_path.split("/")
        if len(parts) != 3:
            raise HostError("an ado PR key is <org>/<project>/<repo>#<id>")
        _org, proj, rname = parts
        base = "/%s/_apis/git/repositories/%s/pullRequests/%d" % (_ado_q(proj), _ado_q(rname), n)
        p = self.http.get(base, self._v()) or {}
        idset = {str(i).casefold() for i in ids}
        state = host_state(self.STATES, p.get("status") or "active")
        head = (p.get("lastMergeSourceCommit") or {}).get("commitId") or ""
        if tracked:
            if str(p.get("status") or "").lower() not in self.STATES:
                raise HostError("incomplete pull request state")
            if state in ("merged", "declined"):
                return {"pr": {"key": key, "host": self.kind, "state": state, "headSha": head}}
        author = (p.get("createdBy") or {}).get("id") or ""
        reviewers, votes, my_stamp, reviewed_commit = [], [], None, None
        for r in p.get("reviewers") or []:
            who = (r or {}).get("id")
            vote = _int((r or {}).get("vote")) or 0
            votes.append(vote)
            if who and who not in reviewers and who != author:
                reviewers.append(who)
            if who and str(who).casefold() in idset and vote:
                reviewed_commit = vote_commit(r) if tracked else None
                my_stamp = {"value": "approved" if vote > 0 else "needs-work", "sha": reviewed_commit or head}
        review_state = "needs-work" if any(v < 0 for v in votes) else (
            "approved" if any(v > 0 for v in votes) else "pending")
        threads, spoke = [], False
        revisions, vote_evidence = {}, []
        if tracked:
            # The Azure 7.1 threads endpoint lists all threads and exposes no paging parameters.
            data = self.http.get(base + "/threads", self._v()) or {}
            thread_rows = checked_rows(data.get("value"), "Azure DevOps threads")
            if (_int(data.get("count")) or 0) > len(thread_rows):
                mark_partial()
        else:
            thread_rows = self._list(base + "/threads")
        for t in thread_rows:
            if t.get("isDeleted"):
                continue
            if tracked:
                checked_rows(t.get("comments"), "Azure DevOps thread comments")
                props = t.get("properties") or {}
                if (props.get("CodeReviewThreadType") or {}).get("$value") == "VoteUpdate":
                    who = (props.get("CodeReviewVotedByTfId") or {}).get("$value") or ""
                    vote = _int((props.get("CodeReviewVoteResult") or {}).get("$value"))
                    order = _int(t.get("id")) or 0
                    if vote is not None and vote < 0:
                        revisions[who] = max(order, revisions.get(who, 0))
                    if who.casefold() in idset:
                        vote_evidence.append(order)
            cs = [c for c in t.get("comments") or [] if isinstance(c, dict) and not c.get("isDeleted")
                  and str(c.get("commentType") or "text").lower() != "system"]
            if not cs:
                continue  # a system thread (votes, pushes, policy notes) is not a conversation
            tid = str(t.get("id"))
            items = []
            for c in cs:
                identity = c.get("author") or {}
                who = identity.get("id") or ""
                spoke = spoke or str(who).casefold() in idset
                item = {"id": "%s.%s" % (tid, c.get("id")), "author": who, "at": c.get("publishedDate"),
                        "body": c.get("content") or ""}
                if tracked and _prl().is_bot({"author": identity.get("uniqueName"),
                                              "authorType": identity.get("type"), "bot": identity.get("isBot")}):
                    item["bot"] = True
                if _int(c.get("parentCommentId")):
                    item["replyTo"] = "%s.%s" % (tid, c["parentCommentId"])  # comment ids are per thread
                items.append(item)
            th = {"id": tid, "resolved": str(t.get("status") or "active").lower() not in ("active", "pending"),
                  "comments": items}
            if not t.get("threadContext"):
                th["general"] = True  # a comment on the PR, not on a line of the diff
            threads.append(th)
        repo = p.get("repository") or {}
        pname = ((repo.get("project") or {}).get("name")) or proj
        url = "%s/%s/_git/%s/pullrequest/%d" % (self.base, _ado_q(pname), _ado_q(repo.get("name") or rname), n)
        branch = str(p.get("sourceRefName") or "")
        branch = branch[len("refs/heads/"):] if branch.startswith("refs/heads/") else branch
        tasks = [{"open": m.group(1) == " ", "text": m.group(2).strip()}
                 for m in _TASK_BOX.finditer(p.get("description") or "")]
        return {"pr": {"key": key, "host": self.kind, "url": url, "state": state, "author": author,
                       "title": p.get("title") or "", "branch": branch, "reviewers": reviewers,
                       "build": self._build(base, p, proj, n, tracked=tracked), "reviewState": review_state, "headSha": head,
                       **({"reviewRevision": revisions, "draft": bool(p.get("isDraft")),
                           "mergeBlocked": None if p.get("mergeStatus") in (None, "notSet", "queued")
                           else p["mergeStatus"] != "succeeded"} if tracked
                          else {"draft": True} if p.get("isDraft") else {})},
                "me": {"ids": list(ids)}, "threads": threads, "tasks": tasks,
                "lastReviewedSha": reviewed_commit or (head if (spoke or my_stamp) else None), "myStamp": my_stamp,
                **({"myVoteRevision": max(vote_evidence, default=None)} if tracked and not reviewed_commit else {})}


HOSTS = {"github": GithubHost, "bitbucket": BitbucketHost, "gitlab": GitlabHost, "ado": AdoHost}


def host_state(states, raw):
    """A host's own PR state as open, merged or declined; '' stays '' (the caller decides what a missing one means)."""
    raw = str(raw or "").lower()
    return states.get(raw, "declined") if raw else ""


def host_for(cfg, env=None, state=None):
    kind = (cfg or {}).get("kind")
    if kind not in HOSTS:
        raise HostError("no PR host kind %r (%s)" % (kind, ", ".join(PR_KINDS)))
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


JIRA_TICKET_PAGE = 100  # issues per search page; at most MAX_PAGES pages (the ado reader's WIQL $top is 200)


def jira_deployment(cfg):
    """'cloud' or 'server' (Server and Data Center): `deployment` when set, else cloud for *.atlassian.net, as the
    Jira watch source decides (watch_sources/jira.py)."""
    dep = cfg.get("deployment")
    if dep:
        if dep not in ("cloud", "server"):
            raise HostError("jira deployment must be cloud or server, got %r" % dep)
        return dep
    host = urllib.parse.urlsplit(str(cfg.get("api") or "")).hostname or ""
    return "cloud" if host.endswith(".atlassian.net") else "server"


def _jira_search(http, cloud, jql, fields):
    """Every issue the JQL finds, page by page: Cloud's enhanced search GET /rest/api/3/search/jql with
    nextPageToken (Atlassian's replacement for /search there), Server / Data Center's GET /rest/api/2/search with
    startAt. At most MAX_PAGES pages; a token or page seen twice ends it."""
    out, token, start, seen = [], None, 0, set()
    for _ in range(MAX_PAGES):
        params = {"jql": jql, "fields": fields, "maxResults": JIRA_TICKET_PAGE}
        if cloud:
            if token:
                params["nextPageToken"] = token
            d = http.get("/rest/api/3/search/jql", params) or {}
        else:
            params["startAt"] = start
            d = http.get("/rest/api/2/search", params) or {}
        issues = [i for i in d.get("issues") or [] if isinstance(i, dict)]
        out.extend(issues)
        if cloud:
            token = d.get("nextPageToken")
            if d.get("isLast", not token) or not token or not issues or token in seen:
                break
            seen.add(token)
        else:
            start += len(issues)
            total = _int(d.get("total"))
            # no total: a short page is the last one (with a total, the server may cap maxResults below ours)
            if not issues or (start >= total if total is not None else len(issues) < JIRA_TICKET_PAGE):
                break
    return out


def tickets_jira(cfg, env=None, state=None):
    """Issues assigned to me (or the entry's own `jql`), Cloud or Server / Data Center, every page (issue #945)."""
    api = (cfg.get("api") or "").rstrip("/")
    if not api:
        raise HostError("jira ticket host needs api (https://<site>.atlassian.net)")
    cloud = jira_deployment(cfg) == "cloud"
    http = _Http(api, cfg.get("auth"), env)
    jql = cfg.get("jql") or "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"
    custom = bool(cfg.get("jql"))  # issue #821: the default query is assigned-to-me; a custom one may not be
    issues = _jira_search(http, cloud, jql, "summary,updated" + (",assignee" if custom else ""))
    from watch_sources import jira as jira_src
    web = (cfg.get("web") or api).rstrip("/")
    out, keys = [], set()
    for i in issues:
        if not i.get("key") or i["key"] in keys:
            continue
        keys.add(i["key"])
        f = i.get("fields") or {}
        try:
            updated = jira_src.iso(jira_src.parse_time(f["updated"])) if f.get("updated") else ""
        except (ValueError, AttributeError):
            updated = ""
        t = {"ref": i["key"], "title": f.get("summary") or "", "url": "%s/browse/%s" % (web, i["key"]),
             "updated": updated}
        if custom:
            a = f.get("assignee") if isinstance(f.get("assignee"), dict) else {}
            t["assignee"] = a.get("accountId") or a.get("name") or a.get("emailAddress") or ""
        out.append(t)
    return out


def my_jira_keys(entries, rows):
    """The Jira keys of this pass that are surely mine (issue #945): rows of a jira ticket entry with the default,
    assigned-to-me query. A custom `jql` row carries its `assignee` (#821) and may be anyone's, so it never counts."""
    jira = {str(t.get("name") or t.get("kind")) for t in entries if isinstance(t, dict) and t.get("kind") == "jira"
            and not t.get("jql")}
    return {r["ref"] for r in rows if r.get("source") in jira and "assignee" not in r and r.get("ref")}


ADO_TICKET_FIELDS = ("System.Id", "System.Title", "System.ChangedDate")
ADO_OPEN_WIQL = "[System.State] NOT IN ('Closed','Done','Removed')"


def tickets_ado(cfg, env=None, state=None):
    """Work items assigned to me in one project: WIQL for the ids, then workitemsbatch for the fields (issue #262;
    the two-step pattern and the UTC dates of watch_sources/ado.py)."""
    from watch_sources import ado as ado_src
    org, proj = cfg.get("org") or "", cfg.get("project") or ""
    if not org or not proj:
        raise HostError("ado ticket host needs org and project")
    http = _ado_http(cfg, env)
    where = ["[System.TeamProject] = %s" % ado_src.wiql_quote(proj), "[System.AssignedTo] = @me", ADO_OPEN_WIQL]
    extra = (cfg.get("query") or "").strip()
    if extra:
        where.append("(%s)" % extra)
    wiql = "SELECT [System.Id] FROM WorkItems WHERE %s ORDER BY [System.ChangedDate] DESC" % " AND ".join(where)
    v = {"api-version": ado_src.API_VERSION}
    res = http.post("/%s/_apis/wit/wiql" % _ado_q(proj), {"query": wiql}, dict(v, **{"$top": 200})) or {}
    ids = [int(w["id"]) for w in res.get("workItems") or [] if isinstance(w, dict) and w.get("id") is not None]
    items = {}
    for i in range(0, len(ids), ADO_BATCH_MAX):
        d = http.post("/%s/_apis/wit/workitemsbatch" % _ado_q(proj),
                      {"ids": ids[i:i + ADO_BATCH_MAX], "fields": list(ADO_TICKET_FIELDS), "errorPolicy": "omit"},
                      v) or {}
        for w in d.get("value") or []:
            if isinstance(w, dict) and w.get("id") is not None:
                items[int(w["id"])] = w.get("fields") or {}
    base = _ado_base(cfg)
    out = []
    for i in ids:
        f = items.get(i)
        if f is None:
            continue
        try:
            updated = ado_src.iso_z(ado_src.parse_iso(f["System.ChangedDate"])) if f.get("System.ChangedDate") else ""
        except ValueError:
            updated = ""
        out.append({"ref": "%s/%s#%d" % (org, proj, i), "title": f.get("System.Title") or "",
                    "url": "%s/%s/_workitems/edit/%d" % (base, _ado_q(proj), i), "updated": updated})
    return out


TICKETS = {"github": tickets_github, "jira": tickets_jira, "ado": tickets_ado}


def task_candidate(t):
    """The one-line TASK-CANDIDATE form DECIDE's intake reads (#193). A ticket that names its assignee (a custom
    Jira query; the default queries are assigned-to-me already) carries it as `assignee=` (#821); an unassigned one
    carries an empty `assignee=`, which intake only marks, never hides."""
    import fleet_watch_contract as C
    ref = _one_word(t["ref"])
    owners = {"assignee": t.get("assignee") or ""} if "assignee" in t else None
    return C.task_candidate_line("ticket:" + ref, ref, _quote(t.get("title")) or "(no title)", t.get("url"),
                                 owners=owners)


# ---------------------------------------------------------------- backoff and snapshot cache (issue #281)

BACKOFF_BASE_MIN = 30  # a limit with no Retry-After: 30 min, doubling per hit in a row, capped
BACKOFF_CAP_MIN = 360
MAX_BACKOFF = datetime.timedelta(days=30)
MAX_BACKOFF_STREAK = (1 << 31) - 1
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
    elif kind == "ado":  # issue #262: two unnamed entries on different projects are different accounts
        raw = "ado:%s:%s:%s" % (_ado_base(cfg), cfg.get("project") or "", cfg.get("name") or "")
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


def repair_backoff(backoff, now=None):
    """Quarantine malformed account limits without shortening a usable deadline."""
    now = now or _now()
    repaired = 0
    for key, value in backoff.items():
        row = value if isinstance(value, dict) else {}
        until = _parse(row.get("until"))
        at = _parse(row.get("at"))
        streak = row.get("streak")
        kind = row.get("kind", "secondary")
        usable = until is not None and until <= now + MAX_BACKOFF
        if (usable and at is not None and at <= now and isinstance(kind, str)
                and type(streak) is int and 0 < streak <= MAX_BACKOFF_STREAK):
            continue
        deadline = until if usable and until > now else now + datetime.timedelta(minutes=BACKOFF_CAP_MIN)
        backoff[key] = {"until": _iso(deadline), "at": _iso(now), "streak": 1, "kind": "secondary"}
        repaired += 1
    return ["repaired %d invalid backoff row(s)" % repaired] if repaired else []


@contextlib.contextmanager
def _sweep_backoff_lock(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _load_sweep_backoff(path, now=None):
    limits = _load(path)
    if not repair_backoff(limits, now):
        return limits
    try:
        with _sweep_backoff_lock(path):
            limits = _load(path)
            if repair_backoff(limits, now):
                _save(path, limits)  # persist the deadline so successive reads do not restart it
    except OSError:
        pass  # keep the repaired limits in memory if the ledger is unwritable
    return limits


def _save_sweep_backoff(path, before, after):
    """Apply this sweep's changes without undoing a repair made during host reads."""
    with _sweep_backoff_lock(path):
        current = _load(path)
        for key in before.keys() - after.keys():
            if current.get(key) == before[key]:
                current.pop(key, None)
        for key, row in after.items():
            if row != before.get(key):
                previous = current.get(key)
                previous_until = previous.get("until") if isinstance(previous, dict) else None
                if previous == before.get(key) or not _parse(previous_until) or row["until"] >= previous_until:
                    current[key] = row
        _save(path, current)


def backoff_until(e, prev, now):
    """Retry-After wins, then the quota reset, else BASE doubling per hit in a row (capped). Never under a minute."""
    if e.retry_after is not None:
        secs = e.retry_after
    elif e.reset:
        secs = e.reset - now.timestamp()
    else:
        streak = int((prev or {}).get("streak") or 0) + 1
        secs = min(BACKOFF_BASE_MIN * 2 ** min(streak - 1, BACKOFF_CAP_MIN.bit_length()), BACKOFF_CAP_MIN) * 60
    return now + datetime.timedelta(seconds=max(60, int(secs)))


# ---------------------------------------------------------------- one sweep

def token_key(tok):
    """A token's identity as a backoff key: a salted, truncated hash, never the token or its login."""
    return hashlib.sha256(("fleet-pr-sweep:" + tok).encode("utf-8")).hexdigest()[:16]


def sweep(cfg, env=None, state=None, regex=None, now=None):
    """cfg = the prSweep block: {"hosts": [...], "tickets": [...]}. Returns
    {"snaps", "evals", "tickets", "errors": [(host, msg)], "limited": [{host, until}], "backoff": [{host, until}],
    "seen": [repo, ...], "offList": n, "failures": [(host, key, why)], "down": [(host, why)]}. One host's failure never
    stops the others. `failures` and `down` are the read errors again with a failure_reason: a host is down when it could
    not be asked at all or none of its PRs could be read, and its PRs are not in `failures` then.

    Issue #354: only a PR whose repo is on cfg["repos"] (fleet_pr_repos.is_allowed) is snapshotted and evaluated; a
    missing or empty list reads none. Every repo the host search found goes in `seen` (the suggestion's input) and
    each skipped PR counts in `offList`.

    Issue #281: a host (or ticket source) whose account is in a rate-limit backoff gets no call at all this pass
    (`backoff`); one that hits the limit now stops for the pass and starts or extends that account's backoff
    (`limited`, plus a fixed-text error). An entry with `account` or `auth` is keyed without any gh call; one with
    neither (gh's own account) is keyed by its token's hash (`gh auth token`, a local read), and each account key
    learns its token hash when its host runs (identity.json), so a limit on either spelling of the same
    account holds both. Backoff and the snapshot cache persist in $FLEET_STATE/pr-sweep."""
    prl = _prl()
    now = now or _now()
    _d, bpath, cpath = _paths(state)
    boff = _load_sweep_backoff(bpath, now)
    backoff_before = dict(boff)
    ident = _load(_ident_path(state))  # account key -> token key, hashes only
    cache_in = _load(cpath)
    cache_out = {}
    out = {"snaps": [], "evals": [], "tickets": [], "errors": [], "limited": [], "backoff": [], "seen": [],
           "offList": 0, "failures": [], "down": []}
    import fleet_pr_repos as R  # issue #354: only PRs in prSweep.repos are read; missing or [] = none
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

    def settle(name, read, unread, hit=False):
        """The PRs that could not be read: single failures, or the host's when none of its PRs could be."""
        if unread and not read and not (hit and only_gone(why for _name, _key, why in unread)):
            out["down"] += [(name, "%s: %s" % (key, why)) for _name, key, why in unread]
        else:
            out["failures"] += unread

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
    registry = prl.load_registry()["loops"]
    for h in cfg.get("hosts") or []:
        if not isinstance(h, dict):
            continue
        name = host_name(h)
        ks = keys_of(h)
        if gated(name, ks):
            continue
        mine, unread, read, hung = [], [], 0, 0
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
                out["seen"].append(R.repo_of(key))
                if not R.is_allowed(cfg, key):  # issue #354: filtered before any read of the PR itself
                    out["offList"] += 1
                    continue
                if hung > 1:  # each further PR could take as long: not asked, which counts as not read
                    out["errors"].append((name, "%s: %s" % (key, NOT_ASKED)))
                    unread.append((name, key, NOT_ASKED))
                    continue
                entry = registry.get(key)
                _, bound = prl.poller_context(key, entry)
                binding = {}
                try:
                    if bound:
                        binding = server_binding(h)
                        origins = web_origins(h)
                        prl.require_same_server(entry, binding, allowed_origins=origins)
                    s = host.snapshot(key, ids)
                    if bound:
                        prl.require_same_server(s["pr"], binding, allowed_origins=origins)
                        s["pr"].update(binding)
                        prl.require_same_server(entry, s["pr"])
                except HostLimited:
                    raise
                except (HostError, ValueError, subprocess.TimeoutExpired) as e:
                    hung = hung + 1 if isinstance(e, subprocess.TimeoutExpired) else 0
                    out["errors"].append((name, "%s: %s" % (key, e)))
                    unread.append((name, key, failure_reason(e)))
                    continue
                read, hung = read + 1, 0
                if isinstance(host, GithubHost) and key in host.cache:
                    cache_out[key] = host.cache[key]
                s = prl.with_acks(s)  # issue #265: a thread the loop acked stays quiet in the sweep too
                out["snaps"].append(s)
                ev = prl.evaluate(s, None, regex, review_drafts=(cfg or {}).get("reviewDrafts"))
                ev["host"] = host.kind
                out["evals"].append(ev)
            if isinstance(host, GithubHost) and host.want_tickets and host.tickets is not None:
                for i in mine:
                    folded[i] = host.tickets
            ok_keys.update(ks)
            settle(name, read, unread)
        except HostLimited as e:
            limited(name, ks, e)
            settle(name, read, unread, hit=True)
        except (HostError, subprocess.SubprocessError, OSError, ValueError) as e:
            out["errors"].append((name, str(e) or type(e).__name__))
            out["down"].append((name, failure_reason(e)))
    for i, t in enumerate(tix):
        name = t.get("name") or t.get("kind") or "?"
        fn = TICKETS.get(t.get("kind"))
        if not fn:
            out["errors"].append((name, "no ticket kind %r (%s)" % (t.get("kind"), ", ".join(TICKET_KINDS))))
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
    mine_keys = my_jira_keys(tix, out["tickets"])
    if mine_keys:  # issue #945: a PR whose title or branch names a Jira ticket assigned to me is mine (author)
        for n, s in enumerate(out["snaps"]):
            me = s.setdefault("me", {})
            me["tickets"] = sorted(set(me.get("tickets") or []) | mine_keys)
            host_kind = out["evals"][n].get("host")
            out["evals"][n] = prl.evaluate(s, None, regex, review_drafts=(cfg or {}).get("reviewDrafts"))
            out["evals"][n]["host"] = host_kind
    for k in ok_keys - hit_now:  # a clean pass ends the streak
        boff.pop(k, None)
    try:
        if boff or os.path.exists(bpath):
            _save_sweep_backoff(bpath, backoff_before, boff)
        if ident:
            _save(_ident_path(state), ident)
        # keep the entries of hosts that did not run this pass, so a backoff does not cost their cache
        keep = {k: v for k, v in cache_in.items() if k not in cache_out and _fresh(v.get("at"), now)
                and (out["backoff"] or out["limited"])}
        _save(cpath, dict(keep, **cache_out))
    except OSError:
        pass
    return out


def _active_limit(record):
    until = _parse(record.get("until"))
    return until is not None and until > _now()


def origin(url):
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.lower(), parsed.netloc.lower()


def configured_url(value):
    if not isinstance(value, str):
        raise ValueError("expected an HTTP URL")
    url = urllib.parse.urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("expected an HTTP URL")
    _ = url.port  # urllib validates the configured port on access
    return url


def host_endpoint(cfg):
    kind = cfg["kind"]
    if kind == "github":
        return "https://github.com"
    value = cfg.get("base" if kind == "ado" else "api")
    if value is not None and not isinstance(value, str):
        raise ValueError("expected an HTTP URL")
    return _ado_base(cfg) if kind == "ado" else value or HOSTS[kind].API


def configured_web_origin(cfg):
    if cfg.get("web") in (None, ""):
        return None
    url = configured_url(cfg["web"])
    return url.scheme, url.netloc.lower()


def web_origins(cfg):
    kind = cfg["kind"]
    if kind == "github":
        return {("https", "github.com")}
    endpoint = configured_url(host_endpoint(cfg))
    api_origin = (endpoint.scheme, endpoint.netloc.lower())
    origins = {api_origin}
    try:
        web = configured_web_origin(cfg)
        if web:
            origins.add(web)
    except ValueError:
        pass  # an optional web origin cannot invalidate the API origin
    if kind == "bitbucket" and api_origin == ("https", "api.bitbucket.org"):
        origins.add(("https", "bitbucket.org"))
    return origins


def server_key(cfg):
    kind = cfg["kind"]
    url = configured_url(host_endpoint(cfg))
    return hashlib.sha256(json.dumps([kind, url.scheme, url.hostname, url.port, url.path.rstrip("/")]).encode()).hexdigest()


def server_binding(cfg):
    return {"host": cfg["kind"], "serverKey": server_key(cfg),
            **({"hostName": cfg["name"]} if cfg.get("name") else {})}


# What a tracked GitHub snapshot depends on, but for the text of inline comments: those sit one connection deeper, which
# makes a full read cost 2 points of the account's 5,000 an hour, in a batch as well (measured: 25 PRs in one query, 52).
# This is 1 point for 20 PRs. A new inline comment shows as a review; only an edit of one waits for RECHECK.
_CHANGE_NODE = ("updatedAt state merged headRefOid isDraft mergeStateStatus reviewDecision "
                "reviewRequests(first:50){nodes{requestedReviewer{... on User{login} ... on Team{slug}}}} "
                "reviews(last:100){nodes{id state updatedAt}} comments(last:100){nodes{id updatedAt}} "
                "reviewThreads(first:100){totalCount nodes{id isResolved}} "
                "commits(last:1){nodes{commit{oid statusCheckRollup{state} checks:statusCheckRollup{"
                "contexts(first:100){totalCount nodes{__typename "
                "... on CheckRun{name status conclusion startedAt completedAt isRequired(pullRequestNumber:%d)} "
                "... on StatusContext{context state createdAt isRequired(pullRequestNumber:%d)}}}}}}}")
CHANGE_BATCH, SMALL_BATCH = 20, 5
CHANGE_TIMEOUT = 20  # seconds for one batch, and twice that for all batches of a host
RECHECK = datetime.timedelta(minutes=30)  # an unchanged PR is read in full again this often


def _longer_than_seen(node):
    """True when a PR has more threads or checks than a change check asks for, so a change could hide in the rest."""
    commits = (node.get("commits") or {}).get("nodes") or [{}]
    rollup = ((commits[0].get("commit") or {}).get("checks") or {}).get("contexts") or {}
    return any((part.get("totalCount") or 0) > 100 for part in (node.get("reviewThreads") or {}, rollup))


class TrackedSnapshots:
    """Read known PRs directly, including terminal PRs omitted by the discovery sweep."""
    def __init__(self, cfg, state, backoff, save_backoff, lock=None):
        self.cfg = cfg
        self.state = state
        self.backoff = backoff
        self.save_backoff = save_backoff
        self.lock = lock or threading.RLock()
        self.clients = {}
        self.default_token = None
        self.default_token_read = False
        self.identity_errors = {}
        self.client_locks = {}
        self.token_lock = threading.Lock()
        self.changes = {}  # key -> {"as", "fp", "merge"}: what this pass's batch said about it
        self.unchanged = {}  # key -> its saved snapshot, which still holds
        self.waiting = set()  # the keys counted in `held`
        self.held = {}  # token hash -> {"left", "limit", "reset", "prs"}: PRs left unread as the hourly quota is low
        self.invalid_hosts = set()

    def invalid_host(self, kind, index):
        label = "%s (prSweep.hosts entry %d)" % (kind, index)
        if label not in self.invalid_hosts:
            print("PR poller: invalid host configuration: " + label, file=sys.stderr)
            self.invalid_hosts.add(label)

    def config_for(self, key, entry, *, name=None):
        prl = _prl()
        kind = entry.get("host") or "github"
        repo, _ = prl.parse_key(key)
        repo = repo.casefold()
        requested = name or entry.get("hostName")
        bound = bool(requested or entry.get("serverKey") or entry.get("url"))
        if kind == "ado":
            org, project, slug = repo.split("/")
        else:
            slug = repo
        matching, direct = [], []
        invalid = unnamed = False
        for index, cfg in enumerate(self.cfg.get("hosts") or [], 1):
            if not isinstance(cfg, dict) or cfg.get("kind") != kind:
                continue
            configured_name = cfg.get("name")
            unnamed |= not configured_name
            listed = cfg.get("repos")
            hints = {item.casefold() for item in listed if isinstance(item, str)} if isinstance(listed, list) else set()
            selected_org = kind != "ado" or str(cfg.get("org") or "").casefold() == org
            configured_project = str(cfg.get("project") or "").casefold()
            try:
                configured_web_origin(cfg)
            except ValueError:
                self.invalid_host(kind, index)
            try:
                if (listed is not None and not isinstance(listed, list)
                        and not (kind in ("ado", "bitbucket") and listed in ("active", "accepted"))):
                    raise ValueError("invalid repo list")
                binding, origins = server_binding(cfg), web_origins(cfg)
            except ValueError:
                self.invalid_host(kind, index)
                if requested:
                    invalid |= configured_name == requested
                elif not bound and selected_org and (kind != "ado" or not configured_project
                                                     or configured_project == project):
                    invalid |= not hints or bool(hints & {repo, slug})
                continue
            if not selected_org or (kind != "github" and requested and configured_name != requested):
                continue
            try:
                prl.require_same_server(entry, binding, allowed_origins=origins)
            except prl.ServerMismatch:
                continue
            matching.append(cfg)
            if repo in hints or slug in hints:
                direct.append(cfg)

        if invalid:
            raise HostError("invalid host configuration for registered PR")
        if kind == "github":
            # Names choose credentials on github.com, whose server identity is shared by all accounts.
            named = [cfg for cfg in matching if requested and cfg.get("name") == requested]
            if len(named) > 1 or (name and not named):
                raise HostError("ambiguous PR server" if named else "configured PR server does not match")
            selected = named[0] if named else (
                None if github_env_token() else github_entry_for({"hosts": matching}, repo))
            if not selected and requested and len(matching) == 1:
                selected = matching[0]
            selected = selected or {"kind": kind}
            try:
                prl.require_same_server(entry, server_binding(selected), allowed_origins=web_origins(selected))
            except prl.ServerMismatch as error:
                raise HostError(str(error)) from error
            return selected

        if kind == "ado" and not requested:
            project_choices = [cfg for cfg in matching if str(cfg.get("project") or "").casefold() == project]
            matching = project_choices or matching
        matching = [cfg for cfg in matching if cfg in direct] or matching
        if len(matching) > 1:
            raise HostError("ambiguous PR server")
        if not matching:
            hint = "; add a name to the host in the config, then rebind" if unnamed else ""
            raise HostError("configured PR server does not match" + hint)
        return matching[0]

    def prior_limit(self, keys):
        sweep_limits = _load_sweep_backoff(_paths(self.state)[1])
        with self.lock:
            return max((limits.get(key) or {} for limits in (self.backoff, sweep_limits) for key in keys),
                       key=lambda item: item.get("until") or "")

    def client(self, cfg, me=None):
        """(host, ids) of a config, made once however many threads read its PRs. `ids` is None on GitHub, whose snapshot
        names the viewer."""
        config_id = json.dumps(cfg, sort_keys=True)
        with self.lock:
            making = self.client_locks.setdefault(config_id, threading.Lock())
        with making:
            if config_id in self.identity_errors:
                raise self.identity_errors[config_id]
            try:
                if config_id not in self.clients:
                    self.clients[config_id] = [host_for(cfg, state=self.state), None]
                client = self.clients[config_id]
                host = client[0]
                if isinstance(host, GithubHost):
                    if not host.token and not github_env_token():
                        host.token = self.gh_token()
                elif me:
                    return host, [me]
                elif client[1] is None:
                    client[1] = host.me()
            except HostLimited:
                raise
            except Exception as e:
                self.identity_errors[config_id] = e
                raise
            return host, client[1]

    def gh_token(self):
        with self.token_lock:
            if not self.default_token_read:
                self.default_token_read = True
                try:
                    self.default_token = _gh(["auth", "token"], timeout=TOKEN_TIMEOUT).strip() or None
                except HostError:
                    pass
            return self.default_token

    def out_of_quota(self, key, cfg):
        """True when KEY has to wait, as its account's hourly quota is low. A PR that did not change needs none."""
        client = self.clients.get(json.dumps(cfg, sort_keys=True))
        if key in self.unchanged or not client or not isinstance(client[0], GithubHost):
            return False
        row = low_quota(client[0].token)
        if row:
            with self.lock:
                self.waiting.add(key)
                self.held.setdefault(_quota_id(client[0].token), dict(row, prs=0))["prs"] += 1
        return bool(row)

    def limit_keys(self, cfg, host=None):
        """(the back-off keys of a config's account, its last limit)."""
        account = account_key(cfg)
        known_token = _load(_ident_path(self.state)).get(account)
        token = isinstance(host, GithubHost) and (
            host.token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        keys = list(dict.fromkeys(k for k in (account, known_token, token and token_key(token)) if k))
        return keys, self.prior_limit(keys)

    def hit_limit(self, keys, prior, error):
        now = _now()
        record = {"until": _iso(backoff_until(error, prior, now)), "at": _iso(now),
                  "streak": int(prior.get("streak") or 0) + 1, "kind": error.kind}
        with self.lock:
            for k in keys:
                self.backoff[k] = record
            self.save_backoff()

    def saved_path(self, key):
        name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return os.path.join(self.state, "pr-poller", "reads", name + ".json")

    def forget_saved(self, tracked):
        """Remove the saved snapshots of PRs that are no longer tracked."""
        keep = {os.path.basename(self.saved_path(key)) for key in tracked}
        folder = os.path.join(self.state, "pr-poller", "reads")
        with contextlib.suppress(OSError):
            for name in set(os.listdir(folder)) - keep:
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(folder, name))

    def find_unchanged(self, entries):
        """Ask GitHub in batches which PRs of one config changed since their saved snapshot, so that only those are read
        in full. A PR a batch could not answer for is read in full, which names its own error. A batch that fails is
        asked again in small ones; after two failures in a row the rest is read one by one."""
        cfg = entries[0][2]
        if cfg.get("kind") != "github":
            return
        try:
            host, _ids = self.client(cfg)
        except Exception:  # noqa: BLE001  snapshot() raises it again for each PR
            return
        keys, prior = self.limit_keys(cfg, host)
        todo = [[key for key, _entry, _cfg in entries[i:i + CHANGE_BATCH]] for i in range(0, len(entries), CHANGE_BATCH)]
        end, misses = time.monotonic() + 2 * CHANGE_TIMEOUT, 0
        while todo and misses < 2 and time.monotonic() < end and not _active_limit(prior) and not low_quota(host.token):
            batch = todo.pop(0)
            try:
                self.ask_changes(host, cfg, batch)
                misses = 0
            except HostLimited as e:
                self.hit_limit(keys, prior, e)
                return
            except Exception:  # noqa: BLE001  it only saves points: what fails here is read in full
                misses += 1
                if len(batch) > SMALL_BATCH:
                    todo[:0] = [batch[i:i + SMALL_BATCH] for i in range(0, len(batch), SMALL_BATCH)]

    def ask_changes(self, host, cfg, batch):
        asks = []
        for i, key in enumerate(batch):
            repo, n = _prl().parse_key(key)
            owner, name = repo.split("/", 1)
            asks.append("p%d:repository(owner:%s,name:%s){pullRequest(number:%d){%s}}" % (
                i, json.dumps(owner), json.dumps(name), n, _CHANGE_NODE % (n, n)))
        d = json.loads(_gh(["api", "graphql", "-f", "query=query{viewer{login} %s}" % " ".join(asks),
                            "--hostname", "github.com"], timeout=CHANGE_TIMEOUT, token=host.token, partial=True))
        data = d.get("data") or {}
        viewer = (data.get("viewer") or {}).get("login")
        bad = {(e.get("path") or [None])[0] for e in d.get("errors") or []}
        if not viewer or None in bad:
            raise HostError("gh api graphql: incomplete change check")
        code = [os.stat(path).st_mtime_ns for path in (__file__, _prl().__file__)]  # an update may read more from a PR
        who = hashlib.sha256(json.dumps([cfg, viewer, github_logins(self.cfg), code],
                                        sort_keys=True).encode("utf-8")).hexdigest()
        for i, key in enumerate(batch):
            node = (data.get("p%d" % i) or {}).get("pullRequest")
            if not node or "p%d" % i in bad or _longer_than_seen(node):
                continue
            merge = node.pop("mergeStateStatus", None)
            fp = hashlib.sha256(json.dumps(node, sort_keys=True).encode("utf-8")).hexdigest()
            self.changes[key] = {"as": who, "fp": fp, "merge": merge}
            old = _load(self.saved_path(key))
            at, now = _parse(old.get("at")), _now()
            # GitHub answers UNKNOWN while it works the merge state out again, for every PR after a push to the base.
            if (at and at <= now < at + RECHECK and old.get("as") == who and old.get("fp") == fp
                    and merge in (old.get("merge"), None, "UNKNOWN") and isinstance(old.get("snap"), dict)):
                self.unchanged[key] = dict(old["snap"], fromSaved=True)

    def save_snapshot(self, key, snap):
        """Keep a PR's snapshot for the next passes. One read while GitHub was working out the merge state is kept as
        that, so the state GitHub then names is a change."""
        change = self.changes.get(key)
        if change:
            import fleet_mesh
            if snap["pr"].get("mergeBlocked") is None:
                change = dict(change, merge="UNKNOWN")
            with contextlib.suppress(OSError):
                fleet_mesh._atomic_write(self.saved_path(key), json.dumps(dict(change, at=_iso(_now()), snap=snap)), private=True)

    def snapshot(self, key, entry, cfg=None, me=None, *, tracked=True):
        cfg = cfg or self.config_for(key, entry)
        keys, prior = self.limit_keys(cfg)
        if _active_limit(prior):
            return None
        try:
            _partial_reads.value = False
            host, ids = self.client(cfg, me)
            if isinstance(host, GithubHost):
                keys, prior = self.limit_keys(cfg, host)
                if _active_limit(prior):
                    return None
                # Using the direct producer gets the viewer from the same request if no identity is configured.
                viewer = me or cfg.get("me") or cfg.get("account")
                def gh(args, token=None):
                    return host._gh_for_snapshot(args + ["--hostname", "github.com"], token=token)
                snap = self.unchanged.pop(key, None) if tracked and not me else None
                if snap is None:
                    snap = _prl().snapshot_github(key, viewer, token=host.token, cfg=self.cfg, gh=gh, tracked=tracked,
                                                  pin_me=bool(me))
                    if tracked and not me:
                        self.save_snapshot(key, snap)
                snap["pr"]["host"] = "github"
            else:
                snap = host.snapshot(key, ids, tracked=tracked)
            request_timeout(1)
            if _partial_reads.value:
                snap["partialRead"] = snap["pr"]["partialRead"] = True
            binding = server_binding(cfg)
            _prl().require_same_server(snap["pr"], binding, allowed_origins=web_origins(cfg))
            snap["pr"].update(binding)
            _prl().require_same_server(entry, snap["pr"])
            with self.lock:
                expired = [k for k in keys if k in self.backoff and not _active_limit(self.backoff[k])]
                for k in expired:
                    del self.backoff[k]
                if expired:
                    self.save_backoff()
            return snap
        except HostLimited as e:
            self.hit_limit(keys, prior, e)
            return None
