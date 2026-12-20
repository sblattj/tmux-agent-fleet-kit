"""fleet outbox refresh: when an unsent draft needs a fresh look (issue #557, the engine half).

A draft names its claims and what each claim cites (`fleet outbox refresh claims ID --file F`). From that:

  TTL       each cite kind has a time to live (defaults below, editable in refresh-defaults.json, per draft with
            `refresh override`). A claim's TTL is the shortest of its cites; a claim with no cite gets the shortest TTL
            of all. The draft's TTL is the shortest of its claims, counted from its last check. Kinds with no TTL
            (commit, pr-merged: a fact that can't change) are never re-checked on a timer.
  stage 1   the cheap check, with no model call: each cited ref gets a fingerprint from a scripted command (gh for PRs, a
            command you configure for tickets) or a local read (a DECIDE call's status, another draft's state). Same
            fingerprint: the draft is unchanged and, after `backoff.after` unchanged checks in a row, its TTL doubles
            (`backoff.factor`) up to `backoff.cap`. A fingerprint that moved, or a claim with no source whose TTL ran
            out, puts the draft on the list for the full re-check, which lib/fleet_outbox_dispatch.py hands to the
            draft's owner lane. A ref whose check fails (signed out, a timeout, no ticket command) is unknown: it is
            retried at the plain TTL, never counts as unchanged and never as moved.
  events    `fleet outbox refresh event KIND REF` (pr-push, pr-merge, ticket, decision-answered, draft-sent,
            draft-dropped) makes every draft that cites REF due now and checks it at once. DECIDE calls and other drafts
            are local, so every check pass reads them whatever the timer says: an answered call or a sent or dropped
            dependency is seen at the next `fleet outbox tick` with no emitter at all. The timer is the backstop.
  plan      `fleet outbox refresh plan` is the dry run: each draft's next check, the claim and cite that set its TTL,
            its backoff, and why.

Drafts with no claims are not tracked here; the #492 reminder (fleet_outbox_living) still covers them.
State: $FLEET_STATE/outbox/refresh.json (claims, fingerprints, timers) and .refresh.lock; defaults in
$FLEET_STATE/outbox/refresh-defaults.json (docs/outbox-refresh.example.json). Lock order: never hold the ledger lock while
waiting for .refresh.lock; dispatch() runs with neither held.
"""
import copy
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time

import fleet_outbox_living as living

ob = living.Core({})


def bind(names):
    global ob
    ob = living.Core(names)


GH_PR = ["gh", "pr", "view", "{number}", "-R", "{repo}", "--json"]
THREADS_QUERY = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
                 "{reviewThreads(first:100){nodes{isResolved comments{totalCount}}}}}}")

# The built-in defaults. refresh-defaults.json changes any of them; `refresh override ID` changes them for one draft.
DEFAULTS = {
    # seconds; null = no timer (the fact can't change, or the ref is local and read on every pass)
    "ttl": {"pr-head": 1800, "pr-ci": 1800, "pr-threads": 3600, "pr-state": 1800, "ticket": 4 * 3600,
            "decision": None, "draft": None, "commit": None, "pr-merged": None},
    "unsourced": None,         # a claim with no cite; null = the shortest TTL in "ttl"
    "backoff": {"after": 3, "factor": 2, "cap": 24 * 3600},
    "timeout": 15,             # one checker command
    "maxRefs": 20,             # external refs one pass checks; the rest wait for the next pass
    "passSeconds": 30,         # wall time one pass spends on checker commands (fleet tick gives the outbox 60 s)
    "checkers": {
        "pr-head": GH_PR + ["headRefOid,state", "--jq", '.headRefOid + " " + .state'],
        "pr-state": GH_PR + ["state,mergedAt,isDraft", "--jq", '.state + " " + (.mergedAt // "") + " " + (.isDraft|tostring)'],
        "pr-ci": GH_PR + ["statusCheckRollup", "--jq",
                          '[.statusCheckRollup[] | (.name // .context) + "=" + ((.conclusion // .state // "") | tostring)]'
                          ' | sort | join(",")'],
        "pr-threads": ["gh", "api", "graphql", "-f", "query=" + THREADS_QUERY, "-F", "o={owner}", "-F", "r={name}",
                       "-F", "n={number}", "--jq",
                       '[.data.repository.pullRequest.reviewThreads.nodes[] | (.isResolved|tostring) + ":" + '
                       '(.comments.totalCount|tostring)] | join(",")'],
        "ticket": None,        # e.g. ["jira", "issue", "view", "{ref}", "--plain"]; null = a ticket ref is unknown
    },
}
KINDS = tuple(DEFAULTS["ttl"])
LOCAL = ("decision", "draft")      # read on every pass, no command
FIXED = ("commit", "pr-merged")    # never change once true
EVENTS = {"pr-push": ("pr-head", "pr-ci", "pr-threads", "pr-state"), "pr-merge": ("pr-head", "pr-state", "pr-ci"),
          "ticket": ("ticket",), "decision-answered": ("decision",), "draft-sent": ("draft",),
          "draft-dropped": ("draft",)}
PR_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+)#(?P<number>[0-9]+)$")
COMMIT_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{7,40}$")
REF_RE = re.compile(r"^[^\s\x00-\x1f-][^\s\x00-\x1f]{0,199}$")  # no leading "-": a ref goes into a checker's argv
CLAIM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
UNKNOWN = "unknown"


def now():
    return living.now()


def odir():
    return ob.ODIR


def state_path():
    return os.path.join(odir(), "refresh.json")


def defaults_path():
    return os.path.join(odir(), "refresh-defaults.json")


# ---- settings --------------------------------------------------------------------------------------------------

def _seconds(value, where):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or value != value:
        raise ob.Fail("%s: a TTL is a positive number of seconds or null" % where)
    return int(value)


def merge_settings(base, extra, where):
    """base with extra laid over it, checked. Unknown keys are refused so a typo doesn't silently do nothing."""
    out = copy.deepcopy(base)
    if not isinstance(extra, dict):
        raise ob.Fail("%s: not a JSON object" % where)
    for key, value in extra.items():
        if key.startswith("_"):
            continue  # comments, at any level
        if key == "ttl":
            if not isinstance(value, dict):
                raise ob.Fail("%s: ttl is an object of kind -> seconds" % where)
            for kind, s in value.items():
                if kind.startswith("_"):
                    continue
                if kind not in KINDS:
                    raise ob.Fail("%s: unknown kind %r in ttl (kinds: %s)" % (where, kind, ", ".join(KINDS)))
                out["ttl"][kind] = _seconds(s, "%s ttl.%s" % (where, kind))
        elif key == "unsourced":
            out["unsourced"] = _seconds(value, where + " unsourced")
        elif key == "backoff":
            if not isinstance(value, dict):
                raise ob.Fail("%s: backoff takes after, factor and cap" % where)
            value = {k: v for k, v in value.items() if not k.startswith("_")}
            if set(value) - {"after", "factor", "cap"}:
                raise ob.Fail("%s: backoff takes after, factor and cap" % where)
            for k, v in value.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 1 or v != v:
                    raise ob.Fail("%s: backoff.%s must be a number of at least 1" % (where, k))
                out["backoff"][k] = v if k == "factor" else int(v)
        elif key in ("timeout", "maxRefs", "passSeconds"):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ob.Fail("%s: %s must be a whole number of at least 1" % (where, key))
            out[key] = value
        elif key == "checkers":
            if not isinstance(value, dict):
                raise ob.Fail("%s: checkers is an object of kind -> argv" % where)
            for kind, argv in value.items():
                if kind.startswith("_"):
                    continue
                if kind not in KINDS or kind in LOCAL + FIXED:
                    raise ob.Fail("%s: kind %r takes no checker" % (where, kind))
                if argv is not None and (not isinstance(argv, list) or not argv
                                         or not all(isinstance(x, str) for x in argv)):
                    raise ob.Fail("%s: checkers.%s is a list of strings (argv) or null" % (where, kind))
                out["checkers"][kind] = argv
        else:
            raise ob.Fail("%s: unknown setting %r" % (where, key))
    return out


def load_defaults():
    path = defaults_path()
    try:
        with open(path) as f:
            extra = json.load(f)
    except FileNotFoundError:
        return copy.deepcopy(DEFAULTS)
    except (OSError, ValueError) as e:
        raise ob.Fail("cannot read %s: %s" % (path, getattr(e, "strerror", None) or "not JSON"))
    return merge_settings(DEFAULTS, extra, path)


def settings_for(base, rec):
    """The draft's settings: the defaults with its override laid over them. A bad override raises ob.Fail: a check
    pass skips that draft with a note (every other draft goes on) and the plan shows it on the defaults. Overrides are
    checked when they are written, so this takes a defaults file changed under them."""
    over = rec.get("override") or {}
    s = merge_settings(base, {k: v for k, v in over.items() if k != "draftTtl"}, "override")
    s["draftTtl"] = over.get("draftTtl")
    return s


# ---- claims ----------------------------------------------------------------------------------------------------

def cite_key(c):
    return "%s %s" % (c["kind"], c["ref"])


def check_cite(c, where):
    if not isinstance(c, dict) or set(c) - {"kind", "ref", "note"}:
        raise ob.Fail("%s: a cite is {\"kind\", \"ref\"}" % where)
    kind, ref = c.get("kind"), c.get("ref")
    if kind not in KINDS:
        raise ob.Fail("%s: unknown kind %r (kinds: %s)" % (where, kind, ", ".join(KINDS)))
    if not isinstance(ref, str) or not REF_RE.match(ref):
        raise ob.Fail("%s: ref must be one word of at most 200 characters, not starting with -" % where)
    if kind.startswith("pr-") and not PR_RE.match(ref):
        raise ob.Fail("%s: a %s ref is owner/repo#NUMBER" % (where, kind))
    if kind == "commit" and not COMMIT_RE.match(ref):
        raise ob.Fail("%s: a commit ref is owner/repo@SHA" % where)
    if kind == "draft" and not ob.ID_RE.match(ref):
        raise ob.Fail("%s: a draft ref is an outbox draft id" % where)
    return {"kind": kind, "ref": ref}


def parse_claims(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        raise ob.Fail("claims: not JSON")
    if isinstance(data, dict):
        data = data.get("claims")
    if not isinstance(data, list) or not data:
        raise ob.Fail("claims: a non-empty list of {\"id\", \"text\", \"cites\"}")
    out, seen = [], set()
    for i, c in enumerate(data):
        where = "claim %d" % (i + 1)
        if not isinstance(c, dict) or set(c) - {"id", "text", "cites"}:
            raise ob.Fail("%s: a claim is {\"id\", \"text\", \"cites\"}" % where)
        cid = c.get("id") or "c%d" % (i + 1)
        if not isinstance(cid, str) or not CLAIM_ID_RE.match(cid) or cid in seen:
            raise ob.Fail("%s: id must be unique and plain (letters, digits, . _ -)" % where)
        seen.add(cid)
        text = c.get("text") or ""
        if not isinstance(text, str) or len(text) > 2000:
            raise ob.Fail("%s: text is a string of at most 2000 characters" % where)
        cites = c.get("cites") or []
        if not isinstance(cites, list):
            raise ob.Fail("%s: cites is a list" % where)
        out.append({"id": cid, "text": living.plain(text), "cites": [check_cite(x, "%s cite %d" % (where, j + 1))
                                                                    for j, x in enumerate(cites)]})
    return out


def shortest(s):
    vals = [v for v in s["ttl"].values() if v]
    return min(vals) if vals else None


def claim_ttl(claim, s):
    """(seconds or None, the cite that set it or None, why)."""
    if not claim["cites"]:
        ttl = s["unsourced"] or shortest(s)
        return ttl, None, "no source: the shortest TTL"
    best = (None, None, "every cite is fixed or local: no timer")
    for c in claim["cites"]:
        ttl = s["ttl"].get(c["kind"])
        if ttl and (best[0] is None or ttl < best[0]):
            best = (ttl, c, "%s TTL" % c["kind"])
    return best


def draft_ttl(rec, s):
    """The plain (un-backed-off) TTL of a draft and what set it: {seconds, claim, cite, why}."""
    if s.get("draftTtl"):
        return {"seconds": s["draftTtl"], "claim": None, "cite": None, "why": "override draftTtl"}
    best = {"seconds": None, "claim": None, "cite": None, "why": "no claim has a timer: events only"}
    for claim in rec["claims"]:
        ttl, cite, why = claim_ttl(claim, s)
        if ttl and (best["seconds"] is None or ttl < best["seconds"]):
            best = {"seconds": ttl, "claim": claim["id"], "cite": cite, "why": why}
    return best


def backed_off(base, unchanged, s):
    """The TTL after `unchanged` unchanged checks in a row: grows by factor per check from `after` on, up to cap."""
    if not base:
        return None
    b = s["backoff"]
    steps = unchanged - b["after"] + 1
    if steps <= 0:
        return base
    try:
        grown = base * (b["factor"] ** min(steps, 64))
    except OverflowError:  # a large float factor: the cap holds
        grown = float("inf")
    return int(min(max(base, b["cap"]), grown))


# ---- state -----------------------------------------------------------------------------------------------------

class Lock:
    """outbox/.refresh.lock. Never wait for it while holding the ledger lock."""

    def __init__(self, wait=None):
        self.wait = wait

    def __enter__(self):
        os.makedirs(odir(), mode=0o700, exist_ok=True)
        self.f = open(os.path.join(odir(), ".refresh.lock"), "a")
        due = None if self.wait is None else time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if due is not None and time.monotonic() >= due:
                    self.f.close()
                    raise ob.Fail("another refresh is running")
                time.sleep(.05)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


EMPTY = {"version": 1, "drafts": {}, "queue": []}


def load_state():
    try:
        with open(state_path()) as f:
            st = json.load(f)
    except FileNotFoundError:
        return copy.deepcopy(EMPTY)
    except (OSError, ValueError):
        raise ob.Fail("cannot read %s; move it aside to start over (claims are set again with refresh claims)"
                      % state_path())
    if not isinstance(st, dict) or not isinstance(st.get("drafts"), dict):
        raise ob.Fail("%s is damaged; move it aside to start over" % state_path())
    st.setdefault("queue", [])
    return st


def save_state(st):
    living.write_private(state_path(), (json.dumps(st, indent=1, sort_keys=True) + "\n").encode())


def read_ledger():
    with ob.Locked(wait=30):
        return ob.load_ledger()


def resolve(d, mid):
    """The draft that holds mid's text now (a merged-away id points at its host), or None."""
    m = d.get(mid)
    if not m:
        return None
    return living.host_of(d, m) or m


def recheck_marker(m):
    """What changes when the owner did the full re-check: new text (sha), a recheck, or dispatch's refresh.done."""
    done = (m.get("refresh") or {}).get("done") if isinstance(m.get("refresh"), dict) else None
    return [m.get("sha"), sorted((m.get("rechecks") or {}).values()), json.dumps(done, sort_keys=True) if done else None]


# ---- the cheap check -------------------------------------------------------------------------------------------

def fill(argv, ref):
    pr = PR_RE.match(ref)
    parts = {"ref": ref, "repo": "", "owner": "", "name": "", "number": ""}
    if pr:
        parts.update(repo="%s/%s" % (pr["owner"], pr["name"]), owner=pr["owner"], name=pr["name"], number=pr["number"])
    return [re.sub(r"\{(ref|repo|owner|name|number)\}", lambda x: parts[x.group(1)], a) for a in argv]


def end_group(p):
    """Kill the checker's whole process group (a wrapper's real gh too, not only the wrapper) and reap it."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        p.wait(timeout=5)
    except subprocess.SubprocessError:
        pass


def run_checker(argv, ref, timeout):
    """sha256 of what the command printed, or UNKNOWN. Never raises an Exception; never shows the output. On a timeout,
    or a SystemExit from a stopped tick, the command's process group goes with it."""
    try:
        p = subprocess.Popen(fill(argv, ref), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    except (OSError, subprocess.SubprocessError, ValueError):
        return UNKNOWN
    try:
        out = p.communicate(timeout=timeout)[0]
    except BaseException as e:
        end_group(p)
        if isinstance(e, Exception):
            return UNKNOWN
        raise
    if p.returncode != 0:
        return UNKNOWN
    return "sha256:" + hashlib.sha256(out.strip()).hexdigest()[:32]


def local_fp(cite, d):
    kind, ref = cite["kind"], cite["ref"]
    if kind == "draft":
        m = d.get(ref)
        if not m:
            return "missing"
        host = resolve(d, ref)
        return "%s%s" % (m.get("state"), "" if host is m else " merged-into:%s" % host["id"])
    if kind == "decision":
        try:
            import fleet_mesh
            row = fleet_mesh.get_decision(ref)
        except Exception:
            return UNKNOWN
        if not row:
            return "missing"
        return "%s rev:%s" % (row.get("status") or "open", row.get("rev") or 0)
    return UNKNOWN


def fingerprint(cite, s, d, until=None):
    if cite["kind"] in LOCAL:
        return local_fp(cite, d)
    if cite["kind"] in FIXED:
        return "fixed"
    argv = s["checkers"].get(cite["kind"])
    timeout = s["timeout"] if until is None else max(.1, min(s["timeout"], until - time.monotonic()))
    return run_checker(argv, cite["ref"], timeout) if argv else UNKNOWN


def new_budget(s, seconds=None):
    """[refs left, monotonic deadline]: a pass stops reading external refs at either and defers the rest."""
    return [s["maxRefs"], time.monotonic() + (s["passSeconds"] if seconds is None else seconds)]


def new_record(claims, m, t):
    return {"claims": claims, "setFor": m.get("sha"), "setAt": ob.iso(t), "fp": {}, "unchanged": 0, "lastCheck": None,
            "next": None, "unknown": {}, "events": [], "marker": recheck_marker(m), "override": {},
            "noSource": {"at": t, "count": 0}}


def no_source_due(rec, s, plain):
    """When the claims with no source are due again: their own backoff from the last expiry or re-check, so an unknown
    ref next to them (retried at the plain TTL) can't make them ask every plain TTL forever."""
    ns = rec.get("noSource") or {"at": rec["lastCheck"] or 0, "count": rec["unchanged"]}
    ttl = backed_off(plain, ns["count"], s)
    return ns["at"] + ttl if ttl else None


def check_one(mid, rec, m, d, base, t, budget, force=False):
    """Stage 1 for one draft. Returns (row for dispatch or None, refs it used). Changes rec in place."""
    s = settings_for(base, rec)
    plain = draft_ttl(rec, s)
    timer_due = force or bool(rec["events"]) or (rec["next"] is not None and t >= rec["next"]) or rec["lastCheck"] is None
    event_refs = {(e["kind"], e["ref"]): e.get("at") for e in rec["events"]}
    moved, unknown, used = [], {}, 0
    # refs the last pass deferred go first, or a draft with more refs than the budget never gets to its last ones
    late = {k for k, v in (rec.get("unknown") or {}).items() if str(v).startswith("deferred")}
    pairs = sorted(((claim, c) for claim in rec["claims"] for c in claim["cites"]), key=lambda p: cite_key(p[1]) not in late)
    before, seen = dict(rec["fp"]), {}  # one read per ref per pass; every claim that cites it compares with before
    for claim, c in pairs:
        key = cite_key(c)
        external = c["kind"] not in LOCAL + FIXED
        if external and not timer_due:
            continue
        if key in unknown:
            continue
        if key not in seen:
            if external:
                if budget[0] <= 0:
                    unknown[key] = "deferred: refs per pass used up"
                    continue
                if time.monotonic() >= budget[1]:
                    unknown[key] = "deferred: pass time used up"
                    continue
                budget[0] -= 1
                used += 1
            seen[key] = fingerprint(c, s, d, until=budget[1] if external else None)
        fp = seen[key]
        was = before.get(key)
        hit = (c["kind"], c["ref"]) in event_refs
        if fp == UNKNOWN:
            if hit:  # an event is the only news a ref we can't read gives us; its time makes each event new to dispatch
                moved.append({"claim": claim["id"], "kind": c["kind"], "ref": c["ref"], "was": was,
                              "now": "event %s" % (event_refs[(c["kind"], c["ref"])] or ob.iso(t)), "reason": "event"})
            else:
                unknown[key] = "check failed or no checker"
            continue
        if was is None:
            rec["fp"][key] = fp  # first sight is the baseline
            continue
        if fp != was:
            moved.append({"claim": claim["id"], "kind": c["kind"], "ref": c["ref"], "was": was, "now": fp,
                          "reason": "moved"})
            rec["fp"][key] = fp
    bare = [claim for claim in rec["claims"] if not claim["cites"]]
    ns_due = no_source_due(rec, s, plain["seconds"]) if bare else None
    if timer_due and rec["lastCheck"] is not None and not force and not rec["events"] and ns_due is not None \
            and t >= ns_due:
        for claim in bare:  # the expiry time makes each expiry new to dispatch, which drops a repeat it answered
            moved.append({"claim": claim["id"], "kind": None, "ref": None, "was": None, "now": "expired %s" % ob.iso(t),
                          "reason": "expired-no-source"})
        ns = rec.setdefault("noSource", {"at": t, "count": 0})
        ns["at"], ns["count"] = t, ns["count"] + 1  # unanswered, it backs off on its own count
    deferred = any(v.startswith("deferred") for v in unknown.values())
    rec["unknown"] = unknown
    if timer_due and not deferred:
        rec["events"] = []
        rec["lastCheck"] = t
        real = [x for x in moved if x["reason"] != "expired-no-source"]
        if real:
            rec["unchanged"] = 0
        elif not unknown:
            rec["unchanged"] += 1
        ttl = plain["seconds"] if (real or unknown) else backed_off(plain["seconds"], rec["unchanged"], s)
        rec["next"] = t + ttl if ttl else None
        if bare and rec["next"] is not None:  # wake for the no-source expiry, never later than it
            later = no_source_due(rec, s, plain["seconds"])
            if later is not None and later < rec["next"]:
                rec["next"] = later
    elif moved:
        rec["unchanged"] = 0
        if plain["seconds"]:
            rec["next"] = min(rec["next"] or t + plain["seconds"], t + plain["seconds"])
    if not moved:
        return None, used
    return {"id": mid, "owner": living.owners(m)[0] if living.owners(m) else None,
            "owners": living.owners(m), "state": m["state"], "moved": moved}, used


def sync_records(st, d, t):
    """Drop finished drafts, follow merges, and reset backoff where the owner did the full re-check."""
    notes = []
    for mid in list(st["drafts"]):
        rec = st["drafts"][mid]
        m = resolve(d, mid)
        if not m or m.get("state") not in ob.OPEN:
            del st["drafts"][mid]
            continue
        if m["id"] != mid:  # merged into another draft: its claims go with the text
            host = st["drafts"].setdefault(m["id"], new_record([], m, t))
            have = {c["id"] for c in host["claims"]}
            host["claims"] += [dict(c, id=c["id"] if c["id"] not in have else "%s.%s" % (mid, c["id"]))
                               for c in rec["claims"]]
            host["fp"].update(rec["fp"])
            del st["drafts"][mid]
            notes.append("%s merged into %s: its claims moved with it" % (mid, m["id"]))
            continue
        marker = recheck_marker(m)
        if marker != rec.get("marker"):
            ns = rec.setdefault("noSource", {"at": t, "count": 0})
            if marker[0] != (rec.get("marker") or [None])[0]:
                rec["unchanged"] = 0  # new text: start the backoff over; a plain "nothing changed" keeps it
                ns["count"] = 0
            # the timer counts from the full re-check: the newest recheck time, never later than now
            times = [ob.parse_iso(x) for x in (m.get("rechecks") or {}).values()]
            rec["lastCheck"] = min(t, max([x for x in times if x] + [rec["lastCheck"] or 0])) \
                if marker[0] == (rec.get("marker") or [None])[0] and any(times) else t
            try:
                s = settings_for(load_defaults_safe(), rec)
            except ob.Fail:
                s = load_defaults_safe()
                s["draftTtl"] = None
            ttl = backed_off(draft_ttl(rec, s)["seconds"], rec["unchanged"], s)
            rec["next"] = rec["lastCheck"] + ttl if ttl else None
            ns["at"] = rec["lastCheck"]  # the owner looked at the claims with no source too
            rec["marker"] = marker
    # a queued row whose draft is gone or sent can never be taken: drop it, or it is offered every pass forever
    st["queue"] = [q for q in st["queue"] if (resolve(d, q.get("id")) or {}).get("state") in ob.OPEN]
    return notes


_defaults_cache = {}


def load_defaults_safe():
    try:
        return load_defaults()
    except ob.Fail as e:
        _defaults_cache["error"] = str(e)
        return copy.deepcopy(DEFAULTS)


def dispatch(rows):
    """Hand the drafts that moved to lib/fleet_outbox_dispatch.py (fleet_outbox binds it). Called with no lock held."""
    try:
        import fleet_outbox_dispatch
    except ModuleNotFoundError as e:
        if e.name != "fleet_outbox_dispatch":
            raise  # a broken dispatcher is a failed dispatch (rows stay queued), not a missing one
        return [{"id": r["id"], "skipped": "no dispatcher installed"} for r in rows]
    return fleet_outbox_dispatch.dispatch(rows)


def run_check(ids=None, force=False, wait=None, quiet=False, whole=False):
    """One pass. Returns {"checked": [...], "recheck": [...], "dispatched": [...], "unknown": {...}, "notes": [...],
    "failed": {id: why}, "queued": [ids whose re-check row is still undelivered]}. whole: the drafts in ids get every one
    of their refs read in this pass (the send card's re-read, #739), not the tick's per-pass ref count."""
    t = now()
    base = load_defaults_safe()
    d = read_ledger()  # ledger lock taken and released before the refresh lock
    out = {"checked": [], "recheck": [], "dispatched": [], "unknown": {}, "notes": [], "failed": {}, "queued": []}
    if "error" in _defaults_cache:
        out["notes"].append("defaults ignored: %s" % _defaults_cache["error"])
    with Lock(wait=wait):
        st = load_state()
        notes, taken = drain_spool(st, t)
        out["notes"] += notes
        out["notes"] += sync_records(st, d, t)
        save_state(st)  # the spooled events are in refresh.json now: only then do their files go
        for path in taken:
            try:
                os.unlink(path)
            except OSError:
                pass
        budget = new_budget(base)
        if whole and ids:
            budget[0] = max(budget[0], sum(len(c["cites"]) for mid in ids if mid in st["drafts"]
                                           for c in st["drafts"][mid]["claims"]))
        # most overdue first (never checked, then the oldest due time), so the per-pass budget can't starve a draft
        for mid in sorted(st["drafts"], key=lambda k: (st["drafts"][k]["lastCheck"] is not None,
                                                       st["drafts"][k]["next"] if st["drafts"][k]["next"] is not None
                                                       else float("inf"), k)):
            if ids and mid not in ids:
                continue
            rec = st["drafts"][mid]
            # a clock that moved back must not push a check out of reach
            if rec["next"] is not None and rec["lastCheck"] is not None and rec["lastCheck"] > t:
                rec["next"], rec["lastCheck"] = t, t
            try:
                row, _ = check_one(mid, rec, resolve(d, mid), d, base, t, budget, force=force)
            except ob.Fail as e:
                out["notes"].append("%s: %s" % (mid, e))
                out["failed"][mid] = str(e)
                continue
            out["checked"].append(mid)
            if rec["unknown"]:
                out["unknown"][mid] = rec["unknown"]
            if row:
                out["recheck"].append(row)
                st["queue"] = enqueue(st["queue"], row)
            save_state(st)  # per draft: a pass stopped part way keeps what it read, and the next one goes on from there
        queue = list(st["queue"])
    # Every pass calls dispatch, also with no rows: it re-delivers a refresh a killed pass left undelivered. A row stays
    # queued while dispatch() fails, when dispatch had no answer for it, or when it said the draft is being sent (it
    # records nothing then and wants the row again); dispatch makes a repeat with the same refs a no-op.
    try:
        out["dispatched"] = dispatch(queue) or []
    except Exception as e:
        out["notes"].append("dispatch failed, tried again next pass: %s" % living.reason(e))
        out["queued"] = sorted({q["id"] for q in queue})
        return out
    taken = {r.get("id") for r in out["dispatched"] if isinstance(r, dict)
             and not str(r.get("skipped") or "").startswith(KEEP_QUEUED)}
    done = [q for q in queue if q["id"] in taken]
    out["queued"] = sorted({q["id"] for q in queue if q not in done})
    if done:
        with Lock(wait=30):
            st = load_state()
            st["queue"] = [q for q in st["queue"] if q not in done]
            save_state(st)
    return out


# dispatch's answers that record nothing and want the row again: the draft is being sent, a fault on that row, a ledger
# row that is damaged until it is restored, no dispatcher yet. Every other answer took it (or never can: gone, sent).
KEEP_QUEUED = ("being sent", "failed", "damaged", "no dispatcher")


def enqueue(queue, row):
    """Add row to the queue. An older undelivered row for the same draft is merged in, not replaced: its moves already
    have their new fingerprints saved, so nothing else would ever report them. Same (claim, kind, ref): the oldest was,
    the newest now."""
    old = [q for q in queue if q["id"] == row["id"]]
    if not old:
        return queue + [row]
    merged, order = {}, []
    for q in old + [row]:
        for x in q["moved"]:
            k = (x["claim"], x["kind"], x["ref"], x["reason"] == "expired-no-source")
            if k in merged:
                merged[k] = dict(x, was=merged[k]["was"])
            else:
                merged[k] = dict(x)
                order.append(k)
    return [q for q in queue if q["id"] != row["id"]] + [dict(row, moved=[merged[k] for k in order])]


def rechecked(mid, how):
    """Push from dispatch when the owner did the full re-check (add, merge part, recheck). Runs inside the ledger lock:
    waits briefly for .refresh.lock and gives up quietly; the next pass sees the same thing in the ledger anyway."""
    try:
        t = now()
        with Lock(wait=2):
            st = load_state()
            rec = st["drafts"].get(mid)
            if not rec:
                return
            if how == "updated":
                rec["unchanged"] = 0
            rec["lastCheck"], rec["events"] = t, []
            ns = rec.setdefault("noSource", {"at": t, "count": 0})
            ns["at"] = t
            if how == "updated":
                ns["count"] = 0
            s = settings_for(load_defaults_safe(), rec)
            ttl = backed_off(draft_ttl(rec, s)["seconds"], rec["unchanged"], s)
            rec["next"] = t + ttl if ttl else None
            rec["lastRecheck"] = {"at": ob.iso(t), "how": how}
            save_state(st)
    except Exception:
        pass


# ---- commands --------------------------------------------------------------------------------------------------

def cmd_claims(a):
    t = now()
    d = read_ledger()
    ob.get(d, a.id)  # refuses an unknown id
    m = resolve(d, a.id)
    if not m:
        raise ob.Fail("%s: its merge chain is broken; run fleet outbox show %s" % (a.id, a.id))
    if m["state"] not in ob.OPEN:
        raise ob.Fail("%s is %s; only an unsent draft gets claims" % (a.id, m["state"]))
    if a.show:
        ob.own_text_only("claims", m["id"], m.get("from"))
        with Lock(wait=30):
            rec = load_state()["drafts"].get(m["id"])
        print(json.dumps({"id": m["id"], "claims": rec["claims"] if rec else []}, indent=1))
        return 0
    if not a.file:
        raise ob.Fail("claims: --file FILE (or - for stdin), or --show")
    raw = sys.stdin.read() if a.file == "-" else read_file(a.file)
    claims = parse_claims(raw)
    living.end_on_signal()
    base = load_defaults()
    with Lock(wait=30):
        st = load_state()
        old = st["drafts"].get(m["id"]) or {}
        if a.id != m["id"]:
            # a part merged into m: its claims sit beside the host's (prefixed with its id), they don't replace them
            mine = "%s." % a.id
            claims = [c for c in old.get("claims") or [] if not c["id"].startswith(mine)] + \
                     [dict(c, id=mine + c["id"]) for c in claims]
        rec = new_record(claims, m, t)
        rec["override"] = old.get("override") or {}
        # Baseline now, so a move between writing the draft and the first pass isn't lost. Same cite: same baseline.
        keep = {cite_key(c) for cl in claims for c in cl["cites"]}
        rec["fp"] = {k: v for k, v in (old.get("fp") or {}).items() if k in keep}
        st["drafts"][m["id"]] = rec
        # every ref gets its baseline now (the per-pass ref count is for the tick), within 4 x passSeconds so a hung gh
        # can't hold the lane for cites x timeout; a ref left over gets its baseline at the first pass
        row, _ = check_one(m["id"], rec, m, d, base, t, [sum(len(c["cites"]) for c in claims) or 1,
                                                          time.monotonic() + 4 * base["passSeconds"]], force=True)
        if row:  # a kept cite moved since its old baseline: that is news for the owner, not a new baseline
            st["queue"] = enqueue(st["queue"], row)
        rec["unchanged"] = 0
        plain = draft_ttl(rec, settings_for(base, rec))
        rec["next"] = t + plain["seconds"] if plain["seconds"] else None
        save_state(st)
    print("OK %s: %d claim(s), next check %s" % (m["id"], len(claims), when(rec["next"], t)))
    return 0


def read_file(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError as e:
        raise ob.Fail("cannot read %s: %s" % (path, e.strerror or type(e).__name__))


def cmd_override(a):
    d = read_ledger()
    ob.get(d, a.id)
    m = resolve(d, a.id)
    base = load_defaults()
    with Lock(wait=30):
        st = load_state()
        rec = st["drafts"].get(m["id"])
        if not rec:
            raise ob.Fail("%s has no claims; set them first with fleet outbox refresh claims" % m["id"])
        over = {} if a.clear else dict(rec.get("override") or {})
        if a.ttl is not None:
            over["draftTtl"] = _seconds(a.ttl, "--ttl")
        if a.cap is not None:
            over.setdefault("backoff", {})["cap"] = _seconds(a.cap, "--cap")
        if a.json_file:
            try:
                extra = json.loads(read_file(a.json_file))
            except ValueError:
                raise ob.Fail("%s: not JSON" % a.json_file)
            merge_settings(base, extra, a.json_file)  # refuse a bad one now, not at the next pass
            for k, v in extra.items():  # one level deeper, so --cap and a file's backoff.factor both stay
                over[k] = dict(over.get(k) or {}, **v) if isinstance(v, dict) and isinstance(over.get(k), dict) else v
        settings_for(base, dict(rec, override=over))
        rec["override"] = over
        plain = draft_ttl(rec, settings_for(base, rec))
        if rec["lastCheck"] is not None:
            ttl = backed_off(plain["seconds"], rec["unchanged"], settings_for(base, rec))
            rec["next"] = rec["lastCheck"] + ttl if ttl else None
        save_state(st)
    print("OK %s override %s" % (m["id"], json.dumps(over, sort_keys=True) if over else "cleared"))
    return 0


def mark_in(st, kind, ref, t):
    """mark_event on a loaded state (the caller holds the refresh lock)."""
    kinds = EVENTS[kind]
    hit = []
    for mid, rec in st["drafts"].items():
        cites = {(c["kind"], c["ref"]) for cl in rec["claims"] for c in cl["cites"]}
        matched = [(k, ref) for k in kinds if (k, ref) in cites]
        if matched:
            for k, r in matched:
                if not any(e["kind"] == k and e["ref"] == r for e in rec["events"]):
                    rec["events"].append({"kind": k, "ref": r, "event": kind, "at": ob.iso(t)})
            hit.append(mid)
    return hit


def mark_event(kind, ref, t):
    """Make every draft that cites ref (in a kind the event covers) due now. Returns their ids."""
    with Lock(wait=30):
        st = load_state()
        hit = mark_in(st, kind, ref, t)
        save_state(st)
    return hit


def spool_path():
    return os.path.join(odir(), "refresh-events.jsonl")


def drain_spool(st, t):
    """Events other parts of the kit appended (fleet_pr_poller.spool_refresh_event: pr-push, pr-merge), one JSON line
    {event, ref, at} each, marked on st. The caller holds the refresh lock. Returns (notes, files): the caller removes
    the files once st is saved, so a pass stopped before that leaves them for the next pass to read again (marking an
    event twice is a no-op). The spool is renamed away first, so a line appended meanwhile lands in a new file."""
    path, notes = spool_path(), []
    try:
        os.rename(path, "%s.%d" % (path, os.getpid()))
    except OSError:
        pass  # nothing spooled
    prefix = os.path.basename(path) + "."
    try:
        names = sorted(x for x in os.listdir(odir()) if x.startswith(prefix) and x[len(prefix):].isdigit())
    except OSError:
        names = []
    files, lines = [os.path.join(odir(), x) for x in names], []
    for f in files:  # this pass's file and any a stopped pass left (we hold the lock: nobody else is reading them)
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                lines += fh.read().splitlines()
        except OSError:
            pass
    if len(lines) > 1000:
        notes.append("spooled events: kept the last 1000 lines, dropped %d older ones (the timer covers them)"
                     % (len(lines) - 1000))
    for line in lines[-1000:]:
        try:
            e = json.loads(line)
            kind, ref = e["event"], e["ref"]
        except (ValueError, KeyError, TypeError):
            notes.append("spooled event ignored: not {event, ref} JSON")
            continue
        if kind not in EVENTS or not isinstance(ref, str) or not REF_RE.match(ref):
            notes.append("spooled event ignored: %s" % str(kind)[:40])
            continue
        hit = mark_in(st, kind, ref, t)
        if hit:
            notes.append("event %s %s: %s" % (kind, ref, ", ".join(hit)))
    return notes, files


def cmd_event(a):
    if a.kind.startswith("pr-") and not PR_RE.match(a.ref):
        raise ob.Fail("event %s: the ref is owner/repo#NUMBER" % a.kind)
    living.end_on_signal()  # a stopped run ends its checker's process group and keeps what it saved
    hit = mark_event(a.kind, a.ref, now())
    out = {"event": a.kind, "ref": a.ref, "drafts": hit}
    if hit and not a.no_check:
        out.update(run_check(ids=set(hit), wait=30))
    if a.json:
        print(json.dumps(out, indent=1, sort_keys=True))
    else:
        print("OK %s %s: %s" % (a.kind, a.ref, ", ".join(hit) if hit else "no draft cites it"))
        print_check(out)
    return 0


def print_check(out):
    for row in out.get("recheck", []):
        print("RECHECK %s: %s" % (row["id"], "; ".join(
            "%s %s %s" % (x["claim"], x["reason"], ("%s %s" % (x["kind"], x["ref"])) if x["ref"] else "") for x in row["moved"])))
    for mid, unk in sorted(out.get("unknown", {}).items()):
        print("UNKNOWN %s: %s" % (mid, "; ".join("%s (%s)" % kv for kv in sorted(unk.items()))))
    for r in out.get("dispatched", []):
        print("DISPATCHED %s" % json.dumps(r, sort_keys=True))
    for n in out.get("notes", []):
        print("NOTE %s" % n)


def cmd_check(a):
    if not os.path.exists(ob.LEDGER):
        return 0
    living.end_on_signal()  # a stopped run ends its checker's process group and keeps what it saved
    out = run_check(ids=set(a.id) if a.id else None, force=a.force, wait=30)
    if a.json:
        print(json.dumps(out, indent=1, sort_keys=True))
    else:
        print_check(out)
        print("OK checked %d draft(s), %d need a full re-check" % (len(out["checked"]), len(out["recheck"])))
    return 0


def when(t_next, t):
    if t_next is None:
        return "never (no timer: events only)"
    if t_next <= t:
        return "due now"
    left = int(t_next - t)
    return "%s (in %s)" % (ob.iso(t_next), "%dh%02dm" % (left // 3600, left % 3600 // 60) if left >= 3600 else "%dm" % (left // 60 or 1))


def plan_rows(st, d, base, t):
    rows = []
    for mid in sorted(st["drafts"]):
        rec = st["drafts"][mid]
        m = resolve(d, mid)
        if not m or m.get("state") not in ob.OPEN:
            continue
        try:
            s = settings_for(base, rec)
            bad = None
        except ob.Fail as e:
            s, bad = copy.deepcopy(base), "override ignored: %s" % e
        plain = draft_ttl(rec, s)
        ttl = backed_off(plain["seconds"], rec["unchanged"], s) if not rec["unknown"] else plain["seconds"]
        why = []
        if rec["events"]:
            why.append("due now: event %s" % ", ".join("%s %s" % (e["event"], e["ref"]) for e in rec["events"]))
        elif rec["lastCheck"] is None:
            why.append("due now: never checked")
        elif rec["next"] is not None and rec["next"] <= t:
            why.append("due now: TTL ran out")
        if plain["seconds"]:
            src = plain["cite"]
            why.append("TTL %s from claim %s%s (%s)" % (
                living.waited(plain["seconds"]) if plain["seconds"] >= 3600 else "%dm" % (plain["seconds"] // 60),
                plain["claim"] or "-", (" cite %s %s" % (src["kind"], src["ref"])) if src else "", plain["why"]))
        else:
            why.append(plain["why"])
        if ttl and plain["seconds"] and ttl != plain["seconds"]:
            why.append("backed off to %s after %d unchanged checks (cap %ds)" % (
                living.waited(ttl) if ttl >= 3600 else "%dm" % (ttl // 60), rec["unchanged"], s["backoff"]["cap"]))
        if rec["unknown"]:
            why.append("unknown, retried at the plain TTL: %s" % ", ".join(sorted(rec["unknown"])))
        bare = [c["id"] for c in rec["claims"] if not c["cites"]]
        if bare and plain["seconds"]:
            due = no_source_due(rec, s, plain["seconds"])
            if due is not None:
                why.append("no source (%s): asks the owner %s, backing off on its own (%d expiries so far)" % (
                    ", ".join(bare), "now" if due <= t else "at " + when(due, t),
                    (rec.get("noSource") or {}).get("count", 0)))
        local = sorted({cite_key(c) for cl in rec["claims"] for c in cl["cites"] if c["kind"] in LOCAL})
        if local:
            why.append("read every pass: %s" % ", ".join(local))
        if rec.get("setFor") and m.get("sha") and rec["setFor"] != m.get("sha"):
            why.append("claims were set for an older text; set them again with refresh claims")
        if rec.get("override"):
            why.append("override %s" % json.dumps(rec["override"], sort_keys=True))
        if bad:
            why.append(bad)
        rows.append({"id": mid, "state": m["state"], "next": "due now" if rec["events"] or rec["lastCheck"] is None
                     else when(rec["next"], t), "nextAt": rec["next"], "ttl": plain["seconds"], "effectiveTtl": ttl,
                     "unchanged": rec["unchanged"], "claim": plain["claim"], "cite": plain["cite"], "why": why})
    tracked = set(st["drafts"])
    untracked = sorted(mid for mid, m in d.items() if m.get("state") in ob.OPEN and mid not in tracked
                       and resolve(d, mid) is m)
    return rows, untracked


def cmd_plan(a):
    t = now()
    base = load_defaults_safe()
    d = read_ledger() if os.path.exists(ob.LEDGER) else living.Ledger()
    if os.path.exists(state_path()):
        with Lock(wait=30):
            st = load_state()
    else:
        st = copy.deepcopy(EMPTY)  # nothing tracked: the dry run creates nothing
    rows, untracked = plan_rows(st, d, base, t)
    if a.json:
        print(json.dumps({"drafts": rows, "untracked": untracked, "defaults": defaults_path(),
                          "defaultsError": _defaults_cache.get("error")}, indent=1, sort_keys=True))
        return 0
    if "error" in _defaults_cache:
        print("NOTE defaults ignored: %s" % _defaults_cache["error"])
    if not rows and not untracked:
        print("no unsent drafts")
    for r in rows:
        print("%s (%s): next check %s" % (living.cell(r["id"]), r["state"], r["next"]))
        for w in r["why"]:
            print("  - %s" % w)
    for mid in untracked:
        print("%s: untracked (no claims; the 4h reminder covers it)" % living.cell(mid))
    return 0


def tick_job():
    """One pass from fleet outbox tick: never waits for another refresh, never raises past the tick's own guard."""
    if not os.path.exists(state_path()):
        return
    try:
        out = run_check(wait=0)
    except ob.Fail as e:
        if "another refresh" in str(e):
            return
        raise
    for row in out["recheck"]:
        print("REFRESH %s needs a full re-check (%d moved)" % (living.cell(row["id"]), len(row["moved"])))


def add_parsers(sp):
    r = sp.add_parser("refresh", help="when unsent drafts need a fresh look (issue #557)")
    rp = r.add_subparsers(dest="refresh_verb")
    x = rp.add_parser("claims")
    x.add_argument("id")
    x.add_argument("--file", help="JSON list of {id, text, cites:[{kind, ref}]}; - reads stdin")
    x.add_argument("--show", action="store_true")
    x = rp.add_parser("override")
    x.add_argument("id")
    x.add_argument("--ttl", type=float, help="this draft's TTL in seconds, whatever its claims say")
    x.add_argument("--cap", type=float, help="this draft's backoff cap in seconds")
    x.add_argument("--json-file", help="settings laid over the defaults for this draft (same keys as the defaults file)")
    x.add_argument("--clear", action="store_true")
    x = rp.add_parser("event")
    x.add_argument("kind", choices=sorted(EVENTS))
    x.add_argument("ref")
    x.add_argument("--no-check", action="store_true", help="only mark the drafts due")
    x.add_argument("--json", action="store_true")
    x = rp.add_parser("check")
    x.add_argument("id", nargs="*")
    x.add_argument("--force", action="store_true", help="check the external refs now, timer or not")
    x.add_argument("--json", action="store_true")
    x = rp.add_parser("plan")
    x.add_argument("--json", action="store_true")
    return {"refresh": cmd_refresh}


def cmd_refresh(a):
    fn = {"claims": cmd_claims, "override": cmd_override, "event": cmd_event, "check": cmd_check,
          "plan": cmd_plan}.get(a.refresh_verb)
    if not fn:
        print(__doc__)
        return 2
    return fn(a)
