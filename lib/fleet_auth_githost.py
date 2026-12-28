"""fleet auth git-host tokens (#77): restore a per-owner git-host token, renew it before it lapses, doctor every one.

Loaded by lib/fleet_auth.py (bind() hands it that module) for these verbs:

  fleet auth restore git-host --host H --owner O [--scopes LIST] [--ask A<n>]
        AUTH or the human. Walks the order, stopping at the first step that works:
          1. cached: the token gh holds for O on H answers GET /user as O. No sign-in, no slot, no DECIDE line.
          2. browser: the human's signed-in browser, only when it is signed in as O. The kit asks the browser step
             `whoami` first and runs `confirm` only on a match, so a session signed in as another account never
             mints a token for O.
          3. injector: the password injector's flow (sign in, TOTP, mint or refresh a scoped token).
          4. decide: a DECIDE call (deduped on the question), only when 1 to 3 did not bring the token back.
        Steps 2 and 3 each run inside `begin`/`end` like every other sign-in. After a step says it worked the kit probes
        GET /user itself and checks the active gh account did not move; the step's own word is never enough. Only when
        gh says it has no account on H at all does O become the active one: the machine's first account.
        --scopes LIST (comma or space separated, like repo,read:org) asks steps 2 and 3 for a token with those rights.
        read:public_key and read:gpg_key are always added: `fleet auth keys` needs them. A cached token then only ends
        the run when it has every right asked for. An empty or odd list is refused, and so is one without repo and
        read:org for gh's active or first account, whose token gh would not save. The auth log keeps the rights asked
        for and the ones the token has, and a WARN line names any difference.
  fleet auth renew [--events]
        anyone. Checks every configured token. One that is dead, or alive with an expiry inside its renew window
        (renewDays, default FLEET_AUTH_RENEW_DAYS or 3), is renewed through the same flow when run as AUTH or the
        human. Any other role (WATCH, a lane) files one `fleet auth ask` for it instead, never a second while that ask
        is open. --events prints one WATCH event line per token that needs work, for a WATCH `command` source.
  fleet auth doctor [--json] [--no-keys]
        anyone. Each configured host and owner: does its token answer as that login, days to expiry. Flags DEAD,
        WRONG-ACCOUNT, MISSING, SOON and UNKNOWN, plus any gh account gh itself fails to log in. Unless --no-keys, also
        each repo whose *DEPLOY_KEY* Actions secret has no deploy key titled like it (NO-DEPLOY-KEY; names and ids
        only). Exits 1 when any token is dead, missing or answers as the wrong account, or on a NO-DEPLOY-KEY.
  fleet auth rotate git-host --host H --owner O [--whole-grant] [--ask A<n>]
        AUTH or the human. Replace a leaked token: list keys, revoke the old token first, mint after, flag lost keys.
        A gh OAuth token (gho_, ghu_) is never revoked as one token (GitHub revokes the whole grant); without
        --whole-grant it opens a DECIDE call and touches nothing.
  fleet auth keys git-host --host H --owner O [--json]
        anyone. The SSH, GPG and deploy keys a revoke of the token's OAuth grant would delete with it. restore and
        renew list them before a step and again after, and log, WARN and ask DECIDE about any that are gone.

Files under $FLEET_STATE/auth/:
  git-hosts.json        optional, written by the human ($FLEET_AUTH_GIT_HOSTS overrides the path):
                        [{"host", "owner", "renewDays"?, "api"?, "browser"?: [argv], "injector"?: [argv]}]. argv items
                        may use {host}, {owner} and {action}. With no file, every account `gh auth status` knows is
                        checked, with steps 2 and 3 unset.
  git-hosts-state.json  per host/owner: the last check, and the expiry with where it came from (the
                        github-authentication-token-expiration header, or the mint's own report).
Every check, renew and restore writes an auth log row (token-check, token-renew, token-restore) with host, owner, step,
result and expiry. A token is never printed, logged, written to a state file or put in argv: it is read from gh's own
store into memory and sent only as the Authorization header of the probe.

Step command contract (steps 2 and 3): run without a shell, stdin closed, GH_TOKEN and friends removed from its env, a
timeout of FLEET_AUTH_STEP_SECS (default 600). Its env has FLEET_AUTH_STEP_HOST, _OWNER and _ACTION, and with
`restore --scopes` FLEET_AUTH_STEP_SCOPES (space separated; confirm and mint only; it wins over a list in the step's own
argv). The last non-empty stdout line is one JSON object:
  browser whoami -> {"login": "<account the browser is signed in as>"}
  browser confirm, injector mint -> {"ok": true|false, "login"?, "expires"?, "name"?, "scopes"?, "reason"?}
The step writes the new token into gh's store itself (or another sink gh reads) and never prints it: a step whose output
holds anything shaped like a secret is discarded as failed, unread. The active gh account must never change, not even
for a moment, because other lanes run gh at the same time. A step writing the token for the account that is already
active may use `gh auth login --with-token` (the token on stdin), which leaves the active account as it was. For any
other account it must never use login followed by `gh auth switch` back. It stores the token the way gh stores a
non-active user (the keyring entry plus the users map in hosts.yml, backed up and parse-checked first), so that
`gh auth token --user O` returns the new token while the active account stays put. If it can't do that reliably it
fails with a clear reason. The kit compares the active account before and after, fails the step if it moved, and
says AUTH sends ROUTE an AUTH-FIX. The one exception is a host gh has no account on: there the step uses `gh auth
login --with-token` and the owner becomes the active account. It never runs `gh auth switch` itself.
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:  # loaded by file path too
    sys.path.insert(0, _LIB)

import fleet_githost_names as names  # noqa: E402
import fleet_http  # noqa: E402  a request with a credential stays on its host

A = None  # lib/fleet_auth.py, set by bind()

RENEW_DAYS_DEFAULT = 3.0
STEP_SECS_DEFAULT = 600
PROBE_SECS = 20
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
EXPIRY_HEADER = "github-authentication-token-expiration"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
BAD = ("dead", "missing", "wrong-account")  # doctor exits 1 on any of these


def bind(mod):
    global A
    A = mod


# ---------------------------------------------------------------- paths / config

def config_path():
    return os.environ.get("FLEET_AUTH_GIT_HOSTS") or os.path.join(A.auth_dir(), "git-hosts.json")


def state_path():
    return os.path.join(A.auth_dir(), "git-hosts-state.json")


def gh_bin():
    return os.environ.get("FLEET_AUTH_GH") or "gh"


def _env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def step_secs():
    return max(1, int(_env_float("FLEET_AUTH_STEP_SECS", STEP_SECS_DEFAULT)))


def _name(field, v):
    v = str(v or "").strip()
    if not _NAME.match(v):
        raise A.Refused("%s %r is not a host or account name" % (field, v))
    return v


def api_base(entry):
    """The REST base for a host: the entry's api, else $FLEET_AUTH_GIT_API (tests point it at a fake host), else
    api.github.com for github.com and https://HOST/api/v3 for a GitHub Enterprise host."""
    b = entry.get("api") or os.environ.get("FLEET_AUTH_GIT_API")
    if b:
        return str(b).rstrip("/")
    if entry["host"] == "github.com":
        return "https://api.github.com"
    return "https://%s/api/v3" % entry["host"]


def _entry(d):
    if not isinstance(d, dict):
        raise A.Refused("%s: every entry is an object {host, owner, ...}" % config_path())
    e = {"host": _name("host", d.get("host") or "github.com").lower(), "owner": _name("owner", d.get("owner"))}
    try:
        e["renewDays"] = float(d.get("renewDays", _env_float("FLEET_AUTH_RENEW_DAYS", RENEW_DAYS_DEFAULT)))
    except (TypeError, ValueError):
        raise A.Refused("%s: renewDays for %s must be a number" % (config_path(), e["owner"]))
    for k in ("browser", "injector"):
        v = d.get(k)
        if v is not None and not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)):
            raise A.Refused("%s: %s for %s must be an argv list of strings" % (config_path(), k, e["owner"]))
        if v:
            e[k] = v
    if d.get("api"):
        e["api"] = str(d["api"])
    return e


def entries():
    """(entries, source): the configured host/owner list, or every account gh knows when there is no config."""
    p = config_path()
    try:
        with open(p) as f:
            data = json.load(f)
    except FileNotFoundError:
        return [_entry({"host": a["host"], "owner": a["login"]}) for a in gh_accounts()], "gh auth status"
    except ValueError as ex:
        raise A.Refused("%s is not valid JSON: %s" % (p, ex))
    if not isinstance(data, list):
        raise A.Refused("%s must be a JSON list of {host, owner, ...}" % p)
    return [_entry(d) for d in data], p


def find_entry(host, owner):
    host, owner = _name("--host", host).lower(), _name("--owner", owner)  # gh keeps hosts in lower case
    es, _ = entries()
    for e in es:
        if e["host"] == host and e["owner"].lower() == owner.lower():
            return e
    return _entry({"host": host, "owner": owner})


def read_state():
    return A._read_json(state_path()) or {}


def _key(e):
    return "%s/%s" % (e["host"], e["owner"])


def _save_state(e, **kw):
    with A._Locked():
        s = read_state()
        cur = s.get(_key(e)) or {}
        cur.update({k: v for k, v in kw.items() if v is not None})
        s[_key(e)] = cur
        A._write_json(state_path(), s)
    return cur


# ---------------------------------------------------------------- gh and the probe (the token stays in memory)

def _clean_env():
    env = dict(os.environ)
    for k in TOKEN_ENV:
        env.pop(k, None)  # gh must read its own store for that account, not a token this shell happens to carry
    return env


STATUS_LINE = re.compile(r"^\s*\S+\s+(Logged in to|Failed to log in to|Timeout trying to log in to)\s+(\S+)\s+account\s+(\S+)")
ACTIVE_LINE = re.compile(r"^\s*-\s*Active account:\s*(true|false)\s*$")


def parse_status_text(text):
    """[{host, login, state, active}] from plain `gh auth status` (gh before `--json`, e.g. 2.72). Only the
    "Logged in to H account U" and "Active account:" lines are read; token lines are skipped unread."""
    out = []
    for ln in (text or "").splitlines():
        if re.match(r"^\s*-\s*Token", ln):
            continue
        m = STATUS_LINE.match(ln)
        if m:
            out.append({"host": m.group(2), "login": m.group(3), "active": False,
                        "state": {"Logged in to": "success", "Failed to log in to": "error"}.get(m.group(1), "timeout")})
            continue
        m = ACTIVE_LINE.match(ln)
        if m and out:
            out[-1]["active"] = m.group(1) == "true"
    return out


def gh_accounts():
    """[{host, login, state, active}] from `gh auth status --json hosts` (no token in it), or from the plain text of
    `gh auth status` on a gh too old for --json. [] if gh can't say."""
    try:
        p = subprocess.run([gh_bin(), "auth", "status", "--json", "hosts"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_clean_env(), timeout=PROBE_SECS,
                           universal_newlines=True)
        data = json.loads(p.stdout or "{}") if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return []
    except ValueError:
        data = None
    if data is None:
        try:
            p = subprocess.run([gh_bin(), "auth", "status"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env=_clean_env(), timeout=PROBE_SECS, universal_newlines=True)
        except (OSError, subprocess.TimeoutExpired):
            return []
        return parse_status_text(p.stdout)
    out = []
    for host, accts in (data.get("hosts") or {}).items():
        for a in accts or []:
            if isinstance(a, dict) and a.get("login"):
                out.append({"host": a.get("host") or host, "login": a["login"], "state": a.get("state") or "",
                            "active": bool(a.get("active"))})
    return out


def active_login(host):
    for a in gh_accounts():
        if a["host"] == host and a["active"]:
            return a["login"]
    return "(none)"


def no_account(host):
    """gh says it has no account on host at all; never True when gh can't say."""
    return names.no_account(gh_bin(), _clean_env(), host, PROBE_SECS)


def ask_scopes(e, text):
    """`restore --scopes` as the scopes the token will be asked for: the list plus the two key scopes. Refuses an empty
    or odd list, and one gh would not save for e, before any step runs."""
    try:
        asked = names.with_key_scopes(" ".join(names.parse_scopes(text))).split()
    except ValueError as ex:
        raise A.Refused(str(ex))
    why = names.gh_refuses(asked)
    if why and (active_login(e["host"]).lower() == e["owner"].lower() or no_account(e["host"])):
        raise A.Refused(why)
    return asked


def _read_token(e):
    try:
        p = subprocess.run([gh_bin(), "auth", "token", "--hostname", e["host"], "--user", e["owner"]],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           env=_clean_env(), timeout=PROBE_SECS, universal_newlines=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    tok = (p.stdout or "").strip()
    return tok if p.returncode == 0 and tok and "\n" not in tok else None


def parse_expiry(s):
    """The token-expiration header ("2026-12-29 12:00:00 UTC" or "... -0800") or an ISO time -> ISO UTC, or ""."""
    s = " ".join(str(s or "").split())
    if not s:
        return ""
    t = None
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M %z"):
        try:
            t = datetime.datetime.strptime(re.sub(r" (UTC|GMT)$", " +0000", s), fmt)
            break
        except ValueError:
            pass
    if t is None:
        try:
            t = A.parse_time(s)
        except (ValueError, TypeError):
            return ""
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def days_left(iso):
    if not iso:
        return None
    try:
        return round((A.parse_time(iso) - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 86400, 1)
    except (ValueError, TypeError):
        return None


def _get(e, path, tok):
    """(status, json body, headers) for GET {api}{path} with the token as the Authorization header. status 0 = no
    answer. The token is only ever in this header."""
    req = urllib.request.Request(api_base(e) + path, headers={
        "Authorization": "token " + tok, "Accept": "application/vnd.github+json", "User-Agent": "fleet-auth"})
    try:
        with urllib.request.urlopen(req, timeout=PROBE_SECS) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "null"), r.headers
    except urllib.error.HTTPError as ex:
        return ex.code, None, ex.headers
    except (urllib.error.URLError, OSError, ValueError) as ex:
        return 0, type(ex).__name__, {}


def probe(e, rights=False):
    """{result: alive | wrong-account | dead | missing | unknown, login?, expires?, reason?}. Only a 401 is dead: a
    timeout, a 5xx or a rate limit is unknown, so a network blip never starts a sign-in. rights: add granted, the
    token's scopes (None when the host names none)."""
    tok = _read_token(e)
    if not tok:
        return {"result": "missing", "reason": "gh holds no token for %s on %s" % (e["owner"], e["host"])}
    code, body, hdr = _get(e, "/user", tok)
    tok = None
    if code == 401:
        return {"result": "dead", "reason": "HTTP 401 from GET /user"}
    if code == 0:
        return {"result": "unknown", "reason": "no answer from %s (%s)" % (api_base(e), body)}
    if code != 200 or not isinstance(body, dict):
        return {"result": "unknown", "reason": "HTTP %d from GET /user" % code}
    exp = parse_expiry(hdr.get(EXPIRY_HEADER))
    login = str(body.get("login") or "")
    out = {"result": "alive" if login.lower() == e["owner"].lower() else "wrong-account", "login": login}
    if exp:
        out["expires"] = exp
        out["expiresFrom"] = "header"
    if rights:
        out["granted"] = _scopes(hdr)
    return out


# ---------------------------------------------------------------- keys a grant revoke would take with it

def _pages(e, path, tok, fail=None):
    """Every item of a paged list endpoint, or None when it does not answer 200 (no scope, no admin, no answer).
    fail, when given, gets the failing answer's code and granted scopes (X-OAuth-Scopes)."""
    out, page = [], 1
    while page <= 20:
        code, body, hdr = _get(e, "%s%sper_page=100&page=%d" % (path, "&" if "?" in path else "?", page), tok)
        if code != 200:
            if fail is not None:
                fail.update(code=code, scopes=_scopes(hdr))
            return None
        items = body.get("secrets") if isinstance(body, dict) else body
        if not isinstance(items, list):
            return None
        out += items
        if len(items) < 100:
            return out
        page += 1
    return out


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def deploy_key_secrets(e, tok, repos=None):
    """[{repo, secret, keys: [{id, title}], match: id or None}] for every repo holding an Actions secret named like
    *DEPLOY_KEY*. A deploy key matches when its title holds the secret's stem (HOMEBREW_DEPLOY_KEY -> homebrew; a bare
    DEPLOY_KEY matches any key), first on the secret's own repo, then on any other repo the account owns (the key often
    sits on the repo the workflow pushes to). Repos whose secrets or keys can't be read are listed with match "unknown"."""
    if repos is None:
        repos = e.get("repos")
    if repos is None:
        got = _pages(e, "/user/repos?affiliation=owner", tok)
        repos = [r.get("full_name") for r in got or [] if isinstance(r, dict) and r.get("full_name")]

    def one(repo):
        secs = _pages(e, "/repos/%s/actions/secrets" % repo, tok)
        if secs is None:
            return []
        names = [s.get("name") for s in secs if isinstance(s, dict) and "DEPLOYKEY" in _norm(s.get("name")).upper()]
        if not names:
            return []
        keys = _pages(e, "/repos/%s/keys" % repo, tok)
        rows = []
        for n in names:
            if keys is None:
                rows.append({"repo": repo, "secret": n, "keys": [], "match": "unknown"})
                continue
            stem = _norm(n).replace("deploykey", "")
            ks = [{"id": k.get("id"), "title": str(k.get("title") or "")[:80]} for k in keys if isinstance(k, dict)]
            m = [k["id"] for k in ks if stem in _norm(k["title"])]
            rows.append({"repo": repo, "secret": n, "keys": ks, "match": m[0] if m else None})
        return rows

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        rows = [r for rs in ex.map(one, repos) for r in rs]
        if any(r["match"] is None for r in rows):  # the key often sits on the repo the secret pushes to (a tap)
            def keys_of(repo):
                ks = _pages(e, "/repos/%s/keys" % repo, tok) or []
                return [(repo, k.get("id"), str(k.get("title") or "")[:80]) for k in ks if isinstance(k, dict)]
            allk = [k for ks in ex.map(keys_of, repos) for k in ks]
            for r in rows:
                if r["match"] is None:
                    stem = _norm(r["secret"]).replace("deploykey", "")
                    m = ["%s#%s" % (repo, i) for repo, i, t in allk if repo != r["repo"] and stem in _norm(t)]
                    if m:
                        r["match"] = m[0]
    return rows


# The scopes that let a token list each kind of key (any one of them is enough).
KEY_SCOPES = {"ssh": ("read:public_key", "write:public_key", "admin:public_key"),
              "gpg": ("read:gpg_key", "write:gpg_key", "admin:gpg_key")}


def _scopes(hdr):
    """The scopes X-OAuth-Scopes grants, or None when the header is absent (a fine-grained token, or no answer)."""
    v = (hdr or {}).get("X-OAuth-Scopes") if hdr else None
    if v is None:
        return None
    return names.granted_scopes(str(v))


def _unreadable_why(e, tok, fails):
    """Why no key list answered: {result: dead | unknown | missing-scope, reason, missingScopes?, scopes?, fix?}.
    Only a 401 is dead. A token that answers GET /user but not a key list lacks a scope: say which one and how to add
    it; that is never a reason to restore, rotate or revoke."""
    codes = [f.get("code") for f in fails.values() if f]
    if 401 in codes:
        return {"result": "dead", "reason": "HTTP 401 listing keys: the token does not answer"}
    code, body, hdr = _get(e, "/user", tok)
    if code == 401:
        return {"result": "dead", "reason": "HTTP 401 from GET /user: the token does not answer"}
    if code != 200:
        return {"result": "unknown", "reason": "no answer from GET /user (%s)" % (
            "HTTP %d" % code if code else body)}
    granted = _scopes(hdr)
    if granted is None:
        granted = next((f.get("scopes") for f in fails.values() if f and f.get("scopes") is not None), None)
    missing = [KEY_SCOPES[k][0] for k in ("ssh", "gpg") if fails.get(k)
               and (granted is None or not set(KEY_SCOPES[k]) & set(granted))]
    codes = {k: f.get("code") for k, f in sorted(fails.items()) if f}
    if granted is not None and not missing:  # the scopes are there: a 5xx, a timeout or a rate limit, not a scope
        return {"result": "unknown", "httpCodes": codes, "scopes": granted, "reason": "the token answers GET /user and "
                "has the key scopes, but a key list did not answer (%s)" % ", ".join(
                    "%s HTTP %s" % (k, c) for k, c in sorted(codes.items()))}
    out = {"result": "missing-scope", "missingScopes": missing, "scopes": granted, "httpCodes": codes}
    if granted is None:
        out["reason"] = ("the token answers GET /user but not the key lists (%s), and names no scopes (a "
                         "fine-grained token?): give it read access to SSH and GPG keys" % ", ".join(
                             "%s HTTP %s" % (k, f.get("code")) for k, f in sorted(fails.items()) if f))
        return out
    want = ",".join(missing)
    active = active_login(e["host"])
    if active.lower() == e["owner"].lower():
        out["fix"] = "gh auth refresh -h %s -s %s" % (e["host"], want)
        how = "%s (AUTH runs it; %s is the active gh account on %s)" % (out["fix"], e["owner"], e["host"])
    else:  # gh auth refresh only acts on the active account, and a lane never runs gh auth switch
        sc = list(granted) + [x for x in missing if x not in granted]  # keep what it has, add what it lacks
        out["fix"] = "fleet-auth-githost confirm|mint --host %s --owner %s --scopes '%s'" % (
            e["host"], e["owner"], " ".join(sc))
        how = ("the owner's browser or injector step with those scopes, %s plus the entry's own flags (AUTH runs it; "
               "it stores the new token without moving the active account). gh auth refresh only refreshes the active "
               "account, %s, and AUTH never runs gh auth switch" % (out["fix"], active))
    out["reason"] = ("the token is alive but lacks the %s scope%s (it has: %s); add %s with: %s. Never a reason to "
                     "restore, rotate or revoke" % (" and ".join(missing), "s" if len(missing) > 1 else "",
                                                    ", ".join(granted) or "none", "them" if len(missing) > 1 else "it",
                                                    how))
    return out


def keys_at_risk(e, repos=None, why=None):
    """The SSH keys, GPG keys and deploy keys (on repos with a *DEPLOY_KEY* secret) the token's account holds: what a
    revoke of the OAuth grant behind the token can delete with it. Ids, titles and names only, never key material.
    None when no list answers; why, when given, gets the reason (dead token, no answer, or a missing scope)."""
    tok = _read_token(e)
    if not tok:
        if why is not None:
            why.update(result="missing", reason="gh holds no token for %s on %s" % (e["owner"], e["host"]))
        return None
    fails = {"ssh": {}, "gpg": {}}
    ssh = _pages(e, "/user/keys", tok, fails["ssh"])
    gpg = _pages(e, "/user/gpg_keys", tok, fails["gpg"])
    dep = deploy_key_secrets(e, tok, repos)
    w = None
    if ssh is None or gpg is None:
        w = _unreadable_why(e, tok, {k: f for k, f in fails.items() if f})
    tok = None
    if ssh is None and gpg is None and not dep:
        if why is not None:
            why.update(w)
        return None
    out = {"ssh": [{"id": k.get("id"), "title": str(k.get("title") or "")[:80]} for k in ssh or []],
           "gpg": [{"id": k.get("id"), "keyId": str(k.get("key_id") or "")[:40]} for k in gpg or []],
           "deploy": [{"repo": d["repo"], "id": k["id"], "title": k["title"], "secret": d["secret"]}
                      for d in dep for k in d["keys"]],
           "secrets": dep, "unreadable": {"ssh": ssh is None, "gpg": gpg is None}}
    if w:
        out["unreadableWhy"] = w
    return out


def key_ids(k):
    if not k:
        return set()
    return (set("ssh:%s" % x["id"] for x in k["ssh"]) | set("gpg:%s" % x["id"] for x in k["gpg"])
            | set("deploy:%s:%s" % (x["repo"], x["id"]) for x in k["deploy"]))


def _blind(k):
    return [kind for kind, u in ((k or {}).get("unreadable") or {}).items() if u]


def baseline_ids(e, k):
    """key_ids(k), keeping the last listing's ids for a kind that could not be listed this time (a missing scope must
    not erase the baseline a later restore compares against)."""
    old = set((read_state().get(_key(e)) or {}).get("keys") or [])
    blind = _blind(k)
    return key_ids(k) | set(x for x in old if x.split(":", 1)[0] in blind)


def keys_summary(k):
    if not k:
        return "keys: could not list"
    return "ssh [%s]; gpg [%s]; deploy [%s]" % (
        ", ".join("%s %s" % (x["id"], x["title"]) for x in k["ssh"]),
        ", ".join("%s %s" % (x["id"], x["keyId"]) for x in k["gpg"]),
        ", ".join("%s#%s %s" % (x["repo"], x["id"], x["title"]) for x in k["deploy"]))


# ---------------------------------------------------------------- log rows

def _log(event, e, **kw):
    with A._Locked():
        row = {"id": A._next_id(A.read_log()), "at": A.now_iso(), "event": event, "by": A.me(), "for": A.me(),
               "what": "git-host token for %s on %s" % (e["owner"], e["host"]), "host": e["host"],
               "owner": e["owner"]}
        for k, v in kw.items():
            if v not in (None, ""):
                try:
                    row[k] = A._clean(k, v) if isinstance(v, str) else v
                except A.Refused:
                    row[k] = "[withheld: looked like a secret]"
        A._append(row)
    return row


def check(e, rights=False):
    """Probe one token, keep its expiry, log a token-check row. The expiry header wins; with none, an expiry the
    mint reported earlier is kept."""
    p = probe(e, rights)
    st = read_state().get(_key(e)) or {}
    if not p.get("expires") and st.get("expires") and p["result"] == "alive":
        p["expires"], p["expiresFrom"] = st["expires"], st.get("expiresFrom") or "mint"
    p["days"] = days_left(p.get("expires"))
    _save_state(e, checkedAt=A.now_iso(), result=p["result"], login=p.get("login"), expires=p.get("expires"),
                expiresFrom=p.get("expiresFrom"))
    _log("token-check", e, result=p["result"], login=p.get("login"), expires=p.get("expires"), note=p.get("reason"))
    return p


def due(e, p):
    """Needs work: dead, missing or the wrong account, or alive with an expiry inside renewDays. No expiry is never
    due (a keyring OAuth grant has none)."""
    if p["result"] in BAD:
        return True
    return p["result"] == "alive" and p.get("days") is not None and p["days"] <= e["renewDays"]


# ---------------------------------------------------------------- steps 2 and 3

def _argv(tmpl, e, action):
    return [os.path.expanduser(a.replace("{host}", e["host"]).replace("{owner}", e["owner"])
                               .replace("{action}", action)) for a in tmpl]


def run_step(tmpl, e, action, scopes=()):
    """Run a step command; return its cleaned JSON result. Output shaped like a secret is discarded unread. scopes: the
    ones `restore --scopes` asked for, handed over in FLEET_AUTH_STEP_SCOPES."""
    env = _clean_env()
    env.pop("FLEET_AUTH_STEP_SCOPES", None)
    if scopes:
        env["FLEET_AUTH_STEP_SCOPES"] = " ".join(scopes)
    env.update(FLEET_AUTH_STEP_HOST=e["host"], FLEET_AUTH_STEP_OWNER=e["owner"], FLEET_AUTH_STEP_ACTION=action)
    try:
        p = subprocess.run(_argv(tmpl, e, action), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=env, timeout=step_secs(), universal_newlines=True)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "%s timed out after %ds" % (action, step_secs())}
    except OSError as ex:
        return {"ok": False, "reason": "%s could not run (%s)" % (action, ex.strerror or type(ex).__name__)}
    lines = [ln for ln in ((p.stdout or "") + "\n" + (p.stderr or "")).splitlines() if ln.strip()]
    if any(A.is_secret(ln) for ln in lines):
        return {"ok": False, "reason": "%s output looked like a secret; discarded unread" % action}
    out_lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    try:
        res = json.loads(out_lines[-1]) if out_lines else None
    except ValueError:
        res = None
    if not isinstance(res, dict):
        return {"ok": False, "reason": "%s exit %d with no JSON result line" % (action, p.returncode)}
    out = {"ok": bool(res.get("ok", action == "whoami")) and p.returncode == 0}
    for k in ("login", "expires", "name", "scopes", "reason"):
        if res.get(k):
            try:
                out[k] = A._clean(k, res[k], 120)
            except A.Refused:
                return {"ok": False, "reason": "%s %s looked like a secret; discarded" % (action, k)}
    if out.get("expires"):
        out["expires"] = parse_expiry(out["expires"])
    return out


def _decide_call(e, mode, why, scopes=()):
    """Step 4: one DECIDE call per host/owner (and list of scopes asked for) while it is open."""
    q = "AUTH: the %s token for %s on %s%s could not be %s by steps 1 to 3 (%s). Make a new one by hand?" % (
        e["host"], e["owner"], e["host"], " with the scopes %s" % " ".join(scopes) if scopes else "",
        "renewed" if mode == "renew" else "restored", why)
    q = A._clean("question", q, 400)
    head = "".join(q.partition(" could not ")[:2])  # all of q when a long list of scopes cut it before that
    for d in A.mesh.decisions():
        if d.get("status") == "open" and str(d.get("question") or "").startswith(head):
            return d.get("id"), "already open"
    res = A.mesh.t_decision_open({"question": q, "from": A.me(), "options": [
        "I'll make a new token for %s by hand and tell AUTH" % e["owner"], "Leave it for now"]})
    m = re.match(r"opened (Q\d+)", res)
    return (m.group(1) if m else ""), res


def restore(e, mode="restore", ask_id="", baseline=None, scopes=None):
    """Steps 1 to 4 for one host/owner. mode renew skips the cached step's early exit (the token works but is about
    to lapse). baseline: key ids listed before (rotate lists them while the old token still works). scopes: the list
    `--scopes` named, None without it: a live token then only ends the run when it has them all, the steps ask for
    them, and the result says when the token's rights differ (warn). Returns (ok, step, result dict); every attempt is
    logged."""
    A._guard_signin("%s a git-host token" % mode)
    event = "token-renew" if mode == "renew" else "token-restore"
    asked = ask_scopes(e, scopes) if scopes is not None else []

    def rights(v):
        """What a log row and the result say about the rights of the token v describes."""
        return {"scopes_asked": asked, "scopes_granted": v.get("granted")} if asked else {}

    p = check(e, bool(asked))
    if p["result"] == "unknown":
        _log(event, e, step="cached", result="unknown", note="probe gave no answer, nothing minted: %s" % p.get("reason"))
        return False, "cached", p
    lacks = names.missing(asked, p.get("granted") or [])
    if p["result"] == "alive" and mode != "renew" and not lacks:
        warn = names.compare(asked, p["granted"]) if asked else ""
        _log(event, e, step="cached", result="ok", login=p.get("login"), expires=p.get("expires"), note=warn,
             **rights(p))
        return True, "cached", dict(p, warn=warn, **rights(p)) if asked else p
    old_exp = p.get("expires") if p["result"] == "alive" else ""
    known = baseline if baseline is not None else _keys_before(e, p, event)
    tried = []
    if asked and p["result"] == "alive":
        tried.append("the token gh has works but lacks %s" % " ".join(lacks) if p["granted"] is not None
                     else "the token gh has works but names no scopes")
    for step, flow, action in (("browser", "session", "confirm"), ("injector", "password", "mint")):
        tmpl = e.get(step)
        if not tmpl:
            tried.append("%s not configured" % step)
            continue
        if step == "browser":  # the account check comes before anything is confirmed
            w = run_step(tmpl, e, "whoami")
            if (w.get("login") or "").lower() != e["owner"].lower():
                why = ("browser signed in as %s, not %s" % (w["login"], e["owner"])) if w.get("login") else (
                    "browser whoami: %s" % (w.get("reason") or "no login"))
                _log(event, e, step="browser", result="skipped", note=why)
                tried.append(why)
                continue
        before = active_login(e["host"])
        first = before == "(none)" and no_account(e["host"])  # then the owner becomes gh's first and active account
        row, _, _ = A.begin("%s %s" % (mode, row_what(e)), ask_id=ask_id, flow=flow)
        r = run_step(tmpl, e, action, asked)
        after = active_login(e["host"])
        v = probe(e, bool(asked)) if r.get("ok") else {"result": "not probed"}
        exp = v.get("expires") or r.get("expires") or ""
        why = ""
        if not r.get("ok"):
            why = "%s: %s" % (step, r.get("reason") or "failed")
        elif after != before and not (first and after.lower() == e["owner"].lower()):
            why = ("%s moved the active gh account on %s from %s to %s; the kit never switches it back: AUTH sends "
                   "ROUTE an AUTH-FIX" % (step, e["host"], before, after))
        elif v["result"] != "alive":
            why = "%s said ok but GET /user is %s%s" % (step, v["result"], (" as %s" % v["login"]) if v.get("login")
                                                         else "")
        elif mode == "renew" and old_exp and not (exp and exp > old_exp):
            why = "%s said ok but the expiry did not move past %s" % (step, old_exp)
        A.end(row["id"], "failed" if why else "ok", note=why or ("%s, expires %s" % (step, exp or "never")),
              verified=None if why else {"identity": v.get("login"), "identityMatch": "match", "site": e["host"]})
        if why:
            _log(event, e, step=step, result="failed", sign_in=row["id"], note=why, scopes_asked=asked or None)
            tried.append(why)
            continue
        _save_state(e, checkedAt=A.now_iso(), result="alive", login=v.get("login"), expires=exp or None,
                    expiresFrom=(v.get("expiresFrom") or "mint") if exp else None)
        warn = names.compare(asked, v.get("granted")) if asked else ""
        res = {"result": "alive", "login": v.get("login"), "expires": exp, "days": days_left(exp)}
        if asked:
            res.update(rights(v), warn=warn)
        _log(event, e, step=step, result="ok", sign_in=row["id"], login=v.get("login"), expires=exp,
             note="; ".join(x for x in (" ".join(x for x in (r.get("name"), r.get("scopes")) if x), warn) if x),
             **rights(v))
        lost = _keys_after(e, known, step, mode)
        if lost:
            res["lostKeys"] = lost
        return True, step, res
    qid, res = _decide_call(e, mode, "; ".join(tried) or p["result"], asked)
    _log(event, e, step="decide", result="called", note="%s: %s" % (qid or "no call", "; ".join(tried)),
         scopes_asked=asked or None)
    return False, "decide", {"result": p["result"], "decision": qid, "tried": tried, "res": res}


def _resolve_exe(cmd, env):
    if os.path.isabs(cmd):
        return cmd if os.path.isfile(cmd) and os.access(cmd, os.X_OK) else ""
    return shutil.which(cmd, path=env.get("PATH")) or ""


def dry_run(e, scopes=None):
    """What restore would do for e, resolved and nothing run: no step, no probe, no slot, no heads-up, no DECIDE
    call, no log row. Returns (all_resolved, rows); each row is {step, status, detail} with status resolved,
    missing or not configured. Any role may run it."""
    asks = "; asks for: %s" % " ".join(ask_scopes(e, scopes)) if scopes is not None else ""
    env = _clean_env()
    rows = []
    gh = _resolve_exe(gh_bin(), env)
    known = any(a["host"] == e["host"] and a["login"].lower() == e["owner"].lower() for a in (gh_accounts() or []))
    rows.append({"step": "cached", "status": "resolved" if gh else "missing",
                 "detail": ("gh %s; %s %s in gh's account list" % (gh, e["owner"], "is" if known else "is not"))
                 if gh else "gh (%s) not found" % gh_bin()})
    for step, actions in (("browser", ("whoami", "confirm")), ("injector", ("mint",))):
        tmpl = e.get(step)
        if not tmpl:
            rows.append({"step": step, "status": "not configured", "detail": "no %s argv for %s in %s" % (
                step, e["owner"], config_path())})
            continue
        argvs = [_argv(tmpl, e, a) for a in actions]
        exe = _resolve_exe(argvs[0][0], env)
        rows.append({"step": step, "status": "resolved" if exe else "missing",
                     "detail": "; ".join("%s: %s" % (a, " ".join([exe or v[0]] + v[1:]))
                                         for a, v in zip(actions, argvs)) + asks if exe
                     else "%s not found on PATH" % argvs[0][0]})
    rows.append({"step": "decide", "status": "resolved", "detail": "a DECIDE call if steps 1 to 3 all fail"})
    return all(r["status"] == "resolved" for r in rows), rows


# ---------------------------------------------------------------- rotate: revoke first, mint after

GRANT_PREFIXES = ("gho_", "ghu_")  # OAuth / user-to-server tokens: revoking one revokes the whole grant
PAT_PREFIXES = ("ghp_", "github_pat_")


def token_kind(tok):
    """grant (an OAuth app token: GitHub's credentials/revoke on it revokes the WHOLE grant, every token from it on
    every machine and the keys made through it), pat (a personal access token, revocable alone) or unknown."""
    tok = tok or ""
    if tok.startswith(GRANT_PREFIXES):
        return "grant"
    if tok.startswith(PAT_PREFIXES):
        return "pat"
    return "unknown"


def _revoke(e, tok):
    """POST {api}/credentials/revoke {"credentials": [tok]}: GitHub's revoke for a leaked credential (no auth header).
    The token is only ever in this request body. No redirect is followed: urllib would drop the body, and the answer to
    that would say nothing about the token. Returns the HTTP status (0 = no answer)."""
    req = urllib.request.Request(api_base(e) + "/credentials/revoke", method="POST",
                                 data=json.dumps({"credentials": [tok]}).encode(),
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "fleet-auth",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(fleet_http.NoRedirect).open(req, timeout=PROBE_SECS) as r:
            return r.status
    except urllib.error.HTTPError as ex:
        return ex.code
    except (urllib.error.URLError, OSError):
        return 0


def _decide_grant(e, summary):
    q = A._clean("question", "AUTH: rotating the gh OAuth token for %s on %s revokes its WHOLE grant: every gh token "
                 "from that grant on every machine, and the keys made through it (%s). For one token use gh auth refresh "
                 "--hostname %s instead. Revoke the grant?" % (e["owner"], e["host"], summary, e["host"]), 400)
    head = q.split(" revokes its ")[0]
    for d in A.mesh.decisions():
        if d.get("status") == "open" and str(d.get("question") or "").startswith(head):
            return d.get("id")
    res = A.mesh.t_decision_open({"question": q, "from": A.me(), "options": [
        "Revoke the whole grant: AUTH runs fleet auth rotate git-host --whole-grant, then re-adds the keys",
        "One token only: AUTH runs gh auth refresh through the browser step; no revoke",
        "Keep the token; no rotation"]})
    m = re.match(r"opened (Q\d+)", res)
    return m.group(1) if m else ""


def rotate(e, whole_grant=False, ask_id=""):
    """Replace a token that must not live on (leaked): list the keys, revoke the old token FIRST, then mint the new
    one through steps 2 and 3 (a revoke after the mint would kill the new token too when both share a grant), probe it,
    and flag the keys that are gone. A gh OAuth token (gho_, ghu_) is never revoked as if it were one token: without
    whole_grant (DECIDE's call) the kit revokes nothing and opens one DECIDE call naming what the grant revoke takes.
    Returns (ok, step, result)."""
    A._guard_signin("rotate a git-host token")
    tok = _read_token(e)
    if not tok:
        _log("token-rotate", e, step="revoke", result="failed", note="gh holds no token to rotate")
        return False, "revoke", {"result": "missing", "reason": "gh holds no token for %s on %s" % (e["owner"], e["host"])}
    kind = token_kind(tok)
    p = check(e)
    known = _keys_before(e, p, "token-rotate")
    summary = "%d key id(s) listed: %s" % (len(known), ", ".join(sorted(known)) or "none") if keys_watched() else \
        "keys not listed"
    if kind != "pat" and not whole_grant:
        tok = None
        qid = _decide_grant(e, summary)
        _log("token-rotate", e, step="revoke", result="refused", kind=kind,
             note="%s token: a revoke takes the whole grant; nothing revoked or minted; DECIDE %s" % (kind, qid))
        return False, "refused", {"result": p["result"], "kind": kind, "decision": qid,
                                  "reason": "a %s token can't be revoked alone (the whole grant goes); DECIDE call %s"
                                            % (kind, qid or "not opened")}
    code = _revoke(e, tok)
    if code not in (200, 202, 204):
        tok = None
        _log("token-rotate", e, step="revoke", result="failed", kind=kind, note="credentials/revoke HTTP %d" % code)
        return False, "revoke", {"result": p["result"], "kind": kind,
                                 "reason": "credentials/revoke answered HTTP %d; nothing minted" % code}
    dead = False
    for _ in range(int(_env_float("FLEET_AUTH_REVOKE_WAIT", 10))):  # GitHub revokes within seconds, not at once
        if _get(e, "/user", tok)[0] == 401:
            dead = True
            break
        time.sleep(1)
    if not dead:
        tok = None
        _log("token-rotate", e, step="revoke", result="failed", kind=kind, note="old token still answers after revoke")
        return False, "revoke", {"result": "alive", "kind": kind,
                                 "reason": "the old token still answers after the revoke; nothing minted"}
    _log("token-rotate", e, step="revoke", result="ok", kind=kind,
         note="whole grant revoked" if kind != "pat" else "old token revoked")
    ok, step, r = restore(e, "restore", ask_id=ask_id, baseline=known)
    new = _read_token(e)
    if ok and new == tok:
        ok, r = False, dict(r, reason="the token gh holds is still the revoked one")
    tok = new = None
    _log("token-rotate", e, step=step, result="ok" if ok else "failed", note=r.get("reason") or r.get("expires"))
    return ok, step, r


def keys_watched():
    return os.environ.get("FLEET_AUTH_KEYS", "1") != "0"


def _keys_before(e, p, event):
    """Before a step that may replace the OAuth grant behind the token: list the keys a revoke of that grant deletes
    with it, log them as a warning, keep their ids. A dead token can't list, so the ids from the last listing (renew,
    doctor) are the baseline. Returns the baseline id set."""
    if not keys_watched():
        return set()
    k = keys_at_risk(e) if p["result"] == "alive" else None
    if k is not None:
        _save_state(e, keys=sorted(baseline_ids(e, k)), keysAt=A.now_iso())
        _log("token-keys", e, step="before", result="listed",
             note="revoking the grant behind this token also deletes the keys made through it; %s" % keys_summary(k))
        return set(read_state().get(_key(e), {}).get("keys") or [])
    return set((read_state().get(_key(e)) or {}).get("keys") or [])


def _keys_after(e, known, step, mode):
    """After a step brought the token back: list again, and flag every baseline key that is gone (a deploy key that
    died with a revoked grant breaks the workflow holding its secret). Opens one DECIDE call for lost keys."""
    if not keys_watched():
        return []
    k = keys_at_risk(e)
    if k is None:
        return []
    _save_state(e, keys=sorted(baseline_ids(e, k)), keysAt=A.now_iso())
    blind = _blind(k)  # a list that did not answer lost nothing
    lost = sorted(x for x in known - key_ids(k) if x.split(":", 1)[0] not in blind)
    if not lost:
        return []
    _log("token-keys", e, step=step, result="lost", note="gone after the %s: %s" % (mode, ", ".join(lost)))
    q = A._clean("question", "AUTH: %d key(s) for %s on %s are gone after the token %s (%s). Re-add them (a deploy "
                 "key also needs its *DEPLOY_KEY* secret updated; add them in the GitHub web session, not through gh: those survive a "
                 "grant revoke)?" % (len(lost), e["owner"], e["host"], mode,
                                                                       ", ".join(lost)), 400)
    head = q.split(" are gone ")[0]
    if not any(d.get("status") == "open" and str(d.get("question") or "").startswith(head) for d in A.mesh.decisions()):
        A.mesh.t_decision_open({"question": q, "from": A.me(), "options": [
            "I'll re-add the keys in the GitHub web session and update their secrets", "Leave them gone"]})
    return lost


def row_what(e):
    return "git-host token for %s on %s" % (e["owner"], e["host"])


# ---------------------------------------------------------------- renew watch, doctor

def _ask_open(e):
    tag = row_what(e)
    return any(tag in str(r.get("what") or "") for r in A.open_asks())


def renew(events=False):
    """[(entry, check, action)]: renew what is due as AUTH or the human; any other role files one ask per token."""
    es, _ = entries()
    out = []
    for e in es:
        p = check(e)
        if not due(e, p):
            out.append((e, p, "ok"))
            continue
        why = p["result"] if p["result"] != "alive" else "expires in %sd" % p["days"]
        if events:
            out.append((e, p, "event"))
        elif A.role() in A.SIGNIN_ROLES:
            ok, step, r = restore(e, "renew" if p["result"] == "alive" else "restore")
            out.append((e, r, "%s via %s" % ("renewed" if ok else "not renewed", step)))
        elif _ask_open(e):
            out.append((e, p, "ask already open"))
        else:
            row, _ = A.ask("renew %s (%s): fleet auth restore git-host --host %s --owner %s" % (
                row_what(e), why, e["host"], e["owner"]), "the renew watch found it")
            out.append((e, p, "asked AUTH %s" % row["id"]))
    return out


def event_line(e, p):
    typ = "auth.token-%s" % ("expiring" if p["result"] == "alive" else p["result"])
    return json.dumps({"at": A.now_iso(), "type": typ, "ref": _key(e), "kind": "ask",
                       "title": "%s is %s" % (row_what(e), p["result"] if p["result"] != "alive" else
                                               "expiring in %sd" % p["days"]),
                       "fields": {"host": e["host"], "owner": e["owner"], "result": p["result"],
                                  "expires": p.get("expires") or ""}}, sort_keys=True)


def doctor(keys=True):
    """(rc, rows, extra, src): one row per configured token, plus gh accounts gh itself fails to log in. With keys,
    each live token's repos are checked for a *DEPLOY_KEY* Actions secret with no matching deploy key."""
    keys = keys and keys_watched()
    es, src = entries()
    rows = []
    for e in es:
        p = check(e)
        flag = {"alive": "OK", "dead": "DEAD", "missing": "MISSING", "wrong-account": "WRONG-ACCOUNT",
                "unknown": "UNKNOWN"}[p["result"]]
        if p["result"] == "alive" and p.get("days") is not None and p["days"] <= e["renewDays"]:
            flag = "SOON"
        row = {"host": e["host"], "owner": e["owner"], "flag": flag, "result": p["result"],
               "login": p.get("login") or "", "expires": p.get("expires") or "", "days": p.get("days"),
               "renewDays": e["renewDays"], "reason": p.get("reason") or "",
               "steps": [k for k in ("browser", "injector") if e.get(k)], "deployKeys": []}
        if keys and p["result"] == "alive":
            k = keys_at_risk(e)
            if k is not None:  # also the baseline a later restore compares against
                _save_state(e, keys=sorted(baseline_ids(e, k)), keysAt=A.now_iso())
                row["deployKeys"] = k["secrets"]
            for d in row["deployKeys"]:
                if d["match"] is None:
                    _log("token-keys", e, step="doctor", result="no-deploy-key",
                         note="%s holds Actions secret %s but no deploy key titled like it (keys: %s)" % (
                             d["repo"], d["secret"], ", ".join("%s %s" % (k["id"], k["title"]) for k in d["keys"])
                             or "none"))
        rows.append(row)
    known = set((e["host"], e["owner"].lower()) for e in es)
    extra = [a for a in gh_accounts() if a["state"] and a["state"] != "success"
             and (a["host"], a["login"].lower()) not in known]
    rc = 1 if (any(r["result"] in BAD for r in rows) or extra
               or any(d["match"] is None for r in rows for d in r["deployKeys"])) else 0
    return rc, rows, extra, src
