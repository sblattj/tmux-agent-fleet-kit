"""fleet auth AWS SSO session expiry (#385): `fleet auth renew` watches the sessions in the AWS CLI's token cache.

Loaded by lib/fleet_auth.py (bind() hands it that module). Nothing to register: every session file in
~/.aws/sso/cache ($FLEET_AUTH_SSO_CACHE overrides the dir) is read on each run. FLEET_AUTH_SSO=0 turns the watch off.

What counts as a session: a file with an accessToken, a startUrl and an expiresAt. The same dir holds client
registrations (clientId and clientSecret with their own expiresAt, months out) and other tools' tokens (no startUrl);
both are skipped. Of each file only expiresAt is kept, plus which fields exist: the JSON reader drops every other
value, so no token can reach a line, the auth log or a message. A session is named by the first 8 characters of its
file name (a hash), never by its start URL or profile.

Flags (lead time FLEET_AUTH_SSO_LEAD_HOURS, default 2: the tick looks at most hourly, so a shorter one can be missed):
  OK       more than the lead time left
  SOON     inside the lead time: due
  CAPPED   inside the lead time, but the file was written inside it too. A login while the portal session is live only
           lasts until that portal session ends, so this one was renewed already and another login gains nothing. Not
           due; it is due again once it expires, when a login gets a full new session
  EXPIRED  due
  OLD      expired more than FLEET_AUTH_SSO_OLD_DAYS (default 7) ago: nobody uses it, not due
  AUTO     has a refreshToken: the AWS CLI renews it by itself and expiresAt is only the current access token's. The
           cache does not say when that session ends, so it is never due and never warned about
  UNKNOWN  expiresAt can't be read. Not due

`fleet auth renew`: the kit never starts a sign-in. AUTH and the human get a `due` line; any other role files one
`fleet auth ask` per session, expiry and stage (SOON, EXPIRED). The auth log is the memory: a resolved ask is not filed
again for the same expiry, so a sign-in AUTH chose to skip stays skipped. --events prints one line per due session
(auth.sso-expiring, auth.sso-expired) with a stable eid, so a watcher and the tick see each stage of an expiry once.
"""
import datetime
import json
import os
import re

A = None  # lib/fleet_auth.py, set by bind()

LEAD_HOURS_DEFAULT = 2.0
OLD_DAYS_DEFAULT = 7.0
DUE = ("SOON", "EXPIRED")
_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|UTC|\+00:?00)$")  # old CLIs wrote "UTC"


def bind(mod):
    global A
    A = mod


def cache_dir():
    return os.environ.get("FLEET_AUTH_SSO_CACHE") or os.path.join(os.path.expanduser("~"), ".aws", "sso", "cache")


def enabled():
    return os.environ.get("FLEET_AUTH_SSO", "1") != "0"


def _env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _expiry_only(pairs):
    """json object hook: expiresAt keeps its value, every other field only the fact that it is set."""
    return {k: (v if k == "expiresAt" else bool(v)) for k, v in pairs}


def _read(p):
    """(fields, mtime) of a session file, else None: a registration, another tool's token, unreadable or half written."""
    try:
        with open(p) as f:
            d = json.load(f, object_pairs_hook=_expiry_only)
            mtime = os.fstat(f.fileno()).st_mtime
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not (d.get("accessToken") and d.get("startUrl") and "expiresAt" in d):
        return None
    return d, mtime


def _parse(v):
    m = _TIME.match(v) if isinstance(v, str) else None
    try:
        return datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=datetime.timezone.utc) if m else None
    except ValueError:
        return None


def _flag(exp, mtime, auto, now, lead):
    if auto:
        return "AUTO"
    if exp is None:
        return "UNKNOWN"
    left = (exp - now).total_seconds()
    if left <= 0:
        return "OLD" if -left > _env_float("FLEET_AUTH_SSO_OLD_DAYS", OLD_DAYS_DEFAULT) * 86400 else "EXPIRED"
    if left > lead * 3600:
        return "OK"
    return "CAPPED" if exp.timestamp() - mtime <= lead * 3600 else "SOON"


def sessions(now=None):
    """One dict per session file: name, expiresAt, hours (left), leadHours, flag."""
    if not enabled():
        return []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    lead = _env_float("FLEET_AUTH_SSO_LEAD_HOURS", LEAD_HOURS_DEFAULT)
    try:
        files = sorted(f for f in os.listdir(cache_dir()) if f.endswith(".json"))
    except OSError:
        return []
    out = []
    for f in files:
        r = _read(os.path.join(cache_dir(), f))
        if r is None:
            continue
        d, mtime = r
        exp = _parse(d["expiresAt"])
        out.append({"name": re.sub(r"[^A-Za-z0-9_-]", "_", f[:-len(".json")])[:8],
                    "expiresAt": exp.strftime("%Y-%m-%dT%H:%M:%SZ") if exp else "",
                    "hours": round((exp - now).total_seconds() / 3600.0, 1) if exp else None,
                    "leadHours": lead, "flag": _flag(exp, mtime, d.get("refreshToken"), now, lead)})
    return out


def row_what(s):
    return "AWS SSO session '%s'" % s["name"]


def _stage(s):
    return "expired at" if s["flag"] == "EXPIRED" else "expires at"


def _tag(s):
    """Opens every ask, so the log's 300-char cut never drops it: one ask per session, stage and expiry."""
    return "renew %s (%s %s)" % (row_what(s), _stage(s), s["expiresAt"])


def _asked(s, rows):
    """'ask already open' / 'already asked ...' when there is nothing new to ask, else ''."""
    if any(row_what(s) in str(r.get("what") or "") for r in A.open_asks(rows)):
        return "ask already open"
    for r in rows:
        if r.get("event") == "requested" and str(r.get("what") or "").startswith(_tag(s)):
            return "already asked for this expiry (%s)" % r.get("id")
    return ""


NOT_DUE = {"OK": "ok", "AUTO": "not watched, the AWS CLI refreshes it and the cache does not say when the session ends", "OLD": "expired long ago, not watched",
           "UNKNOWN": "expiresAt can't be read, not watched",
           "CAPPED": "renewed already, it ends with the portal session; sign in again after it expires"}


def _hint(s):
    if s["flag"] == "EXPIRED":
        return "a sign-in now gets a full new session"
    return "a sign-in before it expires may only last until the portal session ends; then wait for the expiry"


def renew(events=False):
    """[(session, action)]: ok and the other not-due texts, event, due (AUTH or the human), asked AUTH A<n>, ..."""
    out = []
    for s in sessions():
        if s["flag"] not in DUE:
            out.append((s, NOT_DUE[s["flag"]]))
        elif events:
            out.append((s, "event"))
        elif A.role() in A.SIGNIN_ROLES:
            out.append((s, "due, %s" % _hint(s)))
        else:
            # checked under the log's lock, so runs at the same time file one ask between them
            row, res = A.ask("%s: %s" % (_tag(s), _hint(s)), "the renew watch found it",
                             skip=lambda rows, s=s: _asked(s, rows))
            out.append((s, "asked AUTH %s" % row["id"] if row else res))
    return out


def _when(s):
    return "expires %s (%sh, lead %sh)" % (s["expiresAt"], s["hours"], s["leadHours"]) if s["expiresAt"] else "expires ?"


def line(s, action):
    return "aws-sso/%s: %s: %s" % (s["name"], _when(s), action)


def event_line(s):
    typ = "auth.sso-%s" % ("expired" if s["flag"] == "EXPIRED" else "expiring")
    ref = "aws-sso:%s" % s["name"]
    return json.dumps({"at": A.now_iso(), "eid": "%s:%s:%s" % (ref, s["expiresAt"], typ), "type": typ, "ref": ref,
                       "kind": "ask", "title": "%s %s %s" % (row_what(s), _stage(s), s["expiresAt"]),
                       "fields": {"name": s["name"], "expires": s["expiresAt"]}}, sort_keys=True)


def doctor_line(s):
    return "  %s  %s  %s" % (s["flag"], s["name"], _when(s))
