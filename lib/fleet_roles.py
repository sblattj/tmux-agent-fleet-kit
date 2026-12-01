"""fleet roles (issue #143): the box's per-role settings file, roles.toml, over the kit's defaults.

  fleet roles path                      where the file is read from
  fleet roles show [--json]             the resolved setting per role, and where each came from (file|kit)
  fleet roles get SETTING ROLE [--cli C] [--source]
                                        one resolved value (empty line when unset); --source adds a tab and file|kit
  fleet roles check [--json]            validate the file: exit 0 valid or no file, 1 with `roles.toml:LINE: key K: why`
  (`fleet doctor roles` runs the same check next to the install findings.)

File: $FLEET_ROLES_FILE, else ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/roles.toml. Example:

  desks = ["ROUTE", "DECIDE", "AUTH", "WATCH"]   # what `fleet desks up` starts (ROUTE and DECIDE required)
  cost_tag = "acme-ops"                          # FLEET_COST_TAG for desks; a worker's goal file costTag wins for it

  [model]                # Claude lanes only; other CLIs keep their own default unless --model is given
  default = "sonnet"     # every role without its own line
  route = "opus"

  [wake]                 # event | cron:30m | expiry (auth only); unset = today's role-file duties
  watch = "event"
  auth = "expiry"

  [idle_park]            # a duration or "off" (kit default); auth, watch, learn, browse only
  auth = "15m"

  [register_renew]       # a hook `fleet tick` runs when due
  every = "30m"
  run = "~/bin/acme-register --renew"

Precedence: a CLI flag beats the file, the file beats the kit default. No file means today's behavior. A file that
fails `check` is ignored as a whole (kit defaults, one warning on stderr), so a typo never stops a launch.
The parser reads the TOML subset above (tables, strings, a string list, comments) on any python3, no tomllib needed.
"""
import json
import os
import re
import sys

ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "worker")
DESKS = ("ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE")
REQUIRED_DESKS = ("ROUTE", "DECIDE")
PARKABLE = ("auth", "watch", "learn", "browse")  # ROUTE runs the tick and DECIDE is where the human answers
KIT_MODEL = {"claude": "opus"}
TABLES = ("model", "wake", "idle_park", "register_renew")
TOP = ("desks", "cost_tag")
_DUR = re.compile(r"^([1-9][0-9]*)([mhd])$")
_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_MODEL = re.compile(r"^[A-Za-z0-9._:/\[\]@-]+$")


class RolesError(Exception):
    def __init__(self, line, key, why):
        Exception.__init__(self, "line %s: key %s: %s" % (line, key, why))
        self.line, self.key, self.why = line, key, why


def duration_secs(v):
    """'15m', '2h', '1d' -> seconds; None for anything else."""
    m = _DUR.match(v) if isinstance(v, str) else None
    if not m:
        return None
    return int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


def config_dir():
    d = os.environ.get("FLEET_CONFIG_DIR")
    if d:
        return d
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "fleet")


def path():
    return os.environ.get("FLEET_ROLES_FILE") or os.path.join(config_dir(), "roles.toml")


# ---- parser: the TOML subset the file needs ----------------------------------------------------------------------

def _strip_comment(s):
    out, q = [], None
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            out.append(c)
            if c == "\\" and q == '"' and i + 1 < len(s):
                out.append(s[i + 1])
                i += 2
                continue
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            out.append(c)
        elif c == "#":
            break
        else:
            out.append(c)
        i += 1
    return "".join(out).strip()


def _scalar(tok, line, key):
    tok = tok.strip()
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        body = tok[1:-1]
        try:
            return json.loads('"%s"' % body)
        except ValueError:
            raise RolesError(line, key, "bad string %s" % tok)
    if len(tok) >= 2 and tok[0] == tok[-1] == "'":
        return tok[1:-1]
    if tok in ("true", "false"):
        return tok == "true"
    if re.match(r"^-?[0-9]+$", tok):
        return int(tok)
    raise RolesError(line, key, "value %s is not a quoted string, a number, true/false or a list" % (tok or "(empty)"))


def _split_list(body, line, key):
    items, cur, q = [], [], None
    for c in body:
        if q:
            cur.append(c)
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            cur.append(c)
        elif c == ",":
            items.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    if q:
        raise RolesError(line, key, "unclosed quote in the list")
    items.append("".join(cur))
    items = [x for x in (i.strip() for i in items)]
    if items and items[-1] == "":
        items.pop()  # a trailing comma
    return [_scalar(x, line, key) for x in items]


def parse(text):
    """{"top": {key: (value, line)}, "<table>": {key: (value, line)}}; raises RolesError with the line and key."""
    out = {"top": {}}
    table = "top"
    for n, raw in enumerate(text.splitlines(), 1):
        s = _strip_comment(raw)
        if not s:
            continue
        if s.startswith("["):
            m = re.match(r"^\[\s*([A-Za-z0-9_-]+)\s*\]$", s)
            if not m:
                raise RolesError(n, s, "a table header is [name]")
            table = m.group(1)
            if table not in TABLES:
                raise RolesError(n, "[%s]" % table, "unknown table (known: %s)" % ", ".join(TABLES))
            if table in out:
                raise RolesError(n, "[%s]" % table, "table defined twice")
            out[table] = {}
            continue
        if "=" not in s:
            raise RolesError(n, s, "expected key = value")
        k, v = s.split("=", 1)
        k, v = k.strip().strip('"'), v.strip()
        full = k if table == "top" else "%s.%s" % (table, k)
        if not _KEY.match(k):
            raise RolesError(n, full, "bad key name")
        if k in out[table]:
            raise RolesError(n, full, "key set twice")
        if v.startswith("["):
            if not v.endswith("]"):
                raise RolesError(n, full, "a list must open and close on one line")
            val = _split_list(v[1:-1], n, full)
        else:
            val = _scalar(v, n, full)
        out[table][k] = (val, n)
    return out


# ---- validation ----------------------------------------------------------------------------------------------------

def _role_keys(t, name, allowed):
    for k, (_, n) in t.items():
        if k != "default" and k not in allowed:
            raise RolesError(n, "%s.%s" % (name, k), "unknown role (roles: %s, or default)" % ", ".join(allowed))


def validate(doc):
    """The checked settings dict, or RolesError naming the first bad line and key."""
    s = {}
    top = doc.get("top", {})
    for k, (v, n) in top.items():
        if k not in TOP:
            raise RolesError(n, k, "unknown key (top-level keys: %s; tables: %s)" % (", ".join(TOP), ", ".join(TABLES)))
    if "desks" in top:
        v, n = top["desks"]
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise RolesError(n, "desks", "a list of desk names, e.g. [\"ROUTE\", \"DECIDE\", \"AUTH\"]")
        up = [x.upper() for x in v]
        for x in up:
            if x not in DESKS:
                raise RolesError(n, "desks", "unknown desk %s (desks: %s)" % (x, " ".join(DESKS)))
        if len(set(up)) != len(up):
            raise RolesError(n, "desks", "a desk is listed twice")
        for r in REQUIRED_DESKS:
            if r not in up:
                raise RolesError(n, "desks", "%s is required (ROUTE and DECIDE are always up)" % r)
        s["desks"] = [d for d in DESKS if d in up]
    if "cost_tag" in top:
        v, n = top["cost_tag"]
        if not isinstance(v, str) or not v.strip() or not re.match(r"^[A-Za-z0-9._:/#-]+$", v):
            raise RolesError(n, "cost_tag", "a non-empty tag of letters, digits and ._:/#- (no spaces)")
        s["cost_tag"] = v
    if "model" in doc:
        t = doc["model"]
        _role_keys(t, "model", ROLES)
        for k, (v, n) in t.items():
            if not isinstance(v, str) or not _MODEL.match(v):
                raise RolesError(n, "model.%s" % k, "a model name such as \"sonnet\"")
        s["model"] = {k: v for k, (v, _) in t.items()}
    if "wake" in doc:
        t = doc["wake"]
        _role_keys(t, "wake", ROLES)
        for k, (v, n) in t.items():
            ok = isinstance(v, str) and (v == "event" or v == "expiry" or
                                          (v.startswith("cron:") and duration_secs(v[5:])))
            if not ok:
                raise RolesError(n, "wake.%s" % k, "event, cron:<duration> (e.g. cron:30m) or expiry")
            if v == "expiry" and k != "auth":
                raise RolesError(n, "wake.%s" % k, "expiry is for auth only (it wakes AUTH before a sign-in lapses)")
        s["wake"] = {k: v for k, (v, _) in t.items()}
    if "idle_park" in doc:
        t = doc["idle_park"]
        for k, (v, n) in t.items():
            if k in ("route", "decide"):
                raise RolesError(n, "idle_park.%s" % k, "%s is never parked (ROUTE runs the tick; DECIDE is where "
                                 "answers are typed)" % k.upper())
            if k == "worker":
                raise RolesError(n, "idle_park.worker", "workers park by their goal (fleet tick), not by idle_park")
        _role_keys(t, "idle_park", PARKABLE)
        for k, (v, n) in t.items():
            if not (v == "off" or duration_secs(v)):
                raise RolesError(n, "idle_park.%s" % k, "a duration (15m, 2h, 1d) or \"off\"")
        s["idle_park"] = {k: v for k, (v, _) in t.items()}
    if "register_renew" in doc:
        t = doc["register_renew"]
        for k, (v, n) in t.items():
            if k not in ("every", "run", "timeout"):
                raise RolesError(n, "register_renew.%s" % k, "unknown key (every, run, timeout)")
            if k in ("every", "timeout") and not duration_secs(v):
                raise RolesError(n, "register_renew.%s" % k, "a duration such as 30m")
            if k == "run" and (not isinstance(v, str) or not v.strip()):
                raise RolesError(n, "register_renew.run", "the command to run, as a string")
        if "every" not in t or "run" not in t:
            n = min([x[1] for x in t.values()] or [0])
            raise RolesError(n, "register_renew", "needs both every and run")
        s["register_renew"] = {k: v for k, (v, _) in t.items()}
    return s


_WARNED = []


def load(warn=True):
    """(settings, path, error): settings {} when there is no file or it fails the check (error says why)."""
    p = path()
    try:
        with open(p) as f:
            text = f.read()
    except FileNotFoundError:
        return {}, p, None
    except (OSError, UnicodeDecodeError) as e:  # not UTF-8 is a bad file too: warn, kit defaults
        err = "can't read: %s" % e
    else:
        try:
            return validate(parse(text)), p, None
        except RolesError as e:
            err = str(e)
    if warn and not _WARNED:
        _WARNED.append(1)
        sys.stderr.write("fleet: %s: %s; using the kit defaults (fleet roles check)\n" % (p, err))
    return {}, p, err


# ---- resolution ----------------------------------------------------------------------------------------------------

def _per_role(s, setting, role):
    t = s.get(setting) or {}
    if role in t:
        return t[role]
    if "default" in t and not (setting == "idle_park" and role not in PARKABLE):
        if setting == "wake" and t["default"] == "expiry" and role != "auth":
            return None
        return t["default"]
    return None


def resolve(setting, role=None, cli="claude", settings=None):
    """(value, source): source is "file" or "kit". value None means unset."""
    s = load()[0] if settings is None else settings
    role = (role or "worker").lower()
    if setting == "model":
        if cli == "claude":
            v = _per_role(s, "model", role)
            if v:
                return v, "file"
        return KIT_MODEL.get(cli), "kit"
    if setting == "wake":
        v = _per_role(s, "wake", role)
        return (v, "file") if v else (None, "kit")
    if setting == "idle_park":
        v = _per_role(s, "idle_park", role)
        return (v, "file") if v else ("off", "kit")
    if setting == "cost_tag":
        return (s["cost_tag"], "file") if s.get("cost_tag") else (None, "kit")
    if setting == "desks":
        return (list(s["desks"]), "file") if s.get("desks") else (list(DESKS), "kit")
    if setting == "register_renew":
        return (dict(s["register_renew"]), "file") if s.get("register_renew") else (None, "kit")
    raise ValueError("unknown setting %s (model, wake, idle_park, cost_tag, desks, register_renew)" % setting)


def idle_park_secs(role, settings=None):
    """Seconds after which an idle desk of this role is parked, or None (off)."""
    v, _ = resolve("idle_park", role, settings=settings)
    return duration_secs(v) if v and v != "off" else None


def show(settings=None):
    s = load()[0] if settings is None else settings
    rows = []
    for r in ROLES:
        row = {"role": r}
        for k in ("model", "wake", "idle_park"):
            v, src = resolve(k, r, settings=s)
            row[k] = {"value": v, "source": src}
        rows.append(row)
    out = {"path": path(), "exists": os.path.exists(path()), "roles": rows}
    for k in ("cost_tag", "desks", "register_renew"):
        v, src = resolve(k, settings=s)
        out[k] = {"value": v, "source": src}
    return out


def check():
    """(ok, lines): lines name the file, then each finding as `roles.toml:LINE: key K: why`."""
    p = path()
    if not os.path.exists(p):
        return True, ["no %s: the kit defaults apply" % p]
    try:
        with open(p) as f:
            validate(parse(f.read()))
    except RolesError as e:
        return False, ["%s:%s: key %s: %s" % (p, e.line, e.key, e.why)]
    except (OSError, UnicodeDecodeError) as e:
        return False, ["%s: can't read: %s" % (p, e)]
    return True, ["%s: valid" % p]


def _fmt(v):
    if v is None:
        return "-"
    if isinstance(v, list):
        return ",".join(v)
    if isinstance(v, dict):
        return " ".join("%s=%s" % kv for kv in sorted(v.items()))
    return str(v)


def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0 if args else 2
    verb, rest = args[0], args[1:]
    as_json = "--json" in rest
    rest = [a for a in rest if a != "--json"]
    if verb == "path":
        print(path())
        return 0
    if verb == "check":
        ok, lines = check()
        if as_json:
            print(json.dumps({"ok": ok, "path": path(), "lines": lines}))
        else:
            print("\n".join(lines))
        return 0 if ok else 1
    if verb == "show":
        out = show()
        if as_json:
            print(json.dumps(out, indent=1))
            return 0
        print("%s (%s)" % (out["path"], "read" if out["exists"] else "absent: kit defaults"))
        print("%-7s %-22s %-14s %s" % ("ROLE", "MODEL (claude)", "IDLE_PARK", "WAKE"))
        for r in out["roles"]:
            print("%-7s %-22s %-14s %s" % (r["role"], "%s (%s)" % (_fmt(r["model"]["value"]), r["model"]["source"]),
                                           "%s (%s)" % (_fmt(r["idle_park"]["value"]), r["idle_park"]["source"]),
                                           "%s (%s)" % (_fmt(r["wake"]["value"]), r["wake"]["source"])))
        for k in ("desks", "cost_tag", "register_renew"):
            print("%s: %s (%s)" % (k, _fmt(out[k]["value"]), out[k]["source"]))
        return 0
    if verb == "get":
        cli, source = "claude", False
        pos = []
        i = 0
        while i < len(rest):
            if rest[i] == "--cli" and i + 1 < len(rest):
                cli, i = rest[i + 1], i + 2
            elif rest[i] == "--source":
                source, i = True, i + 1
            elif rest[i].startswith("-"):
                sys.stderr.write("fleet roles: unknown option %s\n" % rest[i])
                return 2
            else:
                pos.append(rest[i])
                i += 1
        if not pos or len(pos) > 2:
            sys.stderr.write("usage: fleet roles get SETTING [ROLE] [--cli C] [--source]\n")
            return 2
        try:
            v, src = resolve(pos[0], pos[1] if len(pos) > 1 else None, cli=cli)
        except ValueError as e:
            sys.stderr.write("fleet roles: %s\n" % e)
            return 2
        val = "" if v is None else (" ".join(v) if isinstance(v, list) else
                                    json.dumps(v, sort_keys=True) if isinstance(v, dict) else str(v))
        print("%s\t%s" % (val, src) if source else val)
        return 0
    sys.stderr.write("fleet roles: unknown verb %s (path|show|get|check)\n" % verb)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
