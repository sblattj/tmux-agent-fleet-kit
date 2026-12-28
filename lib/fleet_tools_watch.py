"""Who waits for a tool, shown and said (issue #1163). INTERFACES.md, "Lean tools", 9.

  fleet_tools_watch.py ls       NAME<TAB>tools=... [ask=T7:browser 12m] [tools-pending=browser], for each worker and probe
  fleet_tools_watch.py holds LANE   "ask" or "add" while that probe waits for a tool, "answered" just after; read now
  fleet_tools_watch.py remind   an ask nobody answered, an add that can't go on, a roles.toml no lane can start with

`fleet ls` runs the first, `fleet tick` and its 2-minute job the second. waits() is also what keeps tick from saying park,
and missing() looks in a lane's own records for a tool it was started without and called all the same
(lib/fleet_compact_loop.py runs it, for the lanes it looks at anyway).
"""
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import socket
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
ASK_EVERY, ADD_EVERY, ROLES_EVERY = 600, 1800, 1800
TELL_DECIDE = 3     # with this reminder about an ask DECIDE hears of it too, once
LINES = 20          # in one message to ROUTE
LOOK_FOR, ONE_LOOK = 30, 12  # seconds to find out what holds the adds up, all and each; the rest is said without a reason
LANE = re.compile(r"[A-Za-z0-9._-]+\Z")  # a damaged key could print a line for another lane
OPEN, COMING = "open", "coming"  # lib/fleet_tools_ask.py
LATE, GRACE = 1800, 600  # a probe's ask is closed after LATE; were no tick there to close it, it holds the probe GRACE longer


# ---- the row: light, since tick asks it for every lane ------------------------------------------------------------

def _worker(row):
    return row.get("role") in (None, "", "worker")


def _probe(row):
    return row.get("role") == "probe"


def _asks(row):
    """The asks as far as they can be read: one damaged field must not hide that a lane waits."""
    rec = row.get("tools")
    asks = rec.get("asks") if isinstance(rec, dict) else None
    return [a for a in asks if isinstance(a, dict)] if isinstance(asks, list) else []


def _names(*lists):
    return list(dict.fromkeys(n for v in lists if isinstance(v, list) for n in v if isinstance(n, str)))


def _mark(row):
    """Its add, as far as it can be read: lib/fleet_tools_apply.py is stricter, see _add."""
    m = row.get("toolsPending")
    if not isinstance(m, dict) or m.get("laneId") and row.get("laneId") and m["laneId"] != row["laneId"]:
        return None  # none, or an earlier lane's of this name: nobody approved that one for this lane
    return m


def waits(row):
    """(the asks nobody answered, the names that are on their way) of a worker's or a probe's row."""
    if not (_worker(row) or _probe(row)):
        return [], []
    m, asks = _mark(row) or {}, _asks(row)
    return [a for a in asks if a.get("state") == OPEN], \
        _names(m.get("names"), m.get("more"), [a.get("name") for a in asks if a.get("state") == COMING])


def since(ask):
    """From when an ask waits: also from when a yes to it failed and it was opened again, since ROUTE had answered in between."""
    return max(epoch(ask.get("at")), epoch(ask.get("againAt")))


def _within(at, now, limit):
    """Is it less than `limit` ago? `now` can be a little older than the row; a time far ahead is a damaged one."""
    return -GRACE < now - at < limit


def over(lane):
    """Has this probe reported, or was its question closed? One that no probe row knows is taken as open."""
    import fleet_probe
    try:
        states = [r.get("status") for r in fleet_probe.rows() if r.get("lane") == lane]
    except Exception:  # noqa: BLE001  what can't be read stops nobody
        return False
    return bool(states) and not {"queued", "running"} & set(states)


def holds(row, now, lane):
    """What a lane waits for: "ask", "add" or "". A probe is held for that only so long, and only while its question is open:
    it has no goal that would end the wait, and one that was forgotten may not stand open for ever."""
    asks, coming = waits(row)
    if _probe(row):
        asks = [a for a in asks if _within(since(a), now, LATE + GRACE)]
        times = [epoch(a.get("answeredAt")) for a in _asks(row) if a.get("state") == COMING] + [epoch((_mark(row) or {}).get("at"))]
        coming = coming if any(_within(t, now, LATE) for t in times) else []
        if (asks or coming) and over(lane):
            return ""
    return "ask" if asks else "add" if coming else ""


def answered(row, now):
    """When a probe's last ask was answered: its wait ends there, and its idle time starts."""
    times = [epoch(a.get("answeredAt")) for a in _asks(row)] if _probe(row) else []
    return max([t for t in times if now - t > -GRACE] or [0.0])


def probe_holds(lane, now):
    """holds() of a probe lane, read now, for the last look before it is stopped: what its idle time was taken from is older
    than this moment. "answered": an answer has come so lately that its idle time starts anew."""
    import fleet_probe_contract
    row = _roster().get(lane)
    if not isinstance(row, dict) or not _probe(row):
        return ""
    at = answered(row, now)
    return holds(row, now, lane) or ("answered" if at and now - at <= fleet_probe_contract.STALL_SEC and not over(lane) else "")


def to_say(row):
    """Is there something for remind() in this row?"""
    asks, coming = waits(row)
    return bool(asks or coming or _probe(row) and any(a.get("tell") for a in _asks(row)))


def _ends(row):
    """Does its row hold an earlier lane's add? The next tick ends it or makes it this lane's own, so nothing is said until then."""
    import fleet_tools_apply as apply
    try:
        m = apply._mark(row)
        apply.asks._tools("", row)
        return bool(m) and apply._earlier(row, m) and not row.get("nightParked")
    except Exception:  # noqa: BLE001  the tick can't read it either, so nothing ends it
        return False


def _add(row):
    """What the reminder goes by: the add as lib/fleet_tools_apply.py reads it, or a stand-in with `lost` when names are on
    their way by the row and there is no such record, so nothing brings them."""
    names = waits(row)[1]
    if not (_worker(row) or _probe(row)) or not names and not _mark(row):
        return None
    import fleet_tools_apply as apply
    try:
        m = apply._mark(row) if _mark(row) else None
    except Exception:  # noqa: BLE001  one lane's damaged record never keeps the others' reminders back
        m = None
    if m or not names or _ends(row):
        return m
    times = [a.get("answeredAt") or a.get("at") for a in _asks(row) if a.get("state") == COMING]
    return {"id": "lost", "lost": True, "names": names, "at": max(times, key=epoch, default=None)}


def _real(v):
    return type(v) in (int, float) and abs(v) < 1e12  # neither NaN nor Infinity, which JSON can hold here


def wants_browser(row):
    """Was it given the browser by name? `all` doesn't count: it means what the CLI has."""
    rec = row.get("tools") if isinstance(row.get("tools"), dict) else {}
    m = _mark(row) or {}
    given = _names(rec.get("answer"), rec.get("adds"), m.get("names"), m.get("more"))
    return "browser" in given or "mcp:cdp-toolkit" in given


def epoch(v):
    import calendar
    try:
        return float(calendar.timegm(time.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return 0.0


def _now():
    return float(os.environ.get("FLEET_NOW") or time.time())


def _age(at, now):
    s = now - at
    return "?" if not at or s < 0 else "%dm" % (s // 60) if s < 7200 else "%dh" % (s // 3600) if s < 172800 else "%dd" % (s // 86400)


def _word(name):
    """A server's name can come from any project's file, and this goes to a terminal and into desks' messages."""
    name = "".join(c if c.isprintable() else "?" for c in str(name))
    return name if len(name) <= 100 else name[:100] + "..."


def _csv(names):
    return ",".join(_word(n) for n in names)


# ---- fleet ls -----------------------------------------------------------------------------------------------------

def column(row, damaged, now):
    rec, (asks, coming) = row.get("tools"), waits(row)
    if rec is None:
        text = "unanswered" if _probe(row) else "all(old)"
    elif damaged(rec) or not isinstance(rec.get("asks") or [], list) or not isinstance(rec.get("out") or [], list):
        text = "?"
    else:
        adds, out = _names(rec.get("adds")), rec.get("out")
        late = adds if out is None else [n for n in adds if n in out]  # `out` None: it hasn't started here yet
        m = _mark(row) or {}
        told = _names(m.get("names")) if m.get("step") == "telling" else []  # these were seen, only the lane wasn't told yet
        coming = [n for n in _names(coming, late) if n not in told or n in (out or [])]
        text = ("unanswered" if _probe(row) else "all(unanswered)") if rec["answer"] == "unanswered" else _csv(rec["answer"])
        text += "".join("+" + _word(n) for n in adds if n not in late)
        if (row.get("cli") in ("kiro", "agy") or row.get("opencodeApi") == "v2") and not _probe(row) and not text.startswith("all"):
            text += "(has-all)"  # that CLI leaves nothing out, whatever the answer
    text = "tools=" + text
    if asks:
        text += " ask=" + ",".join("%s:%s %s" % (_word(a.get("id")), _word(a.get("name")), _age(epoch(a.get("at")), now)) for a in asks)
    return text + (" tools-pending=" + _csv(coming) if coming else "")


def ls():
    import fleet_launch_tools as launch
    seen, now = {}, _now()

    def damaged(rec):  # the same few answers over and over, and each look builds the list of known names
        key = json.dumps([rec.get("answer"), rec.get("adds")] if isinstance(rec, dict) else None, sort_keys=True)
        if key not in seen:
            seen[key] = launch.damaged(rec)
        return seen[key]
    for name, row in _roster().items():
        if isinstance(row, dict) and (_worker(row) or _probe(row)) and LANE.match(name):
            try:
                if _probe(row) and any(waits(row)) and over(name):  # nobody waits for these any more
                    row = dict(row, toolsPending=None, tools=dict(row["tools"], asks=[]))
                text = column(row, damaged, now)
            except Exception:  # noqa: BLE001  one lane's damaged record never hides the others
                text = "tools=?"
            print("%s\t%s" % (name, text))


def _state():
    import fleet_launch_tools as launch
    return launch.state_dir()


def _json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return d if isinstance(d, dict) else {}


def _roster():
    import fleet_roster
    return _json(fleet_roster.roster_path(_state()))


# ---- the reminders ------------------------------------------------------------------------------------------------

def due(seen, key, at, every, now):
    """Is it time for this reminder? `seen` is what was sent, and what this one leaves there is kept. A time that can't be
    right (damaged, or in the future after a clock went back) starts the wait anew: not a flood, and not silence."""
    st = seen.get(key)
    if not (isinstance(st, dict) and all(_real(st.get(k)) for k in ("last", "n"))):
        if 0 < at <= now and now - at < every:
            seen.pop(key, None)  # its own time says when, nothing to keep yet
            return False
        st = seen[key] = {"last": at if 0 < at <= now else now, "n": 0}
    elif st["last"] > now:
        st["last"] = now
    if now - st["last"] < every:
        return False
    st.update(last=now, n=st["n"] + 1)
    return True


@contextlib.contextmanager
def _alone(path):
    """fleet tick and the 2-minute job can come at the same moment: the second one leaves it to the first."""
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def remind():
    import fleet_pause
    if os.environ.get("FLEET_TICK_READONLY") == "1" or fleet_pause.on():
        return
    state = _state()
    with _alone(os.path.join(state, "tools-remind.lock")) as mine:
        if mine:
            _remind(state, _now())


def asks_over(lane):
    import fleet_mesh as mesh
    import fleet_tools_ask as asks
    try:
        asks.tell_late(lane, over=True)
    except Exception as e:  # noqa: BLE001  as below: the others' reminders go on
        mesh.log("tool asks of %s not looked at: %s: %s" % (lane, type(e).__name__, e))


def _probe_asks(lane, row, now):
    """Close what nobody answered in time, and say what a probe or ROUTE hasn't heard yet. -> its row after that"""
    import fleet_tools_ask as asks
    closed = [asks.close_late(lane, a["id"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))) for a in waits(row)[0]
              if isinstance(a.get("id"), str) and now - since(a) >= LATE]
    if not any(closed) and not any(a.get("tell") for a in _asks(row)):
        return row
    asks.tell_late(lane)
    row = _roster().get(lane)
    return row if isinstance(row, dict) else {}


def _remind(state, now):
    import fleet_mesh as mesh
    path = os.path.join(state, "tools-remind.json")
    was = _json(path)
    seen, keep, lines, late, adds = json.loads(json.dumps(was)), set(), [], [], []
    for lane, row in sorted(_roster().items()):
        if not isinstance(row, dict) or not LANE.match(lane) or row.get("status") in ("done", "archived"):
            continue
        who = "%s:%s" % (lane, row.get("laneId") or "")
        if _probe(row) and to_say(row):
            if over(lane):  # it has reported: no answer helps it now, but ROUTE may not have heard of a close yet
                if any(a.get("tell") for a in _asks(row)):
                    asks_over(lane)
                continue
            try:
                row = _probe_asks(lane, row, now)
            except Exception as e:  # noqa: BLE001  one probe's damaged record never keeps the others' reminders back
                mesh.log("tool asks of %s not looked at: %s: %s" % (lane, type(e).__name__, e))
        for a in waits(row)[0]:
            key = "ask:%s:%s" % (who, a.get("id"))
            keep.add(key)
            if due(seen, key, since(a) if _probe(row) else epoch(a.get("at")), ASK_EVERY, now):
                lines.append(ask_line(lane, a, now) + (". A probe: after %d minutes it finishes without" % (LATE // 60) if _probe(row) else ""))
            if key in seen and seen[key]["n"] >= TELL_DECIDE and not _probe(row) and not seen[key].get("decide"):
                late.append((key, lane, a))
        m = _add(row)
        if m:
            key = "add:%s:%s" % (who, m.get("id"))
            keep.add(key)
            if due(seen, key, epoch(m.get("at")), ADD_EVERY, now):
                adds.append((lane, m))
    broken = roles_broken(state, seen, keep, now)
    seen = {k: v for k, v in seen.items() if k in keep}

    def save():
        tmp = "%s.%d" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(seen, f, indent=1, sort_keys=True)
        os.replace(tmp, path)

    def send(to, text, key=None):
        try:
            mesh.deliver("fleet", to, text, reopen=False, message_key=key)
        except Exception as e:  # noqa: BLE001  one desk that can't be told must not keep the other from hearing it
            mesh.log("tools reminder to %s not written: %s (%s)" % (to, text.replace("\n", " | "), e))
            return False
        print("TOOLS told %s: %s" % (to, text.replace("\n", " | ")))
        return True
    if seen != was:
        save()  # before anything is sent: a run that is cut off, or a full disk, can't send the same one every 2 minutes

    def to_route(lines):
        if len(lines) > LINES:
            lines[LINES:] = ["and %d more: fleet ls shows them" % (len(lines) - LINES)]
        if lines:
            send(mesh.orch_name(), "\n".join(lines))
    to_route(lines)
    for key, lane, a in late:
        # no matter whether ROUTE could be told, or runs at all. The key stays the same, so a lost record repeats nothing
        if send(mesh.desk_name(), decide_line(lane, a, now), "tool-ask-late-%s" % key):
            seen[key]["decide"] = True
            save()
    for to in (mesh.orch_name(), mesh.desk_name()) if broken else ():
        send(to, broken[0], broken[1])
    end = time.time() + LOOK_FOR  # last, since a look at a lane takes a moment and nothing else may wait for it
    to_route([x for x in (add_line(lane, m, now, min(ONE_LOOK, end - time.time())) for lane, m in adds) if x])


def ask_line(lane, a, now):
    return "TOOL-ASK %s: %s still waits for your answer on %s (%s). Yes: fleet tools add %s %s. No: fleet tools deny %s --why TEXT" % (
        _word(a.get("id")), lane, _word(a.get("name")), _age(epoch(a.get("at")), now), shlex.quote(lane),
        shlex.quote(_word(a.get("name"))), shlex.quote(_word(a.get("id"))))


def decide_line(lane, a, now):
    return "TOOL-ASK %s: ROUTE has not answered %s's ask for %s (%s). For the human, in their own shell, if ROUTE doesn't: " \
        "fleet tools add %s %s, or fleet tools deny %s --why TEXT" % (
            _word(a.get("id")), lane, _word(a.get("name")), _age(epoch(a.get("at")), now), shlex.quote(lane),
            shlex.quote(_word(a.get("name"))), shlex.quote(_word(a.get("id"))))


class _Late(BaseException):
    """Not an Exception, so nothing in the look takes it for a failure of its own and goes on."""


def _held_up(lane):
    """(what holds the lane's add up now, what to do about it or None), or None when nobody waits for it."""
    import fleet_tools_apply as apply
    try:
        row = apply._row(lane)
        m = apply._mark(row) if _mark(row) else None
        if not m:
            return None  # it went through a moment ago, or was dropped
        if m["step"] != "waiting":
            return "it was cut off at the step %s, and the next tick goes on with it" % m["step"], "if it stays so: "
        if not apply._alive(lane, row):
            # its next start brings it, and the lane isn't waiting for it
            return ("the lane isn't running, and the next tick opens it", None) if apply._wanted(lane, row, m) else None
        return apply.closeable(lane, row, m)[0] or "nothing any more, so the next tick closes it and opens it again", None
    except (apply.Wait, apply.asks.Refused) as e:
        return str(e), None


def add_line(lane, m, now, look):
    """What holds an add up, looked at now for at most LOOK seconds, not what its record says. None: nobody waits for it."""
    names, do = _names(m.get("names"), m.get("more")) or _names(m.get("missing")), "--now closes it once its turn is over: "
    state, seen = "is approved and still not there", _names(m.get("names")) if m.get("step") == "telling" else []
    if seen:
        more = [n for n in _names(m.get("more")) if n not in seen]
        names, state = seen, "is there, and the lane was not told yet"
    yes = m.get("yes") if isinstance(m.get("yes"), dict) else {}
    said = not m.get("lost") and all(set(_names(yes.get(n)) or [n]) & set(_names(m.get("nowFor"))) for n in names)
    why = "it wasn't looked at this time"
    if not names:
        return None
    if m.get("lost"):
        why, do = "its record in the roster is gone or damaged, so nothing brings it", "say it again: "
    elif look > 0:
        looking = []

        def late(*_):
            if looking:
                raise _Late
        was = signal.signal(signal.SIGALRM, late)
        try:
            try:
                looking.append(1)
                signal.setitimer(signal.ITIMER_REAL, look, 1)  # its state is asked of other programs, and one that hangs must
                held = _held_up(lane)                          # not keep the message from going out
            finally:
                looking.clear()
            if not held:
                return None
            why, do = held[0], held[1] or do
        except _Late:
            why = "its state could not be read in %d s" % look
        except Exception as e:  # noqa: BLE001  the reminder goes out all the same
            why = "can't tell (%s: %s)" % (type(e).__name__, e)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, was)
    why = _word(" ".join(why.split(": fleet tools add ")[0].splitlines()))
    if seen or said:  # the command would change nothing
        todo = "nothing to add: %s" % ("the next tick tells it" + (", and %s comes with the reopen after that" % _csv(more).replace(",", ", ") if more else "") if seen else "--now is said for it already")
    else:
        todo = "%sfleet tools add %s %s --now" % (do, shlex.quote(lane), shlex.quote(",".join(names)))
    return "TOOL-ADD %s: %s %s (%s). What holds it up: %s. Next: %s" % (
        lane, _csv(names).replace(",", ", "), state, _age(epoch(m.get("at")), now), why, todo)


def roles_broken(state, seen, keep, now):
    """(text, message key) when the notice about a roles.toml no lane can start with is due again."""
    note = os.path.join(state, "roles-broken.json")
    if not os.path.lexists(note):
        return None
    import fleet_launch_tools as launch
    errors = launch._broken()
    with launch._lock(note):
        if not errors:  # mended, and no lane has started since
            with contextlib.suppress(FileNotFoundError):
                os.unlink(note)
            return None
        st = _json(note)
    since = st.get("since") if _real(st.get("since")) else 0
    lanes = sorted(st["lanes"]) if isinstance(st.get("lanes"), dict) else []
    key = "roles:%s:%d" % (st.get("what"), since)
    keep.add(key)
    if not due(seen, key, since, ROLES_EVERY, now):
        return None
    findings = list(dict.fromkeys(x for e in errors.values() for x in str(e).splitlines()))
    path = next(iter(errors.values())).file
    return launch.broken_text(path, errors, findings, lanes, _age(since, now) if since else None), "%s:%d" % (key, now)


# ---- a tool that was left out, called all the same ----------------------------------------------------------------

# What the CLI itself answers. A page or a file can hold the same words, but not in these places: only as the result of a
# call to the very tool that isn't there, which no other tool's output can be.
CLAUDE_SAYS = re.compile(r"<tool_use_error>Error: No such tool available: ([A-Za-z0-9_-]+)(?=[.\s<]|\Z)(?!\. \1 is not available inside subagents)")
OPENCODE_SAYS = re.compile(r"The arguments provided to the tool are invalid: Model tried to call unavailable tool '([^']+)'\. Available tools: ")
CODEX_SAYS = re.compile(r"unsupported call: (\S+)\Z")
CODEX_SCRIPT_CALLS = re.compile(r"\btools\.(\w+)\s*\(")  # the newer models call their tools from a script in the tool `exec`
CODEX_SCRIPT_SAYS = re.compile(r"\bTypeError: tools\.(\w+) is not a function")
NEEDLE = {"claude": (b"No such tool available",), "codex": (b"unsupported call: ", b" is not a function")}
FIRST = 8 << 20  # read of a file at the first look; and again before new rows with the needle, for the call they belong to
CODEX_TOOLS = {"agents": ("spawn_agent",)}


def group(cli, raw, out):
    """The name among those left out (`out`) that would have brought the tool RAW, or None."""
    import fleet_tools
    known = {"claude": fleet_tools.CLAUDE, "opencode": fleet_tools.OPENCODE, "codex": CODEX_TOOLS}.get(cli, {})
    for name in out:
        server = fleet_tools.BROWSER if name == "browser" else name[4:] if name.startswith("mcp:") else None
        if server:
            prefix = fleet_tools.opencode_prefix(server)
            if cli == "opencode":
                if raw.startswith(prefix):
                    return name
            elif re.match(r"mcp__(plugin_[A-Za-z0-9-]+_)?(%s|%s)_" % (re.escape(prefix), re.escape(re.sub("_+", "_", prefix))), raw):
                # the second: Claude is said to write a run of _ in a claude.ai connector's name as one; not seen in a session
                return name
        elif raw in known.get(name, ()) or name == "tool:" + raw:
            return name
    return None


def _new_rows(path, at, needle):
    """(where the next look starts, the rows to look at): none unless what is new holds one of the needles."""
    size = os.path.getsize(path)
    at = max(0, size - FIRST) if at is None else at if at <= size else 0
    if at == size:
        return at, []
    with open(path, "rb") as f:
        f.seek(at)
        new = f.read()
        end = at + new.rfind(b"\n") + 1
        if not any(n in new[:end - at] for n in needle):
            return end, []
        f.seek(max(0, at - FIRST))
        text = f.read(end - f.tell())
    rows = []
    for ln in text.splitlines():
        try:
            rows.append(json.loads(ln.decode("utf-8", "replace")))
        except ValueError:
            pass
    return end, [r for r in rows if isinstance(r, dict)]


def _text(content):
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
        content = content[0].get("text")
    return content if isinstance(content, str) else ""


def claude_missing(rows, since):
    calls = {}
    for r in rows:
        m = r.get("message") if isinstance(r.get("message"), dict) else {}
        for b in m.get("content") if isinstance(m.get("content"), list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and m.get("role") == "assistant":
                calls[b.get("id")] = b.get("name")
            elif b.get("type") == "tool_result" and b.get("is_error") is True and _when(r) >= since:
                said = CLAUDE_SAYS.match(_text(b.get("content")))
                if said and said[1] == calls.get(b.get("tool_use_id")):
                    yield said[1]


def codex_missing(rows, since):
    calls = {}
    for r in rows:
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        if p.get("type") == "function_call":
            calls[p.get("call_id")] = p.get("name")
        elif p.get("type") == "function_call_output" and _when(r) >= since:
            said = CODEX_SAYS.match(_text(p.get("output")))
            if said and said[1] == calls.get(p.get("call_id")):
                yield said[1]
        elif p.get("type") == "custom_tool_call" and p.get("name") == "exec":
            calls[p.get("call_id")] = CODEX_SCRIPT_CALLS.findall(str(p.get("input")))
        elif p.get("type") == "custom_tool_call_output" and _when(r) >= since:
            out = p.get("output")
            said = [_text([x]) for x in out] if isinstance(out, list) else [_text(out)]
            # a script can print a file with these words, so the same script must have made the call too
            yield from dict.fromkeys(n for t in said for n in CODEX_SCRIPT_SAYS.findall(t) if n in (calls.get(p.get("call_id")) or ()))


def opencode_missing(messages, since):
    """OpenCode puts a call to a tool it doesn't have down as a call to its own tool `invalid`."""
    for m in messages or []:
        info = m.get("info") if isinstance(m, dict) else None
        if not isinstance(info, dict) or info.get("role") != "assistant":
            continue
        for p in m.get("parts") or []:
            s = p.get("state") if isinstance(p, dict) and p.get("type") == "tool" and p.get("tool") == "invalid" else None
            said = OPENCODE_SAYS.match(s["output"]) if isinstance(s, dict) and isinstance(s.get("output"), str) else None
            if said and _ms(info) >= since:
                yield said[1]


def _ms(info, key="created"):
    t = info.get("time") if isinstance(info.get("time"), dict) else {}
    return t[key] / 1000.0 if type(t.get(key)) in (int, float) else 0.0


def _when(row):
    import fleet_compact_loop
    return fleet_compact_loop.epoch(row.get("timestamp")) if row.get("timestamp") else 0.0


def called(lane, st):
    """The raw names of the missing tools this lane and its subagents called since the last look. ST keeps where that was."""
    cli, since = lane["cli"], lane["since"]
    if cli == "opencode":
        if lane.get("opencodeApi") == "v2":
            return
        import fleet_compact_loop as loop
        was, sid, port = st.get("updated"), lane["session_id"], lane["port"]
        seen = was if isinstance(was, dict) else {}
        now = st["updated"] = dict(seen)
        todo = [loop.oc_session(lane)]  # raises when the server doesn't answer: then nothing else is asked of it
        try:
            todo += loop.http(port, "/session/%s/children" % sid) or []
        except loop.UNREAD:  # an older server without that list: the lane's own calls still count
            pass
        slow = st["slow"] = _names(st.get("slow"))  # the ones that hung, read after the others from then on
        todo = [(s["id"] if i else sid, s) for i, s in enumerate(todo) if isinstance(s, dict) and (not i or isinstance(s.get("id"), str))]
        for key, s in sorted(todo, key=lambda x: slow.index(x[0]) + 1 if x[0] in slow else 0):
            stamp = _ms(s, "updated")
            if stamp and (stamp == seen.get(key) or stamp < since):
                continue
            try:
                msgs = loop.http(port, "/session/%s/message" % key, timeout=15) if key != sid else loop.oc_messages(lane)
                yield from opencode_missing(msgs, since)
                now[key] = stamp
                hung = False
            except loop.UNREAD as e:  # one session that can't be read; it is asked again next time
                hung = isinstance(e, (TimeoutError, socket.timeout))  # two things before Python 3.10
            if key in slow:
                slow.remove(key)
            if hung:
                slow.append(key)
                return  # the others may hang as well, and there are more lanes to look at
        return
    path, find = lane.get("file"), {"claude": claude_missing, "codex": codex_missing}.get(cli)
    if not path or not find:
        return
    was = st.get("at") if isinstance(st.get("at"), dict) else {}
    now = st["at"] = {}
    for f in [path] + (_subagents(path[:-len(".jsonl")]) if cli == "claude" else []):
        key = os.path.relpath(f, os.path.dirname(path))
        try:
            if key not in was and os.path.getmtime(f) < since:
                continue  # from before this start, when the lane may have had other tools
            now[key], rows = _new_rows(f, was.get(key), NEEDLE[cli])
        except OSError:
            continue
        yield from find(rows, since)


def _subagents(session):
    """Their files, also those a workflow started, which lie deeper."""
    return [os.path.join(b, f) for b, _, files in os.walk(os.path.join(session, "subagents"))
            for f in files if f.startswith("agent-") and f.endswith(".jsonl")]


def missing(lane, st, save):
    """TOOL-MISSING to ROUTE, once for each name the lane was started without, called, and has not asked for."""
    tools = lane.get("tools") or {}
    out, asked = _names(tools.get("out")), _names(tools.get("asked"))
    if not out:
        return []
    mine = st.setdefault("missing", {})
    found = mine.setdefault("found", {})  # kept until ROUTE has it: the rows are not read again
    for raw in called(lane, mine):
        name = group(lane["cli"], raw, out)
        if name:
            found.setdefault(name, raw)
    save()
    told, lines = mine.setdefault("told", []), []
    for name, raw in found.items():
        if name in told or name not in out or name in asked or "all" in asked:
            continue
        import fleet_mesh as mesh
        text = "TOOL-MISSING %s %s: it called %s, which it was started without, and has not asked for it. If the work needs it: " \
            "fleet tools add %s %s" % (lane["name"], _word(name), _word(raw), shlex.quote(lane["name"]), shlex.quote(name))
        mesh.deliver("fleet", mesh.orch_name(), text, reopen=False,
                     message_key="tool-missing-%s-%s-%s" % (lane["name"], lane.get("laneId") or lane["session_id"], name))
        told.append(name)
        save()
        lines.append(text)
    return lines


if __name__ == "__main__":
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    if sys.argv[1:2] == ["holds"] and len(sys.argv) == 3:
        print(probe_holds(sys.argv[2], _now()))
        sys.exit(0)
    verb = {"ls": ls, "remind": remind}.get(" ".join(sys.argv[1:]))
    if not verb:
        sys.exit(__doc__)
    verb()
