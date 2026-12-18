"""The info pane's subscription rows (issue #686): every subscription or account the box depends on, one row each.

What the box depends on: roles.toml [cli] for the worker and each desk, plus every roster lane, live or parked, by its
CLI, its Claude account (the account vault's active one; the other vaulted accounts are standbys) and its provider
(opencode and agy: the model's provider part). A Claude lane whose ANTHROPIC_BASE_URL points away from Anthropic is a
proxied backend: no plan limit.

Each row has limit, used, left, reset and the reading's age. Where the kit has no reader for the limit it says
"no reader"; a reader with nothing recorded yet says "no reading". A reading from before the current reset window is
stale: it shows what was used and how old the reading is, never a share left.

  cli       limit reader                                   used
  claude    weekly(): the latest of the kit's own reading  the same reading
            (claude-limits.json, burn-weekly.jsonl) and
            `ach quota --json`'s 7d row
  standby   the account vault's usage.json                 the same
  codex     weekly(): the kit's rollout reading and ach's  the same
  kiro      kiro-usage.json, which `fleet burn kiro record`  that reading (account-wide), plus the lanes' credits
            saves from kiro-cli /usage (the schedule's      (fleet_burn.kiro_credits, view 1's reader), every Kiro
            kiro-usage job, #743), else no reading or the  roster lane, live or parked
            last check's state (no login, no kiro; #813;
            check failed with its reason, job off; #911);
            a reading over an hour old is marked old
  opencode  no reader                                      no reader
  agy       no reader (issue #662)                         no reader

Issue #911: each CLI's row is read on its own, so a reader that raises gives that one row "? (ErrorName)" and
the other rows still show.

weekly() is the one weekly reader: the quota line, the WEEK row, header line 1 and these rows all read its result.
Tokens and credits only, never money. Read-only: no sign-in, no network, no credential file.
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

NO_READER = "no reader"
NO_READING = "no reading"
OLD_SECS = 3600  # issue #813: a kiro plan reading older than this is marked old (the schedule reads it every 15 min)
ORDER = ("claude", "codex", "kiro", "opencode", "agy")
DESK_CLI_ROLES = ("route", "decide", "auth", "outbox", "inbox")


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _secs(v):
    """Epoch seconds from seconds, milliseconds or an ISO string; None when unreadable."""
    if isinstance(v, str):
        try:
            from fleet_probe import to_epoch
            return to_epoch(v) or None
        except Exception:
            return None
    v = _num(v)
    if v is None or v <= 0:
        return None
    return v / 1000 if v > 1e11 else v


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ---------------------------------------------------------------- the one weekly reader

def ach_week(rows, agent):
    """ach's 7d reading for AGENT as (readAt, used, resetsAt) in epoch seconds, or None. ach marks a window whose
    reset passed unavailable, so only available rows count."""
    best = None
    for r in rows or ():
        if not (isinstance(r, dict) and r.get("agent") == agent and r.get("available") and r.get("window") == "7d"):
            continue
        used, resets = _num(r.get("usedPercent")), _secs(r.get("resetsAt"))
        if used is None or resets is None:
            continue
        at = _secs(r.get("observedAt"))
        if best is None or (at or 0) >= (best[0] or 0):
            best = (at, used, resets)
    return best


def weekly(now, kit, ach_rows, agent):
    """The one weekly reading for AGENT, in the burn pane's weekly() shape (leftPercent, usedPercent, resetsAt,
    readAt, stale, ageSecs, source, why): the later of the kit's own reading KIT and ach's 7d row. A proxied account
    stays proxied. Calling it again on its own result with the same rows gives the same result."""
    kit = dict(kit or {})
    if kit.get("kind") == "proxied":
        return kit
    a = ach_week(ach_rows, agent)
    kit_at = _secs(kit.get("readAt"))
    if kit.get("leftPercent") is not None and kit_at is not None and kit.get("ageSecs") is None:
        kit["ageSecs"] = max(0, int(now - kit_at))  # the burn pane sets ageSecs only on a stale reading
    if a is None:
        return kit
    at, used, resets = a
    if kit.get("leftPercent") is not None and kit_at is not None and kit_at >= (at or 0):
        return kit
    stale = resets <= now
    return {"leftPercent": round(max(0.0, 100 - used), 1), "usedPercent": used, "resetsAt": _iso(resets),
            "readAt": _iso(at) if at else None, "lasts": None, "atReset": None, "why": None, "source": "ach",
            "stale": stale, "ageSecs": max(0, int(now - at)) if at else None}


def merge_weekly(now, weeklies, ach_rows):
    """weekly() over every account in WEEKLIES ({agent: reading}); a new dict."""
    return {n: weekly(now, w, ach_rows, n) for n, w in (weeklies or {}).items()}


# ---------------------------------------------------------------- what the box depends on

def _role_cli(role, s):
    import fleet_roles as roles
    return roles.resolve("cli", role, settings=s)[0] or roles.KIT_CLI


def _provider(cli, role, s):
    if cli not in ("opencode", "agy"):
        return None
    try:
        import fleet_roles as roles
        model = roles.explain("model", role or "worker", cli=cli, settings=s)[0]
    except Exception:
        model = None
    return model.split("/", 1)[0] if isinstance(model, str) and "/" in model else cli


def depends(roster, settings=None):
    """[{"cli", "provider", "users": [...]}]: roles.toml [cli] for the worker and each desk, plus every roster lane,
    live or parked. A user is a lane name or "[cli] <role>"."""
    s = settings
    if s is None:
        try:
            import fleet_roles as roles
            s = roles.load(warn=False)[0]
        except Exception:
            s = {}
    found = {}

    def add(cli, provider, who):
        u = found.setdefault((cli, provider), [])
        if who not in u:
            u.append(who)
    try:
        import fleet_roles as roles
        desks = [d.lower() for d in roles.resolve("desks", settings=s)[0] or ()]
        for role in ["worker"] + [d for d in DESK_CLI_ROLES if d in desks]:
            cli = _role_cli(role, s)
            add(cli, _provider(cli, role, s), "[cli] " + role)
    except Exception:
        pass
    for n, e in sorted((roster or {}).items()):
        if not isinstance(e, dict):
            continue
        cli = e.get("cli") or "claude"
        add(cli, _provider(cli, e.get("role"), s), n)
    rank = lambda k: (ORDER.index(k[0]) if k[0] in ORDER else len(ORDER), k[0], k[1] or "")  # noqa: E731
    return [{"cli": c, "provider": p, "users": found[(c, p)]} for c, p in sorted(found, key=rank)]


# ---------------------------------------------------------------- rows

def label(name, i):
    """A vault account's name, or "account N" when the name is an address (never printed)."""
    return "account %d" % i if not isinstance(name, str) or "@" in name or not name.strip() else name


def _week_row(rid, name, w, users, now, source=None):
    w = w or {}
    row = {"id": rid, "name": name, "limit": "7d plan", "users": users, "source": source or w.get("source"),
           "used": None, "left": None, "reset": None, "age": w.get("ageSecs"), "stale": bool(w.get("stale")),
           "reader": True, "why": None}
    if w.get("kind") == "proxied":
        row.update(limit="no plan limit (proxied)", used="-", left="-", reset="-", reader=True)
        return row
    left = _num(w.get("leftPercent"))
    used = _num(w.get("usedPercent"))
    if used is None and left is not None:
        used = 100 - left
    if used is None:
        row["why"] = w.get("why") or NO_READING
        return row
    row["used"] = used
    if row["stale"]:
        return row  # a reading from before the reset says nothing about what is left now
    row["left"] = max(0.0, 100 - used)
    reset = _secs(w.get("resetsAt"))
    row["reset"] = max(0, int(reset - now)) if reset else None
    return row


def rows(now, m, roster, settings=None, vault=None):
    """One row per subscription or account. M is the pane's model after info() merged the weekly readings."""
    weeklies = (m.get("fleet") or {}).get("weekly") or {}
    out = []
    for dep in depends(roster, settings):
        try:
            out += _dep_rows(now, dep, roster, weeklies, vault)
        except Exception as e:  # issue #911: one failing reader blanks its own row, never every row
            out.append({"id": "sub:%s:error" % dep["cli"], "name": dep["cli"], "limit": "?", "used": None,
                        "left": "?", "reset": "?", "age": None, "users": dep["users"], "source": None,
                        "stale": False, "reader": False, "why": "? (%s)" % type(e).__name__})
    return out


def _dep_rows(now, dep, roster, weeklies, vault):
    """The rows of one dependency from depends()."""
    import fleet_burn as burn
    import fleet_info_pieces as pieces
    out = []
    cli, users = dep["cli"], dep["users"]
    if cli == "claude":
        try:  # a lane's launch env, else the Claude settings env, else this process's env (a role user: no lane)
            backend = burn.claude_backend([u for u in users if not u.startswith("[cli] ")])
            wide = burn.proxied_url(burn._settings_url())
            wide = burn.proxied_url(os.environ.get("ANTHROPIC_BASE_URL")) if wide is None else wide
            fleet_wide = "proxied" if wide else "direct"
        except Exception:
            backend, fleet_wide = {}, None
        proxied = [u for u in users if backend.get(u, fleet_wide) == "proxied"]
        direct = [u for u in users if u not in proxied]
        acc = pieces.accounts(now) if vault is None else vault
        if direct:
            active = (acc or {}).get("active")
            names = [active] + [o["name"] for o in (acc or {}).get("others") or ()]
            title = "claude " + label(active, 1) if active else "claude"
            w = weeklies.get("claude") or {}
            if w.get("kind") == "proxied":
                w = {}
            out.append(_week_row("sub:claude", title, w, direct, now))
            for i, o in enumerate((acc or {}).get("others") or (), 2):
                sw = {"usedPercent": o.get("used"), "resetsAt": o.get("resetsAt"), "ageSecs": o.get("ageSecs"),
                      "stale": bool(o.get("resetPassed")), "why": None if _num(o.get("used")) is not None
                      else NO_READING}
                out.append(_week_row("sub:claude:%d" % i, "claude " + label(names[i - 1], i), sw,
                                     ["standby (account vault)"], now, "account vault usage.json"))
        if proxied:
            out.append(_week_row("sub:claude:proxied", "claude proxied", {"kind": "proxied"}, proxied, now,
                                 "lane launch env ANTHROPIC_BASE_URL"))
    elif cli == "codex":
        out.append(_week_row("sub:codex", "codex", weeklies.get("codex") or {"why": NO_READING}, users, now))
    elif cli == "kiro":
        credits = []
        for u in users:
            e = (roster or {}).get(u)
            if isinstance(e, dict):
                credits += burn.kiro_credits(e) or []
        out.append(kiro_row(now, users, credits))
    else:
        name = cli if not dep["provider"] or dep["provider"] == cli else "%s %s" % (cli, dep["provider"])
        out.append({"id": "sub:%s:%s" % (cli, dep["provider"] or ""), "name": name, "limit": NO_READER,
                    "used": None, "left": NO_READER, "reset": NO_READER, "age": None, "users": users,
                    "source": None, "stale": False, "reader": False, "why": NO_READER})
    return out


KIRO_STATES = {"no login": "kiro-cli is not logged in (AUTH fixes a login: fleet auth ask)",
               "no kiro": "kiro-cli is not on the schedule's PATH",
               "failed": "kiro-cli /usage %s; `fleet burn kiro record --force` runs it now and prints why",
               "off": "the schedule's kiro-usage job is off (fleet auto on kiro-usage)"}
KIRO_WORDS = {"no login": "no login", "no kiro": "no kiro", "failed": "check failed", "off": "job off"}  # #911
KIRO_FAILED = {"timeout": "took longer than its time limit",
               "no credits line": "printed no 'Credits (USED of PLAN covered in plan)' line"}


def kiro_state_text(got):
    """What the last check's state means, for the row's detail (issue #911: a failed check names its reason)."""
    state = got.get("state")
    if state != "failed":
        return KIRO_STATES[state]
    why, code = got.get("why"), got.get("exitCode")
    if why == "exit":
        what = "exited %d" % code if isinstance(code, int) and not isinstance(code, bool) else "exited non-zero"
    else:
        what = KIRO_FAILED.get(why, "failed")
    return KIRO_STATES["failed"] % what


def kiro_never_saved():
    """The note for a box with no kiro-usage.json (issue #911): has the schedule's job ever run here? Read only."""
    import fleet_mesh as mesh
    try:
        with open(os.path.join(mesh.state_dir(), "schedule", "kiro-usage.json")) as f:
            ran = isinstance(__import__("json").load(f), dict)
    except (OSError, ValueError):
        ran = False
    if not ran:
        return "nothing saved yet: the schedule's kiro-usage job has not run on this box (fleet schedule status)"
    return "nothing saved yet: the kiro-usage job ran but saved no check (fleet burn kiro record --force runs it now)"


def kiro_row(now, users, credits):
    """The kiro row (issue #743): limit, used, left and reset from the plan reading `fleet burn kiro record` saved
    (fleet_kiro_usage; account-wide, every Kiro use on the login, not only the fleet's lanes), plus the lanes' own
    credits from their session rows. A reading from before its reset is stale: it shows what was used, never what is
    left. A check that found no login or no kiro-cli keeps the last reading and says so in the detail; with no reading
    the row says it where #686's said no reader. Issue #813: with no usable reading (no file, one that does not parse,
    or no numbers in it) limit, left and reset say no reading or the last check's state, never a number; a reading
    over OLD_SECS old is marked old (the row's own reading age, not the lanes' credit times)."""
    import fleet_burn as burn
    import fleet_kiro_usage as ku
    row = {"id": "sub:kiro", "name": "kiro", "limit": NO_READER, "left": NO_READER, "reset": NO_READER,
           "users": users, "source": "Kiro session usage_summary rows (credits)", "stale": False,
           "reader": False, "why": None, "used": None, "age": None}
    if credits:
        row["credits"] = burn.credit_sums(credits, now)
        row["age"] = max(0, int(now - max(t for t, _ in credits)))
    got = ku.load_raw() or {}
    state = got.get("state") if got.get("state") in KIRO_STATES else None
    r = ku.reading(got)
    if state:
        row["note"] = "last check: %s, %s" % (state, kiro_state_text(got))
    elif not got:
        row["note"] = kiro_never_saved()
    if r is None:
        word = KIRO_WORDS[state] if state else NO_READING
        row.update(limit=word, left=word, reset=word)
        if not credits:
            row["why"] = word
        return row
    at, resets = _secs(r.get("at")), _secs(r.get("resetsAt"))
    pct = _num(r.get("percent"))
    pct = round(100.0 * r["used"] / r["plan"], 1) if pct is None else pct
    row.update(reader=True, limit="%g credits/month" % r["plan"], age=max(0, int(now - at)) if at else None,
               old=bool(at) and now - at > OLD_SECS,
               source="kiro-cli /usage (fleet burn kiro record, %s), lanes: Kiro session usage_summary rows"
               % ku.path(), account={"used": r["used"], "plan": r["plan"], "percent": pct})
    if resets is not None and resets <= now:
        row["stale"] = True
        return row
    row["left"] = "%g (%s)" % (round(max(0.0, r["plan"] - r["used"]), 2), _pct(max(0.0, 100 - pct)))
    row["reset"] = max(0, int(resets - now)) if resets is not None else "?"
    return row


# ---------------------------------------------------------------- text

def _pct(v):
    return "%d%%" % round(v) if _num(v) is not None else "?"


def cells(r):
    """{limit, used, left, reset, read}: the row's five values as text."""
    import fleet_info_pieces as pieces
    if r.get("account"):  # issue #743: Kiro's plan reading, account-wide, with the lanes' own credits beside it
        a = r["account"]
        used = "%g (%s)" % (round(a["used"], 2), _pct(a["percent"]))
        if r.get("credits"):
            used += ", lanes %g 24h, %g so far" % (r["credits"]["h24"], r["credits"]["total"])
    elif r.get("credits"):
        used = "%g credits 24h, %g so far" % (r["credits"]["h24"], r["credits"]["total"])
    elif r["used"] == "-":
        used = "-"
    elif _num(r["used"]) is not None:
        used = _pct(r["used"])
    else:
        used = r.get("why") or NO_READING
    if r.get("stale"):
        left = "stale (read before the reset)"
    elif isinstance(r["left"], str):
        left = r["left"]
    else:
        left = _pct(r["left"]) if _num(r["left"]) is not None else "?"
    if r.get("stale"):
        reset = "passed"
    elif isinstance(r["reset"], str):
        reset = r["reset"]
    else:
        reset = "in " + pieces.dur(r["reset"]) if _num(r["reset"]) is not None else "?"
    read = (pieces.dur(r["age"]) + " ago") if _num(r.get("age")) is not None else "?"
    if r.get("old"):  # issue #813: the kiro plan reading is over an hour old
        read += " (old)"
    if r.get("limit") == NO_READER and not r.get("credits"):
        read = NO_READER if r.get("why") == NO_READER else read
    return {"limit": r["limit"], "used": used, "left": left, "reset": reset, "read": read}


def line(r):
    c = cells(r)
    if c["limit"] == c["used"] == c["left"] and c["limit"] in (NO_READER, NO_READING, *KIRO_WORDS.values()):
        return "  %-20s %s" % (r["name"][:20], c["limit"])  # nothing read: one word (#813: kiro no reading, no login)
    if r.get("stale"):
        return "  %-20s %s  stale: %s used, read %s, before the reset" % (r["name"][:20], c["limit"], c["used"],
                                                                         c["read"])
    if c["used"] == "-":  # a proxied backend: no plan limit, so nothing to use up
        return "  %-20s %s" % (r["name"][:20], c["limit"])
    return "  %-20s %s  used %s  left %s  resets %s  read %s" % (r["name"][:20], c["limit"], c["used"], c["left"],
                                                                 c["reset"], c["read"])


def detail(r, width=80):
    c = cells(r)
    users = r.get("users") or []
    who = ", ".join(users[:6]) + (" and %d more" % (len(users) - 6) if len(users) > 6 else "")
    return ["  %s" % r["name"],
            "  limit  %s" % c["limit"], "  used   %s" % c["used"], "  left   %s" % c["left"],
            "  reset  %s" % c["reset"], "  read   %s" % c["read"],
            "  from   %s" % (r.get("source") or NO_READER), "  used by %s" % (who or "?")] + \
        (["  %s" % r["note"]] if r.get("note") else [])
