"""The info pane's simple mode (issue #856, Q1191 pick c): what the pane opens on, with today's five views kept as dev
mode on d.

  one-glance   (the default) NEEDS YOU counts (open calls, outbox drafts to send, open sign-in asks, the oldest
               call), working / waiting / parked counts, DESKS DOWN (#995: the desks that should be up and are not), RECS (#947: what taking each open call's rec does, STALE
               calls, Net, Take all: the cheap calls, never a rec that acts outside the fleet), WORKING rows (doing text, 1h out), WAITING ON YOU rows (the
               lanes in a goal wait on a call that is open on the desk and their own (#887): id, question, age),
               THIS WEEK (left per account with its reset, Kiro's credit plan under them with its reset
               day (#911), whether every goal's rest fits before the weekly reset), DONE TODAY (lanes parked today
               with every phase done), the fleet's last hour and
               last day out, and one cost line from `fleet cost doctor --json` when that verb is on the kit
  tokens       (t) tokens by your yes: each answered call (Qn), the lanes it started, out so far + the rest to
               finish as a bar, what ran without a yes, the total, and the last 24h per call. t again: 24h only,
               then back. The Qn -> lanes link is lib/fleet_lane_decisions.py (the launcher's record, #854) when the
               kit has it; else Q refs in the lane's name and goal text, and the screen says so
  sign-in      while AUTH holds the sign-in slot the one-glance view gives the pane to the sign-in watch:
               lib/fleet_signin_view.py (#858) takeover(now) / lines(state, width, rows, ...) / keys(token, state)
               when the kit has it, else a text stand-in from AUTH's slot.json and the auth log (the number to
               match in big digits)

The cost line never blocks the pane: `fleet cost doctor --json --since 24h` runs detached at most every
COST_EVERY seconds (bounded by COST_TIMEOUT) into $FLEET_STATE/info-pane/cost-doctor.json, and the pane reads that
file. Exit 1 with JSON is a run with findings; anything else (exit 2: no such verb) is "not on this kit" and draws
no line. $FLEET_INFO_COST_CMD (a command line) replaces the command, empty turns the line off.

Tokens only, never money. Read-only apart from what a key runs. Drawn plain (every line cut to the width first),
then painted when color is on, so color never widens a line.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_call_shown  # noqa: E402
import fleet_info_pane_errors as errors  # noqa: E402

COST_EVERY = 900        # seconds between cost doctor runs
COST_TIMEOUT = 180      # a run older than this is dead: its lock no longer holds
WEEK_SECS = 7 * 86400
DAY_SECS = 86400
NARROW = 64             # below this many columns the phone layout draws
TOKENS_MODES = ("7d", "24h")
LANES_PER_YES = 3       # lane rows under a yes in the tokens view; the rest fold to one line


def k(n):
    import fleet_info_pieces as pieces
    return pieces.k(n)


def width_of(text):
    try:
        import fleet_lane_view as lv
        return sum(map(lv.columns, text))
    except Exception:
        return len(text)


def cut(text, width):
    """text cut to width display columns, a > marking the cut."""
    text = str(text)
    if width_of(text) <= width:
        return text
    out = ""
    for ch in text:
        if width_of(out + ch) > max(0, width - 1):
            break
        out += ch
    return out + ">" if width > 0 else ""


def lr(left, right, width):
    """left and right on one line, right flush to the edge; left is cut first."""
    if not right:
        return cut(left, width)
    left = cut(left, max(0, width - width_of(right) - 1))
    return left + " " * max(1, width - width_of(left) - width_of(right)) + right


def secs_of(text):
    """'42h', '2h05m', '3d', '40m', '15s' as seconds; None when it isn't one."""
    parts = re.findall(r"(\d+)\s*([dhms])", str(text or ""))
    if not parts:
        return None
    return sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u] for n, u in parts)


def age(secs):
    if secs is None:
        return "?"
    secs = max(0, int(secs))
    if secs < 3600:
        return "%dm" % (secs // 60)
    if secs < 2 * 86400:
        return "%dh" % (secs // 3600)
    return "%dd" % (secs // 86400)


def epoch(iso):
    if not iso:
        return None
    try:
        from fleet_probe import to_epoch
        return to_epoch(iso)
    except Exception:
        return None


def clock(at, fmt="%H:%M"):
    t = epoch(at) if isinstance(at, str) else at
    return time.strftime(fmt, time.localtime(t)) if t else "?"


# ---------------------------------------------------------------- data

def all_lanes(m):
    return list(m.get("lanes") or []) + list((m.get("parked") or {}).get("lanes") or [])


def calls_of(m):
    cv = m.get("callsView")
    if not cv:
        return None
    return [c for g in cv.get("groups") or [] for c in g.get("calls") or []]


def human_rows(m):
    """The WAITING ON YOU rows: each lane in a goal wait with a call that is open on the desk and its own (#887), with
    only those calls. Live lanes first, then the parked ones, the young parked waits last. The count, the rows and
    the keys all read this one list."""
    out = []
    for p in (m.get("pinned") or []) + ((m.get("parked") or {}).get("waits") or []):
        calls = [c for c in p.get("calls") or [] if c.get("human")]
        if calls:
            out.append(dict(p, calls=calls))
    return out


def call_notes(m):
    """What the rows leave out: open calls with no row (a lane still at work, or a desk's own), and a call store that
    can't be read, so no real call is hidden without a word."""
    cs = m.get("callStore") or {}
    if cs.get("why"):
        return ["? can't read the call store (%s): what waits on you is unknown" % cs["why"]]
    shown = {c["id"] for p in human_rows(m) for c in p["calls"]}
    more = sum(1 for i in cs.get("open") or [] if i not in shown)
    out = ["+%d more open call%s (c: the calls)" % (more, "" if more == 1 else "s")] if more else []
    if cs.get("damaged"):
        out.append("? %d unreadable row%s in the call store: a call may be missing" % (
            cs["damaged"], "" if cs["damaged"] == 1 else "s"))
    return out


def wrap(text, width, indent, first=""):
    """first + text as lines of at most width display columns, words kept whole where they fit; lines after the first
    start with indent spaces (issue #947: RECS lines wrap, never cut)."""
    out, cur, lead = [], "", first
    for word in str(text).split():
        room = max(8, width - (width_of(lead) if not out else indent))
        if cur and width_of(cur + " " + word) > room:
            out.append(cur)
            cur = ""
            room = max(8, width - indent)
        while width_of(word) > room:  # a word wider than the line: split it
            head = ""
            for ch in word:
                if width_of(cur + head + ch) > room:
                    break
                head += ch
            out.append(cur + head)
            cur, word = "", word[len(head):]
            room = max(8, width - indent)
        cur = cur + " " + word if cur else word
    out.append(cur)
    return [(lead if i == 0 else " " * indent) + ln for i, ln in enumerate(out)]


def _num(cid):
    d = re.sub(r"\D", "", str(cid))
    return int(d) if d else 0


def _plain(text):
    """An asker's words for the pane: terminal escapes and control characters out, spaces folded."""
    try:
        from fleet_decide_queue import plain
        return plain(text)
    except Exception:
        return " ".join("".join(ch for ch in str(text or "") if ch.isprintable() or ch.isspace()).split())


def recs(m):
    """Issue #947: what taking each open call's rec does, from the calls model (None when it can't be read).
    {"rows": [{id, rec, text, posts, impact, take}] (not stale, by number), "stale": [ids], "take": ["12a"] (the cheap
    calls whose rec posts nothing), "held": [ids] (a rec left out of take), "outside": [ids] (a rec that posts or
    sends), "norec": [ids]}."""
    calls = calls_of(m)
    if calls is None:
        return None
    seen, rows, stale_ids = set(), [], []
    for c in sorted(calls, key=lambda c: _num(c.get("id"))):
        cid = str(c.get("id"))
        if cid in seen:
            continue
        seen.add(cid)
        if c.get("stale"):
            stale_ids.append(cid)
            continue
        rec = c.get("rec")
        impact = _plain(c.get("recImpact"))
        if not rec:
            text = "no rec"
        elif impact:
            text = impact
        else:
            text = "%s (no impact line)" % (_plain(c.get("recText")) or "rec %s" % rec)
        posts = bool(rec and c.get("recPosts", True))
        # Q1330: Take all takes only what the kit's own batch would (lc's cheap flag: no unchecked claims, not urgent,
        # no option that posts), and never a rec whose own words or impact post (recPosts)
        rows.append({"id": cid, "label": fleet_call_shown.lead(c), "rec": rec, "text": text, "posts": posts, "impact": bool(impact),
                     "take": bool(rec and not posts and c.get("cheap") is True)})
    take = ["%d%s" % (_num(r["id"]), r["rec"]) for r in rows if r["take"]]
    return {"rows": rows, "stale": stale_ids, "take": take, "held": [r["id"] for r in rows if r["rec"] and not r["take"]],
            "outside": [r["id"] for r in rows if r["posts"]],
            "norec": [r["id"] for r in rows if not r["rec"]]}


def recs_lines(m, width, cap=None):
    """Issue #947: the RECS section, [] when there is no open call (or the calls can't be read: NEEDS YOU says ?).
    One wrapped line per call (a leading ! on a rec that posts or sends), the STALE ones on one line, then Net and
    Take all. Take all holds only the cheap calls (lc's rule: no unchecked claims, not urgent, no option that posts)
    whose rec posts or sends nothing, never a stale or no-rec call; it names what it leaves out. At most cap call lines, the rest folded to one "+N more" line."""
    r = recs(m)
    if not r or not (r["rows"] or r["stale"]):
        return []
    out = [Line("RECS", "dim")]
    id_w = max([len(x["id"]) for x in r["rows"]] + [3])
    rows, more = _capped(r["rows"], cap, None)
    if more and r["stale"]:  # folded: the STALE ids join the +N line
        more += len(r["stale"])
    for x in rows:
        pre = ("! " if x["posts"] else "  ") + x["id"].ljust(id_w) + "  "
        kind = "bad" if x["posts"] else "dim" if not x["rec"] else None
        out += [Line(ln, kind) for ln in wrap(x["label"] + x["text"], width, len(pre), pre)]
    if more:
        out.append(Line("  +%d more recs (c: the calls)" % more, "dim"))
    elif r["stale"]:
        out += [Line(ln, "dim") for ln in wrap("(%s): nothing happens until their askers refresh them." %
                                               ", ".join(r["stale"]), width, 2, "STALE ")]
    if width < NARROW:  # the phone layout: the same counts and picks, short words
        net = ["%d to take" % len(r["take"])] + (["%d yours (%d ! outside)" % (len(r["held"]), len(r["outside"]))
                                                   if r["outside"] else "%d yours" % len(r["held"])] if r["held"] else []) + (
            ["%d no rec" % len(r["norec"])] if r["norec"] else []) + (["%d stale" % len(r["stale"])] if r["stale"] else [])
        out += [Line(ln, None) for ln in wrap(", ".join(net), width, 5, "Net: ")]
        take = (" ".join(r["take"]) if r["take"] else "none") + (
            " (left for you: %s)" % ", ".join(r["held"]) if r["held"] else "")
        out += [Line(ln, "title") for ln in wrap(take, width, 10, "Take all: ")]
        return out
    net = ["Take all answers %d call%s" % (len(r["take"]), "" if len(r["take"]) == 1 else "s")]
    if r["outside"]:
        net.append("%d act%s outside the fleet (post, send, merge), left for your own pick" % (
            len(r["outside"]), "s" if len(r["outside"]) == 1 else ""))
    other = len(r["held"]) - len(r["outside"])
    if other:
        net.append("%d more left for your own pick (unchecked claims, urgent, or an option that posts)" % other)
    if r["norec"]:
        net.append("%d %s no rec" % (len(r["norec"]), "has" if len(r["norec"]) == 1 else "have"))
    if r["stale"]:
        net.append("%d stale do%s nothing" % (len(r["stale"]), "es" if len(r["stale"]) == 1 else ""))
    out += [Line(ln, None) for ln in wrap("; ".join(net) + ".", width, 5, "Net: ")]
    take = " ".join(r["take"]) if r["take"] else "nothing safe to take"
    if r["held"]:
        take += " (left for your own pick: %s)" % ", ".join(r["held"])
    out += [Line(ln, "title") for ln in wrap(take, width, 10, "Take all: ")]
    return out


def drafts_of(m):
    rows = m.get("outbox")
    if not isinstance(rows, list):
        return None
    # issue #950: the queue's rule (fleet_decide_send.need) over each row's status entry, so both say the same "to send"
    try:
        import fleet_decide_send as desk
    except Exception:
        return None
    return sum(1 for r in rows if isinstance(r, dict) and desk.need(
        {"state": r.get("status"), "number": r.get("number"), "unread": r.get("unread"), "held": r.get("held")}) == "to send")


def signin_asks():
    try:
        import fleet_auth
        return len(fleet_auth.open_asks())
    except Exception:
        return None


def needs(m):
    calls = calls_of(m)
    oldest = None
    for c in calls or []:
        s = secs_of(c.get("age"))
        if s is not None and (oldest is None or s > oldest[0]):
            oldest = (s, str(c.get("id")))
    return {"calls": None if calls is None else len(calls), "drafts": drafts_of(m), "snoozed": len(m.get("outboxSnoozed") or []), "signins": signin_asks(),
            "oldest": oldest}


def done_today(m, now):
    """Lanes parked today (local date) with every phase done, newest first."""
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    out = []
    for r in (m.get("parked") or {}).get("lanes") or []:
        ph = r.get("phases") or {}
        t = epoch(r.get("lastAt"))
        if not t or time.strftime("%Y-%m-%d", time.localtime(t)) != today:
            continue
        if not ph.get("total") or ph.get("done") != ph.get("total"):
            continue
        out.append({"name": r["name"], "out": r.get("soFarOut"), "at": t})
    return sorted(out, key=lambda x: -x["at"])


# ---- the Qn -> lanes link

QREF = re.compile(r"(?<![A-Za-z0-9])[Qq](\d{2,})(?![0-9])")


def link_module():
    try:
        import fleet_lane_decisions as ld
        return ld if hasattr(ld, "lanes_by_decision") else None
    except Exception:
        return None


def guess_q(row, roster_entry=None):
    """The fallback (before #854 lands): a q<N> at the end of the lane's name, else the first Q ref in its goal
    text."""
    mt = re.search(r"-q(\d{2,})$", row.get("name") or "", re.I)
    if mt:
        return "Q" + mt.group(1)
    for text in (row.get("task"), (roster_entry or {}).get("goal"), (roster_entry or {}).get("task")):
        mt = QREF.search(text or "")
        if mt:
            return "Q" + mt.group(1)
    return None


def yes_link(m, roster=None):
    """({lane name: Qn}, source): source is "launcher" (lib/fleet_lane_decisions.py) or "guess"."""
    ld = link_module()
    names = {r["name"] for r in all_lanes(m)}
    if ld is not None:
        try:
            by = ld.lanes_by_decision(roster) if roster is not None else ld.lanes_by_decision()
            got = {}
            for q, lanes in sorted(by.items(), key=lambda kv: int(re.sub(r"\D", "", kv[0]) or 0)):
                for n in lanes:
                    got.setdefault(n, q if str(q).upper().startswith("Q") else "Q%s" % q)
            # a lane the launcher has no id for (an old row, before the backfill) still gets the guess
            for r in all_lanes(m):
                if r["name"] not in got:
                    q = guess_q(r, (roster or {}).get(r["name"]))
                    if q:
                        got[r["name"]] = q
            return {n: q for n, q in got.items() if n in names}, "launcher"
        except Exception:
            pass
    got = {}
    for r in all_lanes(m):
        q = guess_q(r, (roster or {}).get(r["name"]))
        if q:
            got[r["name"]] = q
    return got, "guess"


_QUESTIONS = {"key": None, "rows": {}}


def questions(path=None):
    """{Qn: question} from the call store (decisions.jsonl), read again only when the file changes."""
    if path is None:
        import fleet_mesh as mesh
        path = os.path.join(mesh.state_dir(), "decisions.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_mtime, st.st_size)
    if _QUESTIONS["key"] != key:
        rows = {}
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("id") and r.get("question"):
                    rows[str(r["id"])] = " ".join(str(r["question"]).split())
        _QUESTIONS.update(key=key, rows=rows)
    return _QUESTIONS["rows"]


def answers(path=None):
    """{Qn: (answer time, the answer's words)} from the decisions log, the last answer per id. The words of an answer
    given outside DECIDE say so."""
    import fleet_mesh as mesh
    if path is None:
        path = os.path.join(mesh.state_dir(), "decisions-log.jsonl")
    out = {}
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("takenBack"):
                    out.pop(str(r.get("id")), None)
                elif isinstance(r, dict) and r.get("id") and r.get("verbatim"):
                    mark = " (answered elsewhere)" if mesh.is_elsewhere(r) else ""
                    out[str(r["id"])] = (r.get("at"), str(r["verbatim"]) + mark)
    except OSError:
        pass
    return out


def yes_words(verbatim):
    """'a: yes: start a writing lane' -> 'yes: start a writing lane' (the option letter dropped)."""
    text = re.sub(r"^\s*[a-z]\s*[:.)]\s*", "", verbatim or "", flags=re.I).strip()
    return text or (verbatim or "").strip()


def by_yes(m, now, link, source, said, window="7d", asked=None):
    """Rows per Qn over the window: {id, title, at, lanes: [{name, state, so, rest}], so, rest, h24}."""
    span = WEEK_SECS if window == "7d" else DAY_SECS
    groups, other = {}, 0
    for r in all_lanes(m):
        t = epoch(r.get("lastAt"))
        if not t or now - t > span:
            continue
        live = r.get("state") not in ("park", "stop") and r.get("burnState") not in ("parked", "stopped")
        so = r.get("soFarOut") if window == "7d" else r.get("h24Out")
        rest = ((r.get("rest") or {}).get("out") if live else 0) or 0
        q = link.get(r["name"])
        if not q:
            other += r.get("h24Out") or 0
            continue
        g = groups.setdefault(q, {"id": q, "lanes": [], "so": 0, "rest": 0, "h24": 0})
        done = bool(r.get("phases")) and (r["phases"].get("done") == r["phases"].get("total"))
        g["lanes"].append({"name": r["name"], "live": live, "done": done or not live, "so": so or 0, "rest": rest})
        g["so"] += so or 0
        g["rest"] += rest
        g["h24"] += r.get("h24Out") or 0
    for q, g in groups.items():
        at, words = said.get(q, (None, None))
        g["title"] = (asked or {}).get(q) or (yes_words(words) if words else None)
        g["answer"] = words
        g["at"] = at
    rows = sorted(groups.values(), key=lambda g: (-(g["so"] + g["rest"]), g["id"]))
    desks = sum(d.get("h24Out") or 0 for d in m.get("desks") or [])
    return {"rows": rows, "desks24": desks, "other24": other, "source": source, "window": window}


# ---- the cost line

def cost_cmd():
    raw = os.environ.get("FLEET_INFO_COST_CMD")
    if raw is not None:
        return shlex.split(raw) if raw.strip() else None
    return [os.path.join(os.path.dirname(HERE), "bin", "fleet"), "cost", "doctor", "--json", "--since", "24h"]


def cost_dir():
    import fleet_mesh as mesh
    return os.path.join(mesh.state_dir(), "info-pane")


def cost_paths():
    d = cost_dir()
    return os.path.join(d, "cost-doctor.json"), os.path.join(d, "cost-doctor.lock")


def read_cost(now=None):
    """The cached run: {"at", "ok": dict|None, "why": text|None} or None when there is none yet."""
    path, _ = cost_paths()
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def refresh_cost(now, spawn=True):
    """Start one detached run when the cache is older than COST_EVERY and no run holds the lock. Returns True when
    it started one."""
    cmd = cost_cmd()
    if not cmd:
        return False
    path, lock = cost_paths()
    got = read_cost()
    if got and now - (got.get("ranAt") or 0) < COST_EVERY:
        return False
    try:
        with open(lock) as f:
            held = float(f.read().split()[1])
        if now - held < COST_TIMEOUT:
            return False
    except (OSError, ValueError, IndexError):
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(lock, "w") as f:
        f.write("%d %f\n" % (os.getpid(), now))  # pid and start time: a run older than COST_TIMEOUT is dead
    if not spawn:
        return True
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--refresh-cost"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def run_cost(now=None):
    """The detached run itself: the command with a bound, its JSON (exit 0, or 1 = findings) into the cache."""
    path, lock = cost_paths()
    now = time.time() if now is None else now
    out = {"ranAt": now, "ok": None, "why": None}
    try:
        p = subprocess.run(cost_cmd(), capture_output=True, text=True, timeout=COST_TIMEOUT - 10,
                           stdin=subprocess.DEVNULL)
        if p.returncode in (0, 1):
            try:
                out["ok"] = json.loads(p.stdout)
            except ValueError:
                out["why"] = "unreadable output"
        else:
            out["why"] = "absent" if p.returncode == 2 else "exit %d" % p.returncode
    except subprocess.TimeoutExpired:
        out["why"] = "timed out"
    except OSError as e:
        out["why"] = "absent: %s" % type(e).__name__
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".%d.tmp" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(out, f)
    os.replace(tmp, path)
    try:
        os.remove(lock)
    except OSError:
        pass
    return out


def tok_total(t):
    if isinstance(t, dict):
        return sum(v for kk, v in t.items() if kk in ("in", "cacheWrite", "cacheRead", "out") and isinstance(v, (int, float)))
    return t if isinstance(t, (int, float)) else 0


def cost_summary(d):
    """The doctor's JSON as {tokens, rebuild (share 0-1 or None), top: [(seat, tokens)], findings}."""
    seats = [s for s in d.get("seats") or [] if isinstance(s, dict)]
    tokens = sum(tok_total(s.get("tokens")) for s in seats)
    waste = sum((s.get("cacheWaste") or {}).get("tokens") or 0 for s in seats if isinstance(s.get("cacheWaste"), dict))
    writes = sum((s.get("cacheWaste") or {}).get("cacheWrite") or 0 for s in seats
                 if isinstance(s.get("cacheWaste"), dict))
    top = sorted(((s.get("seat") or "?", tok_total(s.get("tokens"))) for s in seats), key=lambda x: -x[1])[:3]
    return {"tokens": tokens, "rebuild": (waste / writes) if writes else None, "top": [t for t in top if t[1]],
            "findings": len(d.get("findings") or [])}


def cost_line(got, width):
    """'' when there is nothing to say (the verb is absent, or the line is off)."""
    if got is None:
        return "cost  reading (fleet cost doctor, in the background)" if cost_cmd() else ""
    if not got.get("ok"):
        why = got.get("why") or ""
        return "" if why.startswith("absent") else "cost  ? (fleet cost doctor: %s)" % why
    s = cost_summary(got["ok"])
    parts = ["cost 24h %s tokens" % k(s["tokens"])]
    if s["rebuild"] is not None:
        parts.append("rebuild %d%%" % round(100 * s["rebuild"]))
    if s["top"]:
        parts.append("top " + ", ".join("%s %s" % (n, k(v)) for n, v in s["top"]))
    parts.append("%d finding%s" % (s["findings"], "" if s["findings"] == 1 else "s"))
    line = "  ".join(parts)
    if width_of(line) > width and s["top"]:  # narrow: the top seat only
        parts[-2] = "top %s %s" % (s["top"][0][0], k(s["top"][0][1]))
        line = "  ".join(parts)
    if width_of(line) > width and s["top"]:  # phone width: no seats, the count still shows
        del parts[-2]
        line = "  ".join(parts)
    return line


# ---- the sign-in takeover

def signin_module():
    try:
        import fleet_signin_view as sv
        return sv if hasattr(sv, "takeover") and hasattr(sv, "lines") else None
    except Exception:
        return None


def signin_state(now):
    """The sign-in in progress, or None: lib/fleet_signin_view.py's takeover(now) when the kit has it (#858), else
    the stand-in from AUTH's slot.json and log. A slot older than FLEET_AUTH_SLOT_SECS is a crashed sign-in, and a
    sign-in with an `ended` row is over: none. A failing view falls back to the stand-in, never a stuck takeover."""
    sv = signin_module()
    if sv is not None:
        try:  # #858 takes an aware datetime for now, not epoch seconds
            import datetime
            return sv.takeover(datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
        except Exception:
            pass
    try:
        import fleet_auth
        slot = fleet_auth.read_slot()
        if not slot or not slot.get("id"):
            return None
        started = epoch(slot.get("at"))
        if started and now - started > fleet_auth.slot_secs():
            return None
        got = {"standIn": True, "id": slot["id"], "what": slot.get("what"), "site": slot.get("site"),
               "for": slot.get("for"), "by": slot.get("by"), "flow": slot.get("flow"), "ask": None, "match": None,
               "at": slot.get("at")}
        for r in fleet_auth.read_log():
            if r.get("id") != slot["id"]:
                continue
            if r.get("event") == "ended":
                return None
            if r.get("event") == "number-shown" and r.get("match"):
                got["match"] = r["match"]
            for key in ("ask", "what", "site", "for", "flow"):
                if r.get(key) and not got.get(key):
                    got[key] = r[key]
        return got
    except Exception:
        return None


def signin_body(state, width, rows, color=False):
    sv = signin_module()
    if sv is not None and not state.get("standIn"):
        try:
            try:  # #858: text only here; the picture (kitty or symbols) is fleet signin-view's own loop
                got = sv.lines(state, width, rows, color=color, frame=None, gfx="text", picture=False)
            except TypeError:
                got = sv.lines(state, width, rows, color=color)
            return [cut(x, width) for x in got][:rows]
        except Exception as e:
            return ["the sign-in view failed: %s" % type(e).__name__]
    import fleet_auth
    out = []
    who = state.get("for") or state.get("by") or "?"
    out.append(cut("asked by %s (%s%s)" % (who, state.get("ask") or state.get("id") or "?",
                                           (", " + state["what"]) if state.get("what") else ""), width))
    out.append("")
    out.append(cut("AUTH is signing in%s, started %s" % (
        (" (%s)" % state["flow"]) if state.get("flow") else "", clock(state.get("at"))), width))
    out.append("")
    if state.get("match"):
        out.append("NUMBER TO MATCH on your phone")
        out += [cut("  " + x, width) for x in fleet_auth.big(str(state["match"])).splitlines()]
    else:
        out.append("no number to match yet")
    out.append("")
    out.append(cut("a push nobody announced is logged as an anomaly", width))
    out.append(cut("(text stand-in: the sign-in view, lib/fleet_signin_view.py, is not on this kit)", width))
    return out[:rows]


def collect(m, now, roster=None):
    """The simple mode's own data, added to the pane's model in place (m["glance"])."""
    g = {"needs": needs(m), "done": done_today(m, now), "signin": signin_state(now), "cost": None}
    try:
        g["cost"] = read_cost()
        refresh_cost(now)
    except Exception:
        g["cost"] = {"ok": None, "why": "unreadable cache"}
    try:
        link, source = yes_link(m, roster)
        said, asked = answers(), questions()
        g["yes"] = {w: by_yes(m, now, link, source, said, w, asked) for w in TOKENS_MODES}
    except Exception as e:
        g["yes"] = {"error": type(e).__name__}
    m["glance"] = g
    return m


# ---------------------------------------------------------------- drawing

class Line(str):
    """A drawn line with a paint style and the item it shows (enter's target)."""
    def __new__(cls, text, style=None, item=None):
        s = str.__new__(cls, text)
        s.style, s.item = style, item
        return s


STYLE = {"head": "\x1b[1;38;5;255;48;5;236m", "title": "\x1b[1m", "dim": "\x1b[38;5;245m", "work": "\x1b[32m",
         "wait": "\x1b[33m", "good": "\x1b[1;32m", "bad": "\x1b[1;31m", "keys": "\x1b[30;42m", "big": "\x1b[1;33m"}


def bar(frac, rest_frac, cells, gl):
    used = max(0, min(cells, round(frac * cells)))
    rest = max(0, min(cells - used, round(rest_frac * cells)))
    return gl["used"] * used + gl["rest"] * rest + gl["empty"] * (cells - used - rest)


def head(title, width, m, narrow):
    right = ("d=dev " if narrow else "simple  d=dev mode  ") + clock(m.get("at"))
    return Line(lr(title, right, width), "head")


PLAN_IDS = ("sub:kiro",)  # issue #911: view 5's credit-plan rows; the weekly accounts already have their own lines


def plan_rows(m, weekly):
    """Issue #911: view 5's credit-plan rows (m["subs"], lib/fleet_usage_subs.py kiro_row; PLAN_IDS, and a row of
    theirs that failed to build): Kiro's monthly credits. Every other row (a Claude account, a proxied backend, codex,
    a no-reader CLI) stays in view 5 only: the weekly accounts above already draw what has a weekly reading."""
    out = []
    for r in m.get("subs") or []:
        if not isinstance(r, dict) or not r.get("name") or r["name"] in weekly:
            continue
        rid = str(r.get("id") or "")
        if any(rid == p or rid.startswith(p + ":") for p in PLAN_IDS):
            out.append(r)
    return out


def plan_line(r, m, narrow):
    """(left fraction or None, tail) for a plan row: what is left of the plan and the day it resets, else the row's
    own word (no reading, check failed, job off) or stale reading."""
    acct = r.get("account") if isinstance(r.get("account"), dict) else None
    if r.get("stale"):
        return None, "stale reading"
    pct = acct.get("percent") if acct else None
    if not isinstance(pct, (int, float)) or isinstance(pct, bool):
        word = r.get("left") if isinstance(r.get("left"), str) else "?"
        return None, word
    left = max(0.0, 100.0 - pct)
    if narrow:
        return left, "%d%%" % round(left)
    at = epoch(m.get("at")) or time.time()
    reset = r.get("reset")
    when = (", resets " + clock(at + reset, "%b %d")) if isinstance(reset, (int, float)) and not isinstance(
        reset, bool) else ""
    return left, "%d%% left%s%s" % (round(left), when, " (old)" if r.get("old") else "")


def week_lines(m, width, narrow, gl):
    f = m.get("fleet") or {}
    weekly = f.get("weekly") or {}
    out = []
    try:
        plans = plan_rows(m, weekly)
    except Exception:  # view 5 shows the rows; the home view must not fail on them
        plans = []
    if not weekly and not plans:
        return out
    name_w = max(len(n) for n in list(weekly) + [r["name"] for r in plans])
    cells = 10 if narrow else max(10, min(30, width - 50))
    label = "WEEK " if narrow else "THIS WEEK  "
    first_reset = None
    for i, r in enumerate(plans):
        left, tail = plan_line(r, m, narrow)
        pre = (label if not weekly and i == 0 else " " * len(label)) + r["name"].ljust(name_w) + " "
        b = bar(left / 100.0, 0, cells, gl) if left is not None else gl["empty"] * cells
        plans[i] = Line(cut(pre + b + " " + tail, width), None)
    if not weekly:
        return plans
    for i, (n, w) in enumerate(weekly.items()):
        w = w or {}
        left = w.get("leftPercent")
        pre = (label if i == 0 else " " * len(label)) + n.ljust(name_w) + " "
        if w.get("stale"):
            tail = "stale reading"
        elif left is None:
            tail = "?"
        else:
            reset = clock(w.get("resetsAt"), "%a %H:%M") if w.get("resetsAt") else None
            first_reset = first_reset or reset
            tail = "%d%%" % round(left) if narrow else "%d%% left%s" % (round(left), (", resets " + reset) if reset else "")
        b = bar((left or 0) / 100.0, 0, cells, gl) if left is not None and not w.get("stale") else gl["empty"] * cells
        out.append(Line(cut(pre + b + " " + tail, width), None))
    out += plans  # issue #911: a credit plan under the weekly accounts; the fit line below is the weekly reset's
    fits = f.get("fitsBeforeReset")
    word = "yes" if fits is True else "no" if fits is False else "?"
    rest = f.get("restOut")
    if narrow:
        text = " " * len(label) + ("resets %s  " % first_reset if first_reset else "") + "fits: " + word
    else:
        text = " " * len(label) + "all goals fit before the reset: %s%s" % (
            word, ("  (rest of every goal ~%s out)" % k(rest)) if rest is not None else "")
    out.append(Line(cut(text, width), "good" if fits is True else "bad" if fits is False else "dim"))
    return out


def glance_lines(m, width, st, gl, room=None):
    """The one-glance view's lines (header first, keys line not included), at most room lines when room is given:
    DONE TODAY folds first, then the relay files, then RECS (issue #947: down to its Net and Take all lines), then
    WORKING, then WAITING, each to a "+N more" line, so the week gauge, the out totals and the cost line always show.
    Items: lane:<name>."""
    caps = {"done": None, "files": None, "work": None, "wait": None, "recs": None}
    while True:
        out = _glance(m, width, st, gl, caps)
        if room is None or len(out) <= room:
            return out
        for key in ("done", "files", "recs", "work", "wait"):  # issue #947: RECS folds to its Net and Take all lines alone
            n = _section_len(m, key) if caps[key] is None else caps[key]
            if n > (0 if key == "recs" else 1):
                caps[key] = n - 1
                break
        else:
            return out


def _section_len(m, key):
    if key == "done":
        return len((m.get("glance") or {}).get("done") or [])
    if key == "files":
        import fleet_relay_progress as rp
        return min(rp.MAX_ROWS, len(m.get("relayFiles") or []))
    if key == "work":
        return sum(1 for r in m.get("lanes") or [] if r.get("state") == "work")
    if key == "recs":
        return len((recs(m) or {}).get("rows") or [])
    return len(human_rows(m))


def _capped(rows, cap, sel_of):
    """rows cut to cap, keeping a selected row in; the number left out."""
    if cap is None or len(rows) <= cap:
        return rows, 0
    return rows[:cap], len(rows) - cap


def _part(name, width, fn):
    """One section's lines, or one line with its error (issue #991): the rest of the view still draws."""
    return errors.drawn(name, fn, lambda said: [Line(cut("%s: ? %s" % (name, said), width), "bad")])


def _glance(m, width, st, gl, caps):
    narrow = width < NARROW
    g = m.get("glance") or {}
    nd = g.get("needs") or {}
    pinned, notes = human_rows(m), call_notes(m)
    unknown = bool((m.get("callStore") or {}).get("why"))
    working = [r for r in m.get("lanes") or [] if r.get("state") == "work"]
    parked_n = (m.get("parked") or {}).get("count")
    n = lambda v: "?" if v is None else str(v)  # noqa: E731
    wants = (nd.get("calls") or 0) + (nd.get("drafts") or 0) + (nd.get("signins") or 0)
    mood = "needs you" if wants else "calls unknown" if unknown else "all moving" if working else "quiet"
    out = [head("FLEET  " + mood, width, m, narrow), Line("")]
    if narrow:
        need = "NEEDS YOU %s calls  %s send" % (n(nd.get("calls")), n(nd.get("drafts")))
        if nd.get("signins"):
            need += "  %s sign-in" % nd["signins"]
    else:
        need = "NEEDS YOU  %s calls  %s draft%s to send  %s sign-ins" % (
            n(nd.get("calls")), n(nd.get("drafts")), "" if nd.get("drafts") == 1 else "s", n(nd.get("signins")))
        if nd.get("oldest"):
            need += "    oldest %s (%s)" % (age(nd["oldest"][0]), nd["oldest"][1])
    if nd.get("snoozed"):
        aside = "  %s snoozed" % nd["snoozed"]
        if len(need + aside) > width:
            out.append(Line(cut(need, width), "title"))
            need = aside
        else:
            need += aside
    out += [Line(cut(need, width), "title"), Line("")]
    counts = ("* %d work  * %s wait  o %s parked" if narrow else "* %d working  * %s waiting on you  o %s parked") % (
        len(working), "?" if unknown else len(pinned), n(parked_n))
    out += [Line(cut(counts, width)), Line("")]
    import fleet_info_views as views
    for top in (m.get("wakeLine"), m.get("pausedLine"), views.desk_down_line(m)):  # issues #1077, #1053
        if top:
            out += [Line(cut(top, width), "bad"), Line("")]
    sel = (st or {}).get("gsel")
    name_w = min(28, max([len(r["name"]) for r in working + pinned] + [8]))
    rl = _part("recs", width, lambda: recs_lines(m, width, caps.get("recs")))  # issue #947: above WORKING and WAITING ON YOU
    if rl:
        out += rl + [Line("")]
    if working:
        out.append(Line("WORKING", "dim"))
        rows_, more = _capped(working, caps["work"], None)
        for r in rows_:
            rate = "%s/h" % k(r.get("h1Out")) if r.get("h1Out") is not None else "?"
            left = "%s %s" % (">" if sel == "lane:" + r["name"] else "*", r["name"].ljust(name_w))
            if not narrow:
                left += "  " + (r.get("doing") or "").replace("\n", " ")
            out.append(Line(lr(left, rate, width), "work", "lane:" + r["name"]))
        if more:
            out.append(Line("  +%d more working (d, view 1)" % more, "dim"))
        out.append(Line(""))
    if pinned or notes:
        out.append(Line("WAITING ON YOU", "dim"))
        rows_, more = _capped(pinned, caps["wait"], None)
        for p in rows_:
            c = p["calls"][0]
            left = "%s %s  %s" % (">" if sel == "lane:" + p["name"] else "*", p["name"].ljust(name_w), c["id"])
            if len(p["calls"]) > 1:
                left += " +%d" % (len(p["calls"]) - 1)
            left += "  " + c["label"] if c.get("label") else ""
            if not narrow:
                left += "  " + (c.get("question") or "").replace("\n", " ")
            out.append(Line(lr(left, age(p.get("ageSecs")), width), "wait", "lane:" + p["name"]))
        if more:
            out.append(Line("  +%d more waiting (c: the calls)" % more, "dim"))
        out += [Line(cut("  " + t, width), "dim") for t in notes]
        out.append(Line(""))
    files = _part("relay files", width, lambda: _relay(m, width, narrow, caps.get("files")))
    if files:
        out += files + [Line("")]
    wk = _part("week", width, lambda: week_lines(m, width, narrow, gl))
    if wk:
        out += wk + [Line("")]
    done = g.get("done") or []
    if done:
        out.append(Line("DONE TODAY", "dim"))
        rows_, more = _capped(done, caps["done"], None)
        for d in rows_:
            right = ("%s  %s" % (k(d["out"]), clock(d["at"]))) if narrow else "%s out" % k(d["out"])
            left = "v %s" % d["name"] + ("" if narrow else "  ".ljust(max(2, name_w - len(d["name"]) + 2)) +
                                         "goal met, parked")
            out.append(Line(lr(left, right, width), "dim", "lane:" + d["name"]))
        if more:
            out.append(Line("  +%d more done today" % more, "dim"))
        out.append(Line(""))
    f = m.get("fleet") or {}
    h1, h24 = (f.get("h1") or {}).get("out"), (f.get("h24") or {}).get("out")
    out.append(Line(cut(("1h %s out  24h %s out" if narrow else "last hour %s out   last day %s out") % (k(h1), k(h24)),
                        width), "dim"))
    cl = cost_line(g.get("cost"), width)
    if cl:
        out.append(Line(cut(cl, width), "dim"))
    return out


def _relay(m, width, narrow, cap):
    """Q1272: the RELAY FILES section (lib/fleet_info_views.py relay_lines), at most cap transfer rows."""
    import fleet_info_views as views
    got = views.relay_lines(m, width, narrow)
    if cap is not None and len(got) > cap + 1:
        got = got[:cap + 1] + [("  +%d more transfers (d, view 1)" % (len(m.get("relayFiles") or []) - cap), "more")]
    style = {"head": "dim", "receiving": "work", "sending": "work", "sent": "work", "checking": "work",
             "stalled": "wait", "failed": "bad", "done": "good", "more": "dim"}
    return [Line(cut(t, width), style.get(st)) for t, st in got]


def glance_items(m):
    g = m.get("glance") or {}
    its = ["lane:" + r["name"] for r in m.get("lanes") or [] if r.get("state") == "work"]
    its += ["lane:" + p["name"] for p in human_rows(m)]
    its += ["lane:" + d["name"] for d in g.get("done") or []]
    return its


def tokens_lines(m, width, st, gl, room=None):
    """The tokens view, at most room lines when room is given: the last yes groups fold into one "+N more" line so
    the totals and LAST 24H always show. st["tshown"] keeps the ids drawn, for j/k."""
    y = (((m.get("glance") or {}).get("yes") or {}).get((st or {}).get("tokens") or "7d") or {})
    keep = len(y.get("rows") or [])
    while True:
        out = _tokens(m, width, st, gl, keep)
        if room is None or len(out) <= room or keep <= 1:
            return out
        keep -= 1


def yes_lanes(r):
    """One yes's lanes: the live ones first (#886), then by work left and tokens."""
    return sorted(r["lanes"], key=lambda x: (not x["live"], x["done"], -x["so"], x["name"]))


def _tokens(m, width, st, gl, keep):
    narrow = width < NARROW
    window = (st or {}).get("tokens") or "7d"
    g = (m.get("glance") or {}).get("yes") or {}
    title = "TOKENS BY YOUR YES  " + ("last 7 days" if window == "7d" else "last 24h")
    out = [head(title, width, m, narrow), Line("")]
    if "error" in g:
        return out + [Line(cut("? (could not read: %s)" % g["error"], width))]
    y = g.get(window) or {"rows": [], "source": "guess", "desks24": 0, "other24": 0}
    rows = y["rows"]
    full = max([r["so"] + r["rest"] for r in rows] + [1])
    what = "so far" if window == "7d" else "out in the last 24h"
    out.append(Line(cut("out tokens per yes (Qn), all its lanes, %s + the rest to finish" % what if not narrow else
                        "out tokens per yes (Qn), all its lanes", width), "dim"))
    out.append(Line(cut("bar: so far %s rest %s  full = %s" % (gl["used"], gl["rest"], k(full)), width), "dim"))
    if y["source"] != "launcher":
        out.append(Line(cut("(Qn guessed from lane names and goal text: the launcher's record is not on this kit)",
                            width), "dim"))
    out.append(Line(""))
    sel = (st or {}).get("tsel")
    if not rows:
        out.append(Line(cut("no lane linked to a yes in this window", width), "dim"))
    cells = 10 if narrow else max(10, min(30, width - 60))
    if st is not None:
        st["tshown"] = ["yes:" + r["id"] for r in rows[:keep]]
    for r in rows[:keep]:
        nums = k(r["so"]) + ("+~%s" % k(r["rest"]) if r["rest"] else "")
        when = age(time.time() - epoch(r["at"])) if r.get("at") and epoch(r["at"]) else "?"
        mark = ">" if sel == "yes:" + r["id"] else " "
        title_ = ('"%s"' % r["title"]) if r.get("title") else "(no answer on record)"
        b = bar(r["so"] / float(full), r["rest"] / float(full), cells, gl)
        if narrow:
            out.append(Line(lr("%s%-6s %s" % (mark, r["id"], title_.strip('"')), nums, width), "title", "yes:" + r["id"]))
            out.append(Line(cut("        %s %d lane%s, %s" % (b, len(r["lanes"]), "" if len(r["lanes"]) == 1 else "s",
                                                             when), width), None, "yes:" + r["id"]))
            continue
        left = "%s%-6s %s" % (mark, r["id"], title_)
        left = cut(left, max(10, width - cells - 22)).ljust(max(10, width - cells - 22))
        out.append(Line(lr(left + b, "%s  %4s" % (nums, when), width), "title", "yes:" + r["id"]))
        shown = yes_lanes(r)
        more = len(shown) - LANES_PER_YES
        shown = shown[:LANES_PER_YES] if more > 0 else shown
        for ln in shown:
            sub = "        %s %s" % ("v" if ln["done"] else "*", ln["name"])
            amount = k(ln["so"]) + (" done" if ln["done"] else (" +~%s" % k(ln["rest"]) if ln["rest"] else ""))
            out.append(Line(cut(sub, width - cells - 22).ljust(width - cells - 22) + cut(amount, cells + 20), "dim",
                            "yes:" + r["id"]))
        if more > 0:
            out.append(Line(cut("          +%d more lane%s, %s out" % (more, "" if more == 1 else "s", k(sum(
                x["so"] for x in yes_lanes(r)[LANES_PER_YES:]))), width),
                "dim", "yes:" + r["id"]))
    if len(rows) > keep:
        left = rows[keep:]
        out.append(Line(cut("  +%d more yes%s, %s out" % (len(left), "" if len(left) == 1 else "es",
                                                        k(sum(r["so"] for r in left))), width), "dim"))
    out.append(Line(""))
    so, rest = sum(r["so"] for r in rows), sum(r["rest"] for r in rows)
    out.append(Line(cut(("no yes on record  desks %s, other lanes %s (24h)" if narrow else
                         "not from a yes   desks and ROUTE %s, other lanes %s in the last 24h (they run without a Qn)")
                        % (k(y["desks24"]), k(y["other24"])), width)))
    out.append(Line(cut("yes total  %s out so far, ~%s to finish, tokens only" % (k(so), k(rest)), width), "title"))
    last = sorted(((r["id"], r["h24"]) for r in rows if r["h24"]), key=lambda x: -x[1])[:3 if narrow else 5]
    if last:
        out.append(Line(""))
        out.append(Line(cut("LAST 24H  " + "  ".join("%s %s" % (q, k(v)) for q, v in last) +
                            ("" if narrow else "   (the busiest yes first)"), width)))
    return out


def tokens_items(m, st):
    window = (st or {}).get("tokens") or "7d"
    y = ((m.get("glance") or {}).get("yes") or {}).get(window) or {}
    its = ["yes:" + r["id"] for r in y.get("rows") or []]
    shown = (st or {}).get("tshown")
    return [i for i in its if i in shown] if shown else its


def signin_lines(m, width, rows, st, color=False):
    g = m.get("glance") or {}
    state = g.get("signin")
    narrow = width < NARROW
    site = state.get("site") or state.get("what") or "?"
    # #858's view draws its own "SIGN-IN <id> <site>" line; the stand-in does not
    title = "FLEET  sign-in in progress" if signin_module() is not None and not state.get("standIn") \
        else "SIGN-IN  " + site
    out = [head(title, width, m, narrow), Line("")]
    out += [Line(x, "big" if x.strip() and set(x.strip()) <= set("#\u2588 ") else None) for x in
            signin_body(state, width, max(1, rows - 2), color)]
    return out


KEYS = {"glance": [("enter", "open lane"), ("c", "calls"), ("t", "tokens"), ("d", "dev mode"), ("?", "keys")],
        "tokens": [("enter", "the yes"), ("t", "7d/24h"), ("esc", "back"), ("d", "dev mode"), ("?", "keys")],
        "signin": [("l", "auth log"), ("d", "dev mode"), ("?", "keys")]}  # the picture is fleet signin-view's


def keys_line(screen, width):
    pairs = KEYS[screen]
    out = ""
    for key, what in pairs:
        piece = ("  " if out else "") + "%s %s" % (key, what)
        if width_of(out + piece) > width:
            break
        out += piece
    return out


LEGEND = ["SIMPLE MODE KEYS",
          "  d             dev mode: the five views (1 lanes 2 calls 3 outbox 4 desks 5 usage); d goes back",
          "                (in the calls view letters answer calls: D there, or tab away first)",
          "  t             tokens by your yes; t again: last 24h only; t again or esc: back",
          "  c             the calls view (dev mode, view 2)",
          "  1-5           that dev mode view",
          "  j k, arrows   pick a lane (one-glance) or a yes (tokens)",
          "  enter         one-glance: fleet attach the lane; tokens: the yes in full on the status line",
          "  l p           while AUTH signs in: the auth log, the picture on or off",
          "  r             swap ROUTE in here",
          "  ?             this legend; esc closes it",
          "  q             quit (asks y/n)",
          "",
          "WHAT IT SHOWS",
          "  NEEDS YOU     open calls, outbox drafts to send, open sign-in asks, the oldest call",
          "  RECS          what taking each open call's rec does (! acts outside the fleet), STALE calls,",
          "                Net, and Take all: the picks the cheap batch would take, none that posts or sends",
          "  WORKING       lanes at work: what each is doing, out tokens in the last hour",
          "  WAITING       lanes held by a call: the call, its question, how long",
          "  THIS WEEK     left per account and its reset, a credit plan (kiro) under them; whether every goal's",
          "                rest fits before the weekly reset",
          "  DONE TODAY    lanes parked today with every phase done",
          "  cost          fleet cost doctor --json, last 24h, refreshed in the background every 15 min",
          "  sign-in       while AUTH holds the sign-in slot this screen gives way to the sign-in watch",
          "tokens only, never money"]


def screen_name(m, st):
    if st.get("tokens"):
        return "tokens"
    if (m.get("glance") or {}).get("signin"):
        return "signin"
    return "glance"


def screen(m, width, rows, st, gl, color=False, top=()):
    """The simple mode's frame: top (the focusbar row), the screen's lines, padding, the status line, the keys."""
    name = screen_name(m, st)
    foot = []
    if st.get("prompt") == "quit":
        foot.append("quit? y/n")
    elif st.get("status"):
        foot.append(cut(st["status"], width))
    foot.append(keys_line(name, width))
    room = max(1, rows - len(top) - len(foot))
    if st.get("legend"):
        body = [Line(cut(x, width), "title" if x and not x.startswith(" ") else None) for x in LEGEND]
        body = body[st.get("ltop", 0):]
    elif name == "tokens":
        body = tokens_lines(m, width, st, gl, room)
    elif name == "signin":
        body = signin_lines(m, width, room, st, color)
    else:
        body = glance_lines(m, width, st, gl, room)
    sel = st.get("tsel") if name == "tokens" else st.get("gsel")
    at = [i for i, ln in enumerate(body) if sel and getattr(ln, "item", None) == sel]
    off = 0
    if at and at[-1] >= room:  # keep the selected row in sight; the header line stays
        off = at[-1] - room + 1
        body = body[:1] + body[1 + off:]
    body = body[:room]
    body += [Line("")] * (room - len(body))
    lines = list(top) + [paint(ln, width, color, sel) for ln in body] + [
        paint(Line(cut(foot[i], width), "keys" if i == len(foot) - 1 else "dim"), width, color, None)
        for i in range(len(foot))]
    return lines[:rows]


def paint(ln, width, color, sel):
    text = cut(str(ln), width)
    if not color:
        return text
    style = STYLE.get(getattr(ln, "style", None) or "")
    if sel and getattr(ln, "item", None) == sel and str(ln).lstrip()[:1] == ">":
        return "\x1b[7m" + text + " " * max(0, width - width_of(text)) + "\x1b[0m"
    if getattr(ln, "style", None) in ("head", "keys"):
        return style + text + " " * max(0, width - width_of(text)) + "\x1b[0m"
    return (style + text + "\x1b[0m") if style else text


# ---------------------------------------------------------------- keys

def key(token, st, m, ui):
    """One key in simple mode. Returns ("exit"|None, handled). Dev-mode switches set st["mode"]."""
    import fleet_info_views as V
    act = V.act_of(token)
    if act in ("focus-in", "focus-out"):
        st["focus"], st["focusEvents"] = act == "focus-in", True
        return None
    if st.get("prompt") == "quit":
        st["prompt"] = None
        if token in ("y", "Y"):
            st["quit"] = True
            return "exit"
        st["status"] = "kept running"
        return None
    st["status"] = ""
    name = screen_name(m or {}, st)
    if act == "quit":
        st["prompt"] = "quit"
    elif act == "legend":
        st["legend"], st["ltop"] = not st.get("legend"), 0
    elif st.get("legend"):
        if act == "close":
            st["legend"] = False
        elif act in ("down", "up"):
            st["ltop"] = max(0, st.get("ltop", 0) + (1 if act == "down" else -1))
    elif token in ("d", "D"):
        st["mode"] = "dev"
        st["status"] = "dev mode: d goes back (D in the calls view)"
    elif token in V.VIEW_KEYS:
        st["mode"], st["view"] = "dev", ui.views[int(token) - 1].name
    elif token == "c":
        st["mode"], st["view"] = "dev", "calls"
    elif token == "t":
        cur = st.get("tokens")
        st["tokens"] = "7d" if not cur else "24h" if cur == "7d" else None
    elif act == "close":
        st["tokens"] = None
    elif name == "signin" and token == "l":
        sv = signin_module()
        state = (m.get("glance") or {}).get("signin") if m else None
        out = None
        if sv is not None and hasattr(sv, "keys") and state and not state.get("standIn"):
            try:
                out = sv.keys(token, state)
            except Exception as e:
                out = "%s failed: %s" % (token, type(e).__name__)
        st["status"] = out or ("%s: the sign-in view is not on this kit" % token)
    elif act in ("down", "up", "home", "end", "pgdn", "pgup"):
        its = tokens_items(m or {}, st) if name == "tokens" else glance_items(m or {})
        slot = "tsel" if name == "tokens" else "gsel"
        if its:
            i = its.index(st.get(slot)) if st.get(slot) in its else -1
            at = {"down": i + 1, "up": max(0, i - 1), "home": 0, "end": len(its) - 1, "pgdn": i + 5,
                  "pgup": i - 5}[act]
            st[slot] = its[max(0, min(len(its) - 1, at))]
    elif act == "enter":
        if name == "tokens":
            q = (st.get("tsel") or "")[4:]
            y = ((m.get("glance") or {}).get("yes") or {}).get(st.get("tokens") or "7d") or {}
            r = next((x for x in y.get("rows") or [] if x["id"] == q), None)
            st["status"] = ("%s: you said %s; %s" % (q, r.get("answer") or "? (no answer on record)",
                                                    ", ".join(x["name"] for x in r["lanes"]))) if r else "j/k picks a yes"
        else:
            sel = st.get("gsel")
            if sel and sel in glance_items(m or {}):
                st["run"] = ["fleet", "attach", sel[5:]]
                st["status"] = ui.run(["attach", sel[5:]])
            else:
                st["status"] = "j/k picks a lane"
    elif act == "route":
        st["status"] = ui.run(["desks", "layout", "swap-route"])
    return None


def dev_back(token, st, views):
    """In dev mode: True when token goes back to simple mode (d, or D in the calls view), and no prompt holds it."""
    import fleet_info_views as V
    if token not in ("d", "D") or st.get("prompt"):
        return False
    v = V.view_of(views, st["view"])
    if getattr(v, "own_keys", False) and v.prompting(st):
        return False
    if v.name == "calls" and token == "d":
        return False  # letters answer calls there
    return True


if __name__ == "__main__":
    if sys.argv[1:] == ["--refresh-cost"]:
        run_cost()
        sys.exit(0)
    sys.stderr.write("usage: fleet_info_glance.py --refresh-cost\n")
    sys.exit(2)
