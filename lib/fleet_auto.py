"""fleet auto (issue #142): one switch for WATCH's, LEARN's and LISTEN's automated work, on by default.

  fleet auto status [watch|learn|listen|all] [--json]   each desk's state: `auto: on`, or
                                                      `auto: off (since 14:02, back on at 16:02)`
  fleet auto off [watch|learn|listen|all] [--for 2h] [--why TEXT]   stop the automated ticks; --for turns it back on by itself
  fleet auto on  [watch|learn|listen|all]             back on now

The desk defaults to all. What "off" stops:
  watch: the scheduled `fleet watch run` loop, `fleet probe due --start`.
  listen (issue #208): the live-nudge watcher's timer nudges and problem probes heard on a live call. With no listen
          entry of its own, LISTEN follows WATCH's entry, so a `fleet auto off watch` from before LISTEN still holds;
          `fleet auto on listen` writes an explicit on that WATCH's entry no longer overrides.
  learn: `fleet learn sync` run on its own (LEARN's source mining) and WATCH's LEARN-ITEM hand-offs to LEARN.
What it does not stop: explicit commands (`fleet watch run --once`, `fleet watch poll-now NAME`, `fleet probe start`,
`fleet learn sync --force`), messages a lane sends by hand, and the desks themselves (they stay up and read their
inboxes).

State: $FLEET_STATE/auto.json {"watch": {"on": false, "since": ISO, "until": ISO|null, "by": NAME, "why": TEXT}, ...}.
No file, no entry for a desk, or an unreadable or wrong-shaped one means on (fail open). A past `until` means on (read time; the next write drops the entry).
Every flip appends {"kind": "auto", "at", "by", "desk", "on", "until", "text"} to decisions-log.jsonl, so ROUTE sees it.
`fleet cost-mode on` (issue #147) turns both off through set_auto(by="cost-mode"); `off` puts each desk's prior entry
back with restore_entry(), unless the entry was flipped by hand meanwhile.
Clock: $FLEET_AUTO_NOW (ISO) overrides now, for tests.
"""
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402
import fleet_stale as stale  # noqa: E402

DESKS = ("watch", "learn", "listen")


def now():
    v = _parse(os.environ.get("FLEET_AUTO_NOW"))
    if v:
        return v
    return datetime.datetime.now(datetime.timezone.utc)


def _parse(s):
    if not s:
        return None
    try:
        t = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def _iso(t):
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def path():
    return os.path.join(mesh.state_dir(), "auto.json")


def _read():
    try:
        with open(path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(d):
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def _desks(which):
    which = (which or "all").lower()
    if which == "all":
        return list(DESKS)
    if which not in DESKS:
        raise ValueError("unknown desk %r (watch|learn|listen|all)" % which)
    return [which]


def state(desk, at=None):
    """{"desk", "on", "since", "until", "by", "why", "text"} for one desk, at `at` (default now)."""
    at = at or now()
    d = _read()
    e = d.get(desk)
    if desk == "listen" and "listen" not in d:  # issue #208: LISTEN took the live-call half of WATCH's switch
        e = d.get("watch")
    if not isinstance(e, dict):  # a hand-edited or wrong-shaped file fails open: automation stays on
        e = {}
    until = _parse(e.get("until"))
    off = e.get("on") is False and not (until and until <= at)
    st = {"desk": desk, "on": not off, "since": e.get("since") if off else None,
          "until": e.get("until") if off else None, "by": e.get("by") if off else None,
          "why": e.get("why") if off else None}
    st["text"] = text(st)
    return st


def _clock(iso):
    t = _parse(iso)
    if not t:
        return "?"
    local = t.astimezone()
    if local.date() == now().astimezone().date():
        return local.strftime("%H:%M")
    return local.strftime("%m-%d %H:%M")


def text(st):
    if st["on"]:
        return "auto: on"
    bits = ["since %s" % _clock(st["since"])]
    if st.get("until"):
        bits.append("back on at %s" % _clock(st["until"]))
    return "auto: off (%s)" % ", ".join(bits)


def is_on(desk):
    return state(desk)["on"]


def why_skipped(desk, what):
    """The one line a gated path prints when it skips: names the state and the explicit way round."""
    st = state(desk)
    return "%s skipped: %s %s (`fleet auto on %s` turns it back on)" % (what, desk.upper(), st["text"], desk)


def _log(row):
    try:
        with open(mesh.decisions_log_path(), "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def set_auto(which, on, for_=None, why=None, by=None):
    """Flip one or both desks. Returns the new states. --for only with off."""
    at = now()
    until = None
    if for_:
        if on:
            raise ValueError("--for goes with off (it turns automation back on by itself)")
        span = stale.parse_duration(for_)
        if not span or span.total_seconds() <= 0:
            raise ValueError("bad --for %r (e.g. 30m, 2h, 1d)" % for_)
        until = at + span
    by = by or os.environ.get("FLEET_NAME") or "human"
    d = _read()
    out = []
    for desk in _desks(which):
        if on and desk == "listen":  # an explicit on, so a WATCH entry that is off no longer applies (#208)
            d[desk] = {"on": True}
        elif on:
            d.pop(desk, None)
        else:
            d[desk] = {"on": False, "since": _iso(at), "until": _iso(until) if until else None, "by": by,
                       "why": why or None}
        out.append(desk)
    for k in list(d):  # drop expired and wrong-shaped entries while we are writing anyway
        if not isinstance(d[k], dict):
            d.pop(k)
        elif d[k].get("on") is False and _parse(d[k].get("until")) and _parse(d[k]["until"]) <= at:
            d.pop(k)
    _write(d)
    states = [state(x, at) for x in out]
    for st in states:
        _log({"kind": "auto", "at": _iso(at), "by": by, "desk": st["desk"], "on": st["on"], "until": st["until"],
              "text": "%s %s%s" % (st["desk"].upper(), st["text"], (": " + why) if why else "")})
    return states


def entry(desk):
    """The raw auto.json entry for one desk, exactly as stored (None when absent): what `fleet cost-mode on` keeps."""
    e = _read().get(desk)
    return json.loads(json.dumps(e)) if e is not None else None


def restore_entry(desk, prior, by=None, why=None):
    """Issue #147: put one desk's auto.json entry back exactly as `prior` (a dict as entry() returned it), or remove
    the key when prior is None. No expiry cleanup and no other key touched, so the file comes back byte-identical.
    Logs a {"kind": "auto"} row like set_auto. Returns the desk's state()."""
    if desk not in DESKS:
        raise ValueError("unknown desk %r (watch|learn|listen)" % desk)
    at = now()
    by = by or os.environ.get("FLEET_NAME") or "human"
    d = _read()
    if prior is None:
        d.pop(desk, None)
    else:
        d[desk] = prior
    _write(d)
    st = state(desk, at)
    _log({"kind": "auto", "at": _iso(at), "by": by, "desk": desk, "on": st["on"], "until": st["until"],
          "text": "%s %s (restored%s)" % (desk.upper(), st["text"], (": " + why) if why else "")})
    return st


def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__.split("\n\n", 1)[0] + "\n" + __doc__.split("\n\n", 1)[1].split("\n\n", 1)[0] + "\n")
        return 0 if args else 2
    verb, rest = args[0], args[1:]
    which, for_, why, as_json = "all", None, None, False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--for" and i + 1 < len(rest):
            for_, i = rest[i + 1], i + 2
        elif a == "--why" and i + 1 < len(rest):
            why, i = rest[i + 1], i + 2
        elif a == "--json":
            as_json, i = True, i + 1
        elif not a.startswith("-"):
            which, i = a, i + 1
        else:
            sys.stderr.write("fleet auto: unknown option %s\n" % a)
            return 2
    try:
        if verb == "status":
            states = [state(x) for x in _desks(which)]
        elif verb in ("on", "off"):
            states = set_auto(which, verb == "on", for_=for_, why=why)
        else:
            sys.stderr.write("fleet auto: unknown verb %s (on|off|status)\n" % verb)
            return 2
    except ValueError as e:
        sys.stderr.write("fleet auto: %s\n" % e)
        return 2
    if as_json:
        print(json.dumps({"desks": states}, indent=1))
    else:
        for st in states:
            print("%-5s %s" % (st["desk"].upper(), st["text"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
