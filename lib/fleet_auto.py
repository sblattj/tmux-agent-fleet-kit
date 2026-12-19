"""fleet auto (issue #142): one switch for WATCH's, LEARN's and LISTEN's automated work (and one for the
schedule's kiro-usage job, #743). On by default, except LEARN: it follows the lessons switch, which is off by default.

  fleet auto status [watch|learn|listen|all|kiro-usage] [--json] each desk's state: `auto: on`, or
                                                      `auto: off (since 14:02, back on at 16:02)`
  fleet auto off [watch|learn|listen|all|kiro-usage] [--for 2h] [--why TEXT]   stop the automated ticks; --for turns it back on by itself
  fleet auto on  [watch|learn|listen|all|kiro-usage]  back on now

The desk defaults to all. What "off" stops:
  watch: the scheduled `fleet watch run` loop's feed sources (GitHub, trackers, programs).
  listen (issue #208, #230): the live-nudge watcher's timer nudges, problem probes heard on a live call, the
          scheduled poll of the call source (watch_sources moved to listen_sources/call.py) and `fleet probe due
          --start`. LISTEN has its own entry: a WATCH flip never moves it. Migration (issue #230): a file from before
          #230 has no listen key; the first read copies an off, unexpired WATCH entry into it (marked
          "migratedFrom": "watch"), prints one WARN on stderr and logs the flip, so `fleet auto off watch` from
          before still holds for LISTEN once. Every write keeps a listen key, so the copy never happens again.
  learn: `fleet learn sync` run on its own (LEARN's source mining) and WATCH's LEARN-ITEM hand-offs to LEARN.
          With no flip of its own LEARN is on only while `fleet decisions lessons on` holds. `fleet auto on learn`
          keeps it on either way, `fleet auto off learn` off. `fleet auto on` (all) undoes an off; it never turns
          LEARN on against the lessons switch.
  kiro-usage (issue #743): the schedule's `fleet burn kiro record`, Kiro's plan reading for the info pane. A job, not
          a desk: `all` (and so night mode and cost mode) leaves it alone; name it: `fleet auto off kiro-usage`.
What it does not stop: explicit commands (`fleet burn kiro record --force`, `fleet watch run --once`, `fleet watch poll-now NAME`, `fleet probe start`,
`fleet learn sync --force`), messages a lane sends by hand, and the desks themselves (they stay up and read their
inboxes).

State: $FLEET_STATE/auto.json {"watch": {"on": false, "since": ISO, "until": ISO|null, "by": NAME, "why": TEXT}, ...}.
No file, no entry for a desk, or an unreadable or wrong-shaped one means on (fail open), for LEARN "as the lessons
switch" (decisions-lessons.json; missing or unreadable is off). LEARN's explicit on is stored as {"on": true}, and an
off that replaced one carries "back": true, so it comes back when --for ends. A past `until` means on (read time; the next write drops the entry).
A WATCH that the move to 1.0 retired (lib/fleet_desks_retired.py) is off whatever auto.json says, so a `fleet watch run`
loop started outside its pane stops its scheduled work once WATCH is retired; `fleet auto on watch` doesn't undo that.
When desks-off.json or the roster can't be read, a 1.x kit counts WATCH as retired and a 0.x kit as not.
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
JOBS = ("kiro-usage",)  # issue #743: a switch for one schedule job; never part of `all`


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
    if which not in DESKS + JOBS:
        raise ValueError("unknown desk %r (watch|learn|listen|all, or kiro-usage)" % which)
    return [which]


def lessons_off():
    """Why the lessons switch counts as off, or None while the human has lessons on."""
    import fleet_decide_lessons as lessons
    try:
        return None if lessons.read_state().get("on") is True else "lessons are off"
    except lessons.Unreadable:
        return "the lessons switch can't be read"


def _kept_on(e):
    """Is this LEARN entry an explicit on, or an off that replaced one?"""
    return isinstance(e, dict) and (e.get("on") is True or (e.get("on") is False and e.get("back") is True))


def state(desk, at=None):
    """{"desk", "on", "since", "until", "by", "why", "text"} for one desk, at `at` (default now)."""
    at = at or now()
    d = _read()
    if desk == "listen" and "listen" not in d:  # issue #230: LISTEN has its own entry; a pre-#230 file migrates once
        _migrate_listen(d, at, write=True)
    st = entry_state(desk, d.get(desk), at)
    retired = _retired(desk) if desk == "watch" else None
    if retired:
        st.update(on=False, since=None, until=None, by=None, why=None, retired=retired)
        st["text"] = text(st)
    return st


def entry_state(desk, e, at=None):
    """state() for the auto.json entry E (None when absent), whatever the file holds now; WATCH's retirement aside."""
    at = at or now()
    if not isinstance(e, dict):  # a hand-edited or wrong-shaped file fails open: automation stays on
        e = {}
    until = _parse(e.get("until"))
    off = e.get("on") is False and not (until and until <= at)
    st = {"desk": desk, "on": not off, "since": e.get("since") if off else None,
          "until": e.get("until") if off else None, "by": e.get("by") if off else None,
          "why": e.get("why") if off else None}
    if desk == "learn" and not _kept_on(e):
        default = lessons_off()
        if default and (not off or until):  # off now, or still off once a --for ends
            st.update(on=False, default=default)
    st["text"] = text(st)
    return st


def _retired(desk):
    """Why the move to 1.0 has retired DESK, or None. Any read failure counts as retired on a 1.x kit only."""
    import fleet_desks_retired as retired
    try:
        return "%s retired by the move to 1.0" % desk.upper() if retired.gone(desk.upper()) else None
    except Exception as e:
        try:
            major = retired.kit_major()
        except Exception:
            major = 1
        if major < 1:
            return None
        return "can't tell whether %s is retired (%s), so it counts as retired" % (desk.upper(), type(e).__name__)


def _watch_off(d, at):
    w = d.get("watch")
    if not isinstance(w, dict) or w.get("on") is not False:
        return None
    until = _parse(w.get("until"))
    return None if until and until <= at else w


def _migrate_listen(d, at, write=False):
    """Issue #230: give LISTEN its own entry in `d` (in place). A file from before #230 whose WATCH entry is off and
    unexpired hands that off to LISTEN once (WARN on stderr, a logged auto row); otherwise LISTEN gets an explicit
    on. With write=True the file is written only when it migrated an off (a plain read of an on box writes nothing)."""
    w = _watch_off(d, at)
    if w is None:
        d["listen"] = {"on": True}
        return False
    d["listen"] = dict(w, migratedFrom="watch")
    sys.stderr.write("WARN auto.json had no LISTEN entry; LISTEN takes WATCH's off (%s) once, as before #230. "
                     "From now on WATCH and LISTEN flip separately (`fleet auto on listen` turns it back on)\n"
                     % (w.get("why") or "no reason given"))
    if write:
        try:
            _write(d)
        except OSError:
            return True
    _log({"kind": "auto", "at": _iso(at), "by": "auto-migration", "desk": "listen", "on": False,
          "until": w.get("until"), "text": "LISTEN auto: off, migrated from WATCH's entry (issue #230)"})
    return True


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
    if st.get("retired"):
        return "auto: off (%s)" % st["retired"]
    bits = ["since %s" % _clock(st["since"])] if st.get("since") else []
    if st.get("default"):
        bits.append(st["default"])
    elif st.get("until"):
        bits.append("back on at %s" % _clock(st["until"]))
    return "auto: off (%s)" % ", ".join(bits)


def is_on(desk):
    return state(desk)["on"]


def why_skipped(desk, what):
    """The one line a gated path prints when it skips: names the state and the explicit way round."""
    st = state(desk)
    if st.get("retired"):
        return "%s skipped: %s %s" % (what, desk.upper(), st["text"])
    if st.get("default") and not st.get("since"):
        return "%s skipped: %s %s (`fleet decisions lessons on` turns lessons on, `fleet auto on %s` only this)" % (
            what, desk.upper(), st["text"], desk)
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
    if "listen" not in d:  # issue #230: migrate before any flip, so a WATCH flip can never move LISTEN
        _migrate_listen(d, at)
    out = []
    which = (which or "all").lower()
    for desk in _desks(which):
        if on and desk == "listen":  # an explicit on: the listen key always exists after a write (#230)
            d[desk] = {"on": True}
        elif on and desk == "learn" and (which == "learn" or _kept_on(d.get(desk))):
            d[desk] = {"on": True}  # no entry means "as the lessons switch", so an explicit on is stored
        elif on:
            d.pop(desk, None)
        else:
            kept = desk == "learn" and _kept_on(d.get(desk))
            d[desk] = {"on": False, "since": _iso(at), "until": _iso(until) if until else None, "by": by,
                       "why": why or None}
            if kept:
                d[desk]["back"] = True
        out.append(desk)
    for k in list(d):  # drop expired and wrong-shaped entries while we are writing anyway
        if not isinstance(d[k], dict):
            d.pop(k)
        elif d[k].get("on") is False and _parse(d[k].get("until")) and _parse(d[k]["until"]) <= at:
            if k == "listen" or (k == "learn" and _kept_on(d[k])):
                d[k] = {"on": True}  # #230: keep the key, or the next read would migrate WATCH's off again
            else:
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
