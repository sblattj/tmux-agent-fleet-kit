#!/usr/bin/env python3
"""Stale open calls (issue #63): claim refs that changed, and calls past their recheck time.

Pure helpers first (no file or mesh access), then the two small ledgers, then a CLI the refresh path runs.

  match(calls, events)        open calls x WATCH events -> one hit per (call, claim, ref): the ref changed
  stale_line(hit)             'STALE Q92 claim c1: ref acme/widget#333 changed (pr.merged) <eid>'  (WATCH -> DECIDE)
  recheck_due(calls, now)     open calls whose recheckAfter has passed
  recheck_line(call, note)    'RECHECK Q12 from <asker>: recheckAfter <iso> passed[; <note>]'     (WATCH -> DECIDE)
  check_pinned(call)          issue #280: a due call's pinned PR re-read: unchanged / moved / failed
  parse_recheck(value, now)   ISO 8601 UTC or a duration (30m, 4h, 2d) -> ISO 8601 UTC

Call TTL (issue #140): every open call goes stale on time alone, even with no recheckAfter.
  call_kind(call)             "external" (its picks post or change something outside the fleet) or "local"
  ttl_of(call)                the call's TTL: its own `ttl`, else the default for its kind (2h external, 24h local)
  due_at(call)                when it goes stale: its recheckAfter, else (refreshedAt or at) + ttl
  age_info(call, now)         {openedAt, refreshedAt, age, refreshedAgo, ttl, dueAt, stale, text}
  age_text(call, now)         'asked 5h ago, not refreshed' / 'STALE: asked 5h ago, not refreshed, ttl 2h'
  option_irreversible(o, c)   does picking option o post or change something outside the fleet
  read_subject(ref, host)     re-read a pinned subject on the host it is on (#405): GitHub with gh, a PR or an issue
                              (#313); Bitbucket, GitLab and Azure DevOps through their prSweep entry
  subject_moved(pin, now)     what moved between the pin and a fresh read: ['head abc1234 -> def5678', ...]

Matching is on machine refs only, never free text: a claim ref matches an event when it equals the event's ref or
its url, after trimming. A claim ref must use WATCH's ref form ("owner/repo#12", "PROJ-1") or the full URL; a bare
"#12" matches nothing, so one repo's #12 never flags a call about another repo's #12.

Ledgers (append-only JSONL, each key once):
  $FLEET_STATE/watch/stale.jsonl     written by WATCH: {at, id, claim, ref, eid, type, url, line}
  $FLEET_STATE/watch/recheck.jsonl   written by WATCH: {at, id, recheckAfter, line}
  $FLEET_STATE/decide/recheck-pinged.jsonl   written by DECIDE intake: {at, id, recheckAfter, to}, or with
                                             {leftOut, again}: not asked now, WATCH sends the line again after `again`

  python3 lib/fleet_stale.py candidates    JSON lines for a `candidates` refresh source (kind "stale")
  python3 lib/fleet_stale.py scan          what WATCH would flag now, without writing (debug)

Python 3.9+ stdlib only.
"""
import datetime
import json
import os
import re
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

STALE_LINE = re.compile(r"^STALE\s+(Q\d+)\s+claim\s+([A-Za-z0-9_.-]+):\s+ref\s+(\S+)\s+changed\s+\(([^)]*)\)\s+(\S+)\s*$")
RECHECK_LINE = re.compile(r"^RECHECK\s+(Q\d+)\s+from\s+(\S+):\s+recheckAfter\s+(\S+)\s+passed(?:;\s*(.*?))?\s*$")
_DUR = re.compile(r"^\s*(\d+)\s*([mhd])\s*$", re.I)
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
REF_MAX = 500


# ---------------------------------------------------------------- time

def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not isinstance(s, str) or not _ISO.match(s.strip()):
        return None
    try:
        return datetime.datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_recheck(value, now=None):
    """recheckAfter as given by the asker: an ISO 8601 time, or a duration from now (30m, 4h, 2d). Returns ISO UTC."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("`recheckAfter` must be an ISO 8601 time or a duration like 30m, 4h, 2d")
    m = _DUR.match(value)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if n <= 0:
            raise ValueError("`recheckAfter` duration must be positive")
        delta = {"m": datetime.timedelta(minutes=n), "h": datetime.timedelta(hours=n),
                 "d": datetime.timedelta(days=n)}[unit]
        return iso((now or utcnow()) + delta)
    t = parse_iso(value)
    if t is None:
        raise ValueError("`recheckAfter` must be an ISO 8601 time or a duration like 30m, 4h, 2d (got %r)" % value)
    return iso(t)


# ---------------------------------------------------------------- claims (one accessor: the #61 shape lives here)

def claims_of(call):
    """The claims a call rests on: decision_open's `claims` list (#61), each {text, source, options, refs}."""
    c = call.get("claims") if isinstance(call, dict) else None
    return [x for x in c if isinstance(x, dict)] if isinstance(c, list) else []


def norm_ref(r):
    if not isinstance(r, str):
        return None
    r = r.strip()
    if not r or len(r) > REF_MAX or "\n" in r:
        return None
    return r


def claim_id(cl, k):
    """A claim's id (#58 schema: "c1", "c2"...), or c<k> by position when the row predates claim ids."""
    i = cl.get("id")
    return i.strip() if isinstance(i, str) and re.match(r"^\s*[A-Za-z0-9_.-]{1,40}\s*$", i) else "c%d" % k


def claim_refs(call):
    """[(claim id, ref)] for every machine ref of every claim."""
    out = []
    for n, cl in enumerate(claims_of(call), 1):
        k = claim_id(cl, n)
        refs = cl.get("refs")
        if isinstance(refs, str):
            refs = [refs]
        for r in refs if isinstance(refs, list) else []:
            n = norm_ref(r)
            if n and (k, n) not in out:
                out.append((k, n))
    return out


def _get(ev, k):
    return ev.get(k) if isinstance(ev, dict) else getattr(ev, k, None)


def event_keys(ev):
    return {n for n in (norm_ref(_get(ev, "ref")), norm_ref(_get(ev, "url"))) if n}


def is_open(call):
    return isinstance(call, dict) and call.get("status", "open") == "open"


def match(calls, events, now=None):
    """One hit per (call id, claim, ref): the latest event whose ref or url equals the claim ref and that happened at
    or after the call opened. An event without a usable source time happened when WATCH received it.
    Calls that are not open, and events without an eid, are skipped."""
    received = now or utcnow()
    hits = {}
    for call in calls:
        if not is_open(call) or not call.get("id"):
            continue
        refs = claim_refs(call)
        subject = call.get("subject")
        pinned = norm_ref(subject.get("ref")) if isinstance(subject, dict) else None
        if not refs and not pinned:
            continue
        opened = parse_iso(call.get("at"))
        for ev in events:
            eid = _get(ev, "eid")
            if not eid:
                continue
            keys = event_keys(ev)
            if not keys:
                continue
            fields = _get(ev, "fields") or {}
            source_at = fields.get("changeAt", _get(ev, "at")) if isinstance(fields, dict) else _get(ev, "at")
            event_time = parse_iso(source_at)
            at = event_time or received
            if opened and at < opened:
                continue  # the call was asked after this change: its claims already saw it
            event_type = str(_get(ev, "type") or "changed")
            matched_refs = refs
            if pinned in keys and event_type == "pr.review_requested":
                matched_refs = [(claim, ref) for claim, ref in refs if ref != pinned]
            pin_activity = event_type == "pr.review" or event_type.startswith(
                ("pr.comment", "pr.review.", "pr.approved", "pr.changes_requested"))
            if pinned and pinned in keys and pin_activity and not any(ref == pinned for _, ref in refs):
                matched_refs = refs + [("subject", pinned)]
            if event_type.startswith("pr.comment"):
                matched_refs = [(claim, ref) for claim, ref in matched_refs if pinned and ref == pinned]
            pin_change = event_type in ("pr.pushed", "pr.merged", "pr.closed", "pr.reopened",
                                        "issue.transition", "issue.closed", "issue.reopened")
            host = (subject.get("host") or "github") if isinstance(subject, dict) else "github"
            if pinned and pinned in keys and pin_change and host in (_get(ev, "sourceKind"), _get(ev, "source")):
                matched_refs = matched_refs + [("subject", pinned)]
            for k, ref in matched_refs:
                if ref not in keys:
                    continue
                key = (call["id"], k, ref)
                prev = hits.get(key)
                previous_time = parse_iso(prev["at"]) if prev else None
                if previous_time and previous_time > at:
                    continue
                hits[key] = {"id": call["id"], "from": call.get("from"), "claim": k, "ref": ref, "eid": eid,
                             "type": event_type, "at": source_at if event_time else iso(received),
                             "url": _get(ev, "url") or ""}
    return sorted(hits.values(), key=lambda h: (_idnum(h["id"]), _idnum(h["claim"]), h["claim"], h["ref"]))


def _idnum(i):
    m = re.search(r"(\d+)$", i or "")
    return int(m.group(1)) if m else 0


def _one_word(s):
    return re.sub(r"[\s()]+", "-", str(s or "changed")).strip("-") or "changed"


def stale_line(hit):
    return "STALE %s claim %s: ref %s changed (%s) %s" % (hit["id"], hit["claim"], hit["ref"], _one_word(hit["type"]),
                                                          hit["eid"])


def parse_stale_line(line):
    m = STALE_LINE.match(line or "")
    if not m:
        return None
    return {"id": m.group(1), "claim": m.group(2), "ref": m.group(3), "type": m.group(4), "eid": m.group(5)}


def recheck_due(calls, now=None):
    """Open calls past their due time: recheckAfter when the asker set one, else the default TTL (issue #140)."""
    now = now or utcnow()
    out = []
    for call in calls:
        if not is_open(call) or not call.get("id"):
            continue
        t = due_at(call)
        if t and t <= now:
            out.append(call)
    return out


def recheck_line(call, note=None):
    """Issue #280: NOTE (what moved on a pinned PR, or why it could not be read) rides after '; '."""
    line = "RECHECK %s from %s: recheckAfter %s passed" % (call["id"], _one_word(call.get("from") or "unknown"),
                                                         due_iso(call))
    note = " ".join(str(note or "").split())
    return "%s; %s" % (line, note) if note else line


def parse_recheck_line(line):
    m = RECHECK_LINE.match(line or "")
    if not m:
        return None
    out = {"id": m.group(1), "from": m.group(2), "recheckAfter": m.group(3)}
    if m.group(4):
        out["note"] = m.group(4)
    return out


def ask_revise_text(hit):
    """What the desk sends the asker when a stale row is confirmed (refresh choose B + confirm)."""
    return ("[DECIDE] %s claim %s: ref %s changed (%s) since you asked. Check that the claim still holds; if it "
            "does not, call decision_revise on %s with the corrected text and why." % (
                hit["id"], hit["claim"], hit["ref"], hit["type"], hit["id"]))


def recheck_text(call, note=None):
    return ("[DECIDE] %s is still open and its recheck time (%s, %s) has passed%s. Re-check what the call rests on: "
            "if nothing moved, call decision_refresh on %s (or run `fleet decisions refresh-call %s --note ...`); if "
            "anything moved, call decision_revise on %s (or `fleet decisions revise %s ... --why ...`)." % (
                call["id"], due_iso(call), age_text(call), (" (WATCH: %s)" % note) if note else "", call["id"],
                call["id"], call["id"], call["id"]))


BATCH_MAX = 3500  # characters of one batch message: under fleet_mesh.REWAKE_CARRY_MAX, so a wake can still carry it


def recheck_batch_text(rows):
    """One message to an asker for ROWS, [(call, note)]. One call reads as recheck_text; a batch too long for a line per
    call lists the ids alone, all of them."""
    if len(rows) == 1:
        return recheck_text(*rows[0])
    head = ("[DECIDE] %d of your calls are still open and their recheck times have passed. Re-check what each one rests "
            "on: if nothing moved, call decision_refresh on it (or run `fleet decisions refresh-call ID --note ...`); if "
            "anything moved, call decision_revise on it (or `fleet decisions revise ID ... --why ...`).\n" % len(rows))
    text = head + "\n".join("%s (%s, %s)%s" % (c["id"], due_iso(c), age_text(c), " (WATCH: %s)" % note if note else "")
                            for c, note in rows)
    if len(text) <= BATCH_MAX:
        return text
    noted = [c["id"] for c, note in rows if note]
    return head + " ".join(c["id"] for c, _ in rows) + (
        "\nWATCH saw a change on %s, or could not read its PR." % " ".join(noted) if noted else "")


# ---------------------------------------------------------------- call TTL (issue #140)
#
# Every call has a TTL. The asker may set `ttl` (a duration) or `recheckAfter` (a time); otherwise the default by
# kind applies: "external" calls, whose picks post or change something outside the fleet (a PR review verdict, a
# reply, a merge, a send), go stale after 2h; "local" calls after 24h. A refresh (decision_refresh, decision_revise)
# sets refreshedAt and restarts the clock. Defaults: decisions-ui.json {"callTtl": {"external": "2h", "local": "24h"}}.
# Everything is computed when read, so calls opened before #140 go stale too.

DEFAULT_TTL = {"external": "2h", "local": "24h"}
_MAX_TTL = datetime.timedelta(days=366)
# words that make an option an outside post or change; SAFE wins (hold, skip, do not post ...)
_POST = re.compile(r"\b(approve[sd]?|needs[ -]work|request(ing)?[ -]changes|repl(y|ies)|resolve[sd]?|merge[sd]?|"
                   r"post(s|ed)?|send|publish(es|ed)?|comment|push(es|ed)?|close[sd]?|delete[sd]?|tag|release|"
                   r"rebase|force|reopen|file (an |the )?issue|deploy)\b", re.I)
_SAFE = re.compile(r"^\s*(\(?[a-z]\)\s*|[a-z]:\s*)?(no\b|not\b|hold|skip|wait|don'?t|do not|never|drop|later|"
                   r"snooze|ignore|leave|keep (it )?open|nothing)", re.I)
# owner/repo#12; more parts for a GitLab subgroup or an Azure DevOps org/project/repo (#405)
_PR_REF = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/[A-Za-z0-9._-]{1,100}){0,8})/([A-Za-z0-9._-]{1,100})"
                     r"#(\d{1,9})$")
# PROJ-12: a Jira issue key (#945); upper case only, as Jira writes it, so UTF-8 or a lane name is no ticket
_TICKET_REF = re.compile(r"[A-Z][A-Z0-9_]{1,99}-\d{1,9}")
SUBJECT_KEYS = ("ref", "host", "headSha", "state", "reviewDecision", "updatedAt", "pinnedAt")
_COMPARED = (("headSha", "head"), ("state", "state"), ("reviewDecision", "review"))


def parse_duration(value):
    """'30m', '4h', '2d' -> timedelta (None for anything else)."""
    m = _DUR.match(value) if isinstance(value, str) else None
    if not m:
        return None
    unit = {"m": "minutes", "h": "hours", "d": "days"}[m.group(2).lower()]
    try:
        count = int(m.group(1))
        return datetime.timedelta(**{unit: count}) if count > 0 else None
    except (ValueError, OverflowError):
        return None


def short_dur(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm" % (sec // 60)
    if sec < 172800:
        return "%dh" % (sec // 3600)
    return "%dd" % (sec // 86400)


def _ttl_config():
    """callTtl from $FLEET_STATE/decisions-ui.json, over the defaults; a bad value keeps the default."""
    out = dict(DEFAULT_TTL)
    try:
        with open(os.path.join(_mesh().state_dir(), "decisions-ui.json")) as f:
            config = _mesh().decode_json(f.read())
            user = config.get("callTtl") if isinstance(config, dict) else None
    except (OSError, ValueError):
        user = None
    if isinstance(user, dict):
        for k in out:
            duration = parse_duration(user.get(k))
            if duration and duration <= _MAX_TTL:
                out[k] = user[k]
    return out


def _opt_text(o):
    if isinstance(o, dict):
        return str(o.get("text") or "")
    return str(o or "")


def option_irreversible(o, call=None):
    """Does picking this option post or change something outside the fleet? The option's own `irreversible` flag
    wins; then a hold/skip/do-not wording is safe; then post verbs (approve, needs work, reply, merge, send ...) are
    irreversible; else any option of a call with a pinned subject is (its subject is outside the fleet)."""
    if isinstance(o, dict) and isinstance(o.get("irreversible"), bool):
        return o["irreversible"]
    t = _opt_text(o)
    if _SAFE.match(t):
        return False
    if _POST.search(t):
        return True
    return bool(isinstance(call, dict) and call.get("subject"))


def call_kind(call):
    """'external' when the call pins an outside subject, says so (`external`), or any option is irreversible."""
    if not isinstance(call, dict):
        return "local"
    if isinstance(call.get("external"), bool):
        return "external" if call["external"] else "local"
    if call.get("subject") or claim_refs(call):
        return "external"
    return "external" if any(option_irreversible(o, call) for o in (call.get("options") or [])) else "local"


_MAX_TTL = datetime.timedelta(days=366)
_MALFORMED_TTL = "malformed stored TTL"


def supported_ttl(value):
    duration = parse_duration(value)
    return duration if duration and duration <= _MAX_TTL else None


def ttl_of(call):
    """(seconds, text, source): the call's own TTL (capped at 366 days), else its kind default."""
    own = call.get("ttl") if isinstance(call, dict) else None
    duration = parse_duration(own)
    if duration:
        if duration > _MAX_TTL:
            return int(_MAX_TTL.total_seconds()), "%dd" % _MAX_TTL.days, "asker (capped)"
        return int(duration.total_seconds()), own, "asker"
    kind = call_kind(call)
    txt = _ttl_config()[kind]
    source = "default %s" % kind
    if own is not None:
        source += " (%s)" % _MALFORMED_TTL
    return int(parse_duration(txt).total_seconds()), txt, source


def due_at(call):
    """When the call goes stale: its recheckAfter when set, else (refreshedAt or at) + ttl. None without a time."""
    if not isinstance(call, dict):
        return None
    seconds = ttl_of(call)[0]
    t = parse_iso(call.get("recheckAfter"))
    if t:
        return t
    base = parse_iso(call.get("refreshedAt")) or parse_iso(call.get("at"))
    if not base:
        return None
    return base + datetime.timedelta(seconds=seconds)

def due_iso(call):
    t = due_at(call)
    return iso(t) if t else None


def age_info(call, now=None):
    """Card fields for a call's age (issue #140): openedAt, refreshedAt, ageSec, age, refreshedAgo, ttl, ttlSource,
    dueAt, stale (past dueAt while open), text (the one-line form, e.g. 'STALE: asked 5h ago, not refreshed')."""
    now = now or utcnow()
    opened = parse_iso(call.get("at"))
    ref = parse_iso(call.get("refreshedAt"))
    sec = int((now - opened).total_seconds()) if opened else None
    rsec = int((now - ref).total_seconds()) if ref else None
    _, ttl, src = ttl_of(call)
    due = due_at(call)
    stale = bool(due and due <= now and is_open(call))
    parts = ["asked %s ago" % short_dur(sec) if sec is not None else "asked ?",
             "refreshed %s ago" % short_dur(rsec) if rsec is not None else "not refreshed"]
    text = ", ".join(parts)
    if stale:
        text = "STALE: %s, %s" % (text, ("ttl " + ttl) if not parse_iso(call.get("recheckAfter")) else
                                  "recheck time " + call["recheckAfter"] + " passed")
    if _MALFORMED_TTL in src:
        text += "; %s, using %s" % (_MALFORMED_TTL, ttl)
    return {"openedAt": call.get("at"), "refreshedAt": call.get("refreshedAt"), "ageSec": sec,
            "age": short_dur(sec) if sec is not None else "", "refreshedAgo": short_dur(rsec) if rsec is not None
            else None, "ttl": ttl, "ttlSource": src, "kind": call_kind(call), "dueAt": iso(due) if due else None,
            "stale": stale, "text": text}


def age_text(call, now=None):
    return age_info(call, now)["text"]


def parse_pr_ref(ref):
    m = _PR_REF.match(ref.strip()) if isinstance(ref, str) else None
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def parse_ticket_ref(ref):
    """'PROJ-12' for a Jira issue key subject (#945), else None. Never matches an owner/repo#N ref."""
    v = ref.strip() if isinstance(ref, str) else ""
    return v if _TICKET_REF.fullmatch(v) else None


def parse_subject_ref(ref):
    """True when REF is a subject the kit can pin: owner/repo#N (a PR or a GitHub issue) or a Jira issue key."""
    return bool(parse_pr_ref(ref) or parse_ticket_ref(ref))


def _owner_env(repo):
    """Issue #258: the environment for a GitHub read of REPO: GH_TOKEN of the account the prSweep mapping
    ($FLEET_STATE/watch.json github entries, `owners`/`repos`) names for its owner; None (inherit) without one.
    The token never leaves the child's environment."""
    try:
        import fleet_pr_loop
        import fleet_pr_hosts
        cfg = fleet_pr_loop.sweep_config()
    except (ImportError, OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    try:
        tok, _me = fleet_pr_hosts.github_auth_for_repo(cfg, repo)
    except Exception as e:  # noqa: BLE001  HostError: the account's own message, never the token
        raise RuntimeError("gh pr view %s: account for its owner: %s" % (repo, e))
    return dict(os.environ, GH_TOKEN=tok) if tok else None


_NOT_A_PR = re.compile(r"Could not resolve to a PullRequest with the number of", re.I)


def _gh_view(kind, p, fields, timeout):
    """(returncode, stdout, stderr) of `gh KIND view N -R owner/repo --json FIELDS` (read-only)."""
    import subprocess
    gh = os.environ.get("FLEET_GH_BIN") or "gh"
    repo = "%s/%s" % (p[0], p[1])
    try:
        r = subprocess.run([gh, kind, "view", str(p[2]), "-R", repo, "--json", fields], capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=_owner_env(repo))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError("gh %s view %s/%s#%s: %s" % (kind, p[0], p[1], p[2], e))
    return r.returncode, r.stdout, (r.stderr.strip() or r.stdout.strip())


def _json_of(kind, ref, out):
    try:
        d = json.loads(out)
    except ValueError:
        raise RuntimeError("gh %s view %s: not JSON" % (kind, ref))
    if not isinstance(d, dict):
        raise RuntimeError("gh %s view %s: not a JSON object" % (kind, ref))
    return d


def read_subject(ref, host=None, timeout=20):
    """Re-read a subject 'owner/repo#12' on the host it is on (issue #405, fleet_subject_host.where: HOST from the
    subject, else the box's own config, else GitHub). Raises RuntimeError when it can't be read there; the message
    names that host. A given HOST is kept in the result, so a re-pin stays on it (an entry's name for a github entry
    becomes "github").
    A Jira key 'PROJ-12' (#945) is read on the prSweep.tickets jira entry HOST names (or "jira": the only one), as an
    issue: state open or closed (its status category is done), no head."""
    import fleet_subject_host as sh
    key = parse_ticket_ref(ref)
    if key:
        return dict(sh.read_jira(sh.jira_entry(host, key), key), host=host or "jira")
    if not parse_pr_ref(ref):
        raise RuntimeError("subject ref %r is not owner/repo#number or a Jira key (PROJ-12)" % ref)
    kind, entry, sure = sh.where(ref, host)
    if kind != "github":
        got = sh.read(entry, ref)
    else:
        try:
            got = _read_github(ref, timeout)
        except RuntimeError as e:
            if sure:
                raise
            raise RuntimeError("%s; read on GitHub because nothing in watch.json names another host for it: if it is "
                               "on one, pass subject.host (fleet decisions refresh-call: --host)" % e)
    return dict(got, host="github" if kind == "github" else host) if host else got


def check_host(ref, host):
    """ValueError when a subject's given HOST can't be used for REF: such a call could never be picked (#405)."""
    import fleet_subject_host as sh
    try:
        key = parse_ticket_ref(ref)
        if key:
            sh.jira_entry(host, key)
        else:
            sh.where(ref, host)
    except RuntimeError as e:
        raise ValueError(str(e))


def _read_github(ref, timeout=20):
    """Read 'owner/repo#12' with gh (read-only; $FLEET_GH_BIN overrides gh, for tests). A PR is read with
    `gh pr view`: {ref, kind "pr", headSha, state, reviewDecision, updatedAt}. Issue #313: when gh says the number
    is not a PullRequest it is read as an issue with `gh issue view`: kind "issue", state and updatedAt, headSha and
    reviewDecision '' (subject_moved compares an issue on state alone, even when its pin carries a hand-passed
    head). Raises RuntimeError when it can't be read as either."""
    p = parse_pr_ref(ref)
    ref = ref.strip()
    rc, out, err = _gh_view("pr", p, "headRefOid,state,reviewDecision,updatedAt", timeout)
    if rc == 0:
        d = _json_of("pr", ref, out)
        return {"ref": ref, "kind": "pr", "headSha": d.get("headRefOid") or "",
                "state": str(d.get("state") or "").lower(), "reviewDecision": d.get("reviewDecision") or "",
                "updatedAt": d.get("updatedAt") or ""}
    if not _NOT_A_PR.search(err):
        raise RuntimeError("gh pr view %s: %s" % (ref, err[-200:]))
    rc, out, ierr = _gh_view("issue", p, "state,updatedAt", timeout)
    if rc != 0:
        raise RuntimeError("gh issue view %s (not a PR): %s" % (ref, ierr[-200:]))
    d = _json_of("issue", ref, out)
    return {"ref": ref, "kind": "issue", "headSha": "", "state": str(d.get("state") or "").lower(),
            "reviewDecision": "", "updatedAt": d.get("updatedAt") or ""}


def _short(v, k):
    v = str(v or "none")
    return v[:7] if k == "headSha" else v


_HEX_SHA = re.compile(r"^[0-9a-f]{7,64}$")


def _same(k, a, b):
    """Pinned value a equals current value b. Two hex heads match when one is a prefix of the other (issue #239: an
    asker pins a 7-char short sha, gh reads the full 40-char oid of the same commit)."""
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    if k == "headSha" and _HEX_SHA.match(a) and _HEX_SHA.match(b):
        return a.startswith(b) or b.startswith(a)
    return a == b


def _shown(a, b, k):
    """(old, new) as printed: the short forms, or the full values (JSON-quoted) when the short forms read the same,
    so a refusal never says 'X -> X' (issue #239)."""
    sa, sb = _short(a, k), _short(b, k)
    if sa.lower() != sb.lower():
        return sa, sb
    fa, fb = str(a if a is not None else ""), str(b if b is not None else "")
    return (fa, fb) if fa.lower() != fb.lower() else (json.dumps(a), json.dumps(b))


# the hosts' own words for a state, as an asker may have pinned them (#405)
_STATE_WORDS = {"opened": "open", "active": "open", "completed": "merged", "closed": "declined",
                "superseded": "declined", "abandoned": "declined"}


def subject_moved(pin, now):
    """['head abc1234 -> def5678', 'state open -> merged', ...] for every pinned field that differs; [] when none.
    A field the pin never recorded is not compared, nor a PR-only field when NOW was read as an issue (#313: an
    issue pin opened before the fix carries a hand-passed head). A PR on another host than GitHub (#405) has no
    reviewDecision either, and its pinned state may be in the host's own words. A Jira issue (#945) is an issue on
    another host: open or closed as read, so its pinned "closed" is not a PR host's word for declined."""
    out = []
    if now.get("host") not in (None, "", "github") and now.get("kind") != "issue":
        st = str(pin.get("state") or "").strip().lower()
        pin = dict(pin, state=_STATE_WORDS.get(st, st), reviewDecision="")
    for k, label in _COMPARED:
        if pin.get(k) in (None, ""):
            continue
        if now.get("kind") == "issue" and k in ("headSha", "reviewDecision"):
            continue
        if not _same(k, pin.get(k), now.get(k)):
            out.append("%s %s -> %s" % ((label,) + _shown(pin.get(k), now.get(k), k)))
    return out


# ---------------------------------------------------------------- ledgers

def read_jsonl(path):
    out = []
    try:
        with open(path, "rb") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rec = _mesh().decode_json(ln.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        pass
    return out


def append_jsonl(path, recs):
    if not recs:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+b") as f:
        for r in recs:
            _mesh()._append_record(f, json.dumps(r, sort_keys=True))
        os.fsync(f.fileno())


def stale_key(h):
    return "%s|%s|%s|%s" % (h.get("id"), h.get("claim"), h.get("ref"), h.get("eid"))


def recheck_key(c):
    """id|due time of a ledger row or a parsed RECHECK line (both carry the due time as recheckAfter)."""
    return "%s|%s" % (c.get("id"), c.get("recheckAfter"))


def new_stale(ledger_path, hits, now=None, *, notice_pending=False):
    """Hits not yet in the ledger; appends them (with their STALE line) and returns them."""
    seen = {stale_key(r) for r in read_jsonl(ledger_path)}
    at = iso(now or utcnow())
    fresh, recs = [], []
    for h in hits:
        k = stale_key(h)
        if k in seen:
            continue
        seen.add(k)
        fresh.append(h)
        recs.append({"at": at, "id": h["id"], "from": h.get("from"), "claim": h["claim"], "ref": h["ref"],
                     "eid": h["eid"], "type": h["type"], "url": h.get("url") or "", "eventAt": h.get("at"),
                     "line": stale_line(h), **({"noticePending": True} if notice_pending else {})})
    append_jsonl(ledger_path, recs)
    return fresh


def facts_changed(call, state_dir):
    """Whether a live pin check or WATCH found a change since the facts were checked."""
    refreshed = parse_iso(facts_refreshed_at(call))
    moved = parse_iso(call.get("subjectChangedAt"))
    if moved and (not refreshed or moved > refreshed):
        return True
    cid = call.get("id")
    parents = {parent for parent in call.get("factParents") or [] if isinstance(parent, str)}
    hits = stale_by_call(ledger_paths(state_dir)["stale"], {cid, *parents})
    current = hits.get(cid, [])
    if parents:
        refs = set(claim_refs(call))
        subject = call.get("subject")
        pin = norm_ref(subject.get("ref")) if isinstance(subject, dict) else None
        if pin:
            refs.add(("subject", pin))
        # Parent calls may now track different facts from the split call.
        current += [hit for parent in parents - {cid} for hit in hits.get(parent, [])
                    if (hit["claim"], hit["ref"]) in refs]
    return bool(current_fact_changes(call, current))


def recheck_unflagged(ledger_path, calls, again=None):
    """Issue #280: due calls not yet in the recheck ledger for their due time (nothing written). AGAIN is
    recheck_again's: a call intake left out is due for its line once more."""
    seen = {notice_key(r) for r in read_jsonl(ledger_path)}
    return [c for c in calls if notice_key(_flag(c, again)) not in seen]


def _flag(call, again):
    """The recheck ledger's fields for a due CALL: its effective due time (issue #140), and `again` when this is the
    line intake left out earlier."""
    row = {"id": call.get("id"), "recheckAfter": due_iso(call)}
    at = (again or {}).get(recheck_key(row))
    return dict(row, again=at) if at else row


def notice_key(row):
    """recheck_key, plus the `again` time of a line that is sent once more."""
    return recheck_key(row) + ("|" + row["again"] if row.get("again") else "")


def check_pinned(call, read=None):
    """Issue #280: re-read a due call's pinned PR subject. Returns (None, None) when the call pins no subject, else
    ('unchanged', current), ('moved', 'head abc1234 -> def5678; state open -> merged') or ('failed', reason)."""
    subj = call.get("subject") if isinstance(call, dict) else None
    if not isinstance(subj, dict) or not subj.get("ref"):
        return None, None
    try:
        cur = (read or read_subject)(subj["ref"], subj.get("host"))
    except RuntimeError as e:
        return "failed", " ".join(str(e).split())[:200]
    moved = subject_moved(subj, cur)
    if moved:
        return "moved", "; ".join(moved)
    if facts_changed(call, _mesh().state_dir()):
        return "moved", "WATCH recorded a change to tracked facts"
    return "unchanged", cur


def new_recheck(ledger_path, calls, now=None, notes=None, *, notice_pending=False, again=None):
    """Due calls not yet flagged for this recheckAfter value; appends them and returns them. NOTES {id: text}
    (issue #280) rides on each one's RECHECK line. AGAIN: see recheck_unflagged."""
    notes = notes or {}
    seen = {notice_key(r) for r in read_jsonl(ledger_path)}
    at = iso(now or utcnow())
    fresh, recs = [], []
    for c in calls:
        flag = _flag(c, again)
        k = notice_key(flag)
        if k in seen:
            continue
        seen.add(k)
        fresh.append(c)
        recs.append({"at": at, **flag,
                     "line": recheck_line(c, notes.get(c["id"])),
                     **({"noticePending": True} if notice_pending else {})})
    append_jsonl(ledger_path, recs)
    return fresh


# An asker that was just asked to refresh a call is not asked again within this time, or within the call's own TTL when
# that is shorter.
ASKED_RECENTLY = 3600
_ASKS_REFRESH = re.compile(r"\b(?:decision_refresh|decision_revise|refresh|refresh-call|re-?check|revise)\b", re.I)
_CALL_IDS = re.compile(r"\bQ[1-9][0-9]*\b")


def asks_in_inbox(path, desk):
    """{call id: when DESK last asked for it} from an asker's inbox: a message that woke the lane, names the call and
    asks to refresh, re-check or revise, or the kit's own request from anyone. The desk also asks in its own words, and
    the inbox is the only record of that."""
    out = {}
    for row in read_jsonl(path):
        text, at = row.get("text"), parse_iso(row.get("at"))
        if row.get("quiet") or not at or not isinstance(text, str):
            continue
        # issue #1033: the kit's own request (fleet_mesh.ask_refresh) carries its real caller's name, so any sender counts
        if row.get("from") != desk and not text.startswith("[refresh Q"):
            continue
        if _ASKS_REFRESH.search(text):
            for cid in _CALL_IDS.findall(text):
                out[cid] = max(at, out.get(cid, at))
    return out


def recent(call, at, now):
    """When AT (a time or None) is too recent to ask about CALL again: the time it may be asked, else None."""
    if not at:
        return None
    until = at + datetime.timedelta(seconds=min(ASKED_RECENTLY, ttl_of(call)[0]))
    return until if until > now else None


SEND_EXPIRES = datetime.timedelta(minutes=10)  # a send recorded as started and not finished by then never will


def recheck_again(pinged_path, now):
    """{recheck_key: again} of the lines intake left out (an ask was still recent, or a send failed) whose `again` time
    has come, and of sends that started and never finished (#1073: the process was stopped). WATCH writes a line once per
    due time, so without this the call would never be asked about."""
    last = {}
    for r in read_jsonl(pinged_path):
        last[recheck_key(r)] = r
    again = {k: r["again"] for k, r in last.items() if r.get("leftOut")}
    for k, r in last.items():
        at = parse_iso(r.get("at")) if r.get("sending") else None
        if at:
            again[k] = iso(at + SEND_EXPIRES)
    return {k: v for k, v in again.items() if (parse_iso(v) or now + datetime.timedelta(1)) <= now}


def stale_by_call(ledger_path, open_ids=None):
    """Return the newest source event per call, claim and ref from the WATCH ledger."""
    out = {}
    for row in read_jsonl(ledger_path):
        cid = row.get("id")
        if not isinstance(cid, str) or not cid or (open_ids is not None and cid not in open_ids):
            continue
        key = (row.get("claim"), row.get("ref"))
        if any(part is not None and not isinstance(part, str) for part in key):
            continue
        hits = out.setdefault(cid, {})
        event = parse_iso(row.get("eventAt")) or parse_iso(row.get("at"))
        if key in hits:
            previous, _ = hits[key]
            if previous and (not event or event < previous):
                continue
        fields = ("claim", "ref", "type", "at", "eid", "url", "eventAt")
        hits[key] = (event, {field: row.get(field) for field in fields if field in row or field != "eventAt"})
    return {cid: sorted((row for _, row in hits.values()), key=lambda row: (str(row["claim"] or ""), row["ref"] or ""))
            for cid, hits in out.items()}


def facts_refreshed_at(row):
    """A WATCH pin check does not verify the claims that support the call."""
    if "factsRefreshedAt" in row:
        return row["factsRefreshedAt"]
    # Older explicit refreshes and revisions have an audit entry. An older
    # automatic pin check left only refreshedAt, which cannot prove a claim check.
    joined = row.get("askers")
    askers = [row.get("from"), *(joined if isinstance(joined, list) else [])]
    checked = []
    for key in ("refreshes", "revisions"):
        entries = row.get(key)
        if isinstance(entries, list):
            checked.extend(entry["at"] for entry in entries if isinstance(entry, dict) and entry.get("by")
                           and entry["by"] in askers and parse_iso(entry.get("at")))
    return max(checked, key=parse_iso, default=None)


def record_refresh(row, at, by, *, checked_claims=False):
    """Restart the TTL while retaining the facts baseline unless the asker rechecked it."""
    row["factsRefreshedAt"] = at if checked_claims else facts_refreshed_at(row)
    row["refreshedAt"], row["refreshedBy"] = at, by


def current_fact_changes(row, hits=None):
    if hits is None:
        cid = row.get("id")
        hits = stale_by_call(ledger_paths(_mesh().state_dir())["stale"], {cid}).get(cid, [])
    opened = parse_iso(row.get("at"))
    refreshed = parse_iso(facts_refreshed_at(row))
    current = []
    for hit in hits:
        when = parse_iso(hit.get("eventAt")) or parse_iso(hit.get("at"))
        if when and (not opened or when >= opened) and (not refreshed or when > refreshed):
            current.append(hit)
    return current


def candidates(ledger_path, open_ids):
    """Refresh candidates (fleet_decisions refresh, kind 'stale'): one per open call, its latest stale row. The quote
    is the ledger row's STALE line, which is verbatim in the ledger file, so the refresh grounding check holds."""
    latest = {}
    for r in read_jsonl(ledger_path):
        cid = r.get("id")
        if cid in open_ids and r.get("line"):
            latest[cid] = r
    out = []
    for cid in sorted(latest, key=_idnum):
        r = latest[cid]
        h = {"id": cid, "claim": r.get("claim"), "ref": r.get("ref"), "type": r.get("type")}
        out.append({"id": cid, "kind": "stale", "quote": r["line"], "path": ledger_path, "at": r.get("at"),
                    "text": ask_revise_text(h), "claim": r.get("claim"), "ref": r.get("ref")})
    return out


# ---------------------------------------------------------------- CLI (uses the mesh for paths and calls)

def _mesh():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import fleet_mesh
    return fleet_mesh


def ledger_paths(state_dir):
    return {"stale": os.path.join(state_dir, "watch", "stale.jsonl"),
            "recheck": os.path.join(state_dir, "watch", "recheck.jsonl"),
            "pinged": os.path.join(state_dir, "decide", "recheck-pinged.jsonl")}


def main(argv):
    mesh = _mesh()
    lp = ledger_paths(mesh.state_dir())
    cmd = argv[0] if argv else ""
    calls = [d for d in mesh.decisions() if is_open(d)]
    if cmd == "candidates":
        for c in candidates(lp["stale"], {d["id"] for d in calls}):
            print(json.dumps(c, sort_keys=True))
        return 0
    if cmd == "scan":
        events = read_jsonl(os.path.join(mesh.state_dir(), "watch", "events.jsonl"))
        for h in match(calls, events):
            print(stale_line(h))
        for c in recheck_due(calls):
            print(recheck_line(c))
        return 0
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
