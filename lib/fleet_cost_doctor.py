#!/usr/bin/env python3
"""fleet cost doctor (issue #853): where a fleet's tokens go to waste, per desk and lane, from the local Claude
transcripts and fleet state. Read-only: no model call, and it never changes roles.toml, the roster, lanes, settings or
transcripts. Tokens only, never money; no message text is printed.

  fleet cost doctor [--since 24h|7d|90m] [--lane NAME] [--desks|--lanes] [--all-rows] [--json]

Exit 0 when no check flags anything, 1 with findings, 2 on a bad flag. A seat whose transcript can't be read is listed
as unknown, never an error. Rows go by check (C1 first), then worst first by the tokens the finding names (`tokens`,
of the `kind` it says); the text view shows 8 rows per check (--all-rows: every one), --json every one.

Checks (seat = a roster desk or lane; fleet = the whole box):
  C1  cache TTL vs wake gap   the seat's expiry rewrites (fleet burn's cache waste, #851): a call that wrote over half
                              its context again after a gap past the cache's TTL. Flags >= 5 rewrites that are >= 20%
                              of the seat's cache writes. Gaps under 1h on a 5m cache: [cache] ROLE = "1h" keeps them;
                              gaps over 1h: no TTL does, so park the seat while idle or wake it on events.
  C2  wake cadence            a desk's cron wake (roles.toml [wake], #850) longer than its cache TTL ([cache], auto
                              read from the env as Claude Code does): every idle wake rewrites the whole context.
  C3  idle wakes              a desk's timer wakes whose turn wrote under 1500 out tokens: flags >= 6 timer wakes with
                              over half idle; says so when the desk's input source is off (desks-off.json).
  C4  context size            p50/p90 context per call (in + cache write + cache read) of the seat's own calls; flags
                              p90 over cost_fresh_context_tokens (roles.toml, kit 120000).
  C5  model vs role           a routing or messaging desk (route, outbox, inbox, auth) whose calls ran on the top model
                              tier (opus, fable): shows the tokens a [model] change would move off it, and changes
                              nothing (a quality-for-price choice).
  C6  subagent model          a seat's subagent (helper) calls on the top tier while CLAUDE_CODE_SUBAGENT_MODEL is unset:
                              the tokens a cheaper subagent model would move; shown, not applied.
  C7  background model        ANTHROPIC_DEFAULT_HAIKU_MODEL / ANTHROPIC_SMALL_FAST_MODEL (env, then the Claude
                              settings env) set to a retired id; and models Claude Code's cost-state counted that no
                              transcript call names: background calls fleet burn never sees.
  C8  start-up weight         per session start, the first call's context; flags a fleet median over 40000 with >= 5
                              starts, and names the biggest start-up attachments (estimate: characters / 4).
  C9  hook output             text PreToolUse, PostToolUse and UserPromptSubmit hooks add to the context (the hook
                              attachment's content; estimate: characters / 4); flags over 500 a call on average.
  C10 parallel burst          worker sessions that started within 10 minutes of each other: flags a group over 8 whose
                              first calls each carried over 30000 context; fix: stagger or share one warm brief.
  C11 unaccounted spend       per session, Claude Code's own cost-state token counters against the transcript's calls
                              of that session and its helpers: flags a fleet gap over 10% (tokens only; points at C7).

Clock: $FLEET_BURN_NOW (ISO) overrides now, for tests. Claude home: $FLEET_CLAUDE_HOME, else $CLAUDE_CONFIG_DIR, else
~/.claude. Roles: $FLEET_ROLES_FILE.
"""
import json
import os
import re
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_burn as burn  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_roles as roles  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

HOUR, DAY = 3600, 86400
CHECKS = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9", "C10", "C11")
TOP_TIER = ("opus", "fable")  # the model ids C5 and C6 count as the top tier
LIGHT_ROLES = ("route", "outbox", "inbox", "auth")  # routing, messaging and mechanical desks (C5)
C1_MIN_REWRITES, C1_MIN_SHARE = 5, 0.20
C3_IDLE_OUT, C3_MIN_WAKES, C3_SHARE = 1500, 6, 0.5
C8_MEDIAN, C8_MIN_STARTS = 40000, 5
C9_PER_CALL = 500
C10_WINDOW, C10_MAX, C10_BRIEF = 600, 8, 30000
C11_GAP = 0.10
CHARS_PER_TOKEN = 4
HOOK_EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit")
START_TYPES = ("instructions", "skill_listing", "mcp_instructions_delta", "agent_listing_delta", "deferred_tools_delta",
               "hook_success", "hook_additional_context")
BG_ENV = ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL")
RETIRED_MODEL = re.compile(r"claude-(instant|2|3)(\b|[-.])")
_SINCE = re.compile(r"^(\d+)([mhd])$")


def since_secs(v):
    m = _SINCE.match(v or "")
    return int(m.group(1)) * {"m": 60, "h": HOUR, "d": DAY}[m.group(2)] if m and int(m.group(1)) > 0 else None


def human(n):
    return burn.human(n)


def _now():
    t = to_epoch(os.environ.get("FLEET_BURN_NOW")) if os.environ.get("FLEET_BURN_NOW") else 0
    return t or time.time()


def _pct(x, d):
    return int(round(100.0 * x / d)) if d else 0


def _quant(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def _top(model):
    return bool(model) and any(t in model for t in TOP_TIER)


def _tok(chars):
    return int(chars // CHARS_PER_TOKEN)


# ---------------------------------------------------------------- transcripts

class Reader(burn.Claude):
    """fleet burn's Claude reader plus what the doctor needs: hook text per session (C9), the attachments before a
    session's first call (C8) and Claude Code's cost-state counters (C11). Lines are filtered on bytes first, as burn
    does, so a large transcript is not parsed whole."""

    def __init__(self, now, since):
        super().__init__(now)
        self.wake_span = now - since
        self.since = since
        self.hooks = {}   # sid -> [(ts, chars, event, command basename)]
        self.starts = {}  # path -> {"sid", "ts", "parts": {type: chars}}
        self.costs = {}   # sid -> {model: tokens} (the largest cost-state record: its counters only grow)

    def _file(self, path, sid, helper):
        super()._file(path, sid, helper)
        if helper:
            return
        first, parts = None, {}
        with open(path, "rb") as f:
            for ln in f:
                if first is None and b'"assistant"' in ln and b'"usage"' in ln:
                    r = self._rec(ln)
                    if r.get("type") == "assistant":
                        first = to_epoch(r.get("timestamp"))
                        continue
                if b'"attachment"' in ln and (first is None or b'"hook_' in ln):
                    r = self._rec(ln)
                    a = r.get("attachment") if r.get("type") == "attachment" else None
                    if not isinstance(a, dict):
                        continue
                    t = a.get("type")
                    if first is None and t in START_TYPES:
                        body = {k: v for k, v in a.items() if k not in ("type", "stdout", "stderr", "command",
                                                                     "toolUseID", "durationMs", "exitCode")}
                        key = "hook %s" % a.get("hookEvent") if str(t).startswith("hook") else t
                        parts[key] = parts.get(key, 0) + len(json.dumps(body))
                    if str(t).startswith("hook") and a.get("hookEvent") in HOOK_EVENTS:
                        c = a.get("content")
                        c = c if isinstance(c, str) else json.dumps(c) if c else ""
                        ts = to_epoch(r.get("timestamp"))
                        if c and ts:
                            cmd = str(a.get("command") or a.get("hookName") or "?").split()
                            self.hooks.setdefault(sid, []).append(
                                (ts, len(c), a.get("hookEvent"), os.path.basename(cmd[0]) if cmd else "?"))
                elif b'"cost-state"' in ln:
                    r = self._rec(ln)
                    mu = r.get("modelUsage") if r.get("type") == "cost-state" else None
                    if isinstance(mu, dict):
                        tot = {m: sum(burn._num(u.get(k)) for k in ("inputTokens", "outputTokens",
                                                                     "cacheReadInputTokens",
                                                                     "cacheCreationInputTokens"))
                               for m, u in mu.items() if isinstance(u, dict)}
                        if sum(tot.values()) >= sum(self.costs.get(sid, {}).values()):
                            self.costs[sid] = tot
        if first:
            self.starts[path] = {"sid": sid, "ts": first, "parts": parts}


def _settings_env():
    out = {}
    for f in ("settings.json", "settings.local.json"):
        env = burn._json(os.path.join(burn._claude_home(), f)).get("env")
        if isinstance(env, dict):
            out.update({k: v for k, v in env.items() if isinstance(v, str)})
    return out


def _setting(k, senv):
    v = os.environ.get(k)
    return (v, "env") if v else ((senv[k], "settings") if senv.get(k) else (None, None))


# ---------------------------------------------------------------- checks

def finding(seat, role, check, tokens, kind, text, fix, evidence):
    return {"seat": seat, "role": role, "check": check, "tokens": int(tokens or 0), "kind": kind, "text": text,
            "fix": fix, "evidence": evidence}


def c1(seat, role, evs, compacts, since):
    gaps = []
    w = burn.cache_waste(evs, compacts, since, gaps)
    if w["rewrites"] < C1_MIN_REWRITES or w["tokens"] < C1_MIN_SHARE * max(1, w["cacheWrite"]):
        return None, w
    short = [g for g in gaps if g[1] < HOUR and g[0] <= HOUR]
    long_ = [g for g in gaps if g[0] > HOUR]
    med = statistics.median(g[0] for g in gaps)
    ev = {"rewrites": w["rewrites"], "rewriteTokens": w["tokens"], "cacheWrite": w["cacheWrite"],
          "byTtl": w["byTtl"], "medianGapSecs": int(med), "under1hOn5m": len(short),
          "under1hOn5mTokens": sum(g[2] for g in short), "over1h": len(long_), "over1hTokens": sum(g[2] for g in long_)}
    text = "%d cache expiry rewrites, %s c.write = %d%% of its cache writes (median idle gap %s)" % (
        w["rewrites"], human(w["tokens"]), _pct(w["tokens"], w["cacheWrite"]), _dur(med))
    if long_ and sum(g[2] for g in long_) >= sum(g[2] for g in short):
        text += "; %d after over 1h idle (%s)" % (len(long_), human(ev["over1hTokens"]))
        fix = ("no cache TTL covers a gap over 1h: park %s while idle (roles.toml [idle_park] %s) or wake it on events, "
               "not a timer" % (seat, role or "worker"))
    else:
        text += "; %d were on a 5m cache with a gap under 1h (%s)" % (len(short), human(ev["under1hOn5mTokens"]))
        fix = "roles.toml [cache] %s = \"1h\" (or fleet launch --cache-ttl 1h)" % (role if role in roles.CACHE_KEYS
                                                                                    else "worker")
    return finding(seat, role, "C1", w["tokens"], "cacheWrite", text, fix, ev), w


def _dur(s):
    s = int(s)
    return "%dh%02dm" % (s // HOUR, s % HOUR // 60) if s >= HOUR else "%dm" % (s // 60) if s >= 60 else "%ds" % s


def c2(seat, role, settings, w, timer_wakes):
    if role not in roles.CLI_DESK_ROLES:
        return None
    wake, wsrc = roles.resolve("wake", role, settings=settings)
    if not (isinstance(wake, str) and wake.startswith("cron:")):
        return None
    d = roles.duration_secs(wake[5:])
    ttl, tsrc = roles.resolve("cache", role, settings=settings)
    secs, why = roles.cache_secs(ttl)
    if not d or d <= secs:
        return None
    worst = d <= 3 * secs
    text = "wake %s (%s) on a %s cache (%s%s): about %.1f cold rewrites an hour while idle%s; %d timer wakes in the window" % (
        wake, wsrc, "1h" if secs == HOUR else "5m", ttl, ", " + why if why else "", HOUR / d,
        ", the worst band (TTL to 3x TTL)" if worst else "", timer_wakes)
    wake_fix = "[wake] %s = \"cron:%s\" or less" % (role, "60m" if secs == HOUR or d > HOUR else "5m")
    if secs == HOUR:  # already on the longest cache: only the wake can change
        fix = "roles.toml " + wake_fix
    else:  # a wake over 1h outlives a 1h cache too, so it needs both
        fix = "roles.toml [cache] %s = \"1h\" %s %s" % (role, "and" if d > HOUR else "or", wake_fix)
    return finding(seat, role, "C2", (w or {}).get("tokens", 0), "cacheWrite", text, fix,
                   {"wake": wake, "wakeSource": wsrc, "wakeSecs": d, "cache": ttl, "cacheSource": tsrc,
                    "cacheSecs": secs, "timerWakes": timer_wakes})


def c3(seat, role, wakes, evs, off):
    timers = []
    for i, (ts, kind) in enumerate(wakes):
        if kind != "timer":
            continue
        end = wakes[i + 1][0] if i + 1 < len(wakes) else float("inf")
        calls = [e for e in evs if not e.helper and ts <= e.ts < end]
        timers.append((sum(e.v[3] for e in calls), sum(e.v[1] for e in calls), sum(e.v[0] for e in calls)))
    idle = [t for t in timers if t[0] < C3_IDLE_OUT]
    if len(timers) < C3_MIN_WAKES or len(idle) <= C3_SHARE * len(timers):
        return None
    cw = sum(t[1] for t in idle)
    text = "%d%% of %d timer wakes idle (under %d out tokens), %s c.write on them%s" % (
        _pct(len(idle), len(timers)), len(timers), C3_IDLE_OUT, human(cw), ", input source off" if off else "")
    fix = ("park %s while its source is off (roles.toml [idle_park] %s)" % (seat, role) if off
           else "wake %s on events, not a timer, or set roles.toml [idle_park] %s" % (seat, role))
    return finding(seat, role, "C3", cw, "cacheWrite", text, fix,
                   {"timerWakes": len(timers), "idleWakes": len(idle), "idleCacheWrite": cw,
                    "idleIn": sum(t[2] for t in idle), "sourceOff": bool(off)})


def c4(seat, role, evs, limit):
    ctx = [sum(e.v[:3]) for e in evs if not e.helper]
    if not ctx:
        return None
    p50, p90 = _quant(ctx, 0.5), _quant(ctx, 0.9)
    if p90 <= limit:
        return None
    over = [c for c in ctx if c > limit]
    above = sum(c - limit for c in over)
    text = "p50 context %s, p90 %s: %d of %d calls over %s (%s context tokens above it)" % (
        human(p50), human(p90), len(over), len(ctx), human(limit), human(above))
    fix = "hand off before %s (fleet handoff %s, then fleet reopen %s --fresh) or lower [compact] threshold" % (
        human(limit), seat, seat)
    return finding(seat, role, "C4", above, "context", text, fix,
                   {"p50": p50, "p90": p90, "calls": len(ctx), "over": len(over), "limit": limit, "aboveTokens": above})


def _kinds(evs):
    return burn.add(evs)


def c5(seat, role, evs):
    if role not in LIGHT_ROLES:
        return None
    top = [e for e in evs if not e.helper and _top(e.model)]
    if not top:
        return None
    k = _kinds(top)
    models = sorted({e.model for e in top})
    text = "%s desk on %s: %d calls, in %s, c.write %s, c.read %s, out %s would move off the top tier" % (
        ("an " if role[0] in "aeiou" else "a ") + role, ", ".join(models), len(top), human(k["in"]), human(k["cacheWrite"]), human(k["cacheRead"]),
        human(k["out"]))
    fix = "a choice, shown only: roles.toml [model] %s = \"sonnet\" moves these tokens to a cheaper model" % role
    return finding(seat, role, "C5", k["cacheWrite"] + k["in"] + k["out"], "in+cacheWrite+out", text, fix,
                   {"calls": len(top), "models": models, "tokens": k})


def c6(seat, role, evs, sub_model):
    if sub_model:
        return None
    top = [e for e in evs if e.helper and _top(e.model)]
    if not top:
        return None
    k = _kinds(top)
    text = "%d subagent calls on the top tier (%s), CLAUDE_CODE_SUBAGENT_MODEL unset: in %s, c.write %s, c.read %s, out %s" % (
        len(top), ", ".join(sorted({e.model for e in top})), human(k["in"]), human(k["cacheWrite"]),
        human(k["cacheRead"]), human(k["out"]))
    fix = ("a choice, shown only: CLAUDE_CODE_SUBAGENT_MODEL=sonnet (or a model per Agent dispatch) for mechanical "
           "subagents")
    return finding(seat, role, "C6", k["cacheWrite"] + k["in"] + k["out"], "in+cacheWrite+out", text, fix,
                   {"calls": len(top), "tokens": k})


def c7(senv, bg_models):
    out = []
    for k in BG_ENV:
        v, src = _setting(k, senv)
        if v and RETIRED_MODEL.search(v):
            out.append(finding("fleet", None, "C7", 0, "-", "%s=%s (%s) is a retired model id" % (k, v, src),
                               "set %s to a current small model, or unset it for Claude Code's default" % k,
                               {"key": k, "value": v, "source": src}))
    if bg_models:
        tot = sum(bg_models.values())
        out.append(finding(
            "fleet", None, "C7", tot, "all kinds",
            "%s tokens on %s counted by Claude Code but in no transcript call: background calls fleet burn never sees"
            % (human(tot), ", ".join("%s %s" % (m, human(t)) for m, t in sorted(bg_models.items(),
                                                                              key=lambda x: -x[1]))),
            "pick the background model on purpose (ANTHROPIC_DEFAULT_HAIKU_MODEL); read C11 for the whole gap",
            {"models": bg_models}))
    return out


def c8(starts):
    if len(starts) < C8_MIN_STARTS:
        return None
    ctx = [s["ctx"] for s in starts]
    med = statistics.median(ctx)
    if med <= C8_MEDIAN:
        return None
    parts = {}
    for s in starts:
        for k, v in s["parts"].items():
            parts[k] = parts.get(k, 0) + v
    big = sorted(parts.items(), key=lambda x: -x[1])[:4]
    biggest = ", ".join("%s ~%s" % (k, human(_tok(v / len(starts)))) for k, v in big)
    text = "median start-up context %s over %d session starts (%s in all)%s" % (
        human(med), len(starts), human(sum(ctx)), "; biggest per start: " + biggest if big else "")
    fix = "trim what every session loads first (instructions, skill list, MCP servers, SessionStart hooks)"
    return finding("fleet", None, "C8", sum(ctx), "context", text, fix,
                   {"starts": len(starts), "median": med, "p90": _quant(ctx, 0.9), "total": sum(ctx),
                    "perStartEstimate": {k: _tok(v / len(starts)) for k, v in big}})


def c9(seat, role, hooks, calls):
    if not hooks or not calls:
        return None
    chars = sum(h[1] for h in hooks)
    per = _tok(chars) / calls
    if per <= C9_PER_CALL:
        return None
    by = {}
    for h in hooks:
        by[(h[2], h[3])] = by.get((h[2], h[3]), 0) + h[1]
    big = sorted(by.items(), key=lambda x: -x[1])[:3]
    text = "hooks add about %d tokens a call (estimate), %s over %d calls; biggest: %s" % (
        per, human(_tok(chars)), calls, ", ".join("%s %s ~%s" % (e, c, human(_tok(n))) for (e, c), n in big))
    fix = "make the hook quiet when it has nothing new, or move its text to a skill the model loads on demand"
    return finding(seat, role, "C9", _tok(chars), "context (estimate)", text, fix,
                   {"hookTokensEstimate": _tok(chars), "calls": calls, "perCall": int(per),
                    "byHook": [{"event": e, "command": c, "tokensEstimate": _tok(n)} for (e, c), n in big]})


def c10(lane_starts):
    """lane_starts: [(ts, seat, first-call context)] of worker sessions that started in the window."""
    xs = sorted(s for s in lane_starts if s[2] > C10_BRIEF)
    best, j = [], 0
    for i in range(len(xs)):
        while xs[i][0] - xs[j][0] > C10_WINDOW:
            j += 1
        if i - j + 1 > len(best):
            best = xs[j:i + 1]
    if len(best) <= C10_MAX:
        return None
    seats = sorted({s[1] for s in best})
    tot = sum(s[2] for s in best)
    text = "%d sessions started within %dm at %s, each with over %s context first (%s start-up tokens in all)" % (
        len(best), C10_WINDOW // 60, burn.iso(best[0][0]), human(C10_BRIEF), human(tot))
    fix = "stagger the launches, or launch them from one shared short brief instead of a large brief each"
    return finding("fleet", None, "C10", tot, "context", text, fix,
                   {"sessions": len(best), "seats": seats[:20], "at": burn.iso(best[0][0]), "startTokens": tot})


def c11(rows):
    """rows: [(sid, counted by cost-state, counted in the transcript)]."""
    rows = [r for r in rows if r[1]]
    if not rows:
        return None
    cs, tr = sum(r[1] for r in rows), sum(r[2] for r in rows)
    gap = cs - tr
    if gap <= C11_GAP * cs:
        return None
    text = ("Claude Code counted %s tokens in %d sessions, their transcripts show %s: %d%% (%s) is in no transcript "
            "call" % (human(cs), len(rows), human(tr), _pct(gap, cs), human(gap)))
    fix = "fleet burn reads transcripts only, so it undercounts by this much; C7 names the background models"
    return finding("fleet", None, "C11", gap, "all kinds", text, fix,
                   {"sessions": len(rows), "costState": cs, "transcript": tr, "gap": gap})


# ---------------------------------------------------------------- report

def report(now, span, lane=None, scope="all"):
    since = now - span
    roster, sides, owner, side_sids, cx_sids = burn.usage_scope()
    rd = Reader(now, span)
    rd.scan(lambda p, sid, helper, mt: mt > since)
    for p, sid, helper, mt, _ in rd.files:
        if not helper and p in rd.read and sid not in owner and sid not in rd.names:
            n = rd.head_name(p)
            if n:
                rd.names[sid] = n

    def seat_of(sid):
        n = owner.get(sid) or rd.names.get(sid)
        return n if n in roster else None

    settings = roles.load(warn=False)[0]
    limit = roles.resolve("cost_fresh_context_tokens", settings=settings)[0] or 120000
    off = burn._json(os.path.join(mesh.state_dir(), "desks-off.json"))
    senv = _settings_env()
    sub_model = _setting("CLAUDE_CODE_SUBAGENT_MODEL", senv)[0]

    by = {}
    for e in rd.msgs.values():
        n = seat_of(e.sid)
        if n:
            by.setdefault(n, []).append(e)
    findings, seats, unknown = [], [], []
    for n, entry in sorted(roster.items()):
        role = entry.get("role")
        desk = role in burn.DESK_ROLES
        if lane and n != lane:
            continue
        if not lane and ((scope == "desks" and not desk) or (scope == "lanes" and desk)):
            continue
        live = entry.get("status") not in ("parked", "done", "archived")
        allev = by.get(n, [])
        evs = [e for e in allev if e.ts > since]
        cli = entry.get("cli") or "claude"
        if not evs:
            if live or lane:
                unknown.append({"seat": n, "role": role, "why": "%s: no usage it can read in the window" % cli
                                if cli == "claude" else "%s: the doctor reads Claude transcripts only" % cli})
            continue
        sids = {e.sid for e in allev}
        wakes = [w for w in burn.wake_list(n, sids, rd.wakes) if w[0] > since] if desk else []
        f1, w = c1(n, role, allev, rd.compacts, since)
        dead = isinstance(off.get(n.upper()), dict) and not off[n.upper()].get("retired")
        timer = sum(1 for x in wakes if x[1] == "timer")
        calls = sum(1 for e in evs if not e.helper)
        hooks = [h for s in sids for h in rd.hooks.get(s, ()) if h[0] > since]
        seat_f = [f1, c2(n, role, settings, w, timer) if desk else None, c3(n, role, wakes, evs, dead) if desk else None,
                  c4(n, role, evs, limit), c5(n, role, evs), c6(n, role, evs, sub_model), c9(n, role, hooks, calls)]
        seat_f = [f for f in seat_f if f]
        findings += seat_f
        k = burn.add(evs)
        seats.append({"seat": n, "role": role, "desk": desk, "calls": calls, "helperCalls": len(evs) - calls,
                      "tokens": k, "cacheWaste": w, "findings": len(seat_f)})
    if not lane:
        starts, firsts = [], {}
        for e in rd.msgs.values():
            if e.stream and not e.helper and not e.stream[1]:
                f = firsts.get(e.stream[0])
                if f is None or e.ts < f.ts:
                    firsts[e.stream[0]] = e
        for p, s in rd.starts.items():
            if s["ts"] <= since:
                continue
            first = firsts.get(p)
            if first is None:
                continue
            n = seat_of(s["sid"])
            if scope == "desks" and (not n or roster[n].get("role") not in burn.DESK_ROLES):
                continue
            if scope == "lanes" and n and roster[n].get("role") in burn.DESK_ROLES:
                continue
            starts.append({"ts": s["ts"], "seat": n or "other", "ctx": sum(first.v[:3]), "parts": s["parts"],
                           "desk": bool(n) and roster[n].get("role") in burn.DESK_ROLES})
        seen_models = {e.model for e in rd.msgs.values() if e.model}
        bg, rows = {}, []
        tr_by_sid = {}
        for e in rd.msgs.values():
            tr_by_sid[e.sid] = tr_by_sid.get(e.sid, 0) + sum(e.v)
        for sid, mu in rd.costs.items():
            for m, t in mu.items():
                if m not in seen_models and t:
                    bg[m] = bg.get(m, 0) + t
            rows.append((sid, sum(mu.values()), tr_by_sid.get(sid, 0)))
        findings += c7(senv, bg)
        findings += [f for f in (c8(starts), c10([(s["ts"], s["seat"], s["ctx"]) for s in starts if not s["desk"]]),
                                 c11(rows)) if f]
    findings.sort(key=lambda f: (CHECKS.index(f["check"]), -f["tokens"], f["seat"]))
    return {"at": burn.iso(now), "since": burn.iso(since), "spanSecs": span, "lane": lane, "scope": scope,
            "findings": findings, "seats": seats, "unknown": unknown,
            "thresholds": {"contextLimit": limit, "c1MinRewrites": C1_MIN_REWRITES, "c1MinShare": C1_MIN_SHARE,
                           "c3IdleOut": C3_IDLE_OUT, "c8Median": C8_MEDIAN, "c9PerCall": C9_PER_CALL,
                           "c10Window": C10_WINDOW, "c10Max": C10_MAX, "c10Brief": C10_BRIEF, "c11Gap": C11_GAP},
            "transcripts": len(rd.read)}


TEXT_ROWS = 8  # rows per check in the text view; --all-rows or --json shows every one


def show(d, limit=TEXT_ROWS):
    print("fleet cost doctor: %s to %s, %d transcripts read; tokens only, read-only" % (d["since"], d["at"],
                                                                                       d["transcripts"]))
    if not d["findings"]:
        print("clean: no check flagged anything")
    w = min(32, max([len(f["seat"]) for f in d["findings"]] + [6]))
    for c in CHECKS:
        rows = [f for f in d["findings"] if f["check"] == c]
        for f in rows[:limit]:
            print("%-*s %-4s %s" % (w, f["seat"], f["check"], f["text"]))
            print("%-*s      fix: %s" % (w, "", f["fix"]))
        if len(rows) > limit:
            print("%-*s %-4s +%d more (--all-rows or --json lists them)" % (w, "", c, len(rows) - limit))
    for u in d["unknown"]:
        print("%-*s ?    unknown: %s" % (w, u["seat"], u["why"]))
    print("%d finding%s" % (len(d["findings"]), "" if len(d["findings"]) == 1 else "s"))


USAGE = "usage: fleet cost doctor [--since 24h|7d|90m] [--lane NAME] [--desks|--lanes] [--all-rows] [--json]"


def main(argv):
    if not argv or argv[0] != "doctor":
        sys.stderr.write(USAGE + "\n")
        return 2
    args, span, lane, scope, as_json, rows = argv[1:], DAY, None, "all", False, TEXT_ROWS
    while args:
        a = args.pop(0)
        if a in ("-h", "--help"):
            print(USAGE)
            print(__doc__)
            return 0
        if a == "--json":
            as_json = True
        elif a == "--all-rows":
            rows = 10 ** 9
        elif a in ("--desks", "--lanes", "--all"):
            scope = a[2:]
        elif a in ("--since", "--lane") and args:
            v = args.pop(0)
            if a == "--lane":
                lane = v
            else:
                span = since_secs(v)
                if not span:
                    sys.stderr.write("fleet cost doctor: --since takes N followed by m, h or d (24h, 7d)\n")
                    return 2
        else:
            sys.stderr.write(USAGE + "\n")
            return 2
    if lane and lane not in burn.usage_scope()[0]:
        sys.stderr.write("fleet cost doctor: %s is not in the roster\n" % lane)
        return 2
    d = report(_now(), span, lane, scope)
    if as_json:
        print(json.dumps(d, indent=1))
    else:
        show(d, rows)
    return 1 if d["findings"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
