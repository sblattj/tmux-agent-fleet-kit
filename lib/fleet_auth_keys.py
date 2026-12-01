"""fleet auth non-git key expiry (#158): a registry of API keys that expire on a date, watched by `fleet auth renew`.

Loaded by lib/fleet_auth.py (bind() hands it that module) for these verbs:

  fleet auth key set NAME --expires DATE [--lead-days N] [--renew HINT] [--store REF] [--owner LANE] [--note N]
        anyone. Add a key or update one in place (fields not given are kept). DATE is ISO (2027-03-01 or
        2027-03-01T21:18Z). HINT says how the key is renewed (a console, a helper command); REF names where the
        value lives (a keychain item, a secret-store entry); LANE is the lane that owns it. Every field is checked:
        anything shaped like a secret is refused and nothing is written.
  fleet auth key rm NAME
  fleet auth key list [--json]
        anyone. Each key with its expiry, days left, lead time and a flag: OK, SOON (inside its lead time), EXPIRED.
  fleet auth renew
        lists every key after the git-host tokens. A key inside its lead time (leadDays, default
        FLEET_AUTH_KEY_LEAD_DAYS or 14) or past its expiry is due. The kit never renews a key itself: AUTH and the
        human get a `due` line with the hint and the `key set` to run after; any other role files one `fleet auth
        ask` per key while that ask is open. --events prints one WATCH event line per due key (auth.key-expiring,
        auth.key-expired; ref key:NAME), which the roles.toml `wake.auth = "expiry"` tick counts too.

File: $FLEET_STATE/auth/keys.json ($FLEET_AUTH_KEYS overrides the path), a JSON list of
  {name, expiresAt, leadDays?, renew?, store?, owner?, note?, updatedAt?, by?}
Names and dates only: a key's value never goes in it, in the auth log or in a message. An unknown field (say "value")
makes the whole file refused, so a value written by hand is never read or echoed.
"""
import datetime
import json
import os
import re
import tempfile

A = None  # lib/fleet_auth.py, set by bind()

LEAD_DAYS_DEFAULT = 14.0
FIELDS = ("name", "expiresAt", "leadDays", "renew", "store", "owner", "note", "updatedAt", "by")
TEXT_FIELDS = ("renew", "store", "owner", "note")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def bind(mod):
    global A
    A = mod


def path():
    return os.environ.get("FLEET_AUTH_KEYS") or os.path.join(A.auth_dir(), "keys.json")


def lead_default():
    try:
        return float(os.environ.get("FLEET_AUTH_KEY_LEAD_DAYS") or LEAD_DAYS_DEFAULT)
    except ValueError:
        return LEAD_DAYS_DEFAULT


def _name(v):
    v = str(v or "")
    if not _NAME.match(v):
        raise A.Refused("key name %r: letters, digits, '.', '_' and '-' only, 1 to 100 chars" % v[:40])
    return v


def parse_expiry(s):
    """ISO date or datetime -> 'YYYY-MM-DDTHH:MM:SSZ' (UTC). A bare date means 00:00 UTC that day."""
    s = str(s or "").strip()
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            d = datetime.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
        else:
            d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        raise A.Refused("--expires %r is not an ISO date (2027-03-01 or 2027-03-01T21:18Z)" % s[:40])
    return d.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lead(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise A.Refused("leadDays must be a number of days")
    if f < 0:
        raise A.Refused("leadDays must be 0 or more")
    return f


def _check(e, where):
    if not isinstance(e, dict):
        raise A.Refused("%s: each key is a JSON object" % where)
    extra = sorted(set(e) - set(FIELDS))
    if extra:
        raise A.Refused("%s: unknown field(s) %s for key %r; the registry holds names and dates only, never a key's "
                        "value (fields: %s)" % (where, ", ".join(extra), str(e.get("name"))[:40], ", ".join(FIELDS)))
    out = {"name": _name(e.get("name")), "expiresAt": parse_expiry(e.get("expiresAt"))}
    if e.get("leadDays") is not None:
        out["leadDays"] = _lead(e["leadDays"])
    for k in TEXT_FIELDS + ("updatedAt", "by"):
        if e.get(k):
            out[k] = A._clean(k, e[k])
    return out


def entries():
    try:
        with open(path()) as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except ValueError as ex:
        raise A.Refused("%s is not valid JSON: %s" % (path(), ex))
    if not isinstance(data, list):
        raise A.Refused("%s must be a JSON list of {name, expiresAt, ...}" % path())
    return [_check(e, path()) for e in data]


def _write(es):
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".keys.")
    with os.fdopen(fd, "w") as f:
        json.dump(es, f, indent=2)
        f.write("\n")
    os.replace(tmp, p)


def set_key(name, expires, lead=None, renew=None, store=None, owner=None, note=None):
    name = _name(name)
    new = {"name": name, "expiresAt": parse_expiry(expires)}
    if lead is not None:
        new["leadDays"] = _lead(lead)
    for k, v in (("renew", renew), ("store", store), ("owner", owner), ("note", note)):
        if v is not None:
            new[k] = A._clean("--" + k, v)  # refuses anything shaped like a secret
    with A._Locked():
        es = entries()
        old = next((e for e in es if e["name"] == name), None)
        e = dict(old or {}, **new)
        e["updatedAt"], e["by"] = A.now_iso(), A.me()
        e = _check(e, "--")
        es = [x for x in es if x["name"] != name] + [e]
        _write(es)
    return e, old is not None


def rm_key(name):
    name = _name(name)
    with A._Locked():
        es = entries()
        if not any(e["name"] == name for e in es):
            raise A.Refused("no key named %s in %s" % (name, path()))
        _write([e for e in es if e["name"] != name])


def lead_of(e):
    return e["leadDays"] if "leadDays" in e else lead_default()


def status(e, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    exp = datetime.datetime.strptime(e["expiresAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    days = round((exp - now).total_seconds() / 86400.0, 1)
    flag = "EXPIRED" if days <= 0 else ("SOON" if days <= lead_of(e) else "OK")
    return {"name": e["name"], "expiresAt": e["expiresAt"], "days": days, "leadDays": lead_of(e), "flag": flag,
            "renew": e.get("renew") or "", "store": e.get("store") or "", "owner": e.get("owner") or "",
            "note": e.get("note") or ""}


def row_what(e):
    return "API key '%s'" % e["name"]  # quoted: 'speech' never matches 'speech-api' in the open-ask dedup


def _ask_open(e):
    tag = row_what(e) + " "
    return any(tag in str(r.get("what") or "") for r in A.open_asks())


def _after(e):
    return "then fleet auth key set %s --expires <new date>" % e["name"]


def renew(events=False):
    """[(status, action)] for every key: ok, event, due (AUTH or the human), asked AUTH A<n>, ask already open."""
    out = []
    for e in entries():
        s = status(e)
        if s["flag"] == "OK":
            out.append((s, "ok"))
            continue
        why = "expired %sd ago" % abs(s["days"]) if s["flag"] == "EXPIRED" else "expires in %sd" % s["days"]
        hint = s["renew"] or "renew it where it was minted"
        if events:
            out.append((s, "event"))
        elif A.role() in A.SIGNIN_ROLES:
            out.append((s, "due, renew: %s; %s" % (hint, _after(e))))
        elif _ask_open(e):
            out.append((s, "ask already open"))
        else:
            # the auth log cuts `what` at 300 chars: the step that stops the re-asks, the owner and the store go
            # first, the free-text hint last (#176)
            bits = ["renew %s (%s, expiry %s), %s" % (row_what(e), why, s["expiresAt"], _after(e))]
            if s["owner"]:
                bits.append("owner %s" % s["owner"])
            if s["store"]:
                bits.append("stored in %s" % s["store"])
            bits.append("how: %s" % hint)
            row, _ = A.ask("; ".join(bits), "the renew watch found it")
            out.append((s, "asked AUTH %s" % row["id"]))
    return out


def line(s, action):
    return "key/%s: expires %s (%sd, lead %sd): %s" % (s["name"], s["expiresAt"], s["days"], s["leadDays"], action)


def event_line(s):
    expired = s["flag"] == "EXPIRED"
    return json.dumps({"at": A.now_iso(), "type": "auth.key-%s" % ("expired" if expired else "expiring"),
                       "ref": "key:%s" % s["name"], "kind": "ask",
                       "title": "API key '%s' %s" % (s["name"], "expired" if expired else
                                                      "is expiring in %sd" % s["days"]),
                       "fields": {"name": s["name"], "expires": s["expiresAt"], "owner": s["owner"]}},
                      sort_keys=True)


def doctor_line(s):
    bits = [s["flag"], s["name"], "expires %s (%sd, lead %sd)" % (s["expiresAt"], s["days"], s["leadDays"])]
    if s["owner"]:
        bits.append("owner %s" % s["owner"])
    if s["renew"]:
        bits.append("renew: %s" % s["renew"])
    return "  " + "  ".join(bits)
