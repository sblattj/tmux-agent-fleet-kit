"""fleet auth: whose account a sign-in landed on, checked before `fleet auth end --result ok` reports ok (#714).

A sign-in with a saved login that belonged to another person was once reported ok, because nothing between the
sign-in and `end` read whose account was signed in. Now `end --result ok` runs a whoami for the sign-in's site and
compares it with the expected account from the fleet's private map, before anything is logged or told:

  match       the ended row is ok and carries identity, identityMatch "match" and site
  mismatch    "signed in as the wrong account": the ended row's result is wrong-account (identityMatch "mismatch",
              identity, expected), the sign-in's verdict is wrong-account, the slot is freed, the asking lane is told
              not to use the session, and `fleet auth end` exits 4
  unverified  no expected account is configured for the site (or no site is named): the row is ok with
              identityMatch "unverified" and a plain reason; the output and the lane's message say "ok-unverified"
  unknown     the site is configured but its whoami gave no answer (timeout, non-zero exit, empty, a value shaped
              like a secret): `end` is refused and nothing is logged; run it again, or end the sign-in as failed

The map is private state, never in the repo: $FLEET_STATE/auth/identities.json ($FLEET_AUTH_IDENTITIES overrides the
path), written by the human. Generic example:

  {"sites": [
    {"site": "github.com", "kind": "git-host", "expect": "example-user"},
    {"site": "tracker.example.com", "kind": "web", "expect": "example-user",
     "whoami": {"url": "https://tracker.example.com/api/me", "field": "login"}},
    {"site": "wiki.example.com", "kind": "web", "expect": "example-user",
     "whoami": {"selector": "[data-testid=account-handle]"}},
    {"site": "cloud-cli", "kind": "cli", "expect": ["example-user", "example-user@example.com"],
     "whoami": {"cmd": ["examplecli", "whoami", "--json"], "field": "user.name"}}
  ]}

The whoami per kind:
  git-host  `gh api user --hostname SITE --jq .login` (the active account gh signed in; $FLEET_AUTH_GH names gh)
  web       in the CDP browser ($FLEET_AUTH_CDP_BASE, else $CDP_BASE, else http://127.0.0.1:9222), in a tab already on
            the site: {url, field} reads a profile endpoint with the tab's own session (same-origin request, the
            response's JSON field), {selector} reads the account menu's text. The kit opens and clicks nothing
  cli       {cmd: argv, field?}: the CLI's own whoami; the first output line, or a JSON field when field is set
Any kind takes {cmd, field?} instead, e.g. the human's own helper that reads an account menu. A cmd runs with no
shell, for at most $FLEET_AUTH_WHOAMI_SECS seconds (default 20).

Which site: `fleet auth begin --site S` (kept on the started row), `fleet auth end --site S`, else the configured
site whose whole name appears in the sign-in's --what (the longest one; "git" never matches "github.com"). The kit's
own sign-ins that verify the account themselves (`fleet auth restore git-host`, `fleet auth claude-login`) pass what
they checked instead of a second read; `fleet auth mcp-login` logs unverified (it checks the browser account before
consent, not the grant after it).

Limits: a git-host read is gh's active account, which a fresh gh sign-in switches to the account it just signed in;
with several owners on one host, the site's expect names the owner this sign-in is for. A web {url} or {selector}
read uses a tab of the CDP browser, but a `--flow password` sign-in runs in its own throwaway profile, so its check is
unverified unless `end --cdp-base URL` names the browser it ran in (a {cmd} whoami is not affected).

What is logged: the site's handle only, an email shortened to its first 3 characters and domain (abc***@example.com),
one line, at most 100 characters. A whoami answer shaped like a token, key or password is never logged: it counts as
no answer."""
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request

A = None  # fleet_auth, bound by bind()
KINDS = ("git-host", "web", "cli")
MATCHES = ("match", "mismatch", "unverified")
WHOAMI_SECS_DEFAULT = 20
IDENTITY_MAX = 100


def bind(mod):
    global A
    A = mod


def config_path():
    return os.environ.get("FLEET_AUTH_IDENTITIES") or os.path.join(A.auth_dir(), "identities.json")


def whoami_secs():
    try:
        return max(1.0, float(os.environ.get("FLEET_AUTH_WHOAMI_SECS") or WHOAMI_SECS_DEFAULT))
    except ValueError:
        return float(WHOAMI_SECS_DEFAULT)


def cdp_base(base=""):
    return (base or os.environ.get("FLEET_AUTH_CDP_BASE") or os.environ.get("CDP_BASE")
            or "http://127.0.0.1:9222").rstrip("/")


class Unknown(Exception):
    """The whoami gave no usable answer."""


# ---------------------------------------------------------------- the map

def sites():
    """[{site, kind, expect: [..], whoami: {..}}] from the private map; [] when there is no map. A malformed map is
    refused: a check that silently reads nothing would pass every sign-in as unverified."""
    p = config_path()
    try:
        with open(p) as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as ex:
        raise A.Refused("%s can't be read: %s" % (p, ex))
    items = data.get("sites") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise A.Refused("%s must be {\"sites\": [{site, kind, expect, whoami?}]}" % p)
    out = []
    for s in items:
        if not isinstance(s, dict) or not str(s.get("site") or "").strip():
            raise A.Refused("%s: every entry needs a site" % p)
        kind = str(s.get("kind") or "web")
        if kind not in KINDS:
            raise A.Refused("%s: site %s has kind %r; one of %s" % (p, s["site"], kind, ", ".join(KINDS)))
        exp = s.get("expect")
        exp = [exp] if isinstance(exp, str) else exp
        exp = [str(x).strip() for x in (exp or []) if str(x).strip()]
        w = s.get("whoami") or {}
        if not isinstance(w, dict):
            raise A.Refused("%s: site %s whoami must be an object ({cmd}, {url, field} or {selector})" % (p, s["site"]))
        if kind != "git-host" and not (w.get("cmd") or w.get("url") or w.get("selector")):
            raise A.Refused("%s: site %s (%s) needs a whoami: {cmd}, {url, field} or {selector}" % (p, s["site"], kind))
        if w.get("cmd") is not None and not (isinstance(w["cmd"], list) and w["cmd"]
                                             and all(isinstance(x, str) for x in w["cmd"])):
            raise A.Refused("%s: site %s whoami.cmd must be a non-empty argv list" % (p, s["site"]))
        out.append({"site": str(s["site"]).strip(), "kind": kind, "expect": exp, "whoami": w})
    return out


def find(site="", what=""):
    """The map entry for site (case-insensitive), else the one whose name appears in what (longest wins); None."""
    ss = sites()
    if site:
        return next((s for s in ss if s["site"].lower() == site.strip().lower()), None)
    w = (what or "").lower()  # a whole name only: site "git" never matches "github.com" or "git-tools"
    hits = [s for s in ss if re.search(r"(?<![\w.-])%s(?![\w-]|\.\w)" % re.escape(s["site"].lower()), w)]
    return max(hits, key=lambda s: len(s["site"])) if hits else None


# ---------------------------------------------------------------- reading whose account it is

def _field(obj, path):
    for k in [x for x in str(path or "").split(".") if x]:
        if isinstance(obj, dict):
            obj = obj.get(k)
        elif isinstance(obj, list) and k.isdigit() and int(k) < len(obj):
            obj = obj[int(k)]
        else:
            return None
    return obj


def _run(argv, field=""):
    env = dict(os.environ)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=whoami_secs(), env=env,
                           stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise Unknown("%s not found" % argv[0])
    except subprocess.TimeoutExpired:
        raise Unknown("%s gave no answer within %ds" % (os.path.basename(argv[0]), whoami_secs()))
    if p.returncode != 0:
        raise Unknown("%s exited %d" % (os.path.basename(argv[0]), p.returncode))
    out = p.stdout.strip()
    if field:
        try:
            out = _field(json.loads(out), field)
        except ValueError:
            raise Unknown("%s output is not JSON (field %s)" % (os.path.basename(argv[0]), field))
    return out


def _gh(site):
    gh = os.environ.get("FLEET_AUTH_GH") or "gh"
    return _run([gh, "api", "user", "--hostname", site, "--jq", ".login"])


def _origin(u):
    s = urllib.parse.urlsplit(u if "://" in u else "https://" + u)
    return (s.scheme, s.hostname or "", s.port)


def _web(site, w, base=""):
    """Read the identity in a tab of the CDP browser already on the site. Nothing is opened, clicked or navigated."""
    import fleet_browse  # page_eval: one Runtime.evaluate over the tab's websocket
    want = _origin(w.get("url") or site)
    try:
        with urllib.request.urlopen(cdp_base(base) + "/json/list", timeout=3) as r:
            tabs = json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as ex:
        raise Unknown("no CDP browser at %s (%s)" % (cdp_base(base), type(ex).__name__))
    tab = next((t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                and _origin(t.get("url") or "")[1:] == want[1:] and _origin(t.get("url") or "")[1]), None)
    if not tab:
        raise Unknown("no open tab on %s in the CDP browser" % want[1])
    if w.get("url"):
        expr = ("(function(){try{var x=new XMLHttpRequest();x.open('GET',%s,false);x.withCredentials=true;x.send();"
                "return x.status===200?x.responseText:null}catch(e){return null}})()" % json.dumps(w["url"]))
    else:
        expr = ("(function(){var e=document.querySelector(%s);return e?(e.textContent||'').trim():null})()"
                % json.dumps(w["selector"]))
    try:
        v = fleet_browse.page_eval(tab["webSocketDebuggerUrl"], expr, timeout=min(whoami_secs(), 10))
    except Exception as ex:  # a websocket that drops, a page that hangs: no answer, never a pass
        raise Unknown("the tab did not answer (%s)" % type(ex).__name__)
    if v is None:
        raise Unknown("the %s gave nothing" % ("profile endpoint" if w.get("url") else "account menu"))
    if w.get("url"):
        try:
            v = _field(json.loads(v), w.get("field") or "login")
        except ValueError:
            raise Unknown("the profile endpoint did not answer JSON")
    return v


def handle(v):
    """The logged form of an identity: one line, an email masked to abc***@domain, at most IDENTITY_MAX characters."""
    v = " ".join(str(v or "").split())
    if "@" in v and " " not in v and "." in v.rpartition("@")[2]:
        local, _, dom = v.partition("@")
        v = "%s***@%s" % (local[:3], dom)
    return v[:IDENTITY_MAX]


def whoami(entry, base=""):
    """The raw identity the site says is signed in, or raises Unknown."""
    w = entry["whoami"]
    if w.get("cmd"):
        v = _run(w["cmd"], w.get("field") or "")
    elif entry["kind"] == "git-host":
        v = _gh(entry["site"])
    else:
        v = _web(entry["site"], w, base)
    v = " ".join(str(v if v is not None else "").split())
    if not v or v.lower() in ("null", "none", "undefined"):
        raise Unknown("whoami for %s gave an empty answer" % entry["site"])
    if A.is_secret(v):
        raise Unknown("whoami for %s answered something shaped like a secret; not logged" % entry["site"])
    return v


def check(site="", what="", flow="", base=""):
    """{site, identityMatch, identity?, expected?, reason?} for a sign-in about to end ok. Raises Unknown when the
    site is configured and its whoami gives no answer. flow is the started row's --flow and base the browser the
    sign-in ran in (end --cdp-base): a password sign-in's own profile is not the CDP browser, so a web read with no
    base would check another session and is unverified instead."""
    e = find(site, what)
    if not e:
        why = ("no expected account configured for site %s in %s" % (site, config_path())) if site else (
            "no site named (fleet auth begin --site S) and none in %s matches the sign-in" % config_path())
        return {"site": site or "", "identityMatch": "unverified", "reason": why}
    if not e["expect"]:
        return {"site": e["site"], "identityMatch": "unverified",
                "reason": "site %s has no expected account in %s" % (e["site"], config_path())}
    if e["kind"] == "web" and not e["whoami"].get("cmd") and flow == "password" and not base:
        return {"site": e["site"], "identityMatch": "unverified",
                "reason": "a password sign-in runs in its own browser profile, so a tab on %s in the CDP browser is "
                          "another session; end --cdp-base URL names the browser it ran in" % e["site"]}
    got = whoami(e, base)
    ok = got.strip().lower() in [x.lower() for x in e["expect"]]
    out = {"site": e["site"], "identityMatch": "match" if ok else "mismatch", "identity": handle(got)}
    if not ok:
        out["expected"] = ", ".join(handle(x) for x in e["expect"])
    return out
