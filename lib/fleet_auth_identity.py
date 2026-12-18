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
            response's JSON field), {selector} reads the account menu's text. The kit opens and clicks nothing.
            The tabs (#921): page and hidden targets (a tab cdp-toolkit opened hidden is type "other", and may be
            only in Target.getTargets), the tab `fleet auth tab` linked to the sign-in first, then hidden, then
            visible ones; a tab that does not answer a trivial read within 1.5 s is skipped, one whose read gives
            nothing gives way to the next, and the whole read keeps inside $FLEET_AUTH_WHOAMI_SECS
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
import base64
import json
import os
import re
import socket
import struct
import subprocess
import time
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


PROBE_SECS = 1.5  # a tab must answer a trivial evaluate this fast, or it is skipped (#921)
LIST_SECS = 3.0  # each listing read: /json/list, /json/version, Target.getTargets
TAB_TYPES = ("page", "other")  # "other": a tab cdp-toolkit opened hidden (CDP_HIDDEN_TABS)
HEX = set("0123456789ABCDEFabcdef")


class _Deadline(object):
    def __init__(self, secs):
        self.at = time.monotonic() + secs

    def left(self, cap=None):
        v = self.at - time.monotonic()
        if cap is not None:
            v = min(v, cap)
        if v <= 0:
            raise socket.timeout("timed out")
        return v


class _Ws(object):
    """Just enough RFC 6455 for CDP: one connection, JSON calls by id, every wait bounded by a _Deadline."""

    def __init__(self, ws_url, dl):
        u = urllib.parse.urlsplit(ws_url)
        self.s = socket.create_connection((u.hostname, u.port or 80), timeout=dl.left())
        self.n = 0
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                            % (u.path + ("?" + u.query if u.query else ""), u.netloc, key)).encode())
            head = b""
            while b"\r\n\r\n" not in head:
                self.s.settimeout(dl.left())
                c = self.s.recv(1)
                if not c:
                    raise OSError("websocket closed during handshake")
                head += c
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                raise OSError("websocket refused")
        except BaseException:
            self.s.close()
            raise

    def close(self):
        self.s.close()

    def _recv(self, n, dl):
        b = b""
        while len(b) < n:
            self.s.settimeout(dl.left())
            c = self.s.recv(n - len(b))
            if not c:
                raise OSError("websocket closed")
            b += c
        return b

    def call(self, method, params, dl):
        self.n += 1
        mid = self.n
        data = json.dumps({"id": mid, "method": method, "params": params}).encode()
        n = len(data)
        if n < 126:
            hdr = bytes([0x81, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.s.settimeout(dl.left())
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        msg = b""
        while True:
            b0, b1 = self._recv(2, dl)
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recv(2, dl))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv(8, dl))[0]
            m = self._recv(4, dl) if b1 & 0x80 else None
            payload = self._recv(ln, dl)
            if m:
                payload = bytes(b ^ m[i % 4] for i, b in enumerate(payload))
            if b0 & 0x0F == 8:
                raise OSError("websocket closed by the browser")
            if b0 & 0x0F in (9, 10):
                continue
            msg += payload
            if b0 & 0x80:
                r = json.loads(msg.decode("utf-8", "replace"))
                msg = b""
                if r.get("id") == mid:
                    if r.get("error"):
                        raise OSError("CDP error on %s" % method)
                    return r.get("result") or {}

    def evaluate(self, expr, dl):
        res = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, dl)
        if res.get("exceptionDetails"):
            raise OSError("the page threw")
        return (res.get("result") or {}).get("value")


def _site_tabs(base, want, dl):
    """[(target id, type, ws url)] of the page and hidden ("other") targets on want's host and port: /json/list plus
    one Target.getTargets over the browser websocket (no attach, nothing else called there), since a hidden tab may be
    missing from /json/list. Raises Unknown when neither listing answers."""
    found, errs = {}, []

    def on_site(url):
        o = _origin(url or "")
        return o[1] and o[1:] == want[1:]
    try:
        with urllib.request.urlopen(base + "/json/list", timeout=dl.left(LIST_SECS)) as r:
            listing = json.loads(r.read().decode("utf-8", "replace"))
        for t in listing if isinstance(listing, list) else []:
            tid = t.get("id") if isinstance(t, dict) else ""
            if tid and t.get("type") in TAB_TYPES and t.get("webSocketDebuggerUrl") and on_site(t.get("url")):
                found.setdefault(tid, (tid, t["type"], t["webSocketDebuggerUrl"]))
    except (OSError, ValueError) as ex:
        errs.append(type(ex).__name__)
    ws = None
    try:
        with urllib.request.urlopen(base + "/json/version", timeout=dl.left(LIST_SECS)) as r:
            bws = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("webSocketDebuggerUrl")
        if not bws:
            raise OSError("no browser websocket")
        sub = _Deadline(dl.left(LIST_SECS))
        ws = _Ws(bws, sub)
        netloc = urllib.parse.urlsplit(base).netloc
        for t in ws.call("Target.getTargets", {}, sub).get("targetInfos") or []:
            tid = str(t.get("targetId") or "")
            if tid and set(tid) <= HEX and t.get("type") in TAB_TYPES and on_site(t.get("url")):
                found.setdefault(tid, (tid, t["type"], "ws://%s/devtools/page/%s" % (netloc, tid)))
    except (OSError, ValueError, AttributeError) as ex:
        errs.append(type(ex).__name__)
    finally:
        if ws:
            ws.close()
    if len(errs) == 2:
        raise Unknown("no CDP browser at %s (%s)" % (base, errs[0]))
    return list(found.values())


def _web(site, w, base="", tab=""):
    """Read the identity in a tab of the CDP browser already on the site. Nothing is opened, clicked or navigated.
    The tabs (#921): page and hidden ("other") targets from /json/list and Target.getTargets; the tab `fleet auth tab`
    linked to the sign-in first, then hidden tabs, then visible ones. A tab must answer a trivial evaluate within
    PROBE_SECS or it is skipped, a tab whose read gives nothing gives way to the next, and the whole read keeps inside
    whoami_secs(). The first tab that answers wins; none answering is Unknown, never a pass."""
    want = _origin(w.get("url") or site)
    b = cdp_base(base)
    dl = _Deadline(whoami_secs())
    tabs = _site_tabs(b, want, dl)
    if not tabs:
        raise Unknown("no open tab on %s in the CDP browser" % want[1])
    tabs.sort(key=lambda t: (0 if tab and t[0] == tab else 1, 0 if t[1] == "other" else 1))
    if w.get("url"):
        expr = ("(function(){try{var x=new XMLHttpRequest();x.open('GET',%s,false);x.withCredentials=true;x.send();"
                "return x.status===200?x.responseText:null}catch(e){return null}})()" % json.dumps(w["url"]))
    else:
        expr = ("(function(){var e=document.querySelector(%s);return e?(e.textContent||'').trim():null})()"
                % json.dumps(w["selector"]))
    last = "the tab did not answer"
    for _tid, _typ, url in tabs:
        ws = None
        try:
            probe = _Deadline(dl.left(PROBE_SECS))
            ws = _Ws(url, probe)
            ws.evaluate("1", probe)  # any reply is alive; a frozen or dead tab is skipped here, not after the bound
            v = ws.evaluate(expr, _Deadline(dl.left(10)))
        except Exception as ex:  # a websocket that drops, a page that hangs: no answer, never a pass
            last = "the tab did not answer (%s)" % type(ex).__name__
            if dl.at <= time.monotonic():
                break
            continue
        finally:
            if ws:
                ws.close()
        if v is None:
            last = "the %s gave nothing" % ("profile endpoint" if w.get("url") else "account menu")
            continue
        if w.get("url"):
            try:
                v = _field(json.loads(v), w.get("field") or "login")
            except ValueError:
                last = "the profile endpoint did not answer JSON"
                continue
            if v is None:
                last = "the profile endpoint gave nothing"
                continue
        return v
    if len(tabs) > 1:
        last += " (tried %d tabs)" % len(tabs)
    raise Unknown(last)


def handle(v):
    """The logged form of an identity: one line, an email masked to abc***@domain, at most IDENTITY_MAX characters."""
    v = " ".join(str(v or "").split())
    if "@" in v and " " not in v and "." in v.rpartition("@")[2]:
        local, _, dom = v.partition("@")
        v = "%s***@%s" % (local[:3], dom)
    return v[:IDENTITY_MAX]


def whoami(entry, base="", tab=""):
    """The raw identity the site says is signed in, or raises Unknown. tab: the CDP target id `fleet auth tab` linked
    to the sign-in, read first for a web site."""
    w = entry["whoami"]
    if w.get("cmd"):
        v = _run(w["cmd"], w.get("field") or "")
    elif entry["kind"] == "git-host":
        v = _gh(entry["site"])
    else:
        v = _web(entry["site"], w, base, tab)
    v = " ".join(str(v if v is not None else "").split())
    if not v or v.lower() in ("null", "none", "undefined"):
        raise Unknown("whoami for %s gave an empty answer" % entry["site"])
    if A.is_secret(v):
        raise Unknown("whoami for %s answered something shaped like a secret; not logged" % entry["site"])
    return v


def check(site="", what="", flow="", base="", tab=""):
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
    got = whoami(e, base, tab)
    ok = got.strip().lower() in [x.lower() for x in e["expect"]]
    out = {"site": e["site"], "identityMatch": "match" if ok else "mismatch", "identity": handle(got)}
    if not ok:
        out["expected"] = ", ".join(handle(x) for x in e["expect"])
    return out
