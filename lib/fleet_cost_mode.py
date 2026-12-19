"""fleet cost-mode (issues #147, #267): a preset over the per-role settings (#143) and WATCH/LEARN/LISTEN auto (#142, #208), in parts.

  fleet cost-mode on [PART...]     turn the mode on with these parts (none: wake idle_park auto, every model kept);
                                   PART is model, wake, idle_park, auto or all (aliases idle-park, loops = auto).
                                   On again with another list replaces the set (adding auto snapshots and turns it
                                   off, dropping auto restores it). Only `model` (or `all`) moves Claude lanes to sonnet.
  fleet cost-mode off              every part stops applying; WATCH, LEARN and LISTEN auto go back to what they were
  fleet cost-mode status [--json]  on/off, its source and parts, each key the parts set per role (the value that wins
                                   and where it came from), auto before and now, running lanes whose model differs
                                   (model part only), dead-zone desk crons, today's spend against cost_cap
  python3 lib/fleet_cost_mode.py guard [--yes]   the launch speed bump (exit 1 only at >= 100% of cost_cap, no --yes)
  python3 lib/fleet_cost_mode.py is-on           exit 0 when the mode is on, 1 when off
  python3 lib/fleet_cost_mode.py ls-line         one footer line for `fleet ls`, or nothing when off

The preset itself (model sonnet, wake event/expiry, idle_park 15m, inbox 10m under its cron:15m wake, #789) lives in lib/fleet_roles.py COST_PRESET and is
applied in fleet_roles.explain(), between roles.toml and the kit, for the parts that are on: a CLI flag beats
roles.toml beats the preset beats the kit. The mode never edits roles.toml and never touches a running lane.
The auto part also skips WATCH's scheduled suggested-repo refresh and its repo questions. With any parts on, the
spend guard, the Artifact tool drop (whatever roles.toml artifact_tool says, #976) and the fresh reopen past cost_fresh_context_tokens apply (none changes a model).

State: $FLEET_STATE/cost-mode.json {"on", "since", "by", "parts": [...], "autoPrior": {"watch": ENTRY|null, ...}}
(autoPrior only while the auto part is on; a file with no parts, from before #267, reads as the default set).
$FLEET_COST_MODE=on|off beats the file, with $FLEET_COST_MODE_PARTS (comma list or all; unset: the default set);
env on with no file leaves auto alone. Adding the auto part keeps the watch, learn and listen auto.json entries in
autoPrior, then turns them off through fleet_auto.set_auto(by="cost-mode"); `on` with the same parts changes nothing.
Dropping it (`off`, or `on` with a list without auto) writes each entry back exactly (fleet_auto.restore_entry) while
it is still the cost-mode one; an entry flipped by hand while the mode was on is kept, and the output says so.
Every flip appends {"kind": "cost-mode", "at", "by", "on", "text"} to decisions-log.jsonl.

Spend: roles.toml cost_cap (a number) and cost_source (run as `sh -c`, 10 s bound): line 1 is today's total in the
source's own units (tokens, say), then optional `LANE N` lines. The result is cached 60 s in
$FLEET_STATE/cost-spend.json. guard prints to stderr: nothing under 80%, `WARN spend N of cap M today (P%, cost
mode)` from 80%, and at 100% `FAIL spend N of cap M today (cost mode): pass --yes to launch anyway` (exit 1) or, with
--yes, `WARN spend N of cap M today (cost mode): over the cap, launching anyway (--yes)` (exit 0). The mode off, no
cost_cap or cost_source, or a source that fails or times out (`spend unknown`) all pass (exit 0).
Clock: $FLEET_COST_NOW (ISO), else $FLEET_AUTO_NOW, overrides now, for tests. $FLEET_COST_SOURCE_TIMEOUT (seconds)
overrides the 10 s bound.
"""
import datetime
import json
import math
import os
import signal
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_auto  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402

DESK_ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "listen", "outbox", "inbox")
SOURCE_TIMEOUT = 10
CACHE_SECS = 60
WARN_PCT = 80
DEAD_ZONE = (300, 900)  # a desk cron strictly between 5m and 15m: just past the prompt cache, a cold rebuild each wake


# ---- clock and files -------------------------------------------------------------------------------------------

def now():
    for k in ("FLEET_COST_NOW", "FLEET_AUTO_NOW"):
        v = fleet_auto._parse(os.environ.get(k))
        if v:
            return v
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(t):
    return fleet_auto._iso(t)


def _clock(iso):
    t = fleet_auto._parse(iso)
    if not t:
        return "?"
    local = t.astimezone()
    return local.strftime("%H:%M") if local.date() == now().astimezone().date() else local.strftime("%m-%d %H:%M")


def path():
    return fleet_roles.cost_mode_path()


def _read():
    try:
        with open(path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(p, d):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def _log(row):
    try:
        with open(mesh.decisions_log_path(), "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _num(v):
    v = float(v)
    return str(int(v)) if v.is_integer() else ("%.2f" % v).rstrip("0").rstrip(".")


# ---- the switch ------------------------------------------------------------------------------------------------

def is_on():
    return fleet_roles.cost_mode()["on"]


def auto_part_on():
    """issue #267: the mode is on with its auto part (the loops off); WATCH's scheduled repo refresh reads this."""
    return fleet_roles.part_on("auto")


def _env_note(want_on):
    env = (os.environ.get("FLEET_COST_MODE") or "").strip().lower()
    if env in ("on", "off") and (env == "on") != want_on:
        return ["note: FLEET_COST_MODE=%s in this environment still wins over the file" % env]
    return []


def _parts_text(parts):
    return " ".join(parts) if parts else "none"


def _model_note(parts):
    return ("Claude lanes get sonnet at their next launch or reopen" if "model" in parts
            else "every model stays as it is (add the model part to move Claude lanes to sonnet)")


def _snapshot():
    return {d: fleet_auto.entry(d) for d in fleet_auto.DESKS}


def _auto_on(prior):
    """Turn auto off (prior: the snapshot taken first, already written to cost-mode.json); lines."""
    states = fleet_auto.set_auto("all", False, by="cost-mode", why="cost mode")
    return ["%s %s (cost mode; was %s)" % (st["desk"].upper(), st["text"], _entry_text(st["desk"], prior.get(st["desk"])))
            for st in states]


def _auto_restore(prior, why):
    """(lines, did): write each cost-mode auto entry back from prior; a desk flipped by hand is kept."""
    lines, did = [], []
    for desk in fleet_auto.DESKS:
        e = fleet_auto.entry(desk)
        if isinstance(e, dict) and e.get("by") == "cost-mode" and e.get("on") is False:
            st = fleet_auto.restore_entry(desk, prior.get(desk), by="cost-mode", why=why)
            lines.append("%s %s (restored)" % (desk.upper(), st["text"]))
            did.append("%s auto restored (%s)" % (desk.upper(), st["text"]))
        else:
            st = fleet_auto.state(desk)
            who = (e.get("by") if isinstance(e, dict) else None) or "hand"
            lines.append("%s auto kept: %s (changed by %s while cost mode was on)" % (desk.upper(), st["text"], who))
            did.append("%s auto kept as %s set it (%s)" % (desk.upper(), who, st["text"]))
    return lines, did


def _file_parts(cur):
    """The parts a cost-mode.json dict holds (no valid list, from before #267: the default set)."""
    return tuple(_valid_parts(cur.get("parts")) or fleet_roles.COST_DEFAULT_PARTS)


def _valid_parts(raw):
    if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw):
        p, bad = fleet_roles.parse_parts(raw)
        if not bad:
            return list(p)
    return None


def turn_on(by=None, parts=None):
    """(changed, lines). parts: a tuple from fleet_roles.parse_parts (None: the default set, every part but model).
    Off -> on: writes cost-mode.json; with the auto part, snapshots the watch/learn/listen auto entries into autoPrior
    and turns auto off through fleet_auto.set_auto(by="cost-mode"). Already on with the same parts: nothing changes.
    Already on with other parts: the set is replaced; adding auto snapshots and turns it off, dropping auto restores."""
    parts = tuple(parts) if parts is not None else fleet_roles.COST_DEFAULT_PARTS
    cur = _read()
    at = now()
    by = by or os.environ.get("FLEET_NAME") or "human"
    if cur.get("on") is True:
        old = _file_parts(cur)
        if tuple(old) == parts:
            return False, ["cost mode: already on with parts %s (since %s by %s); nothing changed"
                           % (_parts_text(parts), _clock(cur.get("since")), cur.get("by") or "?")] + _env_note(True)
        new = dict(cur, parts=list(parts))
        lines = ["cost mode: on, parts %s (were %s): %s" % (_parts_text(parts), _parts_text(old), _model_note(parts))]
        did = []
        if "auto" in parts and "auto" not in old:
            new["autoPrior"] = _snapshot()
            _write_json(path(), new)  # the snapshot is on disk before auto changes
            lines += _auto_on(new["autoPrior"])
            did.append("WATCH, LEARN and LISTEN auto off")
        elif "auto" not in parts and "auto" in old:
            prior = cur.get("autoPrior") if isinstance(cur.get("autoPrior"), dict) else {}
            al, ad = _auto_restore(prior, "cost mode auto part off")
            lines += al
            did += ad
            new.pop("autoPrior", None)
        _write_json(path(), new)
        _log({"kind": "cost-mode", "at": _iso(at), "by": by, "on": True, "parts": list(parts),
              "text": "cost mode parts %s (were %s)%s" % (_parts_text(parts), _parts_text(old),
                                                         "; " + "; ".join(did) if did else "")})
        return True, lines + _env_note(True)
    rec = {"on": True, "since": _iso(at), "by": by, "parts": list(parts)}
    if "auto" in parts:
        rec["autoPrior"] = _snapshot()
    _write_json(path(), rec)  # the snapshot is on disk before auto changes
    auto_lines = _auto_on(rec["autoPrior"]) if "auto" in parts else []
    text = "cost mode on, parts %s: the parts apply to new launches and reopens; %s" % (_parts_text(parts),
                                                                                         _model_note(parts))
    _log({"kind": "cost-mode", "at": _iso(at), "by": by, "on": True, "parts": list(parts), "text": text})
    lines = ["cost mode: on, parts %s (since %s by %s): the parts apply to new launches and reopens; running lanes "
             "keep their model; %s" % (_parts_text(parts), _clock(_iso(at)), by, _model_note(parts))]
    return True, lines + auto_lines + _env_note(True)


def turn_off(by=None):
    """(changed, lines). With the auto part on, writes each desk's autoPrior entry back (fleet_auto.restore_entry)
    while auto.json still holds the cost-mode entry; a desk flipped by hand is kept. Already off: nothing changes."""
    cur = _read()
    if cur.get("on") is not True:
        return False, ["cost mode: already off; nothing changed"] + _env_note(False)
    at = now()
    by = by or os.environ.get("FLEET_NAME") or "human"
    lines = ["cost mode: off: new launches and reopens use roles.toml and the kit defaults again"]
    did = []
    if "auto" in _file_parts(cur) or isinstance(cur.get("autoPrior"), dict):
        prior = cur.get("autoPrior") if isinstance(cur.get("autoPrior"), dict) else {}
        al, did = _auto_restore(prior, "cost mode off")
        lines += al
    _write_json(path(), {"on": False, "since": _iso(at), "by": by})
    _log({"kind": "cost-mode", "at": _iso(at), "by": by, "on": False,
          "text": "cost mode off: roles.toml and the kit defaults again" + ("; " + "; ".join(did) if did else "")})
    return True, lines + _env_note(False)


def _entry_text(desk, e):
    """The `auto: ...` text an auto.json entry reads as now (None: auto: on)."""
    if not isinstance(e, dict):
        return "auto: on"
    until = fleet_auto._parse(e.get("until"))
    off = e.get("on") is False and not (until and until <= now())
    if not off:
        return "auto: on"
    return fleet_auto.text({"on": False, "since": e.get("since"), "until": e.get("until")})


# ---- spend -----------------------------------------------------------------------------------------------------

def _run_source(cmd):
    """(ok, total, lanes, why) from `sh -c cmd`, bounded; the whole process group is killed on timeout."""
    try:
        timeout = float(os.environ.get("FLEET_COST_SOURCE_TIMEOUT") or SOURCE_TIMEOUT)
    except ValueError:
        timeout = SOURCE_TIMEOUT
    try:
        p = subprocess.Popen(["sh", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return False, None, [], "cost_source did not start: %s" % e
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.communicate()
        return False, None, [], "cost_source timed out after %ss" % _num(timeout)
    if p.returncode != 0:
        return False, None, [], "cost_source exited %d" % p.returncode
    lines = out.decode("utf-8", "replace").splitlines()
    try:
        total = float(lines[0].strip())
    except (IndexError, ValueError):
        return False, None, [], "cost_source printed no number on line 1"
    lanes = []
    for ln in lines[1:]:
        parts = ln.strip().rsplit(None, 1)
        if len(parts) == 2:
            try:
                lanes.append([parts[0], float(parts[1])])
            except ValueError:
                pass
    lanes.sort(key=lambda x: -x[1])
    return True, total, lanes, ""


def spend(settings=None):
    """{"configured", "known", "total", "cap", "pct", "lanes" (top 3 [name, n]), "why", "cached"}."""
    s = fleet_roles.load()[0] if settings is None else settings
    cap, cmd = s.get("cost_cap"), s.get("cost_source")
    if not cap or not cmd:
        return {"configured": False, "known": False, "total": None, "cap": cap, "pct": None, "lanes": [],
                "why": "no cost_cap and cost_source in roles.toml", "cached": False}
    cpath = os.path.join(fleet_roles.state_dir(), "cost-spend.json")
    t = now().timestamp()
    rec, cached = None, False
    try:
        with open(cpath) as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("source") == cmd and 0 <= t - float(c.get("at")) < CACHE_SECS:
            rec, cached = c, True
    except (OSError, ValueError, TypeError):
        pass
    if rec is None:
        ok, total, lanes, why = _run_source(cmd)
        rec = {"source": cmd, "at": t, "ok": ok, "total": total, "lanes": lanes, "why": why}
        try:
            _write_json(cpath, rec)
        except OSError:
            pass
    out = {"configured": True, "known": bool(rec.get("ok")), "total": rec.get("total"), "cap": cap, "pct": None,
           "lanes": (rec.get("lanes") or [])[:3], "why": rec.get("why") or "", "cached": cached}
    if out["known"]:
        out["pct"] = float(out["total"]) * 100.0 / float(cap)
    return out


def _pct(p):
    return "%d%%" % int(math.floor(p + 1e-9))


def spend_line(sp):
    if not sp["configured"]:
        return "spend: no cost_cap and cost_source in roles.toml (the spend guard is off)"
    if not sp["known"]:
        return "spend: unknown (%s); the guard lets launches through" % sp["why"]
    line = "spend: %s of cap %s today (%s)" % (_num(sp["total"]), _num(sp["cap"]), _pct(sp["pct"]))
    if sp["lanes"]:
        line += "; top lanes: " + ", ".join("%s %s" % (n, _num(v)) for n, v in sp["lanes"])
    if sp["pct"] >= 100:
        line += "; WARN over the cap: launches and reopens need --yes"
    elif sp["pct"] >= WARN_PCT:
        line += "; WARN past %d%% of the cap" % WARN_PCT
    return line


def guard(yes=False):
    """(rc, lines for stderr). See the module doc for the exact lines."""
    if not is_on():
        return 0, []
    sp = spend()
    if not sp["configured"]:
        return 0, []
    if not sp["known"]:
        return 0, ["cost mode: spend unknown (%s); launching" % sp["why"]]
    n, m = _num(sp["total"]), _num(sp["cap"])
    if sp["pct"] >= 100:
        if yes:
            return 0, ["WARN spend %s of cap %s today (cost mode): over the cap, launching anyway (--yes)" % (n, m)]
        return 1, ["FAIL spend %s of cap %s today (cost mode): pass --yes to launch anyway" % (n, m)]
    if sp["pct"] >= WARN_PCT:
        return 0, ["WARN spend %s of cap %s today (%s, cost mode)" % (n, m, _pct(sp["pct"]))]
    return 0, []


# ---- status ----------------------------------------------------------------------------------------------------

def _header(mode, raw):
    if mode["source"] == "env":
        h = "cost mode: %s (FLEET_COST_MODE=%s)" % ("on" if mode["on"] else "off", "on" if mode["on"] else "off")
        if "on" in raw and (raw.get("on") is True) != mode["on"]:
            h += "; cost-mode.json says %s" % ("on" if raw.get("on") is True else "off")
        return h
    if mode["source"] == "state":
        return "cost mode: %s (since %s by %s)" % ("on" if mode["on"] else "off", _clock(mode["since"]),
                                                    mode["by"] or "?")
    return "cost mode: off"


def status():
    mode = fleet_roles.cost_mode()
    raw = _read()
    s = fleet_roles.load()[0]
    parts = list(fleet_roles.mode_parts(mode))
    out = {"on": mode["on"], "source": mode["source"], "since": mode["since"], "by": mode["by"], "path": path(),
           "parts": parts, "keys": [], "auto": {}, "lanes": [], "deadZone": [], "spend": None}
    if mode["on"]:
        for role in fleet_roles.MODEL_ROLES:
            for setting in ("model", "wake", "idle_park"):
                if setting not in parts:
                    continue
                pv, why = fleet_roles.preset(setting, role, settings=s)
                if pv is None:
                    continue
                v, src = fleet_roles.resolve(setting, role, cli="claude", settings=s, mode=mode)
                note = "cost-mode" if src == "cost-mode" else (
                    "roles.toml beats cost-mode" if src == "file" else src)
                if role == "worker" and setting == "model" and src == "cost-mode":
                    note = "cost-mode; goal complexity >= %d gets %s" % (
                        fleet_roles.resolve("cost_worker_top_model_min_complexity", settings=s)[0],
                        fleet_roles.COST_TOP_MODEL)
                out["keys"].append({"role": role, "setting": setting, "preset": pv, "value": v, "source": src,
                                    "note": note})
        roster = mesh.load_roster()
        for name in sorted(roster):
            e = roster[name]
            if not isinstance(e, dict) or (e.get("status") or "live") != "live":
                continue
            role, cli = e.get("role"), e.get("cli") or "claude"
            if cli != "claude" or role not in fleet_roles.MODEL_ROLES or "model" not in parts:
                continue
            source = e.get("modelSource")
            if source == "flag" or (source == "file" and e.get("effortSource")):
                continue
            # Rows from before modelSource keep a custom model distinct from the mode-off default.
            if not source and not e.get("effortSource") and e.get("model"):
                off, _ = fleet_roles.resolve(
                    "model", role, cli=cli, settings=s, mode={"on": False}, goal=e.get("goalFile"),
                )
                if e["model"] != off:
                    continue
            want, chosen, _ = fleet_roles.explain(
                "model", role, cli=cli, settings=s, mode=mode, goal=e.get("goalFile"),
                file_model=not e.get("effortSource") or source not in ("kit", "cost-mode"),
            )
            if chosen == "cost-mode" and e.get("model") != want:
                out["lanes"].append({"name": name, "role": role, "model": e.get("model"), "wants": want})
        for role in DESK_ROLES:
            v = fleet_roles.resolve("wake", role, settings=s, mode=mode)[0]
            if isinstance(v, str) and v.startswith("cron:"):
                d = fleet_roles.duration_secs(v[5:])
                if d and DEAD_ZONE[0] < d < DEAD_ZONE[1]:
                    out["deadZone"].append({"role": role, "wake": v})
        out["spend"] = spend(s)
    prior = raw.get("autoPrior") if isinstance(raw.get("autoPrior"), dict) else None
    for desk in fleet_auto.DESKS:
        out["auto"][desk] = {"prior": prior.get(desk) if prior else None, "priorKnown": prior is not None,
                             "priorText": _entry_text(desk, prior.get(desk)) if prior else None,
                             "now": fleet_auto.state(desk)}
    return out


def status_lines(st):
    lines = [_header({"on": st["on"], "source": st["source"], "since": st["since"], "by": st["by"]}, _read())]
    if st["on"]:
        lines.append("parts: %s; %s" % (_parts_text(st["parts"]), _model_note(st["parts"])))
    if not st["on"]:
        lines.append("nothing applied: roles.toml and the kit defaults decide (fleet cost-mode on turns it on)")
        for desk, a in st["auto"].items():
            lines.append("%s %s" % (desk.upper(), a["now"]["text"]))
        return lines
    for k in st["keys"]:
        lines.append("%s %s %s (%s)" % (k["role"], k["setting"], k["value"], k["note"]))
    for desk, a in st["auto"].items():
        if "auto" not in st["parts"]:
            lines.append("%s now: %s (the auto part is off: cost mode leaves it alone)" % (desk.upper(), a["now"]["text"]))
        elif a["priorKnown"]:
            lines.append("%s before: %s; now: %s" % (desk.upper(), a["priorText"], a["now"]["text"]))
        else:
            why = ("FLEET_COST_MODE leaves auto alone" if st["source"] == "env"
                   else "no saved state from fleet cost-mode on")
            lines.append("%s now: %s (%s)" % (desk.upper(), a["now"]["text"], why))
    for ln in st["lanes"]:
        lines.append("lane %s (%s) runs %s; cost mode picks %s (applies at its next launch or reopen%s)"
                     % (ln["name"], ln["role"], ln["model"] or "-", ln["wants"],
                        "; a goal of high enough complexity gets %s" % fleet_roles.COST_TOP_MODEL
                        if ln["role"] == "worker" else ""))
    for dz in st["deadZone"]:
        lines.append("WARN dead zone: %s wake %s is between 5m and 15m, so each wake rebuilds a cold prompt cache; "
                     "use event, a cron of 2m or less, or 20m or more" % (dz["role"], dz["wake"]))
    lines.append(spend_line(st["spend"]))
    return lines


def ls_line():
    mode = fleet_roles.cost_mode()
    if not mode["on"]:
        return ""
    if mode["source"] == "env":
        line = "cost mode: on (FLEET_COST_MODE=on)"
    else:
        line = "cost mode: on (since %s by %s)" % (_clock(mode["since"]), mode["by"] or "?")
    line += ", parts " + _parts_text(fleet_roles.mode_parts(mode))
    sp = spend()
    if sp["configured"]:
        line += ", spend %s of cap" % _pct(sp["pct"]) if sp["known"] else ", spend unknown"
    return line


# ---- CLI -------------------------------------------------------------------------------------------------------

def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write("\n\n".join(__doc__.split("\n\n")[:2]) + "\n")
        return 0 if args else 2
    verb, rest = args[0], args[1:]
    as_json = "--json" in rest
    yes = "--yes" in rest
    extra = [a for a in rest if a not in ("--json", "--yes")]
    parts = None
    if verb == "on" and extra:
        parts, bad = fleet_roles.parse_parts(extra)
        if bad:
            sys.stderr.write("fleet cost-mode: unknown part %s (%s or all)\n"
                             % (" ".join(bad), ", ".join(fleet_roles.COST_PARTS)))
            return 2
        extra = []
    if extra or (yes and verb != "guard"):
        sys.stderr.write("fleet cost-mode: unexpected %s\n" % " ".join(extra or ["--yes"]))
        return 2
    if verb in ("on", "off"):
        changed, lines = turn_on(parts=parts) if verb == "on" else turn_off()
        if as_json:
            print(json.dumps({"changed": changed, "lines": lines, "status": status()}, indent=1))
        else:
            print("\n".join(lines))
        return 0
    if verb == "status":
        st = status()
        if as_json:
            print(json.dumps(st, indent=1))
        else:
            print("\n".join(status_lines(st)))
        return 0
    if verb == "guard":
        rc, lines = guard(yes)
        for ln in lines:
            sys.stderr.write(ln + "\n")
        return rc
    if verb == "is-on":
        return 0 if is_on() else 1
    if verb == "ls-line":
        line = ls_line()
        if line:
            print(line)
        return 0
    sys.stderr.write("fleet cost-mode: unknown verb %s (on|off|status|guard|is-on|ls-line)\n" % verb)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
