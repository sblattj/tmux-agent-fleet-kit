#!/usr/bin/env python3
"""fleet calendar add (issue #650): write one event to one calendar on Microsoft Graph or Google Calendar.

  fleet calendar add (--calendar NAME | --provider graph|google --calendar-id ID --token REF)
                     --start T --end T [--tz ZONE] --title TEXT [--private] [--dry-run] [--json]
  fleet calendar list [--json]      the named calendars in calendars.json (name, provider, id; never the token)

The read path (`fleet inbox calendar`, #596) stays read-only and times-only; this is a separate write path.

  calendars.json  $FLEET_CALENDARS_CONFIG, else <config dir>/calendars.json:
                  {"calendars": {"NAME": {"provider": "graph"|"google", "id": "default"|"primary"|ID, "token": REF}}}
  REF             a credential reference, never a literal: env:NAME, keychain:SERVICE or cmd:COMMAND (the same form
                  watch.json and the probe take). It must give an OAuth access token with the write scope:
                  graph Calendars.ReadWrite, google https://www.googleapis.com/auth/calendar.events.
  T               ISO time. With no offset it is wall time in --tz (an IANA zone; required then).

Steps: list the window [start, end] and skip when an event that is not cancelled has the same title and the same
start and end instants (exit 0, `skipped`); an event that is not cancelled and whose times cannot be read
fails closed (exit 1, nothing written); else write it (shown as busy, no attendees, Google sends no updates;
--private sets Graph sensitivity private and Google visibility private), then read it back by id and fail when it
is missing or its title or times differ. --dry-run lists the window and prints what it would write; it sends no
write. Nothing is written to fleet state; the title is printed only to the caller.

Exit: 0 added, skipped or dry run; 1 a provider error or a read-back miss; 2 usage or config; 3 the token was
refused (401/403) or did not resolve: the line names the scope, and the lane hands it to AUTH with
`fleet auth ask --what "..."`. The kit never starts a sign-in.
Endpoints: FLEET_CALENDAR_GRAPH_API (default https://graph.microsoft.com/v1.0) and FLEET_CALENDAR_GOOGLE_API
(default https://www.googleapis.com/calendar/v3); https, or http to a loopback host (tests).
"""
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PROVIDERS = ("graph", "google")
SCOPES = {"graph": "Calendars.ReadWrite", "google": "https://www.googleapis.com/auth/calendar.events"}
DEFAULT_API = {"graph": "https://graph.microsoft.com/v1.0", "google": "https://www.googleapis.com/calendar/v3"}
API_ENV = {"graph": "FLEET_CALENDAR_GRAPH_API", "google": "FLEET_CALENDAR_GOOGLE_API"}
MAX_PAGES = 20
TIMEOUT = 30


class Usage(Exception):
    pass


class AuthNeeded(Exception):
    pass


class ProviderError(Exception):
    pass


# ---------------------------------------------------------------- config and token

def config_path():
    if os.environ.get("FLEET_CALENDARS_CONFIG"):
        return os.environ["FLEET_CALENDARS_CONFIG"]
    import fleet_roles
    return os.path.join(fleet_roles.config_dir(), "calendars.json")


def load_calendars():
    path = config_path()
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Usage("calendars.json is unreadable: %s" % type(e).__name__)
    cals = doc.get("calendars") if isinstance(doc, dict) else None
    if not isinstance(cals, dict):
        raise Usage("calendars.json needs a \"calendars\" object")
    out = {}
    for name, c in cals.items():
        if not isinstance(c, dict):
            raise Usage("calendars.%s must be an object" % name)
        out[name] = check_calendar(c.get("provider"), c.get("id"), c.get("token"), "calendars.%s" % name)
    return out


def check_calendar(provider, cal_id, token, where):
    import fleet_watch_contract as W
    if provider not in PROVIDERS:
        raise Usage("%s: provider must be graph or google" % where)
    if not isinstance(cal_id, str) or not cal_id.strip():
        raise Usage("%s: no calendar id" % where)
    if not W.is_credential_ref(token):
        # never echo the value: it may be the token itself
        raise Usage("%s: token must be a credential reference (env:, keychain: or cmd:), not a literal" % where)
    return {"provider": provider, "id": cal_id.strip(), "token": token}


def resolve_token(ref):
    """The access token a reference gives. Neither the command nor its output reaches an error message."""
    import fleet_watch_contract as W
    scheme, arg = W.parse_ref(ref)
    if scheme == "env":
        v = os.environ.get(arg, "")
    else:
        argv = ["security", "find-generic-password", "-s", arg, "-w"] if scheme == "keychain" else arg
        try:
            p = subprocess.run(argv, shell=scheme == "cmd", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, universal_newlines=True, timeout=30)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise AuthNeeded("the %s token reference did not resolve" % scheme) from None
        v = p.stdout if p.returncode == 0 else ""
    v = (v or "").strip()
    if not v:
        raise AuthNeeded("the %s token reference gave no token" % scheme)
    if not re.fullmatch(r"[\x21-\x7e]+", v):
        raise AuthNeeded("the %s token reference gave more than one token" % scheme)
    return v


# ---------------------------------------------------------------- time

def parse_instant(v, tz, flag):
    if not isinstance(v, str) or not v.strip():
        raise Usage("%s needs a time" % flag)
    s = v.strip()
    try:
        d = datetime.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
    except ValueError:
        raise Usage("%s %s is not an ISO time" % (flag, s))
    if d.tzinfo is None:
        if not tz:
            raise Usage("%s has no offset: give --tz ZONE (an IANA name)" % flag)
        try:
            from zoneinfo import ZoneInfo
            d = d.replace(tzinfo=ZoneInfo(tz))
        except Exception:
            raise Usage("--tz %s is not a known zone" % tz)
    return d.timestamp()


def utc(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc)


def iso_z(t):
    return utc(t).strftime("%Y-%m-%dT%H:%M:%SZ")


_FRACTION = re.compile(r"(\.\d+)")


def read_instant(v, tz=None):
    """Epoch seconds for a provider's time: Graph's 2030-01-01T10:00:00.0000000 with a timeZone, Google's RFC 3339.
    None when it cannot be read."""
    if not isinstance(v, str) or not v.strip():
        return None
    s = _FRACTION.sub("", v.strip(), count=1)  # Python 3.9 reads at most 6 fraction digits; whole seconds suffice
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        if tz in (None, "", "UTC", "Etc/UTC", "GMT"):
            d = d.replace(tzinfo=datetime.timezone.utc)
        else:
            try:
                from zoneinfo import ZoneInfo
                d = d.replace(tzinfo=ZoneInfo(tz))
            except Exception:
                return None
    return d.timestamp()


# ---------------------------------------------------------------- http

def api_base(provider):
    b = (os.environ.get(API_ENV[provider]) or DEFAULT_API[provider]).rstrip("/")
    u = urllib.parse.urlparse(b)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        return b
    raise Usage("%s must be https (or loopback http)" % API_ENV[provider])


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc:
            return None  # never hand the bearer token to another host
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(provider, token, method, url, body=None, headers=None):
    h = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    opener = urllib.request.build_opener(_SameHostRedirects)
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AuthNeeded("%s refused the token (HTTP %d)" % (provider, e.code)) from None
        if e.code == 404 and method == "GET":
            return None
        raise ProviderError("%s %s answered HTTP %d" % (provider, method, e.code)) from None
    except (urllib.error.URLError, OSError) as e:
        raise ProviderError("%s %s failed: %s" % (provider, method, type(e).__name__)) from None
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ProviderError("%s %s printed no JSON" % (provider, method)) from None


# ---------------------------------------------------------------- providers

def _q(s):
    return urllib.parse.quote(s, safe="")


class Graph:
    name = "graph"
    PREFER = {"Prefer": 'outlook.timezone="UTC"'}

    def __init__(self, cal_id, token):
        self.base, self.cal_id, self.token = api_base("graph"), cal_id, token

    def _cal(self):
        return self.base + ("/me/calendar" if self.cal_id == "default" else "/me/calendars/" + _q(self.cal_id))

    @staticmethod
    def event_of(ev):
        def t(k):
            v = ev.get(k) or {}
            return read_instant(v.get("dateTime"), v.get("timeZone"))
        return {"id": ev.get("id"), "title": ev.get("subject"), "start": t("start"), "end": t("end"),
                "cancelled": ev.get("isCancelled") is True, "private": ev.get("sensitivity") == "private"}

    def window(self, start, end):
        url = self._cal() + "/calendarView?" + urllib.parse.urlencode({
            "startDateTime": iso_z(start), "endDateTime": iso_z(end),
            "$select": "id,subject,start,end,isCancelled,sensitivity", "$top": "100"})
        out = []
        for _ in range(MAX_PAGES):
            doc = request("graph", self.token, "GET", url, headers=self.PREFER)
            if doc is None:
                raise ProviderError("graph has no calendar with that id")
            out += [self.event_of(e) for e in doc.get("value") or [] if isinstance(e, dict)]
            url = doc.get("@odata.nextLink")
            if not url:
                return out
            if urllib.parse.urlparse(url).netloc != urllib.parse.urlparse(self.base).netloc:
                raise ProviderError("graph paged to another host")
        raise ProviderError("graph window has more than %d pages" % MAX_PAGES)

    def body(self, title, start, end, private):
        b = {"subject": title,
             "start": {"dateTime": utc(start).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
             "end": {"dateTime": utc(end).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
             "showAs": "busy", "isReminderOn": False, "attendees": []}
        if private:
            b["sensitivity"] = "private"
        return b

    def insert(self, body):
        return self.event_of(request("graph", self.token, "POST", self._cal() + "/events", body) or {})

    def get(self, ev_id):
        doc = request("graph", self.token, "GET", self.base + "/me/events/" + _q(ev_id), headers=self.PREFER)
        return None if doc is None else self.event_of(doc)


class Google:
    name = "google"

    def __init__(self, cal_id, token):
        self.base, self.cal_id, self.token = api_base("google"), cal_id, token

    def _cal(self):
        return self.base + "/calendars/" + _q(self.cal_id)

    @staticmethod
    def event_of(ev):
        def t(k):
            v = ev.get(k) or {}
            return read_instant(v.get("dateTime") or v.get("date"), v.get("timeZone"))
        return {"id": ev.get("id"), "title": ev.get("summary"), "start": t("start"), "end": t("end"),
                "cancelled": ev.get("status") == "cancelled", "private": ev.get("visibility") == "private"}

    def window(self, start, end):
        params = {"timeMin": iso_z(start), "timeMax": iso_z(end), "singleEvents": "true", "maxResults": "250"}
        out = []
        for _ in range(MAX_PAGES):
            doc = request("google", self.token, "GET", self._cal() + "/events?" + urllib.parse.urlencode(params))
            if doc is None:
                raise ProviderError("google has no calendar with that id")
            out += [self.event_of(e) for e in doc.get("items") or [] if isinstance(e, dict)]
            if not doc.get("nextPageToken"):
                return out
            params["pageToken"] = doc["nextPageToken"]
        raise ProviderError("google window has more than %d pages" % MAX_PAGES)

    def body(self, title, start, end, private):
        b = {"summary": title, "start": {"dateTime": iso_z(start)}, "end": {"dateTime": iso_z(end)},
             "transparency": "opaque", "reminders": {"useDefault": False}}
        if private:
            b["visibility"] = "private"
        return b

    def insert(self, body):
        return self.event_of(request("google", self.token, "POST", self._cal() + "/events?sendUpdates=none", body)
                             or {})

    def get(self, ev_id):
        doc = request("google", self.token, "GET", self._cal() + "/events/" + _q(ev_id))
        return None if doc is None else self.event_of(doc)


def provider_for(provider, cal_id, token):
    return (Graph if provider == "graph" else Google)(cal_id, token)


def same(ev, title, start, end):
    return (not ev["cancelled"] and ev["title"] == title and ev["start"] is not None and ev["end"] is not None
            and abs(ev["start"] - start) < 1 and abs(ev["end"] - end) < 1)


# ---------------------------------------------------------------- add

def parse_add(argv):
    a = {"calendar": None, "provider": None, "calendar_id": None, "token": None, "start": None, "end": None,
         "tz": None, "title": None, "private": False, "dry_run": False, "json": False}
    flags = {"--calendar": "calendar", "--provider": "provider", "--calendar-id": "calendar_id", "--token": "token",
             "--start": "start", "--end": "end", "--tz": "tz", "--title": "title"}
    bools = {"--private": "private", "--dry-run": "dry_run", "--json": "json"}
    i = 0
    while i < len(argv):
        k = argv[i]
        if k in bools:
            a[bools[k]] = True
            i += 1
        elif k in flags and i + 1 < len(argv):
            a[flags[k]] = argv[i + 1]
            i += 2
        else:
            raise Usage("unknown or incomplete argument %s" % k)
    if a["calendar"] and (a["provider"] or a["calendar_id"] or a["token"]):
        raise Usage("give --calendar NAME or --provider/--calendar-id/--token, not both")
    if not a["title"] or not a["title"].strip():
        raise Usage("--title is required")
    if len(a["title"]) > 255 or re.search(r"[\x00-\x1f]", a["title"]):
        raise Usage("--title must be one line of at most 255 characters")
    return a


def target(a):
    if a["calendar"]:
        cals = load_calendars()
        if a["calendar"] not in cals:
            raise Usage("no calendar named %s in calendars.json" % a["calendar"])
        return a["calendar"], cals[a["calendar"]]
    if not (a["provider"] and a["calendar_id"] and a["token"]):
        raise Usage("give --calendar NAME, or all of --provider, --calendar-id and --token")
    return a["calendar_id"], check_calendar(a["provider"], a["calendar_id"], a["token"], "arguments")


def emit(a, out, text):
    print(json.dumps(out) if a["json"] else text)


def cmd_add(argv):
    a = parse_add(argv)
    start, end = parse_instant(a["start"], a["tz"], "--start"), parse_instant(a["end"], a["tz"], "--end")
    if end <= start:
        raise Usage("--end must be after --start")
    label, cal = target(a)
    base = {"calendar": label, "provider": cal["provider"], "start": iso_z(start), "end": iso_z(end),
            "private": a["private"]}
    try:
        token = resolve_token(cal["token"])
        p = provider_for(cal["provider"], cal["id"], token)
        win = p.window(start, end)
        live = [e for e in win if not e["cancelled"]]
        unreadable = [e for e in live if e["start"] is None or e["end"] is None]
        seen = {"events": len(win), "notCancelled": len(live), "unreadable": len(unreadable)}
        base["window"] = seen
        if unreadable:
            # fail closed: a duplicate it cannot read would be written again on every run
            raise ProviderError("%d event(s) in the window have times it cannot read; wrote nothing"
                                % len(unreadable))
        existing = [e for e in live if same(e, a["title"], start, end)]
        if existing:
            out = dict(base, result="skipped", id=existing[0]["id"], why="an event with this title and times is there")
            emit(a, out, "calendar add: skipped %s %s-%s on %s: already there (id %s)"
                 % (cal["provider"], out["start"], out["end"], label, existing[0]["id"]))
            return 0
        body = p.body(a["title"], start, end, a["private"])
        if a["dry_run"]:
            emit(a, dict(base, result="dry-run", body=body),
                 "calendar add: dry run, window has %d event(s), none the same; would write to %s %s: %s"
                 % (seen["notCancelled"], cal["provider"], label, json.dumps(body)))
            return 0
        made = p.insert(body)
        if not made.get("id"):
            raise ProviderError("%s wrote no event id" % cal["provider"])
        back = p.get(made["id"])
        if back is None or not same(back, a["title"], start, end) or back["private"] != a["private"]:
            emit(a, dict(base, result="failed", id=made["id"], why="read-back did not match"),
                 "calendar add: FAILED %s %s: event %s %s on read-back"
                 % (cal["provider"], label, made["id"], "is missing" if back is None else "does not match"))
            return 1
        emit(a, dict(base, result="added", id=made["id"], readBack=True),
             "calendar add: added %s%s-%s on %s %s (id %s), read back"
             % ("private " if a["private"] else "", base["start"], base["end"], cal["provider"], label, made["id"]))
        return 0
    except AuthNeeded as e:
        scope = SCOPES[cal["provider"]]
        what = "calendar %s (%s) needs a token with scope %s" % (label, cal["provider"], scope)
        emit(a, dict(base, result="auth", why=str(e), scope=scope, authAsk=what),
             "calendar add: %s; scope %s. Hand it to AUTH: fleet auth ask --what \"%s\"" % (e, scope, what))
        return 3
    except ProviderError as e:
        emit(a, dict(base, result="failed", why=str(e)), "calendar add: FAILED %s" % e)
        return 1


def cmd_list(argv):
    if argv not in ([], ["--json"]):
        raise Usage("fleet calendar list [--json]")
    cals = load_calendars()
    rows = [{"name": n, "provider": c["provider"], "id": c["id"]} for n, c in sorted(cals.items())]
    if argv:
        print(json.dumps(rows))
    else:
        for r in rows:
            print("%s\t%s\t%s" % (r["name"], r["provider"], r["id"]))
        if not rows:
            print("no calendars in %s" % config_path())
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip(), file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    verb, rest = argv[0], argv[1:]
    try:
        if verb == "add":
            return cmd_add(rest)
        if verb == "list":
            return cmd_list(rest)
    except Usage as e:
        print("fleet calendar %s: %s" % (verb, e), file=sys.stderr)
        return 2
    print("fleet calendar: unknown verb %s (add|list)" % verb, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
