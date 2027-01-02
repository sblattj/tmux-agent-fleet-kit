#!/usr/bin/env python3
"""fleet auth: the AUTH desk's engine (docs/design/auth-desk.md). Python 3.9+ stdlib only.

AUTH is the fifth standing desk, always open in window deskA, top left beside DECIDE. It owns every login and auth problem for
the fleet and is the only session that runs interactive sign-ins as the human. This module holds its state and verbs,
the same snapshot()/verbs split as the other desks, so a page can sit on top later.

  fleet auth ask --what W [--why Y] [--site S]         any lane: hand an auth failure to AUTH, keep working. --site
                                                        names the site (the same name begin --site and identities.json
                                                        use), stored on the ask and shown to AUTH, so AUTH picks its
                                                        sign-in helper without parsing --what (#755)
  fleet auth wait (--site S | --ask A<n>) [--timeout SECS]
                                                        any role, read-only: block until AUTH reports the newest ask
                                                        for site S (any lane's) or ask A<n> fixed. Exit 0 fixed (a
                                                        `resolved` row, or an ok end of a sign-in that served the ask
                                                        or began with --site S at or after it), 1 no such ask, 3 AUTH
                                                        ended it failed or cancelled with no retry open, 124 timed out
                                                        (default 900 s). A wrong-account end keeps waiting (AUTH signs
                                                        in again). Polls every FLEET_AUTH_WAIT_POLL s (default 5, #755)
  fleet auth begin --what W [--flow session|password] [--for LANE] [--match NN] [--ask A<n>] [--site S]
                                                        AUTH only: take the one sign-in slot, post a one-line heads-up
                                                        to DECIDE, log `started`. --flow session (reuse an already
                                                        signed-in browser session, e.g. confirm a device code there)
                                                        is preferred over a fresh password sign-in (default password)
  fleet auth number NN [A<n>]                           AUTH only: the sign-in page shows a number to match. Prints it
                                                        big in AUTH's pane, logs `number-shown` (time, who asked),
                                                        tells DECIDE
  fleet auth end A<n> --result ok|failed|cancelled [--note N] [--site S]
                                                        AUTH only: log the result, free the slot, tell the asking lane.
                                                        An ok first checks whose account got signed in on the site
                                                        (lib/fleet_auth_identity.py, #714): match ok, mismatch
                                                        wrong-account (exit 4), no expected account ok-unverified.
                                                        A wrong account also tells DECIDE in one line, as do
                                                        claude-login and mcp-login (#1194)
  fleet auth resolve A<n> --note N                      AUTH only: close an open ask that was fixed with no sign-in
                                                        (a cached token came back, a helper was repaired). Logs
                                                        `resolved`, tells the asking lane; DECIDE gets nothing. On an
                                                        ask a sign-in already closed, the --note is logged as a `note`
                                                        row instead (never dropped)
  fleet auth tab TARGET_ID [--signin A<n>]              AUTH only: link the sign-in in progress (or --signin) to the
                                                        browser tab AUTH drives for it, by CDP target id. Logs a `tab`
                                                        row and puts `tab` on slot.json, so `fleet signin-view` and
                                                        the info pane show that tab and no other (#858)
  fleet auth note A<n> --note N [--quote Q]             anyone: add a correction or a later finding to any row id (an
                                                        ask, a sign-in, a push). Logs a `note` row with that id; the
                                                        rows it annotates are never rewritten. No verdict changes
  fleet auth unexpected-push [--at TIME] [--signin A<n>] [--note N] [--quote Q]
                                                        anyone: a push or number prompt that no heads-up announced,
                                                        now or after the fact. Logs `push-unexpected` with the rows near
                                                        TIME and routes it to DECIDE. With --signin only that sign-in
                                                        is marked `anomaly`; without it, every sign-in whose window
                                                        covers TIME (default now)
  fleet auth wrong-account A<n> --note N                AUTH only: a sign-in found after the fact to have landed on the
                                                        wrong account (no phone prompt involved). Logs `wrong-account`,
                                                        its verdict becomes `wrong-account`, the lane it served is told
  fleet auth confirm A<n> --as-expected|--unexpected [--quote Q]
                                                        optional, the human (or DECIDE relaying their typed words in
                                                        --quote): --as-expected turns an assumed-expected sign-in into
                                                        pass, --unexpected makes it fail. Nobody is asked for it
  fleet auth breach [--lane L] [--at T] [--note N] [--url U]
                                                        anyone: a lane started a sign-in outside AUTH (a CLI opened,
                                                        or tried to open, the human's browser). Logs `breach` (url:
                                                        scheme, host and port only), tells AUTH, which sends ROUTE an
                                                        AUTH-FIX. bin/fleet-browser-guard, the BROWSER every
                                                        fleet-launched lane but AUTH gets, runs it for the lane
  fleet auth expected [--at T] [--note N] [--quote Q]   anyone: a prompt the human started on purpose. Logs
                                                        `expected` so trace explains it
  fleet auth log [--last N] [--for LANE] [--json]       the append-only auth log, newest last
  fleet auth trace TIME [--window MIN] [--json]         rows within MIN minutes (default 10) of TIME: who asked for
                                                        the sign-in behind a prompt, in one lookup. A bare HH:MM is
                                                        UTC; the same clock time read as local is searched too, and
                                                        each window is printed in UTC and local
  fleet auth freeze --reason R | fleet auth thaw [--quote Q]
                                                        stop or resume every sign-in (human, ROUTE or DECIDE)
  fleet auth status [--json]                            snapshot: the slot, freeze, open asks, verdicts, last rows
  fleet auth helpers                                    the human's own sign-in helpers, by reference only
  fleet auth restore git-host --host H --owner O [--scopes LIST] [--ask A<n>] [--dry-run]
                                                        AUTH only: bring a per-owner git-host token back: (1) the cached
                                                        token, (2) the browser if signed in as O, (3) the password
                                                        injector, (4) a DECIDE call. Steps 2 and 3 run in a begin/end
                                                        slot restore takes itself, so never run it inside your own
                                                        `fleet auth begin` (it is refused while the slot is held).
                                                        --scopes repo,read:org asks for a token with those rights;
                                                        read:public_key and read:gpg_key are always added
  fleet auth rotate git-host --host H --owner O [--whole-grant] [--ask A<n>]
                                                        AUTH only: replace a leaked token: list keys, revoke the old one
                                                        first, mint after, flag lost keys. A gh OAuth token is never
                                                        revoked alone: without --whole-grant it opens a DECIDE call
  fleet auth renew [--events]                           anyone: the expiry watch. AUTH renews a token inside its window;
                                                        any other role files one ask (lib/fleet_auth_githost.py, #77).
                                                        Then every registered API key: one inside its lead time is due
                                                        (AUTH gets the hint, others file one ask; #158), and every AWS
                                                        SSO session in the AWS CLI's cache (lib/fleet_auth_sso.py, #385)
  fleet auth key set NAME --expires DATE [--lead-days N] [--renew HINT] [--store REF] [--owner LANE] [--note N]
  fleet auth key rm NAME | fleet auth key list [--json]
                                                        anyone: the registry of non-git API keys (names and dates only,
                                                        a field shaped like a secret is refused; lib/fleet_auth_keys.py)
  fleet auth doctor [--json] [--no-keys]                anyone: each host/owner token, alive as the right login, days to
                                                        expiry, and every repo whose *DEPLOY_KEY* Actions secret has no
                                                        matching deploy key; exit 1 on a dead, missing or wrong-account
                                                        token or a secret with no deploy key
  fleet auth claude-login [--expect-account EMAIL [--expect-org UUID]] [--reauth-wait SECS] [--ask A<n>] [--json]
                                                        AUTH only: sign the Claude CLI in again with no human step, only as
                                                        the expected account (default: the one ~/.claude.json has now) and
                                                        its organization (lib/fleet_auth_claude.py)
  fleet auth mcp-login SERVER [--cli claude|opencode] [--ask A<n>] [--json]
                                                        AUTH only: renew an HTTP MCP server's OAuth grant with no human
                                                        step: the CLI's own login on a kit-held pty, the authorize URL
                                                        in a 0600 file for the human's per-provider hook (helpers.json,
                                                        "mcp": SERVER), then wait and verify (lib/fleet_auth_mcp.py)
  fleet auth keys git-host --host H --owner O [--json]  anyone: the SSH, GPG and deploy keys a revoke of the grant behind
                                                        the token would delete with it (ids and titles only)

Files, all under $FLEET_STATE/auth/:
  auth-log.jsonl   append-only, one row per event: {id, at, event, by, for, what, flow?, why?, match?, result?, note?,
                   ask?, quote?, near?, signins?, when?, lane?, url?, site?, identity?, identityMatch?, expected?}. event is requested | resolved | started | number-shown | ended |
                   confirmed | push-unexpected | wrong-account | note | tab (target: the CDP target id AUTH drives, #858) | breach | human-started | blocked-open | expected | slot-broken | freeze | thaw | token-check | token-renew | token-keys |
                   token-restore | token-rotate | claude-login | mcp-login | idp-front (those carry host, owner, step, result, expires; token-keys carries key ids and titles; idp-front carries
                   idp (origin only), result, secs, restored, step and sign_in (claude-login); never a token or key). `when` is the
                   moment a breach or expected prompt happened, which trace matches as well as `at`. Rows are never rewritten or deleted.
  slot.json        the sign-in in progress ({id, at, by, for, what, flow, tab?}); absent when the slot is free
  freeze.json      present while sign-ins are frozen ({at, by, reason})
  helpers.json     optional, written by the human, never by the kit: [{name, ref, use}] pointing at their own local
                   scripts and skills ($FLEET_AUTH_HELPERS overrides the path). The kit ships no helper content.
                   An entry with "mcp": SERVER and a "hook" argv is the browser half of `fleet auth mcp-login SERVER`.
  identities.json  optional, the human's: the expected account per site that end checks (#714;
                   $FLEET_AUTH_IDENTITIES overrides; lib/fleet_auth_identity.py has a generic example).
  keys.json        `fleet auth key set|rm` keeps it ($FLEET_AUTH_KEYS overrides the path): [{name, expiresAt, leadDays?,
                   renew?, store?, owner?, note?, updatedAt?, by?}]. Never a key's value; an unknown field is refused.

Rules the code enforces:
  - begin, number and end run only as role auth or in the human's own shell (no FLEET_ROLE); every other role is
    refused with the hand-off hint (`fleet auth ask`).
  - one sign-in at a time: begin is refused while the slot is held; a slot older than FLEET_AUTH_SLOT_SECS (default
    900) is broken with a `slot-broken` row, so a crashed sign-in can't block the fleet forever.
  - the heads-up reaches DECIDE's inbox before the sign-in is logged as started; if it can't be written, nothing
    starts. A push or number prompt during an announced sign-in is expected.
  - a push or prompt no heads-up announced is the anomaly: `unexpected-push` (or the human's `confirm --unexpected`)
    logs it with the rows around that moment and routes it to DECIDE. It can come later: a sign-in whose window
    (started - ANOMALY_SLACK_SECS to ended + ANOMALY_SLACK_SECS) covers the reported time, or the one named with
    --signin (then only that one), shows as "anomaly" from then on, whatever it showed before (#74).
  - nothing given is dropped: a --note on a closed ask becomes a `note` row; `note` corrects any row after the fact.
  - a clean `ended ok` is "assumed-expected" (#74): every prompt so far was the human's or their agents', so nobody is
    asked to confirm it and no decision is opened. The human's `confirm --as-expected` makes it "pass"; an anomaly
    reported later overrides both.
  - begin is refused while sign-ins are frozen (`fleet auth freeze`), until `fleet auth thaw`.
  - no secret in any field: a value that looks like a token, key or password (the WATCH secret patterns) is refused.
"""
import argparse
import datetime
import fcntl
import importlib.util
import json
import math
import os
import re
import stat
import sys
import time
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mesh = _load("fleet_mesh")
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_inbox_text  # noqa: E402
import fleet_owed  # noqa: E402  (part of issue #505: an answer that can't be delivered while desks-off.json is damaged)
githost = _load("fleet_auth_githost")
githost.bind(sys.modules[__name__])  # it uses this module's log, lock, begin/end and guards
claude = _load("fleet_auth_claude")
claude.bind(sys.modules[__name__])
keys = _load("fleet_auth_keys")
keys.bind(sys.modules[__name__])
sso = _load("fleet_auth_sso")
sso.bind(sys.modules[__name__])
mcp = _load("fleet_auth_mcp")
mcp.bind(sys.modules[__name__], claude)
identity = _load("fleet_auth_identity")
identity.bind(sys.modules[__name__])  # whose account a sign-in landed on, checked before end reports ok (#714)
SLOT_SECS_DEFAULT = 900
RESULTS = ("ok", "failed", "cancelled")
FLOWS = ("password", "session")
SIGNIN_ROLES = ("", "auth")
HUMAN_ROLES = ("", "decide")  # the human's own shell, or DECIDE relaying the human's typed words (--quote required)
FREEZE_ROLES = ("", "route", "decide")
ANOMALY_SLACK_SECS = 300  # a push reported up to 5 min outside a sign-in's started..ended span still points at it


class Refused(Exception):
    pass


# ---------------------------------------------------------------- paths / env

def auth_dir():
    return os.path.join(mesh.state_dir(), "auth")


def log_path():
    return os.path.join(auth_dir(), "auth-log.jsonl")


def slot_path():
    return os.path.join(auth_dir(), "slot.json")


def freeze_path():
    return os.path.join(auth_dir(), "freeze.json")


def helpers_path():
    return os.environ.get("FLEET_AUTH_HELPERS") or os.path.join(auth_dir(), "helpers.json")


def auth_name():
    """AUTH desk lane: $FLEET_AUTH, else AUTH."""
    return os.environ.get("FLEET_AUTH") or "AUTH"


def me():
    return os.environ.get("FLEET_NAME") or "human"


def role():
    return os.environ.get("FLEET_ROLE") or ""


def slot_secs():
    try:
        return max(1, int(os.environ.get("FLEET_AUTH_SLOT_SECS") or SLOT_SECS_DEFAULT))
    except ValueError:
        return SLOT_SECS_DEFAULT


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_bare(s):
    return len(s) <= 5 and ":" in s and "T" not in s


def _bare_at(s, tz):
    """HH:MM as a clock time in tz: today's, or yesterday's when today's is more than an hour ahead (a traced prompt
    already happened)."""
    h, m = s.split(":")
    now = datetime.datetime.now(tz)
    t = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    if (t - now).total_seconds() > 3600:
        t -= datetime.timedelta(days=1)
    return t


def parse_time(s):
    """ISO time (Z or offset, seconds optional) or a bare HH:MM -> aware datetime. A bare HH:MM is UTC, the zone every
    auth log row is written in (an ISO time with no zone is local time, as Python reads it)."""
    s = (s or "").strip()
    if not s:
        raise ValueError("empty time")
    if _is_bare(s):
        return _bare_at(s, datetime.timezone.utc)
    t = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.astimezone()
    return t


# ---------------------------------------------------------------- secrets

_LISTEN = None


def is_secret(text):
    global _LISTEN
    if _LISTEN is None:
        _LISTEN = _load("fleet_listen")
    return _LISTEN.is_secret(text or "")


def _clean(field, value, limit=300):
    v = " ".join(str(value or "").split())
    if is_secret(v):
        raise Refused("%s looks like a secret; a token, key or password never goes in the auth log or a message" % field)
    if len(v) > limit:
        v = v[:limit - 3] + "..."
    return v


# ---------------------------------------------------------------- text another lane reads (#1237)

# The longest text a typed command takes (for ask, --what and --why together). It is about 1,000 tokens in the reader's
# context, twice a long request with its limits, and what a doorbell wake carries (REWAKE_CARRY_MAX): anything longer
# is a log or a document, and belongs in a file the reader can open.
TEXT_MAX = 4000


_MARKS = ">|\\\u2502\u2503"  # what quotes, continues or boxes a line
_HALF = re.compile(r"(?=[A-Za-z0-9+]*\d)(?=[A-Za-z0-9+]*[a-z])(?=[A-Za-z0-9+]*[A-Z])[A-Za-z0-9+]{8,}")


def _split_token(text):
    """A token broken over two lines: the last word of a line glued to the first word of the next, only those two, so
    the words around them neither hide the token nor join into one. A key with no known shape counts when both halves
    look like key material (upper case, lower case and digits, 8 or more)."""
    lines = [w for w in ([x for x in ln.split() if x.strip(_MARKS)] for ln in text.splitlines()) if w]
    for a, b in zip(lines, lines[1:]):
        head, tail = a[-1].rstrip("\\"), b[0]
        random = _HALF.fullmatch(head) and _HALF.fullmatch(tail) and is_secret(head + tail)
        is_secret("")  # loads fleet_listen
        if random or _LISTEN.is_token(head + tail):
            return True
    return False


def _whole(field, value):
    """(line, whole) for text another lane reads. line is _clean's one short line, for the log's usual fields, every
    display and the renew checks; whole is the text with its line breaks, for the message."""
    v = str(value or "").strip()
    if _split_token(v):  # _clean below checks the text as one line, as before
        raise Refused("%s looks like a secret; a token, key or password never goes in the auth log or a message" % field)
    return _clean(field, fleet_inbox_text.UNSAFE.sub(" ", v)), "\n".join(v.splitlines())


def _fits(limit, what, *texts):
    """Refuse, never cut. limit 0: no bound, for the kit's own askers, whose request must not be lost."""
    n = sum(len(t) for t in texts)
    if limit and n > limit:
        raise Refused("%s is %d characters, over the %d limit; nothing was filed or sent. Keep what must be done and "
                      "its limits here, put long output or detail in a file, name its path, and run it again"
                      % (what, n, limit))


def _keep(row, key, line, whole):
    """row[key] stays the short line older code reads; row[key + "Full"] holds the whole text when it differs."""
    if line:
        row[key] = line
        if whole != line:
            row[key + "Full"] = whole


def _note(rid, note, limit, verb):
    """(line, whole) of an end or resolve --note. A refusal starts with what is still open and how to finish, so AUTH
    cannot take the refused command for done."""
    try:
        line, whole = _whole("note", note)
        _fits(limit, "--note", whole)
    except Refused as ex:
        open_ = _still_open(rid, verb)
        if not open_:
            raise
        raise Refused("%s Why: %s" % (open_, ex))
    return line, whole


def _still_open(rid, verb):
    """The first words of a refused end or resolve, '' when nothing is open. No command is rebuilt: a flag left out of
    it (--site) would skip a check."""
    rows = read_log()
    events = {r.get("event") for r in rows if r.get("id") == rid}
    again = " Shorten --note and run the same fleet auth %s %s command again, every other flag as before." % (verb, rid)
    if verb == "end":
        if "started" not in events or "ended" in events:
            return ""
        held = (read_slot() or {}).get("id") == rid
        return "sign-in %s NOT ENDED%s.%s" % (rid, ", the slot is STILL HELD" if held else "", again)
    if "requested" not in events or "resolved" in events:
        return ""
    served = [r.get("id") for r in rows if r.get("event") == "started" and r.get("ask") == rid]
    if any(r.get("event") == "ended" and r.get("id") in served for r in rows):
        return ""
    if served:
        again = " Sign-in %s serves it: finish with fleet auth end %s." % (served[-1], served[-1])
    return "ask %s NOT RESOLVED, it is STILL OPEN.%s" % (rid, again)


def _one_line(text):
    """All of a text on one line, " / " where its lines broke."""
    lines = (fleet_inbox_text.UNSAFE.sub(" ", ln).strip() for ln in text.split("\n"))
    return " / ".join(ln for ln in lines if ln)


def _full(row, key):
    return row.get(key + "Full") or row.get(key)


# ---------------------------------------------------------------- log (append-only)

def read_log():
    rows = []
    try:
        with open(log_path()) as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        rows.append(json.loads(ln))
                    except ValueError:
                        continue
    except FileNotFoundError:
        pass
    return rows


class _Locked:
    """Exclusive flock on auth/.lock: ids, the slot and the log move together."""

    def __enter__(self):
        os.makedirs(auth_dir(), exist_ok=True)
        self.f = open(os.path.join(auth_dir(), ".lock"), "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _next_id(rows):
    n = 0
    for r in rows:
        rid = str(r.get("id") or "")
        if rid.startswith("A") and rid[1:].isdigit():
            n = max(n, int(rid[1:]))
    return "A%d" % (n + 1)


def _append(row):
    with open(log_path(), "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _read_json(p):
    try:
        with open(p) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def _write_json(p, obj):
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def read_slot():
    return _read_json(slot_path())


def read_freeze():
    return _read_json(freeze_path())


def _age(at):
    try:
        return (datetime.datetime.now(datetime.timezone.utc) - parse_time(at)).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


def _guard_human(verb, quote):
    if role() not in HUMAN_ROLES:
        raise Refused("only the human (their own shell, or DECIDE relaying their typed answer) may %s" % verb)
    if role() == "decide" and not quote:
        raise Refused("DECIDE records this only with the human's typed words: --quote \"<their answer>\"")


def _guard_signin(verb):
    if role() not in SIGNIN_ROLES:
        raise Refused("only AUTH runs sign-ins (role %s may not %s); hand it over and keep working: "
                      "fleet auth ask --what \"<what failed>\"" % (role(), verb))


# ---------------------------------------------------------------- big digits (the number to match, readable at a glance)

_FONT = {
    "0": [" ### ", "#   #", "#   #", "#   #", " ### "],
    "1": ["  #  ", " ##  ", "  #  ", "  #  ", " ### "],
    "2": [" ### ", "#   #", "  ## ", " #   ", "#####"],
    "3": ["#### ", "    #", " ### ", "    #", "#### "],
    "4": ["#   #", "#   #", "#####", "    #", "    #"],
    "5": ["#####", "#    ", "#### ", "    #", "#### "],
    "6": [" ### ", "#    ", "#### ", "#   #", " ### "],
    "7": ["#####", "    #", "   # ", "  #  ", "  #  "],
    "8": [" ### ", "#   #", " ### ", "#   #", " ### "],
    "9": [" ### ", "#   #", " ####", "    #", " ### "],
}


def big(number):
    """The digits of number as a 5-row block banner, each glyph doubled in width so it reads across a pane."""
    rows = []
    for i in range(5):
        rows.append("   ".join("".join(c * 2 for c in _FONT[d][i]) for d in number if d in _FONT))
    return "\n".join(r.rstrip() for r in rows)


# ---------------------------------------------------------------- verbs

def ask(what, why="", site="", skip=None, limit=0):
    """(row, delivery). skip(rows) runs under the log's lock: a text it returns means no ask is filed, (None, text).
    AUTH's line holds the whole what and why; limit refuses a longer request (the typed command passes TEXT_MAX)."""
    what, what_full = _whole("what", what)
    if not what:
        raise Refused("--what is empty")
    why, why_full = _whole("why", why)
    _fits(limit, "the request (--what and --why together)", what_full, why_full)
    site = _site_ok(site)
    with _Locked():
        rows = read_log()
        no = skip(rows) if skip else ""
        if no:
            return None, no
        rid = _next_id(rows)
        row = {"id": rid, "at": now_iso(), "event": "requested", "by": me(), "for": me()}
        _keep(row, "what", what, what_full)
        _keep(row, "why", why, why_full)
        if site:
            row["site"] = site  # #755: AUTH picks its helper by site, and fleet auth wait --site finds the ask
        _append(row)
    text = "AUTH-ASK %s from %s: %s%s%s" % (rid, me(), what_full, (" (site: %s)" % site) if site else "",
                                          (" (why: %s)" % why_full) if why_full else "")
    res = mesh.deliver(me(), auth_name(), text)
    return row, res


def _site_ok(site):
    """#755: a site name is one token (letters, digits, . _ : / @ -), the name begin --site and identities.json use."""
    site = _clean("site", site, 120)
    if site and not all(c.isalnum() or c in "._:/@-" for c in site):
        raise Refused("--site is one name (letters, digits and . _ : / @ -), not free text: %r" % site)
    return site


def _match_ok(match):
    match = _clean("match", match, 16)
    if match and not match.isalnum():
        raise Refused("the number to match is letters and digits only")
    return match


def _wake_decide(text):
    """Deliver to DECIDE and wake it, the way peer_send does (#71). DECIDE's pane never gets typed keys, so a CLI
    delivery alone only left an inbox line and a tmux notice, and the heads-up was read after the sign-in had run.
    From AUTH's own Claude session the native route is taken: the inbox line is marked native-pending, a detached
    waker leaves the notice if no SendMessage follows, and the returned hint (WAKE-DECIDE ...) tells AUTH to send the
    same text with SendMessage now, before the sign-in starts. Other senders keep the usual wake."""
    res = mesh.deliver(me(), mesh.desk_name(), text, native_ok=True)
    if "Now call SendMessage" in res:
        return res, ("WAKE-DECIDE before you start: SendMessage to=\"%s\" with exactly this text, now: %s"
                     % (mesh.desk_name(), text))
    roster = mesh.load_roster()
    mine = roster.get(me()) or {}
    if me() == auth_name() and mine.get("cli") not in (None, "", "claude"):
        return res, kit_wake_line(mine.get("cli"), roster.get(mesh.desk_name()) or {}, res)
    return res, ""


def kit_wake_line(cli, decide, res):
    """#664: the WAKE-DECIDE line for an AUTH desk on a CLI with no SendMessage (agy, codex, ...). The kit has already
    delivered the heads-up, so the line says how DECIDE hears it and that AUTH has nothing to send. A Claude DECIDE's
    inbox doorbell (its Stop hook runs `fleet_mesh.py rewake`) sees the unread line within seconds; a wake the delivery
    reports as ok reached it; anything else left only the inbox line and a tmux notice, and the line says so plainly."""
    d = mesh.desk_name()
    if "wake via" in res and " ok)" in res:
        how = "woken now (%s)" % res[res.find("wake via") + 9:res.rfind(" ok)")]
    elif (decide.get("cli") or "claude") == "claude" and decide.get("status") not in ("parked", "done") \
            and decide.get("pane"):
        how = "its inbox doorbell wakes it within seconds"
    elif not decide:
        how = "NOT woken: %s has no live lane, only its inbox line is written" % d
    else:
        how = ("NOT woken: %s runs on %s with no inbox doorbell, so only its inbox line and a tmux notice were left; "
               "the human sees the heads-up only on %s's screen" % (d, decide.get("cli"), d))
    return ("WAKE-DECIDE sent by the kit (AUTH on %s has no SendMessage, nothing to send yourself): %s %s"
            % (cli, d, how))


def begin(what, for_lane="", match="", ask_id="", flow="password", site="", limit=0):
    _guard_signin("begin a sign-in")
    what, what_full = _whole("what", what)
    _fits(limit, "--what", what_full)
    site = _clean("site", site, 120)
    if not what:
        raise Refused("--what is empty")
    if flow not in FLOWS:
        raise Refused("--flow must be one of %s" % ", ".join(FLOWS))
    for_lane = _clean("for", for_lane or "human", 64)
    match = _match_ok(match)
    notes = []
    with _Locked():
        rows = read_log()
        if ask_id and not any(r.get("id") == ask_id and r.get("event") == "requested" for r in rows):
            raise Refused("no ask %s in the auth log" % ask_id)
        if ask_id and for_lane == "human":
            for_lane = next(r.get("by") for r in rows if r.get("id") == ask_id and r.get("event") == "requested")
        fr = read_freeze()
        if fr:
            raise Refused("sign-ins are frozen since %s by %s: %s (fleet auth thaw lifts it)" % (
                fr.get("at"), fr.get("by"), fr.get("reason")))
        slot = read_slot()
        if slot:
            age = _age(slot.get("at"))
            if age <= slot_secs():
                raise Refused("sign-in %s is in progress (%s for %s since %s); one at a time: wait for "
                              "fleet auth end %s" % (slot.get("id"), slot.get("what"), slot.get("for"), slot.get("at"),
                                                     slot.get("id")))
            _append({"id": slot.get("id"), "at": now_iso(), "event": "slot-broken", "by": me(),
                     "for": slot.get("for"), "what": slot.get("what"),
                     "note": "slot held %ds > FLEET_AUTH_SLOT_SECS %d" % (age, slot_secs())})
            notes.append("WARN broke stale sign-in slot %s (%ds old)" % (slot.get("id"), age))
        rid = _next_id(rows)
        heads = "AUTH heads-up: sign-in %s, %s for %s, starting now (%s)%s" % (
            rid, _one_line(what_full), for_lane, "reuses a signed-in browser session" if flow == "session" else "fresh password sign-in",
            ("; match %s on the prompt" % match) if match else "; any number to match shows in AUTH's pane")
        res, hint = _wake_decide(heads)  # raises before anything starts if the inbox can't be written
        if hint:
            notes.append(hint)
        at = now_iso()
        row = {"id": rid, "at": at, "event": "started", "by": me(), "for": for_lane, "flow": flow}
        _keep(row, "what", what, what_full)
        if match:
            row["match"] = match
        if ask_id:
            row["ask"] = ask_id
        if site:
            row["site"] = site  # the site end checks whose account landed on (#714)
        _append(row)
        _write_json(slot_path(), {"id": rid, "at": at, "by": me(), "for": for_lane, "what": what, "flow": flow})
    return row, res, notes


def number(match, rid=""):
    """AUTH: the page shows a number to match. Log it (time, who asked), tell DECIDE; the caller prints it big."""
    _guard_signin("show a number to match")
    match = _match_ok(match)
    if not match:
        raise Refused("no number given")
    with _Locked():
        slot = read_slot()
        if not rid:
            if not slot:
                raise Refused("no sign-in in progress: a number with no announced sign-in is an unexpected prompt "
                              "(fleet auth unexpected-push)")
            rid = slot.get("id")
        st = [r for r in read_log() if r.get("id") == rid and r.get("event") == "started"]
        if not st:
            raise Refused("no started sign-in %s in the auth log" % rid)
        st = st[-1]
        row = {"id": rid, "at": now_iso(), "event": "number-shown", "by": me(), "for": st.get("for"),
               "what": st.get("what"), "match": match}
        _append(row)
    try:
        res, hint = _wake_decide("AUTH %s: match %s now (%s for %s)" % (rid, match, st.get("what"), st.get("for")))
        if hint:
            res = "%s\n%s" % (hint, res)
    except (OSError, ValueError) as ex:  # the number is already on screen and logged; DECIDE's copy is a courtesy
        res = "DECIDE not told: %s" % ex
    return row, res


def tell_desk_wrong_account(rid, service, lane, ask_id="", changed=False):
    """#1194: a sign-in found another account, so the kit itself tells DECIDE, in one line with the service and the
    asking lane only (no address, identity or note). One per service, lane and ask (with no ask: per sign-in), so a
    retry adds none; changed (a login that ended on another account) is a second event and says it once too. It never fails the caller: the sign-in result is already recorded, and this says so on stderr."""
    desk = mesh.desk_name()
    service = service if service and "@" not in service else "unnamed"  # a --site token may hold an @
    lane = "an unnamed lane" if "@" in (lane or "") else lane or "human"  # nor is --for checked to be a lane name
    text = ("AUTH %s wrong account: the %s sign-in for %s did not land on the expected account "
            "(details: fleet auth log)" % (rid, service, lane))
    try:
        mesh.deliver(me(), desk, text, message_id="wrong-account:%s:%s:%s%s" % (
            service, lane, ask_id or rid, ":changed" if changed else ""), wake_duplicate=False)
    except Exception as ex:  # whatever stops the message, the caller's result and cleanup stand
        print("WARN %s was not told of the wrong account (%s): tell them yourself; the result of sign-in %s stands"
              % (desk, ex, rid), file=sys.stderr)


def end(rid, result, note="", site="", verified=None, cdp_base="", limit=0):
    """AUTH: log the result, free the slot, tell the asking lane (and DECIDE of a wrong account, #1194). Before an ok
    is logged, whose account the sign-in landed on is checked (#714, lib/fleet_auth_identity.py): a match logs ok with
    the identity, a mismatch logs
    result wrong-account ("signed in as the wrong account") and tells the lane not to use the session, no expected
    account logs ok with identityMatch unverified, and a configured site whose whoami gives no answer is refused
    (nothing logged, the slot kept). verified: a caller that already checked the account itself (restore git-host,
    claude-login) passes {"identity", "identityMatch", "site"?} instead of a second read."""
    _guard_signin("end a sign-in")
    if result not in RESULTS:
        raise Refused("--result must be one of %s" % ", ".join(RESULTS))
    note, note_full = _note(rid, note, limit, "end")
    site = _clean("site", site, 120)
    with _Locked():
        rows = read_log()
        started = [r for r in rows if r.get("id") == rid and r.get("event") == "started"]
        if not started:
            hint = ""
            if any(r.get("id") == rid and r.get("event") == "requested" for r in rows):
                hint = "; %s is an ask: one fixed with no sign-in closes with fleet auth resolve %s --note N" % (rid, rid)
            raise Refused("no started sign-in %s in the auth log%s" % (rid, hint))
        if any(r.get("id") == rid and r.get("event") == "ended" for r in rows):
            raise Refused("sign-in %s already ended" % rid)
        st = started[-1]
        idc = None
        if result == "ok":
            if verified:
                idc = {"site": site or st.get("site") or verified.get("site") or "",
                       "identityMatch": verified.get("identityMatch") or "match",
                       "identity": identity.handle(verified.get("identity")), "reason": verified.get("reason") or ""}
            else:
                try:
                    linked = next((r.get("target") or "" for r in reversed(rows)
                                   if r.get("id") == rid and r.get("event") == "tab"), "")  # fleet auth tab (#921)
                    idc = identity.check(site or st.get("site") or "", st.get("what") or "", st.get("flow") or "",
                                         cdp_base, tab=linked)
                except identity.Unknown as ex:
                    raise Refused("sign-in %s not ended: could not read whose account it landed on (%s). Nothing is "
                                  "logged and the slot is still yours: fix the read and run end again, or end it "
                                  "--result failed" % (rid, ex))
            if idc["identityMatch"] == "mismatch":
                result = "wrong-account"
        row = {"id": rid, "at": now_iso(), "event": "ended", "by": me(), "for": st.get("for"), "what": st.get("what"),
               "result": result}
        if idc:
            for k in ("site", "identity", "identityMatch", "expected"):
                if idc.get(k):
                    row[k] = _clean(k, idc[k], 200)
            if idc.get("reason"):
                note = ("%s; %s" % (note, idc["reason"])) if note else idc["reason"]
                note_full = ("%s; %s" % (note_full, idc["reason"])) if note_full else idc["reason"]
        if st.get("ask"):
            row["ask"] = st["ask"]  # the ask this sign-in served, so the ended row alone closes it
        _keep(row, "note", note, note_full)
        _append(row)
        slot = read_slot()
        if slot and slot.get("id") == rid:
            os.remove(slot_path())
    res = None
    lane = st.get("for") or ""
    # DECIDE as the asker of a wrong account gets only tell_desk_wrong_account's line: this one carries the identity
    if lane and lane not in ("human", me()) and not (result == "wrong-account" and lane == mesh.desk_name()):
        try:
            mesh._check_name(lane)
            # name the ask this sign-in served: a lane waiting on it (fleet-goal wait on A<n>) re-arms only on a
            # message naming its call id, and the sign-in's own id is a different one
            if result == "wrong-account":
                text = ("AUTH %s wrong-account%s: %s signed in as the wrong account (%s, expected %s); do not use this "
                        "session, AUTH signs in again" % (rid, (" (ask %s)" % st["ask"]) if st.get("ask") else "",
                                                          st.get("what"), row.get("identity"), row.get("expected")))
            else:
                text = "AUTH %s %s%s: %s%s" % (
                    rid, "ok-unverified" if row.get("identityMatch") == "unverified" else result,
                    (" (ask %s)" % st["ask"]) if st.get("ask") else "", st.get("what"),
                    (" (%s)" % note_full) if note_full else "")
            res = fleet_owed.send(mesh.deliver, me(), lane, text)
        except (OSError, ValueError):
            res = None
    if result == "wrong-account":
        tell_desk_wrong_account(rid, row.get("site"), lane, st.get("ask"))
    return row, res


TARGET_ID_CHARS = set("0123456789ABCDEFabcdef")


def tab(target, rid=""):
    """AUTH (#858): link a running sign-in to the browser tab AUTH drives for it, by CDP target id. A `tab` row (the
    sign-in's id, target) and `tab` on slot.json when it is the slot's sign-in. The sign-in view
    (lib/fleet_signin_view.py) watches that tab and no other: no link, no picture. An id only, never a URL or a title."""
    _guard_signin("link a sign-in to its tab")
    target = (target or "").strip()
    if not (16 <= len(target) <= 64 and set(target) <= TARGET_ID_CHARS):
        raise Refused("a tab is its CDP target id (16 to 64 hex characters, as /json/list shows it): %r" % target)
    with _Locked():
        rows = read_log()
        slot = read_slot()
        if not rid:
            if not slot:
                raise Refused("no sign-in in progress: name one with --signin A<n>")
            rid = slot.get("id")
        st = [r for r in rows if r.get("id") == rid and r.get("event") == "started"]
        if not st:
            raise Refused("no started sign-in %s in the auth log" % rid)
        if any(r.get("id") == rid and r.get("event") == "ended" for r in rows):
            raise Refused("sign-in %s already ended" % rid)
        st = st[-1]
        row = {"id": rid, "at": now_iso(), "event": "tab", "by": me(), "for": st.get("for"), "what": st.get("what"),
               "target": target}
        _append(row)
        if slot and slot.get("id") == rid:
            _write_json(slot_path(), dict(slot, tab=target))
    return row


def resolve(rid, note, limit=0):
    """AUTH: close an open ask that was fixed with no sign-in. A `resolved` row (the ask's id), the asking lane told.
    No sign-in ran, so DECIDE gets nothing and the ask gets no verdict. An ask a sign-in served closes with end; once
    that sign-in has ended, resolve says "already closed by A<n> ended <result>", logs the --note as a `note` row on
    the ask (never dropped) and tells nobody again (exit 0)."""
    _guard_signin("resolve an ask")
    note, note_full = _note(rid, note, limit, "resolve")
    if not note:
        raise Refused("--note is empty: say how it was fixed")
    with _Locked():
        rows = read_log()
        asked = [r for r in rows if r.get("id") == rid and r.get("event") == "requested"]
        if not asked:
            raise Refused("no ask %s in the auth log" % rid)
        if any(r.get("id") == rid and r.get("event") == "resolved" for r in rows):
            raise Refused("ask %s already resolved" % rid)
        served = [r.get("id") for r in rows if r.get("event") == "started" and r.get("ask") == rid]
        if served:
            ended = [r for r in rows if r.get("event") == "ended" and r.get("id") in served]
            if ended:  # already closed: say by what, keep the note as a `note` row, tell nobody again
                d = ended[-1]
                kept = _note_row(rows, rid, note, closed_by=d.get("id"))
                _keep(kept, "note", note, note_full)
                _append(kept)
                return dict(d, id=rid, event="already-closed", by_signin=d.get("id")), None
            raise Refused("ask %s was served by sign-in %s, still open; close that with fleet auth end %s" % (
                rid, served[-1], served[-1]))
        a = asked[-1]
        row = {"id": rid, "at": now_iso(), "event": "resolved", "by": me(), "for": a.get("by"), "what": a.get("what")}
        _keep(row, "note", note, note_full)
        _append(row)
    res = None
    lane = a.get("by") or ""
    if lane and lane not in ("human", me()):
        try:
            mesh._check_name(lane)
            res = fleet_owed.send(mesh.deliver, me(), lane, "AUTH %s resolved: %s (%s)" % (rid, a.get("what"), note_full))
        except (OSError, ValueError):
            res = None
    return row, res


def _note_row(rows, rid, note, quote="", closed_by=""):
    """A `note` row on id rid: it copies for/what from the row it annotates (the first row with that id)."""
    base = next((r for r in rows if r.get("id") == rid), {})
    row = {"id": rid, "at": now_iso(), "event": "note", "by": me(), "for": base.get("for"), "what": base.get("what"),
           "note": note, "on": base.get("event")}
    if closed_by:
        row["closedBy"] = closed_by
    if quote:
        row["quote"] = quote
    return row


def note(rid, text, quote=""):
    """Anyone: a correction or a later finding on any row id (an ask, a sign-in, a push). An append-only `note` row
    with that id; the annotated rows are never rewritten, and no verdict or open ask changes."""
    if role() == "decide" and not quote:
        raise Refused("DECIDE records this only with the human's typed words: --quote \"<their answer>\"")
    rid = _clean("id", rid, 16)
    text = _clean("note", text)
    quote = _clean("quote", quote)
    if not text:
        raise Refused("--note is empty: say what to add")
    with _Locked():
        rows = read_log()
        if not any(r.get("id") == rid for r in rows):
            raise Refused("no row %s in the auth log" % rid)
        row = _note_row(rows, rid, text, quote)
        _append(row)
    return row


def wrong_account(rid, text, limit=0):
    """AUTH: a sign-in that landed on the wrong account, found after the fact (an OAuth grant went to another login).
    No phone prompt is involved, so this is not unexpected-push: a `wrong-account` row on the sign-in, its verdict
    becomes wrong-account (an anomaly still wins), and the lane it served is told not to trust what it got."""
    _guard_signin("mark a sign-in as wrong-account")
    text, text_full = _whole("note", text)
    _fits(limit, "--note", text_full)
    if not text:
        raise Refused("--note is empty: say which account it landed on and how it was found")
    with _Locked():
        rows = read_log()
        st = _started(rows, rid)
        if not st:
            raise Refused("no started sign-in %s in the auth log" % rid)
        row = {"id": rid, "at": now_iso(), "event": "wrong-account", "by": me(), "for": st.get("for"),
               "what": st.get("what")}
        _keep(row, "note", text, text_full)
        _append(row)
    res = None
    lane = st.get("for") or ""
    if lane and lane not in ("human", me()):
        try:
            mesh._check_name(lane)
            res = fleet_owed.send(mesh.deliver, me(), lane,
                                  "AUTH %s wrong-account: %s landed on the wrong account (%s); do not use what it gave "
                                  "you, AUTH signs in again" % (rid, st.get("what"), text_full))
        except (OSError, ValueError):
            res = None
    return row, res


def signin_spans(rows):
    """{sign-in id: (start, end)}: started .. ended (or slot-broken); an open sign-in runs to now."""
    out = {}
    for r in rows:
        rid, ev = r.get("id"), r.get("event")
        try:
            t = parse_time(r.get("at"))
        except (ValueError, TypeError):
            continue
        if ev == "started":
            out[rid] = [t, None]
        elif ev in ("ended", "slot-broken") and rid in out and out[rid][1] is None:
            out[rid][1] = t
    now = datetime.datetime.now(datetime.timezone.utc)
    return {k: (a, b or now) for k, (a, b) in out.items()}


def signins_at(rows, centers):
    """Sign-in ids whose span, widened by ANOMALY_SLACK_SECS each side, covers any of the instants in centers."""
    slack = datetime.timedelta(seconds=ANOMALY_SLACK_SECS)
    return [k for k, (a, b) in signin_spans(rows).items() if any(a - slack <= c <= b + slack for c in centers)]


def unexpected(at="", note="", quote="", rid="", signin=""):
    """Anyone: a push or number prompt no heads-up announced, now or after the fact. Log it with the rows near that
    moment, mark the sign-ins whose window covers it (and --signin) as anomalies, route it to DECIDE."""
    if role() == "decide" and not quote:
        raise Refused("DECIDE records this only with the human's typed words: --quote \"<their answer>\"")
    note = _clean("note", note)
    quote = _clean("quote", quote)
    signin = _clean("signin", signin, 16)
    t = parse_time(at) if at else datetime.datetime.now(datetime.timezone.utc)
    centers = [c for _, c in trace_centers(at)] if at else [t]
    with _Locked():
        rows = read_log()
        if signin and not any(r.get("id") == signin and r.get("event") == "started" for r in rows):
            raise Refused("no started sign-in %s in the auth log" % signin)
        if rid:
            marked = []  # confirm --unexpected: that sign-in's own `fail` covers it
        elif signin:
            marked = [signin]  # named: only that one, never every sign-in the default --at (now) happens to cover
        else:
            marked = signins_at(rows, centers)
        near = []
        for r in rows:
            try:
                if abs((parse_time(r.get("at")) - t).total_seconds()) <= 600:
                    near.append(r)
            except (ValueError, TypeError):
                continue
        slot = read_slot()
        row = {"id": rid or _next_id(rows), "at": now_iso(), "event": "push-unexpected", "by": me(), "for": "human",
               "what": "a push or number prompt no heads-up announced, around %s" % t.astimezone(
                   datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "near": sorted(set("%s %s by %s" % (r.get("id"), r.get("event"), r.get("by")) for r in near))[:20]}
        if marked:
            row["signins"] = marked
        if note:
            row["note"] = note
        if quote:
            row["quote"] = quote
        _append(row)
    if marked:
        lead = "marked as anomaly: %s" % ", ".join(
            "%s (%s for %s)" % (k, _started(rows, k).get("what"), _started(rows, k).get("for")) for k in marked)
    elif slot:
        lead = "sign-in %s was open (%s for %s), so check it was that one" % (slot.get("id"), slot.get("what"),
                                                                            slot.get("for"))
    else:
        lead = "no sign-in covers that time"
    text = ("AUTH ANOMALY %s: a push or number prompt reached the human that no heads-up announced (around %s); %s. "
            "Auth log rows within 10 min: %s. Ask the human whether they approved it; ROUTE or DECIDE can "
            "fleet auth freeze." % (row["id"], t.astimezone(datetime.timezone.utc).strftime("%H:%M:%SZ"), lead,
                                    ", ".join(row["near"]) or "none"))
    res = mesh.deliver(me(), mesh.desk_name(), text)
    return row, res


def _started(rows, rid):
    return next((r for r in rows if r.get("id") == rid and r.get("event") == "started"), {})


def _host(url):
    """scheme://host[:port] of a URL, never its userinfo, path or query (a device code or token can ride there)."""
    u = str(url or "").strip()
    if not u:
        return ""
    try:
        import urllib.parse
        sp = urllib.parse.urlsplit(u)
        port = sp.port
    except ValueError:
        return "(unparsed url)"
    if not sp.scheme or not sp.hostname:
        return "(not a url)"
    return "%s://%s%s" % (sp.scheme[:10], sp.hostname[:120], (":%d" % port) if port else "")


def _when(at):
    t = parse_time(at) if at else datetime.datetime.now(datetime.timezone.utc)
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def breach(lane="", at="", note="", url="", event="breach", what="a sign-in started outside AUTH, in lane %s"):
    """Anyone (the lane BROWSER guard too): a sign-in started outside AUTH. Log a `breach` row, tell AUTH.
    With --url only the scheme and host are kept. A note that looks like a secret is dropped, never the row."""
    lane = _clean("lane", lane or os.environ.get("FLEET_NAME", ""), 80)
    if not lane:
        raise Refused("--lane is empty (and FLEET_NAME is not set)")
    when = _when(at)
    dropped = False
    try:
        note = _clean("note", note)
    except Refused:
        note, dropped = "", True
    host = _host(url)
    if host and is_secret(host):
        host, dropped = "", True
    with _Locked():
        rows = read_log()
        row = {"id": _next_id(rows), "at": now_iso(), "when": when, "event": event, "by": me(), "for": lane,
               "lane": lane, "what": what % lane}
        if host:
            row["url"] = host
        if note:
            row["note"] = note
        if dropped:
            row["dropped"] = "a field that looked like a secret was left out"
        _append(row)
    if event != "breach":
        return row, ""
    text = ("AUTH BREACH %s: lane %s started a sign-in outside AUTH at %s%s%s. Run it through fleet auth begin if it "
            "is still needed (or tell the lane to hand it over with fleet auth ask), and send ROUTE an AUTH-FIX for "
            "the path so the lane hands it over next time." % (
                row["id"], lane, when, (" (opening %s)" % host) if host else "", (": %s" % note) if note else ""))
    try:
        res = mesh.deliver(me(), auth_name(), text)
    except Exception as ex:  # the row is the record; a missing inbox must not lose it
        res = "not delivered to %s: %s" % (auth_name(), ex)
    return row, res


SHELLS = ("sh", "bash", "zsh", "dash", "fish")


def _ps(pid):
    """(ppid, tty, stat, command name) of a process."""
    out = subprocess.run(["ps", "-o", "ppid=,tty=,stat=,comm=", "-p", str(pid)], capture_output=True, text=True, errors="replace",
                         timeout=10).stdout.split(None, 3)
    return int(out[0]), out[1], out[2], os.path.basename(out[3].strip()).lstrip("-")


def _tmux(*args):
    # issue #680: a fleet with its own socket gives lanes a decoy $TMUX, so name the server with -L; a $TMUX that names
    # a live socket is the caller's own server (the pane it runs in), and that one wins
    sock = os.environ.get("FLEET_TMUX_SOCKET", "")
    own = os.environ.get("TMUX", "").split(",")[0]
    try:
        live = bool(own) and stat.S_ISSOCK(os.stat(own).st_mode)
    except OSError:
        live = False
    pre = ["-L", sock] if sock and not live else []
    return subprocess.run(["tmux"] + pre + list(args), capture_output=True, text=True, timeout=10, check=True).stdout.strip()


def human_started(caller):
    """True only when all of these hold for the process that ran the browser guard (issue #287):
    it is in the foreground of this lane pane's terminal (a CLI's tool shell has none); only shells sit between it
    and the pane's process (not a child of another CLI); and a client showing this pane had input from its terminal
    in the last FLEET_BROWSER_HUMAN_SECS (default 60; `tmux send-keys` is not such input). Any doubt is False."""
    pane = os.environ.get("TMUX_PANE", "")
    if not pane or not os.environ.get("TMUX"):
        return False
    try:
        secs = int(os.environ.get("FLEET_BROWSER_HUMAN_SECS", "60"))
        pane_pid, pane_tty = _tmux("display-message", "-p", "-t", pane, "#{pane_pid} #{pane_tty}").split()
        pid = int(caller)
        ppid, tty, stat, _ = _ps(pid)
        if "/dev/" + tty != pane_tty or "+" not in stat:
            return False
        for _hop in range(8):
            if pid == int(pane_pid):
                break
            pid = ppid
            ppid, _, _, name = _ps(pid)
            if name not in SHELLS:
                return False
        else:
            return False
        for line in _tmux("list-clients", "-F", "#{pane_id} #{client_activity}").splitlines():
            shown, at = line.split()
            if shown == pane and time.time() - int(at) <= secs:
                return True
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False
    return False


def _bare_page(url):
    """A site's front page (no path, query or fragment): nothing a sign-in can be."""
    try:
        import urllib.parse
        sp = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return (sp.scheme in ("http", "https") and bool(sp.hostname) and sp.path in ("", "/")
            and not sp.query and not sp.fragment and "@" not in sp.netloc)


def browser_open(lane="", url="", note="", caller=""):
    """The lane BROWSER guard: (row, delivery). A `human-started` or `blocked-open` row tells nobody; anything
    else is a breach."""
    if human_started(caller):
        event, what = "human-started", "a browser open the human started in lane %s's pane"
    elif _bare_page(url):
        event, what = "blocked-open", "a bare home page lane %s tried to open"
    else:
        return breach(lane, "", note, url)
    return breach(lane, "", note.replace("fleet-browser-guard blocked it", "fleet-browser-guard did not open it"),
                  url, event=event, what=what)


def expected(at="", note="", quote=""):
    """A prompt the human started on purpose (their own sign-in to a settings page, say): an `expected` row, so trace
    explains it instead of calling it an anomaly. Anyone; DECIDE records it only with the human's typed words."""
    if role() == "decide" and not quote:
        raise Refused("DECIDE records this only with the human's typed words: --quote \"<their answer>\"")
    note = _clean("note", note)
    quote = _clean("quote", quote)
    when = _when(at)
    with _Locked():
        row = {"id": _next_id(read_log()), "at": now_iso(), "when": when, "event": "expected", "by": me(),
               "for": "human", "what": "a prompt the human started on purpose, around %s" % when}
        if note:
            row["note"] = note
        if quote:
            row["quote"] = quote
        _append(row)
    return row


def confirm(rid, unexpected_seen, quote=""):
    _guard_human("confirm which prompts reached their phone", quote)
    quote = _clean("quote", quote)
    with _Locked():
        rows = read_log()
        ended = [r for r in rows if r.get("id") == rid and r.get("event") == "ended"]
        if not ended:
            raise Refused("no ended sign-in %s in the auth log (confirm after fleet auth end)" % rid)
        row = {"id": rid, "at": now_iso(), "event": "confirmed", "by": me(), "for": ended[-1].get("for"),
               "what": ended[-1].get("what"), "result": "unexpected" if unexpected_seen else "as-expected"}
        if quote:
            row["quote"] = quote
        _append(row)
    res = None
    if unexpected_seen:
        _, res = unexpected(note="the human saw a prompt beyond the announced ones during %s" % rid, quote=quote,
                            rid=rid)
    return row, res


def freeze(reason):
    if role() not in FREEZE_ROLES:
        raise Refused("only the human, ROUTE or DECIDE may freeze sign-ins (role %s)" % role())
    reason = _clean("reason", reason)
    if not reason:
        raise Refused("--reason is empty")
    with _Locked():
        row = {"id": _next_id(read_log()), "at": now_iso(), "event": "freeze", "by": me(), "for": "fleet",
               "what": reason}
        _append(row)
        _write_json(freeze_path(), {"at": row["at"], "by": me(), "reason": reason})
    return row


def thaw(quote=""):
    if role() not in FREEZE_ROLES:
        raise Refused("only the human, ROUTE or DECIDE may thaw sign-ins (role %s)" % role())
    quote = _clean("quote", quote)
    with _Locked():
        fr = read_freeze()
        if not fr:
            raise Refused("sign-ins are not frozen")
        row = {"id": _next_id(read_log()), "at": now_iso(), "event": "thaw", "by": me(), "for": "fleet",
               "what": "lifts: %s" % fr.get("reason")}
        if quote:
            row["quote"] = quote
        _append(row)
        os.remove(freeze_path())
    return row


def verdicts(rows=None):
    """{sign-in id: open | broken | assumed-expected | pass | fail | wrong-account | anomaly}. A clean end is
    assumed-expected (#74); the human's as-expected makes it pass; a later wrong-account row makes it wrong-account;
    a later unexpected-push whose time (or --signin) points at it makes it anomaly, whatever it was before."""
    rows = read_log() if rows is None else rows
    out = {}
    flagged = set()  # an anomaly sticks: a sign-in flagged while still open stays flagged after its end
    wrong = set()  # so does a wrong account: a later end or confirm can't clear it
    for r in rows:
        rid, ev = r.get("id"), r.get("event")
        if ev == "started":
            out[rid] = "open"
        elif ev == "slot-broken" and out.get(rid) == "open":
            out[rid] = "broken"
        elif ev == "ended" and rid in out:
            out[rid] = "assumed-expected" if r.get("result") == "ok" else "fail"
            if r.get("result") == "wrong-account":  # end's own identity check found another account (#714)
                wrong.add(rid)
        elif ev == "push-unexpected":
            if rid in out:  # confirm --unexpected on that sign-in
                out[rid] = "fail"
            flagged.update(r.get("signins") or ())
        elif ev == "wrong-account" and rid in out:
            wrong.add(rid)
        elif ev == "confirmed" and rid in out:
            if r.get("result") == "unexpected":
                out[rid] = "fail"
            elif out[rid] == "assumed-expected":
                out[rid] = "pass"
    for k in wrong:
        out[k] = "wrong-account"
    for k in flagged:
        if k in out:
            out[k] = "anomaly"
    return out


def open_asks(rows=None):
    rows = read_log() if rows is None else rows
    served = set(r.get("ask") for r in rows if r.get("event") == "started" and r.get("ask"))
    served.update(r.get("id") for r in rows if r.get("event") == "resolved")
    return [r for r in rows if r.get("event") == "requested" and r.get("id") not in served]


WAIT_TIMEOUT_RC = 124  # like coreutils timeout(1)
WAIT_NOT_FIXED_RC = 3


def wait_state(rows, site="", ask_id=""):
    """#755: (state, ask row, detail) for fleet auth wait. The ask is ask_id, else the newest `requested` row with
    site S from any lane (parallel lanes share one ask). state: fixed | not-fixed | waiting. Fixed: a `resolved` row
    for the ask, or an `ended` ok row of a sign-in that served the ask (its `ask`) or that began with --site S at or
    after the ask was made; an older ok for the same site does not count. not-fixed: the ask's newest sign-in ended
    failed or cancelled and none is open. A wrong-account end keeps waiting: AUTH signs in again."""
    asks = [(i, r) for i, r in enumerate(rows) if r.get("event") == "requested" and
            ((r.get("id") == ask_id) if ask_id else (site and r.get("site") == site))]
    if not asks:
        raise Refused("no ask %s in the auth log%s" % (
            ask_id or "for site %s" % site,
            "" if ask_id else "; file one first: fleet auth ask --what W --site %s" % site))
    pos, a = asks[-1]
    rid, site = a.get("id"), a.get("site") or ""
    started = {}
    for i, r in enumerate(rows):  # the log is append-only, so "at or after the ask" is its position, not a clock
        if r.get("event") != "started":
            continue
        if r.get("ask") == rid or (site and r.get("site") == site and i > pos):
            started[r.get("id")] = r
    ends = {}
    for r in rows:
        ev = r.get("event")
        if ev == "resolved" and r.get("id") == rid:
            return "fixed", a, "%s resolved: %s" % (rid, r.get("note") or "")
        if ev == "ended" and r.get("id") in started:
            ends[r.get("id")] = r
            if r.get("result") == "ok":
                return "fixed", a, "sign-in %s ended ok: %s" % (r.get("id"), r.get("what"))
    own = [k for k, r in started.items() if r.get("ask") == rid]
    if own and all(k in ends for k in own):
        last = ends[own[-1]]
        if last.get("result") in ("failed", "cancelled"):
            return "not-fixed", a, "sign-in %s for %s ended %s%s" % (
                own[-1], rid, last.get("result"), (": %s" % last["note"]) if last.get("note") else "")
    return "waiting", a, ""


def wait(site="", ask_id="", timeout=900.0, poll=None):
    """#755: poll the auth log until wait_state says fixed or not-fixed, or timeout seconds pass. Read-only: no row,
    no lock held across a sleep. Returns (state, ask row, detail); state timeout when the bound is hit."""
    site = _site_ok(site)
    ask_id = _clean("ask", ask_id, 16)
    if not site and not ask_id:
        raise Refused("name the ask: --site S or --ask A<n>")
    if site and ask_id:
        raise Refused("name the ask one way: --site S (its newest ask) or --ask A<n>, not both")
    if timeout is None or not math.isfinite(timeout) or timeout < 0:
        raise Refused("--timeout is seconds, 0 or more")
    if poll is None:
        try:
            poll = float(os.environ.get("FLEET_AUTH_WAIT_POLL") or 5)
        except ValueError:
            poll = 5.0
    poll = max(0.05, poll)
    deadline = time.monotonic() + timeout
    while True:
        state, a, detail = wait_state(read_log(), site, ask_id)
        if state != "waiting":
            return state, a, detail
        left = deadline - time.monotonic()
        if left <= 0:
            return "timeout", a, ""
        time.sleep(min(poll, left))


def trace_centers(s):
    """The instants a trace TIME can mean: a bare HH:MM is UTC first, then the same clock time read as local when
    that is a different instant (the human may read the time off their phone). An ISO time means one instant."""
    s = (s or "").strip()
    if _is_bare(s):
        out = [("UTC", _bare_at(s, datetime.timezone.utc))]
        loc = _bare_at(s, datetime.datetime.now().astimezone().tzinfo)
        if loc != out[0][1]:
            out.append(("local", loc))
        return out
    return [("as given", parse_time(s))]


def _row_times(r):
    """A row's own time, plus `when` (the moment a breach or expected prompt happened, which can be before `at`)."""
    out = []
    for k in ("at", "when"):
        try:
            if r.get(k):
                out.append(parse_time(r.get(k)))
        except (ValueError, TypeError):
            continue
    return out


def trace_windows(s, window_min=10):
    """[(reading, start, end)] for each instant TIME can mean."""
    w = datetime.timedelta(minutes=window_min)
    return [(lbl, c - w, c + w) for lbl, c in trace_centers(s)]


def fmt_window(lbl, a, b):
    loc = datetime.datetime.now().astimezone().tzinfo
    u = datetime.timezone.utc
    return "%s reading: %s to %s UTC = %s to %s local (%s)" % (
        lbl, a.astimezone(u).strftime("%Y-%m-%dT%H:%M:%SZ"), b.astimezone(u).strftime("%H:%M:%SZ"),
        a.astimezone(loc).strftime("%Y-%m-%d %H:%M:%S"), b.astimezone(loc).strftime("%H:%M:%S"),
        a.astimezone(loc).strftime("%Z"))


def trace(t, window_min=10):
    """Rows whose `at` or `when` falls in any window TIME can mean (see trace_centers)."""
    wins = trace_windows(t, window_min)
    out = []
    for r in read_log():
        if any(a <= x <= b for x in _row_times(r) for _, a, b in wins):
            out.append(r)
    return out


def snapshot():
    rows = read_log()
    return {"slot": read_slot(), "freeze": read_freeze(), "openAsks": open_asks(rows), "verdicts": verdicts(rows),
            "numbers": [r for r in rows if r.get("event") == "number-shown"][-10:],
            "anomalies": [r for r in rows if r.get("event") == "push-unexpected"][-10:],
            "breaches": [r for r in rows if r.get("event") == "breach"][-10:],
            "expected": [r for r in rows if r.get("event") == "expected"][-10:],
            "wrongAccount": [r for r in rows if r.get("event") == "wrong-account"][-10:],
            "notes": [r for r in rows if r.get("event") == "note"][-10:],
            "last": rows[-10:], "rows": len(rows), "log": log_path(), "helpers": helpers_path()}


def helpers():
    p = helpers_path()
    try:
        with open(p) as f:
            data = json.load(f)
    except FileNotFoundError:
        return p, None
    if not isinstance(data, list):
        raise Refused("%s must be a JSON list of {name, ref, use}" % p)
    return p, [{"name": str(h.get("name", "")), "ref": str(h.get("ref", "")), "use": str(h.get("use", "")),
                "mcp": str(h.get("mcp") or "")} for h in data if isinstance(h, dict)]


# ---------------------------------------------------------------- cli

def fmt(r):
    bits = ["%s %s %-19s by=%s for=%s" % (r.get("at"), r.get("id"), r.get("event"), r.get("by"), r.get("for")),
            "what=%s" % json.dumps(r.get("what"))]
    for k in ("on", "closedBy", "when", "server", "host", "owner", "step", "result", "site", "identity", "identityMatch",
              "expected", "login", "expires", "sign_in", "flow", "match", "ask", "url", "target",
              "scopes_asked", "scopes_granted", "why", "note", "quote"):
        if r.get(k):
            v = ",".join(r[k]) if k.startswith("scopes_") else r[k]
            bits.append("%s=%s" % (k, json.dumps(v) if k in ("why", "note", "quote") else v))
    if any(r.get(k + "Full") for k in ("what", "why", "note")):
        bits.append("(whole text: fleet auth log --id %s)" % r.get("id"))
    return " ".join(bits)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fleet auth", description="AUTH desk: sign-ins, the auth log, hand-offs")
    sp = ap.add_subparsers(dest="cmd")
    a = sp.add_parser("ask", help="hand an auth failure to AUTH and keep working")
    a.add_argument("--what", required=True)
    a.add_argument("--why", default="")
    a.add_argument("--site", default="", help="the site to sign in to, one name (as begin --site and identities.json "
                                              "use it): AUTH picks its helper by it, fleet auth wait --site finds it")
    w = sp.add_parser("wait", help="any role, read-only: block until AUTH reports the ask for a site fixed (#755)")
    w.add_argument("--site", default="", help="wait on the newest ask for this site, from any lane")
    w.add_argument("--ask", dest="ask_id", default="", help="wait on this ask, A<n>")
    w.add_argument("--timeout", type=float, default=900.0, help="seconds before giving up, exit 124 (default 900)")
    b = sp.add_parser("begin", help="AUTH only: take the sign-in slot, heads-up to DECIDE, log started")
    b.add_argument("--what", required=True)
    b.add_argument("--for", dest="for_lane", default="")
    b.add_argument("--match", default="")
    b.add_argument("--ask", dest="ask_id", default="")
    b.add_argument("--flow", choices=FLOWS, default="password",
                   help="session: reuse an already signed-in browser session (preferred); password: a fresh sign-in")
    b.add_argument("--site", default="", help="the site whose account end checks (a site in identities.json, #714)")
    n = sp.add_parser("number", help="AUTH only: show the number to match big, log it, tell DECIDE")
    n.add_argument("match")
    n.add_argument("id", nargs="?", default="")
    e = sp.add_parser("end", help="AUTH only: log the result and free the slot")
    e.add_argument("id")
    e.add_argument("--result", required=True, choices=RESULTS)
    e.add_argument("--note", default="")
    e.add_argument("--site", default="", help="the site whose account to check (default: begin's --site, else the "
                                              "identities.json site named in --what)")
    e.add_argument("--cdp-base", default="", help="the browser a web sign-in ran in, for its whoami (a --flow "
                                                  "password sign-in's own profile, #714)")
    tb = sp.add_parser("tab", help="AUTH only: link the running sign-in to the tab AUTH drives (CDP target id, #858)")
    tb.add_argument("target")
    tb.add_argument("--signin", default="", help="the sign-in, A<n> (default: the one in the slot)")
    rs = sp.add_parser("resolve", help="AUTH only: close an open ask fixed with no sign-in, tell the asking lane")
    rs.add_argument("id")
    rs.add_argument("--note", required=True, help="how it was fixed")
    nt = sp.add_parser("note", help="add a correction or later finding to any auth log row id; append-only")
    nt.add_argument("id")
    nt.add_argument("--note", required=True)
    nt.add_argument("--quote", default="")
    wa = sp.add_parser("wrong-account", help="AUTH only: a sign-in that landed on the wrong account, found later")
    wa.add_argument("id")
    wa.add_argument("--note", required=True, help="which account it landed on and how it was found")
    u = sp.add_parser("unexpected-push", help="a push or number prompt no heads-up announced: log it, tell DECIDE")
    u.add_argument("--at", default="", help="when it reached the phone (ISO or HH:MM; default now)")
    u.add_argument("--signin", default="", help="the sign-in it belongs to, A<n>: only that one is marked")
    u.add_argument("--note", default="")
    u.add_argument("--quote", default="")
    br = sp.add_parser("breach", help="a sign-in started outside AUTH (a lane's own CLI sign-in): log it, tell AUTH")
    br.add_argument("--lane", default="", help="the lane that started it (default: this lane)")
    br.add_argument("--caller-pid", default="", help="the BROWSER guard only: the process that ran it")
    br.add_argument("--at", default="", help="when it happened (ISO, or HH:MM in UTC; default now)")
    br.add_argument("--note", default="")
    br.add_argument("--url", default="", help="the URL it tried to open; only scheme and host are kept")
    ex = sp.add_parser("expected", help="a prompt the human started on purpose: log it so trace explains it")
    ex.add_argument("--at", default="", help="when it reached the phone (ISO, or HH:MM in UTC; default now)")
    ex.add_argument("--note", default="")
    ex.add_argument("--quote", default="")
    lg = sp.add_parser("log", help="the append-only auth log")
    lg.add_argument("--last", type=int, default=0)
    lg.add_argument("--for", dest="for_lane", default="")
    lg.add_argument("--json", action="store_true")
    lg.add_argument("--id", dest="rid", default="", help="only this id's rows, each long text in full")
    tr = sp.add_parser("trace", help="rows near a time: who asked for the sign-in behind a prompt")
    tr.add_argument("time")
    tr.add_argument("--window", type=int, default=10, help="minutes either side (default 10)")
    tr.add_argument("--json", action="store_true")
    c = sp.add_parser("confirm", help="optional, the human: --as-expected makes a sign-in pass, --unexpected fails it")
    c.add_argument("id")
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument("--as-expected", action="store_true")
    g.add_argument("--unexpected", action="store_true")
    c.add_argument("--quote", default="")
    fz = sp.add_parser("freeze", help="stop every sign-in")
    fz.add_argument("--reason", required=True)
    th = sp.add_parser("thaw", help="resume sign-ins")
    th.add_argument("--quote", default="")
    st = sp.add_parser("status", help="the slot, freeze, open asks, verdicts, last rows")
    st.add_argument("--json", action="store_true")
    sp.add_parser("helpers", help="the human's own sign-in helpers, by reference")
    ro = sp.add_parser("restore", help="AUTH only: bring a per-owner git-host token back, steps 1 to 4")
    ro.add_argument("kind", choices=("git-host",))
    ro.add_argument("--host", default="github.com")
    ro.add_argument("--owner", required=True)
    ro.add_argument("--ask", dest="ask_id", default="", help="the ask this restore serves, A<n>")
    ro.add_argument("--scopes", default=None, metavar="LIST",
                    help="the rights to ask for, comma or space separated (repo,read:org); read:public_key and "
                         "read:gpg_key are always added. Without it the step's own list is used")
    ro.add_argument("--dry-run", action="store_true", help="resolve every step and run none (any role)")
    rt = sp.add_parser("rotate", help="AUTH only: replace a leaked git-host token: keys listed, old revoked first, "
                                      "new minted after")
    rt.add_argument("kind", choices=("git-host",))
    rt.add_argument("--host", default="github.com")
    rt.add_argument("--owner", required=True)
    rt.add_argument("--whole-grant", action="store_true",
                    help="a gh OAuth token: revoke its whole grant (every token from it, the keys made through it); "
                         "only after DECIDE's call")
    rt.add_argument("--ask", dest="ask_id", default="", help="the ask this rotation serves, A<n>")
    rn = sp.add_parser("renew", help="the expiry watch: renew tokens inside their window (AUTH), or ask AUTH once")
    rn.add_argument("--events", action="store_true", help="print one WATCH event line per token needing work")
    ky = sp.add_parser("key", help="the registry of non-git API keys and their expiry dates (names and dates only)")
    ksp = ky.add_subparsers(dest="key_cmd")
    ks = ksp.add_parser("set", help="add a key or update it in place")
    ks.add_argument("name")
    ks.add_argument("--expires", required=True, help="ISO date or datetime (2027-03-01 or 2027-03-01T21:18Z)")
    ks.add_argument("--lead-days", type=float, default=None,
                    help="days before expiry the watch asks AUTH (default FLEET_AUTH_KEY_LEAD_DAYS or 14)")
    ks.add_argument("--renew", default=None, help="how it is renewed: a console, a helper command (never the value)")
    ks.add_argument("--store", default=None, help="where the value lives, by name (a keychain item, a secret entry)")
    ks.add_argument("--owner", default=None, help="the lane that owns the key")
    ks.add_argument("--note", default=None)
    kr = ksp.add_parser("rm", help="drop a key from the registry")
    kr.add_argument("name")
    kl = ksp.add_parser("list", help="each key: expiry, days left, lead time, OK / SOON / EXPIRED")
    kl.add_argument("--json", action="store_true")
    dr = sp.add_parser("doctor", help="each git-host token: answers as the right login? days to expiry")
    dr.add_argument("--no-keys", action="store_true", help="skip the *DEPLOY_KEY* secret vs deploy key check")
    cl = sp.add_parser("claude-login", help="AUTH only: sign the Claude CLI in again as the expected account, no human step")
    cl.add_argument("--expect-account", default="",
                    help="the email the browser must be signed in as (default: the account the Claude config has now)")
    cl.add_argument("--expect-org", default="",
                    help="its organization uuid; needed when --expect-account is not the account the config has now")
    cl.add_argument("--reauth-wait", type=int, default=claude.REAUTH_WAIT, metavar="SECS",
                    help="how long to wait for a fresh sign-in in the same tab when Claude asks for one (0 = fail at once)")
    cl.add_argument("--ask", dest="ask_id", default="", help="the ask this login serves, A<n>")
    cl.add_argument("--json", action="store_true")
    ml = sp.add_parser("mcp-login", help="AUTH only: renew an HTTP MCP server's OAuth grant, no human step")
    ml.add_argument("server", help="the MCP server's name, as the CLI knows it")
    ml.add_argument("--cli", default="", choices=("", "claude", "codex", "opencode"),
                    help="whose login verb to run (default: the helpers.json entry's cli, else claude)")
    ml.add_argument("--ask", dest="ask_id", default="", help="the ask this login serves, A<n>")
    ml.add_argument("--json", action="store_true")
    ky = sp.add_parser("keys", help="the SSH, GPG and deploy keys a revoke of the token's grant would delete")
    ky.add_argument("kind", choices=("git-host",))
    ky.add_argument("--host", default="github.com")
    ky.add_argument("--owner", required=True)
    ky.add_argument("--json", action="store_true")
    dr.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    # The kit's own askers set this: no length limit, so a request nobody can reword is never lost. Not a flag, so an
    # older kit takes the same call; popped, so a desk reopened by this ask does not inherit it.
    auto = os.environ.pop("FLEET_AUTH_AUTO", "") == "1"
    try:
        if args.cmd == "ask":
            row, res = ask(args.what, args.why, args.site, limit=0 if auto else TEXT_MAX)
            print("OK %s asked AUTH: %s%s" % (row["id"], row["what"], (" (site %s)" % row["site"])
                                              if row.get("site") else ""))
            print(res)
        elif args.cmd == "wait":
            state, a, detail = wait(args.site, args.ask_id, args.timeout)
            if state == "fixed":
                print("OK %s fixed: %s (%s)" % (a["id"], a.get("what"), detail))
                return 0
            if state == "not-fixed":
                print("FAIL %s not fixed: %s (%s); AUTH tells this lane if it tries again" % (
                    a["id"], a.get("what"), detail))
                return WAIT_NOT_FIXED_RC
            print("FAIL %s still open after %gs: %s (fleet auth status shows it; wait again or keep working)" % (
                a["id"], args.timeout, a.get("what")))
            return WAIT_TIMEOUT_RC
        elif args.cmd == "begin":
            row, res, notes = begin(args.what, args.for_lane, args.match, args.ask_id, args.flow, args.site,
                                    limit=TEXT_MAX)
            for x in notes:
                print(x)
            print("OK %s started: %s for %s (%s)%s" % (row["id"], row["what"], row["for"], row["flow"],
                                                       (" match %s" % row["match"]) if row.get("match") else ""))
            print("heads-up -> %s: %s" % (mesh.desk_name(), res))
            if row.get("match"):
                print("\nMATCH THIS NUMBER (%s, %s for %s):\n\n%s\n" % (row["id"], row["what"], row["for"],
                                                                       big(row["match"])))
        elif args.cmd == "number":
            row, res = number(args.match, args.id)
            print("\nMATCH THIS NUMBER (%s, %s for %s, %s):\n\n%s\n" % (row["id"], row["what"], row["for"], row["at"],
                                                                       big(row["match"])))
            if res.startswith("WAKE-DECIDE"):
                hint, res = res.split("\n", 1)
                print(hint)
            print("OK %s number-shown %s; -> %s: %s" % (row["id"], row["match"], mesh.desk_name(), res))
        elif args.cmd == "end":
            row, res = end(args.id, args.result, args.note, args.site, cdp_base=args.cdp_base, limit=TEXT_MAX)
            if row["result"] == "wrong-account":
                print("FAIL %s signed in as the wrong account: %s is %s on %s, expected %s; logged wrong-account, "
                      "the slot is free, do not use this session" % (
                          row["id"], row["what"], row.get("identity"), row.get("site"), row.get("expected")))
                if res:
                    print("told %s: %s" % (row["for"], res))
                return 4
            if row.get("identityMatch") == "match":
                print("OK %s ok: %s, signed in as %s on %s (the expected account)" % (
                    row["id"], row["what"], row.get("identity"), row.get("site")))
            elif row.get("identityMatch") == "unverified":
                print("OK %s ok-unverified: %s; whose account it landed on was NOT checked: %s" % (
                    row["id"], row["what"], row.get("note")))
            else:
                print("OK %s %s: %s" % (row["id"], row["result"], row["what"]))
            if res:
                print("told %s: %s" % (row["for"], res))
        elif args.cmd == "tab":
            row = tab(args.target, args.signin)
            print("OK %s tab %s: fleet signin-view shows this tab while the sign-in runs" % (row["id"], row["target"]))
        elif args.cmd == "resolve":
            row, res = resolve(args.id, args.note, limit=TEXT_MAX)
            if row["event"] == "already-closed":
                print("OK %s already closed by %s ended %s: %s; --note logged as a note row" % (
                    row["id"], row["by_signin"], row.get("result"), row["what"]))
                return 0
            print("OK %s resolved without a sign-in: %s" % (row["id"], row["what"]))
            if res:
                print("told %s: %s" % (row["for"], res))
        elif args.cmd == "note":
            row = note(args.id, args.note, args.quote)
            print("OK %s note logged on %s %s: %s" % (row["id"], row.get("on"), json.dumps(row.get("what")),
                                                      row["note"]))
        elif args.cmd == "wrong-account":
            row, res = wrong_account(args.id, args.note, limit=TEXT_MAX)
            print("OK %s wrong-account: %s for %s" % (row["id"], row["what"], row["for"]))
            if res:
                print("told %s: %s" % (row["for"], res))
        elif args.cmd == "unexpected-push":
            row, res = unexpected(args.at, args.note, args.quote, signin=args.signin)
            print("OK %s push-unexpected logged%s; -> %s: %s" % (
                row["id"], ("; anomaly: %s" % ", ".join(row["signins"])) if row.get("signins") else "",
                mesh.desk_name(), res))
        elif args.cmd == "breach":
            if args.caller_pid:
                row, res = browser_open(args.lane, args.url, args.note, args.caller_pid)
            else:
                row, res = breach(args.lane, args.at, args.note, args.url)
            if row["event"] != "breach":
                print("OK %s %s logged for lane %s at %s" % (row["id"], row["event"], row["for"], row["when"]))
                return 0
            print("OK %s breach logged for lane %s at %s; -> %s: %s" % (row["id"], row["for"], row["when"],
                                                                      auth_name(), res))
        elif args.cmd == "expected":
            row = expected(args.at, args.note, args.quote)
            print("OK %s expected prompt logged at %s" % (row["id"], row["when"]))
        elif args.cmd == "confirm":
            row, res = confirm(args.id, args.unexpected, args.quote)
            if args.unexpected:
                print("OK %s confirmed unexpected prompt: FAIL; routed to %s: %s" % (row["id"], mesh.desk_name(), res))
            else:
                print("OK %s confirmed as expected: %s" % (row["id"], verdicts().get(row["id"])))
        elif args.cmd == "freeze":
            row = freeze(args.reason)
            print("OK sign-ins frozen: %s" % row["what"])
        elif args.cmd == "thaw":
            thaw(args.quote)
            print("OK sign-ins thawed")
        elif args.cmd == "log":
            rows = read_log()
            if args.for_lane:
                rows = [r for r in rows if r.get("for") == args.for_lane or r.get("by") == args.for_lane]
            if args.rid:
                rows = [r for r in rows if r.get("id") == args.rid]
            if args.last:
                rows = rows[-args.last:]
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print("\n".join(fmt(r) for r in rows) if rows else "(auth log empty: %s)" % log_path())
                for r in rows if args.rid else ():
                    for k in ("what", "why", "note"):
                        if r.get(k + "Full"):
                            print("%s %s, in full:\n%s%s" % (r.get("event"), k, fleet_inbox_text.MARK,
                                                            fleet_inbox_text.body(r[k + "Full"])))
        elif args.cmd == "trace":
            rows = trace(args.time, args.window)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                for w in trace_windows(args.time, args.window):
                    print("searched " + fmt_window(*w))
                print("\n".join(fmt(r) for r in rows) if rows else
                      "(no auth log rows within %d min of %s in any window above: that prompt did not come from "
                      "AUTH)" % (args.window, args.time))
        elif args.cmd == "status":
            s = snapshot()
            if args.json:
                print(json.dumps(s, indent=2))
            else:
                sl = s["slot"]
                print("slot: %s" % ("free" if not sl else "%s %s for %s since %s (%s)" % (
                    sl["id"], sl["what"], sl["for"], sl["at"], sl.get("flow"))))
                fr = s["freeze"]
                print("freeze: %s" % ("none" if not fr else "since %s by %s: %s" % (fr["at"], fr["by"], fr["reason"])))
                pend = [k for k, v in s["verdicts"].items() if v == "open"]
                print("sign-ins: %s" % (", ".join("%s %s" % (k, s["verdicts"][k]) for k in pend) or "none pending"))
                flag = [k for k, v in s["verdicts"].items() if v == "anomaly"]
                print("anomalies: %d%s" % (len(s["anomalies"]), ("; sign-ins marked: %s" % ", ".join(flag))
                                           if flag else ""))
                print("breaches: %d%s" % (len(s["breaches"]), "".join(
                    "\n  " + fmt(r) for r in s["breaches"][-3:])))
                print("expected prompts: %d" % len(s["expected"]))
                wa = [k for k, v in s["verdicts"].items() if v == "wrong-account"]
                if wa:
                    print("wrong account: %s" % ", ".join(wa))
                print("open asks: %d" % len(s["openAsks"]))
                for r in s["openAsks"]:
                    print("  " + fmt(r))
                print("log: %s (%d rows)" % (s["log"], s["rows"]))
        elif args.cmd == "helpers":
            p, hs = helpers()
            if hs is None:
                print("(no helpers file: %s; the human lists their own sign-in scripts and skills there as "
                      "[{\"name\", \"ref\", \"use\"}])" % p)
            else:
                for h in hs:
                    print("%s\t%s\t%s%s" % (h["name"], h["ref"], h["use"],
                                              "\t(mcp-login hook for %s)" % h["mcp"] if h["mcp"] else ""))
        elif args.cmd == "restore" and args.dry_run:
            ok, rows = githost.dry_run(githost.find_entry(args.host, args.owner), args.scopes)
            for r in rows:
                print("%-8s %-14s %s" % (r["step"], r["status"], r["detail"]))
            print("%s %s on %s: %s" % ("OK" if ok else "FAIL", args.owner, args.host,
                                       "every step resolved" if ok else "not every step resolved"))
            return 0 if ok else 1
        elif args.cmd == "restore":
            ok, step, r = githost.restore(githost.find_entry(args.host, args.owner), ask_id=args.ask_id,
                                          scopes=args.scopes)
            if ok:
                print("OK %s on %s restored via %s: alive as %s, expires %s" % (
                    args.owner, args.host, step, r.get("login"), r.get("expires") or "never"))
                if r.get("scopes_asked"):
                    print("scopes asked for: %s" % " ".join(r["scopes_asked"]))
                if r.get("warn"):
                    print("WARN %s" % r["warn"])
                if r.get("lostKeys"):
                    print("WARN keys gone since the last listing: %s (DECIDE call opened)" % ", ".join(r["lostKeys"]))
            elif step == "decide":
                print("FAIL %s on %s not restored (%s); DECIDE call %s" % (
                    args.owner, args.host, "; ".join(r["tried"]) or r["result"], r.get("decision") or "not opened"))
                return 1
            else:
                print("FAIL %s on %s: probe %s (%s); nothing minted" % (args.owner, args.host, r["result"],
                                                                       r.get("reason")))
                return 2
        elif args.cmd == "rotate":
            ok, step, r = githost.rotate(githost.find_entry(args.host, args.owner), whole_grant=args.whole_grant,
                                         ask_id=args.ask_id)
            if ok:
                print("OK %s on %s rotated: old token revoked first, new one via %s: alive as %s, expires %s" % (
                    args.owner, args.host, step, r.get("login"), r.get("expires") or "never"))
                if r.get("lostKeys"):
                    print("WARN keys gone since the last listing: %s (DECIDE call opened)" % ", ".join(r["lostKeys"]))
                return 0
            if step == "refused":
                print("FAIL %s on %s not rotated: %s; nothing revoked or minted" % (args.owner, args.host, r["reason"]))
                return 3
            print("FAIL %s on %s not rotated (%s step): %s" % (args.owner, args.host, step,
                                                              r.get("reason") or "; ".join(r.get("tried") or [])))
            return 1
        elif args.cmd == "renew":
            res = githost.renew(args.events)
            try:  # a broken key registry never hides the token pass or fails the tick's --events read (#176)
                kres, kerr = keys.renew(args.events), ""
            except Refused as ex:
                kres, kerr = [], str(ex)
            for e, p, action in res:
                if args.events:
                    if action == "event":
                        print(githost.event_line(e, p))
                    continue
                print("%s/%s: %s, expires %s: %s" % (e["host"], e["owner"], p.get("result"),
                                                     p.get("expires") or "never", action))
            if not res and not args.events:
                print("(no git-host tokens configured or known to gh: %s)" % githost.config_path())
            for ks_, action in kres:
                if args.events:
                    if action == "event":
                        print(keys.event_line(ks_))
                    continue
                print(keys.line(ks_, action))
            if kerr:
                print("FAIL keys: %s" % kerr, file=sys.stderr if args.events else sys.stdout)
            elif not kres and not args.events:
                print("(no API keys registered: %s)" % keys.path())
            for s, action in sso.renew(args.events):
                if not args.events:
                    print(sso.line(s, action))
                elif action == "event":
                    print(sso.event_line(s))
            if kerr and not args.events:
                return 1
            return 1 if any(a.startswith("not renewed") for _, _, a in res) else 0
        elif args.cmd == "key":
            if args.key_cmd == "set":
                e, updated = keys.set_key(args.name, args.expires, lead=args.lead_days, renew=args.renew,
                                          store=args.store, owner=args.owner, note=args.note)
                print("OK key %s %s: %s" % (e["name"], "updated" if updated else "added",
                                            keys.line(keys.status(e), "registered")))
                return 0
            if args.key_cmd == "rm":
                keys.rm_key(args.name)
                print("OK key %s removed" % args.name)
                return 0
            if args.key_cmd == "list":
                ss = [keys.status(e) for e in keys.entries()]
                if args.json:
                    print(json.dumps(ss, indent=2))
                    return 0
                for k in ss:
                    print(keys.doctor_line(k).strip())
                if not ss:
                    print("(no API keys registered: %s)" % keys.path())
                return 0
            ky.print_help()
            return 2
        elif args.cmd == "claude-login":
            rc, r = claude.login(ask_id=args.ask_id, expect_account=args.expect_account, expect_org=args.expect_org,
                                 reauth_wait=args.reauth_wait)
            if args.json:
                print(json.dumps(dict(r, rc=rc), sort_keys=True))
            else:
                print("%s claude login: %s" % ("OK" if rc == 0 else "FAIL", r.get("reason") or
                                               "signed in as %s, organization as expected" % r.get("account")))
            return rc
        elif args.cmd == "mcp-login":
            rc, r = mcp.login(args.server, ask_id=args.ask_id, cli_name=args.cli)
            if args.json:
                print(json.dumps(dict(r, rc=rc), sort_keys=True))
            else:
                print("%s mcp login %s: %s" % ("OK" if rc == 0 else "FAIL", args.server, r.get("reason") or
                                               ("renewed and verified" if r.get("verified") else "renewed")))
            return rc
        elif args.cmd == "keys":
            e = githost.find_entry(args.host, args.owner)
            why = {}
            k = githost.keys_at_risk(e, why=why)
            if args.json:
                print(json.dumps(k if k is not None else {"error": why}, indent=2))
                return 0 if k is not None else 1
            if k is None:
                if why.get("result") == "missing-scope":  # alive: never a reason to restore, rotate or revoke
                    print("FAIL %s on %s: keys can't be listed: %s" % (args.owner, args.host, why["reason"]))
                elif why.get("result") in ("unknown", "missing"):
                    print("FAIL %s on %s: keys can't be listed: %s" % (args.owner, args.host, why["reason"]))
                else:
                    print("FAIL %s on %s: the token does not answer, keys can't be listed" % (args.owner, args.host))
                return 1
            if k.get("unreadableWhy"):
                print("WARN %s on %s: %s keys not listed: %s" % (
                    args.owner, args.host, " and ".join(x for x in ("ssh", "gpg") if k["unreadable"].get(x)),
                    k["unreadableWhy"].get("reason")))
            print("keys a revoke of the grant behind %s's token on %s also deletes (if made through it):" % (
                args.owner, args.host))
            for x in k["ssh"]:
                print("  ssh     %s  %s" % (x["id"], x["title"]))
            for x in k["gpg"]:
                print("  gpg     %s  %s" % (x["id"], x["keyId"]))
            for x in k["deploy"]:
                print("  deploy  %s#%s  %s  (secret %s)" % (x["repo"], x["id"], x["title"], x["secret"]))
            if not (k["ssh"] or k["gpg"] or k["deploy"]):
                print("  (none)")
            return 0
        elif args.cmd == "doctor":
            rc, rows, extra, src = githost.doctor(keys=not args.no_keys)
            try:
                krows, kerr = [keys.status(e) for e in keys.entries()], ""
            except Refused as ex:
                krows, kerr = [], str(ex)
            srows = sso.sessions()
            if args.json:
                d = {"tokens": rows, "ghFailed": extra, "source": src, "keys": krows, "awsSso": srows, "rc": rc}
                if kerr:
                    d["keysError"] = kerr
                print(json.dumps(d, indent=2))
                return rc
            print("git-host tokens (from %s):" % src)
            for r in rows:
                bits = [r["flag"], "%s on %s" % (r["owner"], r["host"])]
                if r["login"] and r["result"] == "wrong-account":
                    bits.append("answers as %s" % r["login"])
                bits.append("expires %s (%sd)" % (r["expires"], r["days"]) if r["expires"] else "no expiry")
                if r["reason"]:
                    bits.append(r["reason"])
                bits.append("steps: %s" % (", ".join(["cached"] + r["steps"] + ["decide"])))
                print("  " + "  ".join(bits))
                for d in r["deployKeys"]:
                    if d["match"] is None:
                        print("    NO-DEPLOY-KEY  %s: Actions secret %s has no deploy key titled like it (keys: %s)" % (
                            d["repo"], d["secret"], ", ".join("%s %s" % (k["id"], k["title"]) for k in d["keys"])
                            or "none"))
                    elif d["match"] == "unknown":
                        print("    UNKNOWN  %s: secret %s, deploy keys not readable" % (d["repo"], d["secret"]))
                    else:
                        print("    ok  %s: secret %s -> deploy key %s" % (d["repo"], d["secret"], d["match"]))
            for a in extra:
                print("  DEAD  %s on %s: gh auth status says %s (failed to log in)" % (a["login"], a["host"],
                                                                                         a["state"]))
            if not rows and not extra:
                print("  (none: list them in %s)" % githost.config_path())
            if kerr:
                print("FAIL keys: %s" % kerr)
            if krows:
                print("API keys (from %s):" % keys.path())
                for k in krows:
                    print(keys.doctor_line(k))
            if srows:
                print("AWS SSO sessions (from %s):" % sso.cache_dir())
                for s in srows:
                    print(sso.doctor_line(s))
            if rc:
                print("restore: fleet auth restore git-host --host H --owner O (AUTH runs it; others: fleet auth ask)")
            return rc
        else:
            ap.print_help()
            return 2
    except Refused as ex:
        print("FAIL %s" % ex, file=sys.stderr)
        return 1
    except (ValueError, OSError) as ex:  # OSError: an inbox or state file can't be written; nothing is half-done
        print("FAIL %s" % ex, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
