#!/usr/bin/env python3
"""fleet outbox: the OUTBOX desk's list of every outbound message to people (issue #151).

One list, one state per message: drafted, verified, staged, sent, dropped, stale, delivery-unclear. Lanes hand drafts to OUTBOX
(`fleet outbox add`, which tells OUTBOX itself, #1104), not to DECIDE. Nothing here sends unless the box turned sending
on AND the human typed "send" for that exact version in DECIDE: off by default, and a peer message or a stage request
never counts.

  fleet outbox add ID --chat C [--topic T] [--text-file F|-] [--sha HEX] [--from LANE] [--join OLD|--separate]
                                    [--app APP] [--thread ID | --member WHO ...] [--attachment FILE ... | --clear-attachments]
                                    [--mention NAME ... | --clear-mentions]
                                    [--account ADDRESS --to ADDRESS ... [--cc ADDRESS ...] [--reply-thread ID --reply-message ID]]
        record a draft (state drafted). Trailing whitespace and newlines are stripped from the text, inner ones kept
        (#870); --sha may name the file as written or the stripped text. The body is kept locally (mode 600) and only its sha256 goes in
        the ledger and log. Guard: a chat that already holds another open draft (drafted, verified or staged) is
        refused with an ASK line, exit 3, instead of overwriting it: --join OLD drops OLD into ID, --separate keeps
        both. Drafts with the same --app and the same exact --thread stay separate (NOTE line); --join OLD merges ID
        with OLD only and keeps both texts (MERGE line), for fleet outbox merge to combine (#628).
        Re-adding an open ID with new text records the new hash (staged -> stale). --mention NAME (repeat, in order):
        the people to @mention, by full name; they go to the stager and onto the card, and send N approves them (#731).
        An @Name in the text that no --mention covers gets a WARN line. A Jira draft names each person as
        --mention "Full Name=accountid:ID" and writes @First (outside code); the Jira sender makes it a real mention by
        that accountId, and refuses an @Name no mention covers or a mention the text doesn't use (#945)
  fleet outbox verify ID            drafted|stale -> verified (pins the hash)
  fleet outbox stage ID [--replace] [--tab TARGET | --in-app]
                                    runs the adapter's stage command when one is set (it fills a compose box; it never
                                    sends), then state staged with the staged hash. An already-staged draft is refused
                                    (exit 1, "already staged") unless --replace, which runs adapter.replace (whosaid:
                                    its stage command plus --replace) to put it back in its chat. Issue #843: a draft
                                    staged with whosaid's drafts stage-file goes to the Teams desktop app first
                                    (teams.stageTarget app, the default; whosaid 1.73.0 or later); it falls back to an
                                    agent's tab only when that chat's app compose box holds text or the app is down,
                                    and says why. --in-app: the app only, no fallback. --replace of an app stage clears
                                    the app box only when whosaid reads it back as this draft's earlier stage, else it
                                    falls back. Issue #711, for the tab: one tab an agent opened (a cdp-toolkit origin
                                    record): --tab, else for --replace the recorded one, else the only agent Teams tab
                                    in the browser; any other mix of Teams tabs is refused with their ids. The page is
                                    recorded as stagedTab and the surface as stagedSurface (app or tab). A draft kept
                                    here takes --replace in every state once its tab is an agent's
  fleet outbox mark-staged ID --tab TARGET --sha SHA
                                    record a stage done by hand in an agent's tab: SHA must be the ledger's and whosaid
                                    must read that tab's compose box back as exactly that text (#711)
  fleet outbox merge ID [--json]    every text that waits to be combined, in full, and the token for the next command
  fleet outbox merge ID --token T --text-file F|-
                                    the combined text as a new version (drafted). Until then nothing can be sent
  fleet outbox recheck ID [--by LANE]
                                    the owner looked again and nothing changed (also answers a pending refresh)
  fleet outbox refresh claims|override|event|check|plan ...
                                    what each draft's claims cite, when to look again and why, and the cheap ref check
                                    (no model call) that hands moved drafts on for a full re-check (#557,
                                    docs/outbox-refresh.md)
  fleet outbox drop-ask ID --reason R [--from LANE] [--pane]
                                    the owner's answer to a refresh when the draft is moot: one DECIDE call to drop it
                                    (not a send call). Drops nothing itself (#557). --pane: the human typed the drop in
                                    OUTBOX's pane, so the call says so and DECIDE takes the answer (#590)
  fleet outbox refresh-dispatch --rows-file F|- [--json]
                                    tell each moved draft's owner lane to re-check it (OUTBOX when that lane is gone,
                                    never a new lane); an approved or staged draft turns stale. The refresh engine
                                    calls this in-process; the verb is for tests and a hand run (#557)
  fleet outbox jira-body ID --attempt A
                                    OUTBOX only, jira.sender mcp (#724): the approved text of a waiting Jira MCP post,
                                    once, after its hashes agree
  fleet outbox jira-posted ID --attempt A (--comment-id CID [--readback-file F|-] | --no-comment)
                                    OUTBOX only: record that post from the comment read back (sent, or sent and flagged
                                    sent-unverified), or that the MCP call failed (stays unclear for DECIDE)
  fleet outbox jira-check ID [--probe] [--json]
                                    the Jira REST sender's dry run for one draft: settings, refusal and mention checks,
                                    the endpoint (through jira.gateway when set) and the mention nodes; posts nothing and
                                    prints no draft text. A lane checks its own drafts. --probe (OUTBOX only): one
                                    read-only GET of /rest/api/2/myself with the token
  fleet outbox drop ID [--reason R] [--with-merged]
  fleet outbox mark-sent ID [--version V] [--message MID] [--confirmed]
                                    the human says it was sent (sync does this too when the adapter says so). Only for
                                    DECIDE, with the version it showed, and for the human's own shell. From DECIDE a word
                                    alone records nothing (#619): one post of the human's own in the chat records it
                                    (adapter.posted, else adapter.arrived), else it asks whether the message is in the
                                    chat (`confirm you pasted and sent it yourself` after a copy of this text), exit 3, and
                                    records only with --confirmed after the human
                                    typed confirm sent N
  fleet outbox mark-unsent ID --reason R
                                    undo a send recorded on a person's word (DECIDE's sent N or the human's shell): the
                                    draft goes back to its earlier state, so its card and send N work again; or withdraw
                                    an open sent N question. Only DECIDE and the human's own shell; logged (#619)
  fleet outbox tell ID [--note TEXT]
                                    OUTBOX or the human: the kit writes DECIDE the line that a draft is ready, with the
                                    number it has at that moment (#891)
  fleet outbox read-check --app APP --thread ID
                                    reads one chat the way send does right before it sends (#890) and says whether that
                                    works. Sends, stages and records nothing
  fleet outbox status [--json]      each draft's number and state: waiting, approved, expired, sending, unclear, copy,
                                    sent. Read-only, for everyone, no recipients and no text
  fleet outbox cards [--json]       DECIDE or the human's own shell (#835): the whole card of every verified or staged
                                    draft in one run, each numbered by its own showing exactly as preview --card does
                                    (cites read again first: a held draft prints HOLD lines and gets no number). Last
                                    line: Send cards: N ID VERSION; ... (the receipts for --send-card). Exit 3 when a
                                    draft was held or skipped. Never sends, approves, stages or copies; the cite
                                    re-check can turn a draft whose cite moved stale and ask its owner, as tick does
  fleet outbox ll [--all] [--json]  every unsent message: id, chat, state, age, flags, rec, one line of text (local
                                    only). rec (#952): one line on what comes next, from the status entry and the flags
                                    (ready: the human's send N in DECIDE; hold: ...; copy: ...; wait: ...; none: ...),
                                    text only, never an action. --json from a lane (#777): full ids, state, app, chat,
                                    topic, owner, created, updated, staged and sent times, messageId, age, flags, mine,
                                    rec; line and text only on the lane's own drafts. DECIDE, OUTBOX and the human get
                                    the whole ledger rows, plus rec
  fleet outbox show ID [--json | --body --version V]
                                    --body prints a preview version's full text locally
  fleet outbox sync [--json]        reconcile against the chat app through the adapter: states, sent message ids,
                                    duplicates in one chat, compose-box text no draft owns, replies since staging
  fleet outbox preview ID [--card]    DECIDE prints the numbered, masked draft and opaque version (JSON); --card
                                    prints the whole card as plain text, also for a draft with unclear delivery.
                                    --card first reads the draft's cites again; with send.recheck_before_card block
                                    (default) a cite that moved or can't be read prints HOLD lines, exit 3, no card
  fleet outbox approve ID --version V --words "<the human's words>" [--decision DID] [--turn TURN_ID] [--from-info-pane]
                                    DECIDE relays the human's exact "send NUMBER" for the displayed version, and
                                    OUTBOX is woken. Exit 4: the draft changed, nothing was recorded, show a new card
  fleet outbox approve --words "send N send M" --send-card N ID VERSION --send-card M ID VERSION [--decision DID]
                                    the same for a typed line of only send NUMBERs (#896): one approval per number, each
                                    for its own card. One that fails refuses the whole line and names the number
  fleet outbox send ID              OUTBOX spends the current approval and runs the enabled snapshot adapter. A draft
                                    staged in a tab (#711) is sent only there, after whosaid read that compose box back
                                    (drafts send --dry-run --tab) as the approved text; else nothing is spent. A
                                    confirmed Teams send is then read back (adapter.delivered, #778): sent-verified with
                                    the message id, server time and source, else sent-unverified and DECIDE asks
                                    whether it landed
  fleet outbox hand-sent ID         OUTBOX only (#731): it pressed Send by hand for the card the human's live send N
                                    approved. Spends that approval, records delivery-unclear (never sent on OUTBOX's
                                    bare word) and reads the chat once: a post of the text settles it sent. No live send N
                                    for the shown card: refused, nothing recorded.
                                    --readback-file F|- [--message-id M] (#949): the post as read back from the chat
                                    (never the compose box) after the press; when it says
                                    what the approved text says, it is recorded sent (proof readback), no sent N or
                                    confirm sent N needed. A readback that differs or is empty: delivery-unclear.
                                    An open sent N question doesn't stop the record; it is closed with it. A refused
                                    report opens it while the approval still counts, so the send waits
  fleet outbox check-delivery ID [--json]
                                    run the delivery check again for a Teams draft OUTBOX sent (#778): whosaid drafts
                                    delivered reads the chat back, read-only. A verified read upgrades sent-unverified
                                    to sent-verified; nothing downgrades a verified one. Also the MCP tool outbox_verify
  fleet outbox delivery-answer ID landed|not-landed
                                    DECIDE or the human's shell: the human's answer to "did it land?" for a send the
                                    read-back couldn't confirm. landed records it delivered; not-landed sends nothing and
                                    puts the draft back, so it needs a new card and a new send N (#778)
  fleet outbox copy ID              put a verified draft on the clipboard as rich text: the human pastes and sends it, then
                                    types sent NUMBER in DECIDE. An approval that wasn't used is void
  fleet outbox answer ID sent|not-sent --attempt A
                                    DECIDE relays the human's answer about an unclear delivery. not-sent sends nothing:
                                    the draft needs a new preview and a new send
  fleet outbox switches [--json]    per app: the switch, the adapter, and whether the way out is send or copy
  fleet outbox snooze ID [WHEN]     the human or DECIDE (typed: snooze draft N [WHEN]) puts a draft away until a time, one day
                                    without one; the times are those of a call's snooze (3h, 2d, 17:30, mon 9am, tomorrow).
                                    It leaves every list, which count it. An approval nobody used is void and the card is
                                    gone. A second snooze moves the time. On return DECIDE gets one line that says what is
                                    new in the chat; it needs a new card and a new send N (#1054)
  fleet outbox unsnooze ID          the same draft back now (typed: unsnooze draft N)
  fleet outbox tick                 run by fleet tick: reminders, snoozed drafts whose time came, unclear deliveries, damaged rows, the landed question
                                    for an unverified send and its answer (#778)
  fleet outbox repair-approvals   discard damaged records and revoke affected pending sends
  fleet outbox backups [--json]     the copies kept of the ledger, the approvals and the holds, one from before each change
  fleet outbox restore COPY         DECIDE or the human: show what joining a copy into the live list would change
                                    (--apply is off in this version)
  fleet outbox log [--json]         the append-only log: ids and hashes, never bodies
  fleet outbox config               the resolved config (send on or off, adapter commands)

Config: $FLEET_OUTBOX_CONFIG, else ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/outbox.json:
  {"adapter": {"format": "fleet"|"whosaid", "list": [argv], "stage": [argv, "{id}", "{stage_file}"], "replace": [argv, "{id}"],
               "reconcile": [argv]},
   "send": {"enabled": false, "snapshot": true, "command": [argv, "{id}", "{approval}", "{approval_file}"], "unconfirmed_exit": [3],
            "apps": ["teams"], "not_delivered_exit": []},
   "switches": {"teams": false, "messages": false, "jira": false, "outlook": false, "email": false}, "copy": {"command": [argv, "{body_file}"]},
   "outlook": {"host": "https://outlook.office.com"}, "email": {"account": "", "auth": {"token": "cmd:COMMAND"}}}
  An email (issue #944): "outlook" in send.builtin plus switches.outlook; add with --app outlook --thread ADDRESS[,ADDRESS]
  --topic SUBJECT, stage it (the kit's own Outlook tab, read back), then send N. docs/design/outbox-desk.md, "Email in
  Outlook on the web".
  An email through Gmail (issue #1003): "email" in send.builtin plus switches.email and the email block; add with --app email
  --account ADDRESS --to ADDRESS --topic SUBJECT, then send N. Same page, "Email through Gmail".
  A send needs the app's switch, send.enabled and the app in send.apps (the apps the send command can reach).
  not_delivered_exit: exit codes that mean "nothing was sent" when the last output line is JSON with ok false and sent
  false. With no list, that line must also say result "not_sent" and exit with its own code (whosaid does). Such a
  refusal is recorded as not sent, nothing typed, with its reason (the line's "error", else the stderr tail), and the
  approval gets one retry, unless it is a formatting refusal the same text always gets. copy.command replaces the
  built-in macOS clipboard copy.
  The send command reports a message ID or explicit confirmation. A configured unconfirmed exit leaves the
  draft in delivery-unclear for reconciliation. The approval is spent before invoking the adapter.
  {approval_file} points to the approved snapshot receipt, valid for the duration of the send command; its keys
  and what a custom command must refuse: docs/design/outbox-desk.md, "The send receipt". {stage_file} in
  adapter.stage is the draft's routing, body file and attachment paths for a stager, while the stage command runs.
  No file: no adapter (the ledger alone) and sending off. docs/outbox.example.json sends whosaid drafts, and Teams
  drafts added here by staging them with whosaid drafts stage-file on send N, then send --snapshot (issue #629);
  docs/outbox.whosaid-ledger.example.json sends drafts added here, both through whosaid.
State: $FLEET_STATE/outbox/ (ledger.json, log.jsonl, approvals.jsonl, bodies/<id>.md, and the files of
lib/fleet_outbox_living.py: living.json, parts/<sha256>.md; backups/ of lib/fleet_outbox_backup.py).
Env: FLEET_STATE, FLEET_ROLE (can refuse, never grants), FLEET_NAME,
FLEET_OUTBOX_TIMEOUT (adapter, 120 s).
"""
import argparse
import calendar
import contextlib
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
from itertools import chain
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import tempfile
import unicodedata
from pathlib import Path
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Run as a script, this is fleet_outbox to the modules that look it up (fleet_outbox_surface, fleet_outbox_tab): a second
# copy would raise a Fail this entry point never catches (a traceback) and rebind them to its own globals (#948)
if __name__ == "__main__":
    sys.modules.setdefault("fleet_outbox", sys.modules[__name__])
import fleet_decide_send as desk  # noqa: E402  the card, status and who records a send (issue #503)
import fleet_outbox_living as living  # noqa: E402  merging, reminders, unclear deliveries, switches (issue #492)
import fleet_outbox_channel as channel  # noqa: E402  a Teams channel as the place a draft goes to (issue #1047)
import fleet_outbox_refresh as refresh  # noqa: E402  claims, TTLs, the cheap ref check, events (issue #557)
import fleet_outbox_dispatch as dispatch  # noqa: E402  who re-checks a draft whose facts moved, the stale hold (#557)
import fleet_info_pane_send as ips  # noqa: E402  send N typed in the info pane's view 3 (issue #683)
import fleet_outbox_tab as tabs  # noqa: E402  the agent's own tab: stage there, read back, send there (issue #711)
import fleet_outbox_delivered as delivered  # noqa: E402  did the Teams message land: whosaid drafts delivered (#778)
import fleet_outbox_numbers as numbers  # noqa: E402  the current draft number in what OUTBOX writes (issue #891)
import fleet_outbox_replies as replies  # noqa: E402  a reply since the card stops the send (issue #890)
import fleet_outbox_text as fulltext  # noqa: E402  one draft in full, for the person only (issue #997)
import fleet_outbox_surface as surface  # noqa: E402  the Teams app first, the agent's tab as the fallback (#843)
import fleet_outbox_hand as hand  # noqa: E402  a press by hand, and the hold on a text that may be posted
import fleet_outbox_snooze as snooze  # noqa: E402  a draft put away until a time (issue #1054)
import fleet_outbox_backup as backup  # noqa: E402  copies of the three lists, and joining one back in
import fleet_outbox_lint as lint  # noqa: E402  a bare link in parentheses breaks in a chat app (issue #949)
import fleet_desk_adopt as adoption  # noqa: E402  a desk session the kit lost track of, and its repair (issue #824)
from fleet_caller import (  # noqa: E402,F401  who really started this command, shared with decision answers (#165, #1034)
    PS, GONE, ENV_ROLE, PANE_ID, LSOF, ADOPTED, _ps, _proc_table, _chain, _launch_envs, _env_roles, _is_tmux,
    _tmux_server, _pane_proc, _pane_id, _pid_matches_registration, _live_lanes, _paneless_live, _no_tmux_above,
    _pane_lane, resolve_caller, resolve_caller_lane)

desk.bind(globals())

STATE = os.environ.get("FLEET_STATE") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")
ODIR = os.path.join(STATE, "outbox")
LEDGER = os.path.join(ODIR, "ledger.json")
LOG = os.path.join(ODIR, "log.jsonl")
APPROVALS = os.path.join(ODIR, "approvals.jsonl")
PREVIEW_SEQUENCE = Path(ODIR, "preview-sequence")
DECIDE_TURNS = os.path.join(ODIR, "decide-turns.jsonl")
AUTHORITY_TTL = 2 * 60 * 60
UNCLEAR = "delivery-unclear"
BODIES = os.path.join(ODIR, "bodies")
LOCK = os.path.join(ODIR, ".lock")

STATES = ("drafted", "verified", "staged", "sent", "dropped", "stale")
OPEN = ("drafted", "verified", "staged", "stale")
READY = ("verified", "staged")
# Which states let which verb write: {verb: (states, states while texts wait to be combined)}. Every verb that changes a
# draft goes through check(). An id that was merged away is checked against the draft that holds its text now. Not in here:
# sync, which records what the chat app did, and the verbs that only read.
VERBS = {
    "add": (OPEN, OPEN),
    "recheck": (OPEN, OPEN),
    "drop-ask": (OPEN, OPEN),
    "merge": ((), OPEN),
    "verify": (("drafted", "stale", "verified"), ()),
    "stage": (READY, ()),
    "copy": (READY, ()),
    "preview": (READY, ()),
    "approve": (READY, ()),
    "send": (READY, ()),
    "hand-sent": (READY, ()),
    "hand-begin": (READY, ()),
    "mark-sent": (OPEN + (UNCLEAR,), ()),
    "mark-unsent": (OPEN + ("sent",), ()),
    "drop": (OPEN + (UNCLEAR,), OPEN),
    "answer": ((UNCLEAR,), (UNCLEAR,)),
    "repair-approvals": (OPEN, OPEN),
    "tell": (READY, ()),
    "snooze": (OPEN, OPEN),
}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
SEND_ROLES = {"preview": "decide", "approve": "decide", "send": "outbox", "hand-sent": "outbox",
              "hand-begin": "outbox", "hand-cancel": "outbox", "answer": "decide",
              "jira-body": "outbox", "jira-posted": "outbox",  # issue #724: the two steps of a Jira MCP post
              "jira-check": "outbox"}  # issue #1046: with --probe only


class Fail(Exception):
    code = 1


class Changed(Fail):
    """What the human answered is no longer what is there. Nothing was recorded; DECIDE shows a new card."""
    code = 4


class AdapterFail(Fail):
    """What the adapter printed is in `detail`: it can hold message text, so only a command somebody runs by hand shows it."""

    def __init__(self, text, detail="", rc=None, stderr=""):
        super().__init__(text)
        self.detail = detail
        self.rc, self.stderr = rc, stderr  # what the send failure shows, masked and cut by adapter_why (issue #600)


class Unreadable(Fail):
    """The whole ledger can't be read, not only one row."""


def now():
    return time.time()


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now() if t is None else t))


def parse_iso(s):
    try:
        return calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return None


def age(s):
    t = parse_iso(s)
    if t is None:
        return "?"
    d = max(0, int(now() - t))
    if d < 3600:
        return "%dm" % (d // 60)
    if d < 86400:
        return "%dh" % (d // 3600)
    return "%dd" % (d // 86400)


def config_path():
    import fleet_whosaid_version  # one rule for where outbox.json lives, shared with fleet doctor (issue #599)
    return fleet_whosaid_version.config_path()


def replace_argv(ad):
    """The command that puts an already-staged draft back in its chat: adapter.replace, else for whosaid its stage
    command plus --replace. None: the adapter can't restage."""
    if ad.get("replace") is not None:
        return ad["replace"]
    if ad.get("format", "fleet") == "whosaid" and ad.get("stage"):
        return list(ad["stage"]) + ["--replace"]
    return None


def load_config():
    p = config_path()
    cfg = {}
    if os.path.exists(p):
        try:
            with open(p) as f:
                cfg = json.load(f)
        except (OSError, ValueError, RecursionError) as e:
            raise Fail("outbox config %s: %s" % (p, e))
        if not isinstance(cfg, dict):
            raise Fail("outbox config %s: not a JSON object" % p)
    ad = cfg.get("adapter") or {}
    sd = cfg.get("send") or {}
    if not isinstance(ad, dict) or not isinstance(sd, dict):
        raise Fail("outbox config %s: adapter and send must be objects" % p)
    for k in ("list", "show", "stage", "replace", "reconcile"):
        v = ad.get(k)
        if v is not None and not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)):
            raise Fail("outbox config %s: adapter.%s must be a non-empty argv list of strings" % (p, k))
    if ad.get("format", "fleet") not in ("fleet", "whosaid"):
        raise Fail("outbox config %s: adapter.format must be fleet or whosaid" % p)
    if ad.get("replace") is not None and ad.get("stage") is None:
        raise Fail("outbox config %s: adapter.replace needs adapter.stage" % p)
    close = ad.get("close")
    if close is not None and close is not False and not (
            isinstance(close, list) and close and all(isinstance(x, str) for x in close) and any("{id}" in x for x in close)):
        raise Fail("outbox config %s: adapter.close must be an argv list with {id}, or false" % p)
    for key in ("posted", "arrived"):  # arrived: whosaid drafts arrived, 1.68.0 (#634)
        look = ad.get(key)
        if look is not None and not (isinstance(look, list) and look and all(isinstance(x, str) for x in look)
                                     and all(any(f in x for x in look) for f in ("{thread}", "{since}", "{body_file}"))):
            raise Fail("outbox config %s: adapter.%s must be an argv list with {thread}, {since} and {body_file}"
                       % (p, key))
    # send is on only for a literal true: "true", 1 or "yes" leave it off
    enabled = sd.get("enabled") is True
    cmd = sd.get("command")
    own_only = cmd is None and sd.get("builtin") and sd.get("apps") == []  # only the kit's own sender is used
    if enabled and not own_only and not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
        raise Fail("outbox config %s: send.enabled is true but send.command is not an argv list" % p)
    unc = sd.get("unconfirmed_exit") or []
    if not (isinstance(unc, list) and all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in unc)):
        raise Fail("outbox config %s: send.unconfirmed_exit must be a list of exit codes > 0" % p)
    return {"path": p, "exists": os.path.exists(p), "adapter": {"format": ad.get("format", "fleet"),
            "list": ad.get("list"), "show": living.show_argv(ad), "stage": ad.get("stage"), "replace": replace_argv(ad), "reconcile": ad.get("reconcile"),
            "posted": ad.get("posted"), "arrived": ad.get("arrived"), "close": close,
            "delivered": delivered.read_setting(ad, p)},
            "teams": {"stageTarget": surface.read_target(cfg, p)},
            "send": {"enabled": enabled, "snapshot": sd.get("snapshot") is True,
                     "command": cmd if enabled else None, "unconfirmed_exit": unc,
                     "require_typed_turn": sd.get("require_typed_turn") is True,
                     "recheck_before_card": recheck_mode(sd, p)},
            **living.read_config(cfg, p), **replies.read_config(cfg, p)}


RECHECK_MODES = ("block", "warn", "off")


def recheck_mode(sd, p):
    """send.recheck_before_card (#739): block (the default) holds the send card while a cite moved or can't be read,
    warn shows it with a WARN line per reason, off reads nothing. Anything else is refused, never read as off."""
    mode = sd.get("recheck_before_card", "block")
    if mode not in RECHECK_MODES:
        raise Fail("outbox config %s: send.recheck_before_card must be one of %s" % (p, ", ".join(RECHECK_MODES)))
    return mode


def recheck_before_card(mid):
    """Read every cite of mid again now, with no timer, no backoff and no per-pass ref count (#739). Returns why its
    send card must wait: a cite that moved since the draft was written, one that can't be read (not landed yet, or no
    checker for its kind), a pass that could not run or check it, or a move its owner was not told about yet. A move
    also goes to the dispatcher, as on any pass: the owner is asked to look again and a ready draft turns stale. A draft
    with no claims has nothing to read. An unsourced claim's expiry never holds it (a forced pass never raises one)."""
    try:
        out = refresh.run_check(ids=[mid], force=True, wait=5, whole=True)
    except Fail as e:
        return ["its cites were not read again (%s)" % e]
    held = []
    if mid in out.get("failed", {}):
        held.append("its cites could not be checked (%s)" % out["failed"][mid])
    for row in out.get("recheck", []):
        for mv in row.get("moved", []) if row.get("id") == mid else []:
            if mv.get("reason") != "expired-no-source":
                held.append("claim %s cites %s %s, which %s since the draft was written"
                            % (mv.get("claim"), mv.get("kind"), mv.get("ref"),
                               "had an event" if mv.get("reason") == "event" else "moved"))
    for key, why in sorted(out.get("unknown", {}).get(mid, {}).items()):
        held.append("%s was not read in time (%s)" % (key, why) if str(why).startswith("deferred")
                    else "%s can't be read: it has not landed yet, or no checker reads its kind" % key)
    if mid in out.get("queued", []):
        held.append("its owner has not been asked to look again yet (the re-check is queued; the next pass retries it)")
    return held


# ---- storage ------------------------------------------------------------------------------------------------

def _mkdirs():
    os.makedirs(BODIES, mode=0o700, exist_ok=True)
    try:
        os.chmod(ODIR, 0o700)
    except OSError:
        pass


class Locked:
    def __init__(self, wait=None):
        self.wait = wait  # seconds; None waits as long as it takes

    def __enter__(self):
        _mkdirs()
        self.f = open(LOCK, "a")
        if self.wait is None:
            fcntl.flock(self.f, fcntl.LOCK_EX)
            return self
        due = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= due:
                    self.f.close()
                    raise Fail("the outbox is busy")
                time.sleep(.05)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def load_ledger():
    try:
        with open(LEDGER) as f:
            d = json.load(f)
    except FileNotFoundError:
        return living.Ledger()
    except (OSError, ValueError, RecursionError):
        raise Unreadable("cannot read the outbox ledger")
    if not isinstance(d, dict):
        raise Unreadable("cannot read the outbox ledger")
    d = living.split_damaged(d)
    # A crash can land between the durable spend and the ledger write.
    try:
        approvals, _ = approval_history()
    except Fail:
        approvals = []
    for row in living.unsettled(approvals):
        m = d.get(row.get("id"))
        if m and m.get("state") in OPEN:
            m.update(state=UNCLEAR, approval=row.get("approval"))
    living.finish_not_sent(d, approvals)
    d.inherited = hand.inherited(d, approvals)
    return d


def save_ledger(d):
    hand.preserve(d)
    tmp = LEDGER + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w") as f:
            json.dump({**d, **d.damaged}, f, indent=1, sort_keys=True)
        backup.before(LEDGER, Path(tmp).read_bytes)
        os.replace(tmp, LEDGER)
    except BaseException:  # a stop too
        Path(tmp).unlink(missing_ok=True)
        raise


def append(path, row):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def read_jsonl(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except (ValueError, RecursionError):
                        pass
    except (OSError, UnicodeError):
        pass
    return out


def who():
    return os.environ.get("FLEET_NAME") or "human"


def log(event, m, **kw):
    mid, chat, sha = living.log_names(m)
    row = {"at": iso(), "event": event, "id": mid, "chat": chat, "sha": sha, "by": who()}
    row.update({k: v for k, v in kw.items() if v is not None})
    append(LOG, row)


def body_path(mid):
    return os.path.join(BODIES, mid.replace("/", "_").replace(":", "_") + ".md")


def first_line(mid, m):
    if m.get("line"):
        return living.plain(m["line"]) or ""
    try:
        with open(body_path(mid)) as f:
            for line in f:
                if line.strip():
                    return line.strip()[:80]
    except (OSError, ValueError):  # not UTF-8, or an id no file can have
        pass
    return ""


def check_id(mid):
    if not ID_RE.match(mid or ""):
        raise Fail("bad message id %r (letters, digits, . _ : @ -, up to 128)" % mid)


def get(d, mid):
    living.refuse_damaged(d, mid)
    if mid not in d:
        raise Fail("no message %s in the outbox (fleet outbox ll --all)" % mid)
    return d[mid]


def allowed(m, verb):
    return m["state"] in VERBS[verb][bool(m.get("merge"))]


def check(m, verb):
    snooze.refuse(m, verb)
    if allowed(m, verb):
        return
    if m.get("merge") and m["state"] in OPEN:
        raise Fail("%s: %s holds %d texts that aren't combined yet (fleet outbox merge %s)"
                   % (verb, m["id"], len(m["merge"]["parts"]), m["id"]))
    if m["state"] == UNCLEAR and m.get("merge"):
        raise Fail("%s is %s and other texts wait in it; answer whether it arrived first (%s refused)"
                   % (m["id"], m["state"], verb))
    states = VERBS[verb][0] or VERBS[verb][1]
    raise Fail("%s is %s; %s needs %s" % (m["id"], m["state"], verb, " or ".join(states)))


def read_text(path):
    """The text of a --text-file, - for stdin, with the line ends made \\n."""
    try:
        if path == "-":
            data = sys.stdin.buffer.read()
        else:
            with open(path, "rb") as f:
                data = f.read()
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError:
        raise Fail("the text in %s isn't UTF-8; nothing was written" % ("stdin" if path == "-" else path))
    except OSError as e:
        raise Fail("cannot read %s: %s" % (path, e.strerror))


def message_text(text):
    """The text a message sends: no trailing whitespace or newlines, inner ones kept. A file written with printf "%s\\n"
    ends in a newline, and a message must never end in a blank line (#870)."""
    return text.rstrip()


def set_state(m, st):
    m["state"] = st
    if st not in OPEN:
        m.pop("snooze", None)  # issue #1054: a send, a drop or an unclear end is no snoozed draft any more
    m["updatedAt"] = iso()


# ---- who may approve or send (issue #165) ----------------------------------------------------------------------
# lib/fleet_caller.py reads the caller from its process ancestry and the live roster, never from its own env alone.

def caller_role():
    return os.environ.get("FLEET_ROLE", "")


def pane_check(a, verb, words=None):
    """Issue #683: a command run --from-info-pane passes only as the child of the kit's own info pane, for keys the
    human's own terminal typed there (lib/fleet_info_pane_send.py). Returns the pane id."""
    try:
        return ips.check(getattr(a, "turn", None), words, verb, DECIDE_TURNS)
    except ips.Refused as e:
        if e.code:  # Q989: the info pane shows its red alert for this row, and DECIDE gets one line
            ips.alert(ips.alerts_path(ODIR), e.code, getattr(a, "id", None), "command")
        raise Fail("%s: refused from the info pane: %s" % (verb, e))
    except (OSError, subprocess.SubprocessError):
        raise Fail("%s: could not resolve the info pane caller" % verb)


def require_sender(verb):
    required = SEND_ROLES[verb]
    role = caller_role()
    if role and role != required:
        raise Fail("%s: requires the live %s desk" % (verb, required.upper()))
    try:
        kind, why = resolve_caller()
    except (OSError, subprocess.SubprocessError):
        raise Fail("%s: could not resolve the calling desk" % verb)
    if kind != required:
        raise Fail("%s: requires the live %s desk (%s). %s" % (verb, required.upper(), why, desk_repair(required)))


def desk_repair(role):
    """Issues #824, #895: the refusal names a command that works in the state the desk is in now."""
    name = adoption.decide_name() if role == "decide" else role.upper()
    try:
        return adoption.way_in(name)
    except Exception as e:  # a broken look must not hide the refusal itself
        return "`fleet desks status` shows the desks (%s)" % type(e).__name__


# ---- adapter ------------------------------------------------------------------------------------------------

def adapter_timeout():
    try:
        value = float(os.environ.get("FLEET_OUTBOX_TIMEOUT", "120"))
        # poll() accepts at most a signed 32-bit number of milliseconds.
        if math.isfinite(value) and 0 < value < (2**31 - 1) / 1000:
            return value
    except ValueError:
        pass
    raise Fail("FLEET_OUTBOX_TIMEOUT must be a positive number of seconds below the adapter polling limit")


def run_group(argv, timeout, input=None, keep=False, **kw):
    """subprocess.run in an own process group. However the command ends (by itself, a timeout, Ctrl-C, a stopped tick),
    everything it started ends with it. keep: what a command that worked leaves running may stay. A child that starts its
    own session escapes this."""
    p = subprocess.Popen(argv, stdin=None if input is None else subprocess.PIPE, encoding="utf-8",
                         start_new_session=True, **kw)

    def end_group():
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # nothing is left, or only the ended command itself

    due, worked = time.monotonic() + timeout, False
    try:
        while True:
            try:
                out, err = p.communicate(input, timeout=max(0, min(.25, due - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                input = None  # it is on its way; communicate() takes it only once
                if time.monotonic() >= due:
                    raise
                if p.poll() is not None and not keep:
                    end_group()  # the command is done, and something it left running holds its output open
        worked = p.returncode == 0
    finally:
        if not (keep and worked):
            end_group()
        if p.returncode is None:
            p.kill()
            p.wait()
        for pipe in (p.stdin, p.stdout, p.stderr):
            if pipe and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    pass
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def run_adapter(name, argv, mid=None, approval=None, approval_file=None, ok=(0,), with_rc=False, pass_fds=(), timeout=None,
                stage_file=None, fields=None, env=None):
    what = "adapter command %s (%s)" % (name, argv[0])
    timeout = adapter_timeout() if timeout is None else timeout
    if fields:
        argv = [re.sub(r"\{(%s)\}" % "|".join(fields), lambda x: fields[x.group(1)], a) for a in argv]
    argv = [a.replace("{id}", mid or "").replace("{approval_file}", approval_file or "")
            .replace("{stage_file}", stage_file or "").replace("{approval}", approval or "") for a in argv]
    try:
        p = run_group(argv, timeout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=pass_fds,
                      env=dict(os.environ, **env) if env else None)
    except subprocess.TimeoutExpired:
        raise AdapterFail("%s took more than %g s and was stopped" % (what, timeout))
    except UnicodeDecodeError:
        raise AdapterFail("%s printed something that isn't UTF-8" % what)
    except ValueError:
        raise AdapterFail("%s can't be run: a character in it isn't allowed" % what)
    except OSError as e:
        raise AdapterFail("%s can't be run: %s" % (what, e.strerror))
    if p.returncode not in ok:
        fail = AdapterFail("%s exited %d" % (what, p.returncode), (p.stderr or p.stdout).strip()[:300], p.returncode,
                           p.stderr or "")
        fail.stdout = p.stdout  # a send's refusal receipt (issue #630)
        raise fail
    return (p.returncode, p.stdout, p.stderr) if with_rc else p.stdout


WHOSAID_STATE = {"drafting": "drafted", "verified": "verified", "staged": "staged",
                 "verified, changed since staged": "stale", "stale, edited after verify": "stale",
                 "dropped": "dropped", "merged": "dropped", "superseded": "dropped", "sent": "sent"}


def normalize(fmt, raw):
    """adapter list output -> (messages, compose). fleet format: a list of messages or {messages, compose}. The one place
    where an adapter's values are checked: after it, every field has its type, and a row that can't be used is gone."""
    try:
        data = json.loads(raw or "[]")
    except (ValueError, RecursionError) as e:
        raise Fail("adapter list did not print JSON: %s" % e)
    compose = []
    if isinstance(data, dict):
        compose = [] if data.get("compose") is None else data["compose"]
        data = [] if data.get("messages") is None else data["messages"]
    if not isinstance(compose, list):
        compose = None  # nobody knows what is in the compose boxes, which isn't the same as empty
    if not isinstance(data, list):
        raise Fail("adapter list: expected a JSON list")
    out = []
    for r in data:
        if not isinstance(r, dict):
            continue
        if fmt == "whosaid":
            st = str(r.get("state") or "")
            sm = r.get("sent_message")
            mid = sm.get("mid") if isinstance(sm, dict) else sm
            if isinstance(sm, dict) and receipt_message_id(mid) is None:
                mid = sm.get("message_id")
            owner = r["owner"] if isinstance(r.get("owner"), dict) else {}
            # whosaid's hashes are opaque strings (a sha256 prefix over the draft, claims, pages and mentions)
            m = {"id": r.get("id"), "chat": r.get("to"), "topic": r.get("topic"), "sha": r.get("content_hash"),
                 "stagedSha": r.get("staged_hash"), "stagedAt": r.get("staged_at"), "threadId": r.get("thread_id"),
                 "state": "sent" if st.startswith("sent") or st.startswith("edit") else WHOSAID_STATE.get(st, "drafted"),
                 "messageId": mid,
                 "from": owner.get("lane") or owner.get("sessionId"),
                 "updatedAt": r.get("updated_at"), "replied": r.get("replied_since_staged")}
            if st == "verified, changed since staged":
                m["flag"] = "changed-since-staged"
        else:
            m = {k: r.get(k) for k in ("id", "chat", "topic", "state", "sha", "line", "messageId", "from",
                                       "updatedAt", "replied")}
            if m["state"] not in STATES:
                m["state"] = "drafted"
        m["odd"] = living.odd(dict(m, state=r.get("state")))
        hashed = m["sha"] is not None
        if living.clean_row(m)["id"]:
            m["shaUnreadable"] = hashed and m["sha"] is None
            out.append(m)
    if compose is not None:
        # A row without a usable chat stays, as a box nobody can name: sync_once then clears no box.
        compose = [living.clean_row({k: c.get(k) if isinstance(c, dict) else None for k in ("chat", "sha", "line")})
                   for c in compose]
    return out, compose


# ---- verbs --------------------------------------------------------------------------------------------------

def open_in_chat(d, app, thread, chat, but=None):
    return sorted((x for x in d.values() if x["id"] != but and x.get("state") in OPEN + (UNCLEAR,) and not x.get("orphan")
                   and living.same_chat(x, app, thread, chat)), key=lambda x: x.get("createdAt") or "")


def whosaid_listed_ids():
    """The ids whosaid lists now, under the whosaid adapter format (a collision guard for add, issue #751). An adapter
    that is missing, can't be run or prints something unreadable gives no ids: sync still marks a clash later."""
    try:
        ad = load_config()["adapter"]
        if ad["format"] != "whosaid" or not ad["list"]:
            return set()
        return {r["id"] for r in normalize("whosaid", run_adapter("list", ad["list"]))[0]}
    except Fail:
        return set()


def cmd_add(a):
    a.saved = None  # issue #1104: what OUTBOX has yet to hear about this draft (owed), False when there is nothing
    try:
        return save_draft(a)
    finally:  # also when a log or a closed pipe stops the command after the save
        if a.saved:
            with contextlib.suppress(OSError):
                sys.stdout.flush()  # the OK line first: waking OUTBOX can take a while
            desk.tell_saved(a.id, lambda: heard(a.id, a.saved))
        elif a.saved is False:
            print("OUTBOX: not told again, nothing changed")


TELLING_SECS = 600  # longer than any wait for a parked OUTBOX to come back


def owed(d, mid, changed):
    """Issue #1104: mark a changed draft as not told to OUTBOX yet, in the same write as the draft, so a stop or a failed
    tell is made up for by the next save. The mark holds the pid that tells and when: while that one runs, another save
    of the same draft leaves it to it. Returns this save's mark, or False."""
    left = d[mid].get("untold")
    if not changed and (not left or telling(left)):
        return False
    d[mid]["untold"] = "%d-%d-%s" % (os.getpid(), time.time(), uuid.uuid4().hex[:12])
    return d[mid]["untold"]


def telling(mark):
    try:
        pid, at = (int(x) for x in mark.split("-")[:2])
        if not 0 <= time.time() - at < TELLING_SECS:
            return False  # long done: that pid is another process now
        os.kill(pid, 0)
        return True
    except (AttributeError, OSError, OverflowError, ValueError):
        return False


def heard(mid, mark):
    """OUTBOX has the line. A mark that can't be cleared, or a newer one, only means one more line at the next save."""
    with contextlib.suppress(OSError, Fail), Locked(10):
        d = load_ledger()
        if d.get(mid, {}).get("untold") == mark:
            del d[mid]["untold"]
            save_ledger(d)


def save_draft(a):
    check_id(a.id)
    text = raw_sha = None
    if a.text_file:
        text = read_text(a.text_file)
        raw_sha = hashlib.sha256(text.encode()).hexdigest()
        text = message_text(text)
        if not text:  # only whitespace: never store an empty body that verifies OK (#870)
            raise Fail("the text is empty (only whitespace in %s); write the message first" % a.text_file)
    sha = hashlib.sha256(text.encode()).hexdigest() if text is not None else (a.sha or None)
    # a --sha of the file as written (with its final newline) still names this text (#870)
    if a.sha and text is not None and a.sha not in (sha, raw_sha):
        raise Fail("--sha does not match the text's sha256")
    metadata = {}
    if a.app is not None:
        if not re.fullmatch(r"[a-z][a-z0-9-]*", a.app):
            raise Fail("--app needs a lowercase app identifier")
        metadata["app"] = a.app
    if a.thread is not None:
        if not a.thread or a.thread != a.thread.strip() or not a.thread.isprintable():
            raise Fail("--thread needs the exact thread or chat id")
        metadata["threadId"] = a.thread
    if a.member is not None:
        metadata["members"] = check_members(a.member, a.thread)
    target = channel.from_add(a)
    if target is not None:
        metadata["channelTarget"] = target
    mail, why = living.gmail.from_add(a)  # issue #1003
    if why:
        raise Fail("%s; nothing was written" % why)
    if mail:
        metadata.update(email=mail, threadId=living.gmail.key(mail))
    if a.attachment is not None or a.clear_attachments:
        metadata["attachments"] = [os.path.abspath(path) for path in (a.attachment or [])]
        for path in metadata["attachments"]:
            check_attachment(path)
    if a.mention is not None or a.clear_mentions:
        metadata["mentions"] = check_mentions(a.mention or [])
    whosaid_ids = whosaid_listed_ids()
    with Locked():
        d = load_ledger()
        living.refuse_damaged(d, a.id)
        cur = d.get(a.id)
        words = hand.local_text(cur) if mail and cur and text is None else text
        why = living.gmail.add_problem(cur, metadata, a, words, d.get(a.join)) or (
            "an email needs its text with --text-file: the kit has none it can check" if mail and words is None else None)
        if why:
            raise Fail("%s; nothing was written" % why)
        if not cur and a.id in whosaid_ids:
            raise Fail("%s is already a draft in whosaid: a local draft and a whosaid draft can't share one id (the send "
                       "card would be refused). Use a new id for this text, or work on the whosaid draft there; nothing "
                       "was written" % a.id)
        if living.in_merge(cur):
            return living.add_part(d, a, cur, text, sha, metadata)
        if cur and not allowed(cur, "add"):
            raise Fail("%s is already %s; use a new id" % (a.id, cur["state"]))
        channel.check_add(cur, metadata, a)
        new_chat_metadata(cur, metadata, a)
        app, thread = (metadata.get(k, (cur or {}).get(k)) for k in ("app", "threadId"))
        if app == "jira":  # issue #978: the To can name the issue, and then the thread can't name another
            place = {"app": app, "threadId": thread, "chat": a.chat or (cur or {}).get("chat")}
            if living.jira.two_issues(place):
                raise Fail("%s: %s; nothing was written" % (a.id, living.jira.two_issues(place)))
            thread = living.thread_of(place)
        to_channel = metadata.get("channelTarget") or (cur or {}).get("channelTarget")
        if to_channel:  # issue #1047
            thread = channel.key(to_channel)
        has_text = text is not None or (cur and living.local(cur) and os.path.isfile(body_path(a.id)))
        twins = [x["id"] for x in living.twins(d, a.id, app, thread)] if has_text else []
        if text is not None:
            living.check_body_name(d, a.id)
        # the same app and thread: kept apart unless --join names one, which is merged below with no text dropped (#628)
        others = [o for o in open_in_chat(d, app, thread, a.chat, but=a.id) if o["id"] not in twins]
        join = a.join if a.join in twins else None
        if join:
            a.join = None
        elif a.join:
            for m in (cur, d.get(a.join)):
                if m and (m.get("merge") or m.get("mergedFrom")):
                    raise Fail("--join: %s holds merged texts; give both drafts the same --app and --thread" % m["id"])
            if a.join not in [o["id"] for o in others if o["state"] in OPEN]:
                raise Fail("--join %s: not an open draft in chat %s" % (a.join, a.chat))
            if not living.local(d[a.join]):
                raise Fail("--join %s: the chat app owns that draft and would keep it; change its text there, or add this one "
                           "with --separate" % a.join)
        elif others and not a.separate and not cur:
            o = others[0]
            if o["state"] == UNCLEAR:
                print("ASK chat %s has delivery unclear for %s: reconcile it or keep the new draft separate "
                      "(--separate); nothing was written" % (a.chat, o["id"]))
                return 3
            if not living.local(o):
                print("ASK chat %s already holds open draft %s (%s), which the chat app owns: ask the human whether this text "
                      "goes into that draft in the app or stays separate (--separate); nothing was written"
                      % (a.chat, o["id"], o["state"]))
                return 3
            print("ASK chat %s already holds open draft %s (%s, %s, %s): ask the human whether this one joins it "
                  "(--join %s) or stays separate (--separate); nothing was written. %s: only drafts with the same --app and "
                  "--thread and a text here keep both texts when joined"
                  % (a.chat, o["id"], o["state"], o.get("topic") or "no topic", age(o.get("createdAt")), o["id"],
                     "Both have the same thread id" if thread and living.thread_of(o) == thread else
                     "It isn't certain that both go to the same place"))
            return 3
        lost = text is not None and not os.path.isfile(body_path(a.id))
        if text is not None:
            living.write_private(body_path(a.id), text.encode())
        if cur:
            living.touch(cur, a.from_ or who())
            dispatch.rechecked(cur, a.from_ or who(), "updated")
            before = living.facts(cur)
            cur.pop("chatFrom", None)
            cur.update(chat=a.chat, topic=a.topic or cur.get("topic"), sha=sha or cur.get("sha"), **metadata)
            changed = living.facts(cur) != before
            if changed:
                living.void(cur)
            m, ev = cur, "update"
        else:
            m = {"id": a.id, "chat": a.chat, "topic": a.topic, "sha": sha, "from": a.from_ or who(),
                 "createdAt": iso(), "updatedAt": iso(), "state": "drafted", **metadata}
            d[a.id] = m
            ev, changed = "add", True
        changed = living.new_bytes(m, m.get("attachments")) or bool(changed or lost or join or a.join)
        if a.join:
            old = d[a.join]
            set_state(old, "dropped")
            old["droppedReason"] = "joined into %s" % a.id
            log("drop", old, reason=old["droppedReason"])
        host = living.fold(d, m, join, new=ev == "add") if join else None
        mark = owed(d, a.id, changed)
        save_ledger(d)
        a.saved = mark
        log(ev, m)
        if host:
            for mid in (a.id, join):
                if mid != host["id"]:
                    living.say_merged(mid, host)
            return 0
        living.kept_apart(d, m)
    print("OK %s %s (chat %s, sha %s)" % (a.id, m["state"], m["chat"], (m.get("sha") or "-")[:12]))
    if text is None and hides(ll_viewer(), m.get("from")):
        return 0  # issue #999: the warnings quote a text this lane neither wrote nor may read
    warn_unlisted_mentions(m)
    for why in lint_problems(m):
        print("WARN %s: %s; verify refuses it until then" % (m["id"], why))
    return 0


def check_members(raw, thread):
    """Issue #948: the members of a chat that doesn't exist yet, in the order given, each once (case aside)."""
    if thread is not None:
        raise Fail("--member is for a chat that doesn't exist yet; a draft with --thread goes to that chat")
    out, seen = [], set()
    for who in raw:
        # whosaid (1.77.0) reads a name with runs of spaces as one space, so its echo would never match it (#948)
        if not who or who != " ".join(who.split()) or not who.isprintable() or len(who) > 200:
            raise Fail("--member needs the exact id of one member, as the chat app lists it, with single spaces")
        if who.casefold() not in seen:
            seen.add(who.casefold())
            out.append(who)
    if len(out) > 50:
        raise Fail("--member: at most 50 members")
    return out


def new_chat_metadata(cur, metadata, a):
    """A draft names its members or its thread. A thread the kit found by its members (chatFound) goes with them."""
    if not cur:
        if "members" in metadata and (metadata.get("app") or "") != "teams":
            raise Fail("--member is only for --app teams")
        return
    if "members" in metadata:
        if (metadata.get("app") or cur.get("app")) != "teams":
            raise Fail("--member is only for --app teams")
        if cur.get("threadId") and cur.get("threadId") != cur.get("chatFound"):
            raise Fail("--member: %s goes to thread %s; a draft names its members or its thread" % (a.id, cur["threadId"]))
        if replies.member_set(metadata["members"]) != replies.member_set(cur.get("members") or []):
            cur.pop("threadId", None)
            cur.pop("chatFound", None)
    elif "threadId" in metadata and cur.get("members"):
        raise Fail("--thread: %s names its members, so it goes to a chat with exactly them" % a.id)


def check_mentions(raw):
    """--mention names, in order (#731): one line each, no leading @, no repeats. The stager picks each one from the
    chat app's @ list, so the name is the full name that list shows."""
    names = []
    for value in raw:
        name = " ".join((value or "").split())
        if not name or not name.isprintable() or len(name) > 200:
            raise Fail("--mention needs a person's full name on one line")
        if name.startswith("@"):
            raise Fail("--mention takes the name without the @ (--mention %s)" % shlex.quote(name[1:]))
        if name in names:
            raise Fail("--mention %s is given twice" % shlex.quote(name))
        if "=accountid:" in name and not living.jira.parse_mention(name):  # issue #945, a Jira draft's form
            raise Fail("--mention %s: a Jira mention is \"Full Name=accountid:ID\", the id only letters, digits, "
                       "and : _ - (at most 128)" % shlex.quote(name))
        names.append(name)
    return names


AT_NAME = re.compile(r"(?<![\w@./:+-])@([A-Za-z][\w'-]*)")
CODE_SPAN = re.compile(r"```.*?```|`[^`\n]*`", re.S)


def unlisted_mentions(text, mentions):
    """The @Name words in text (outside code) that no mention covers: by its first name, or a one-word mention. The
    stager refuses those, since they would paste as plain text and ping nobody (#731)."""
    first = {n.split()[0].lower() for n in mentions or [] if n.split()}
    out = []
    for hit in AT_NAME.finditer(CODE_SPAN.sub(" ", text or "")):
        word = "@" + hit.group(1)
        if hit.group(1).lower() not in first and word not in out:
            out.append(word)
    return out


def warn_unlisted_mentions(m):
    if m.get("app") == "jira":
        return warn_jira_mentions(m)
    if m.get("app") not in (None, "teams") or not living.local(m) or not os.path.isfile(body_path(m["id"])):
        return
    try:
        text = Path(body_path(m["id"])).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return
    for word in unlisted_mentions(text, m.get("mentions")):
        print("WARN %s: the text has %s but no --mention covers it, so a Teams stage refuses it (it would paste as "
              "plain text and ping nobody). Add it again with --mention \"Full Name\" (every name, in order), or "
              "put it in backticks if it isn't a person" % (m["id"], word))


def warn_jira_mentions(m):
    """Issue #945: say at add what the Jira sender would refuse at send, so the text or the mentions get fixed first."""
    if not living.local(m) or not os.path.isfile(body_path(m["id"])):
        return
    try:
        text = Path(body_path(m["id"])).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return
    code = living.jira.mention_problem(text, m.get("mentions"))
    if code:
        print("WARN %s: %s, so the Jira sender refuses it. Give every person as --mention \"Full Name=accountid:ID\" "
              "and @First in the text (outside code), or put a non-person @word in backticks"
              % (m["id"], living.jira.REASONS[code]))


def _transition(a, verb, to, seen=None, unset=(), **extra):
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        if seen:
            seen(m)
        if verb == "verify":
            hand.check_combination(d, m, verb)
        if to == "dropped" and snapshot_active(m):
            raise Fail("%s is being sent; wait for delivery confirmation before dropping it" % a.id)
        check(m, verb)
        if to == "dropped" and m.get("merge") and not a.with_merged:
            raise Fail("%s holds %d texts that aren't combined yet; --with-merged drops all of them"
                       % (a.id, len(m["merge"]["parts"])))
        set_state(m, to)
        if to == "dropped":
            m.pop("composeCleared", None)
        m.update({k: v for k, v in extra.items() if v is not None})
        for k in unset:
            m.pop(k, None)
        save_ledger(d)
        log(to, m, **{k: v for k, v in extra.items() if k in ("reason", "messageId", "stagedTab") and v is not None})
    print("OK %s %s" % (a.id, to))
    return 0


def lint_problems(m):
    """Issue #949: what the draft's own text breaks in its app (fleet_outbox_lint), for a draft whose text is here."""
    if not living.local(m) or not os.path.isfile(body_path(m["id"])):
        return []
    try:
        return lint.problems(m.get("app"), Path(body_path(m["id"])).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return []


def cmd_verify(a):
    with Locked():
        m = get(load_ledger(), a.id)
    held = lint_problems(m)
    if held:
        own_text_only("verify: its text breaks in its app, so nothing was verified", a.id, m.get("from"))  # it quotes the text
        raise Fail("verify: %s; nothing was verified. Add the text again with the fix" % "; ".join(held))
    return _transition(a, "verify", "verified", seen=dispatch.before_verify, verifiedSha=m.get("sha"))


def _already_staged(a, ran=False):
    def seen(m):
        if ran and snooze.until(m):
            raise Fail("%s was snoozed while staging. Text may be in the compose box. Check before continuing." % a.id)
        if m["state"] != "staged" or a.replace:
            return
        if ran:  # another run staged it while this one's adapter ran
            raise Fail("%s was staged by another run while this stage ran; the ledger keeps that stage" % a.id)
        raise Fail("%s is already staged (sha %s, at %s); nothing was run. fleet outbox stage %s --replace opens "
                   "its chat and puts it back" % (a.id, (m.get("stagedSha") or m.get("sha") or "-")[:12],
                                                  m.get("stagedAt") or "?", a.id))
    return seen


def _whosaid_has_it_staged(mid, out):
    return bool(re.search(r"^%s: skip, already staged with this content\b" % re.escape(mid), out or "", re.M))


def _whosaid_staged(mid, out):
    """whosaid's stage CLI exits 0 both when it staged and when it skipped; only "ID: staged in ..." is a stage."""
    if re.search(r"^%s: (staged in |edit staged )" % re.escape(mid), out or "", re.M):
        return
    skip = re.search(r"^%s: skip, (.*)$" % re.escape(mid), out or "", re.M)
    if skip:
        raise Fail("%s was not staged: whosaid skipped it (%s). If whosaid has it staged and the ledger doesn't, run "
                   "fleet outbox sync, then fleet outbox stage %s --replace" % (mid, skip.group(1).strip(), mid))
    raise Fail("%s was not staged: whosaid exited 0 without saying it staged it" % mid)


@contextmanager
def stage_file(m):
    """{stage_file} in adapter.stage (issue #593): what a stager needs to put a draft that lives only in this ledger into
    the app's compose box, since a fixed argv can't carry a list of attachments. The body is the ledger's own file,
    the bytes the send receipt hashes later; attachments are the original files, so the app names each chip after
    the file the receipt names. The file exists only while the command runs."""
    if not living.local(m):
        raise Fail("%s: {stage_file} is for drafts added with fleet outbox add; this one came from the adapter" % m["id"])
    body = body_path(m["id"])
    try:
        digest = hashlib.sha256(Path(body).read_bytes()).hexdigest()
    except OSError:
        raise Fail("%s: cannot read its body to stage it" % m["id"])
    if digest != m.get("sha"):
        raise Fail("%s: its body differs from its ledger hash; refresh and verify it" % m["id"])
    for path in m.get("attachments", []):
        check_attachment(path)
    folder = Path(tempfile.mkdtemp(prefix="stage-", dir=ODIR))
    try:
        path = folder / "stage.json"
        path.write_text(json.dumps({
            "id": m["id"], "app": m.get("app"), "destination": m.get("chat"), "threadId": m.get("threadId"),
            "body_file": os.path.abspath(body), "bodyHash": digest,
            "attachments": [os.path.abspath(p) for p in m.get("attachments", [])],
            "mentions": list(m.get("mentions") or []),
            # issue #948: a chat that doesn't exist yet is staged by its members (whosaid 1.77.0 opens New message to
            # exactly them); a draft with a thread, one whose chat was found by its members included, goes to that thread
            **({"members": list(m["members"])} if m.get("members") and not m.get("threadId") else {}),
            **({"channelTarget": dict(m["channelTarget"])} if m.get("channelTarget") else {})}))
        yield str(path)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _stage_argv(cfg, m):
    """adapter.stage; for a draft send N would stage itself (living.stages_on_send: a Teams draft with a thread kept
    only in this ledger under the whosaid format, which whosaid's store doesn't hold), whosaid's `drafts stage-file
    {stage_file}` instead of a store stage (issue #711). Every other draft keeps adapter.stage."""
    ad = cfg["adapter"]
    argv = ad["stage"]
    if (argv and not any("{stage_file}" in w for w in argv) and living.stages_on_send(cfg, m)):
        return living.stage_file_argv(ad), True
    return argv, False


def _stage_file_staged(mid, out, sha):
    """`whosaid drafts stage-file` prints one JSON line; only staged true for this exact body is a stage."""
    try:
        r = json.loads((out.strip().splitlines() or [""])[-1])
    except ValueError:
        r = None
    if not (isinstance(r, dict) and r.get("staged") is True and r.get("bodyHash") == sha):
        raise Fail("%s was not staged: whosaid did not confirm it staged this exact text" % mid)


def cmd_stage(a):
    """Q793: a draft that is already staged is refused unless --replace, which runs the adapter's replace command; on a
    draft that isn't staged --replace runs the plain stage command, so whosaid keeps its double-send guards. A whosaid
    stage that doesn't print "ID: staged in ..." (a skip prints "ID: skip, why" and exits 0) is not a stage either.
    Issue #767: under --replace, a whosaid skip that says it is already staged (whosaid has it, the ledger doesn't) runs
    the stage once more with --replace.
    Issue #711: the stage goes to one tab, an agent's (--tab, else for a replace the recorded one, else the only agent
    Teams tab; fleet_outbox_tab), recorded as stagedTab. A draft kept in this ledger is staged from a stage file, where
    no double-send guard is lost, so there --replace reaches the stager in every state once the tab is an agent's: it
    clears only that agent's own box, never one the human may be typing in.
    Issue #843: a stage-file stage goes to the Teams app first (fleet_outbox_surface) and falls back to the agent's tab
    only when that chat's app box holds text or the app is down, recorded as stagedSurface (and stagedWhy). A stage-file
    stage with no tab never carries a bare --replace: with nothing to compare, an app box is never cleared."""
    cfg = load_config()
    ad = cfg["adapter"]
    with Locked():
        m = get(load_ledger(), a.id)
    check(m, "stage")  # before the adapter runs, not only before the write
    _already_staged(a)(m)
    if m.get("app") == "outlook":
        return stage_outlook(a, cfg, m)
    argv, derived = _stage_argv(cfg, m)
    name = "stage"
    from_file = bool(argv) and any("{stage_file}" in word for word in argv)
    whosaid = ad["format"] == "whosaid" or tabs.whosaid_drafts(argv)
    in_app = getattr(a, "in_app", False)
    where, _why = surface.plan(cfg, argv, a.tab, in_app)
    if where == "app" and a.replace and not in_app and m.get("stagedSurface") == "tab" and m.get("stagedTab"):
        where = "tab"  # an earlier stage in the agent's tab is replaced where it is
    fell = None
    if where == "app":
        tab, fell = surface.stage_in_app(a.id, m, argv, a.replace, in_app)
        if tab:
            if cfg["send"]["enabled"] and tabs.readback_argv(cfg["send"]["command"] or [], tab):
                readback(a.id, cfg, tab)  # #731: the same read-back as in a tab, of the app's own page
            return _transition(a, "stage", "staged", seen=_already_staged(a, ran=True), stagedSha=m.get("sha"),
                               stagedAt=iso(), stagedTab=tab, stagedSurface="app", unset=("stagedBy", "stagedWhy"))
    recorded = m.get("stagedTab") if a.replace and m.get("stagedSurface") != "app" else None
    tab = (tabs.choose(a.id, a.tab, recorded, auto=bool(argv) and whosaid, open_tab=True)
           if argv or a.tab else None)
    if fell:
        if not tab:
            raise Fail("%s was not staged in the app: %s, and there is no agent Teams tab to fall back to; nothing "
                       "was staged. Open the chat in your own tab (cdp-toolkit new_page) and pass --tab" % (a.id, fell))
        print("%s: not staged in the app: %s; staging in the agent's tab %s instead" % (a.id, fell, tab),
              file=sys.stderr)
    bare = from_file and tabs.whosaid_drafts(argv, ("stage-file",)) and not tab  # #843: never a bare --replace there
    if a.replace and argv and not bare and (m["state"] == "staged" or (from_file and tab)):
        argv, name = (ad["replace"] if not derived and ad["replace"] else tabs.with_replace(argv) if whosaid
                      else None), "replace"
        if not argv:
            raise Fail("%s: --replace needs the adapter's replace command (adapter.replace in %s); nothing was run"
                       % (a.id, cfg["path"]))
    if argv:
        argv = surface.with_siblings_apart(tabs.with_tab(argv, tab, ad["format"], "adapter." + name))  # #848
        if from_file:
            with stage_file(m) as path:
                out = run_adapter(name, argv, mid=a.id, stage_file=path)
        else:
            out = run_adapter(name, argv, mid=a.id)
        if from_file and tabs.whosaid_drafts(argv, ("stage-file",)):
            _stage_file_staged(a.id, out, m.get("sha"))
        elif ad["format"] == "whosaid":
            if a.replace and name == "stage" and _whosaid_has_it_staged(a.id, out):
                # issue #767: whosaid still has it staged though the ledger doesn't (a refused send reopened it), so
                # this is the restage --replace asked for; any other skip keeps whosaid's guards
                out = run_adapter("replace", tabs.with_replace(argv), mid=a.id)
            _whosaid_staged(a.id, out)
        if from_file and tab and cfg["send"]["enabled"] and tabs.readback_argv(cfg["send"]["command"] or [], tab):
            # #731: the stager's own word is that text went in; the read-back checks it is this text, mentions as
            # picked from the @ list included, before the ledger says staged. Only with sending on: it is the check
            # send N makes, and with sending off nothing is pressed from this box
            readback(a.id, cfg, tab)
    if tab:
        surface.forget(a.id)  # the app no longer holds the stage a later --replace-if-box would compare with
    return _transition(a, "stage", "staged", seen=_already_staged(a, ran=bool(argv)), stagedSha=m.get("sha"),
                       stagedAt=iso(), stagedTab=tab, stagedSurface="tab" if tab else None, stagedWhy=fell,
                       unset=("stagedBy",) + (() if tab else ("stagedTab", "stagedSurface"))
                       + (() if fell else ("stagedWhy",)))


def stage_outlook(a, cfg, m):
    """Issue #944: an email draft is staged by the kit itself, in its own Outlook tab (lib/fleet_outlook_web.py), and only
    with the outlook switch on, so with it off nothing touches the browser. The box is read back before the ledger says
    staged. --replace closes the earlier agent tab and stages in a new one."""
    if not cfg["switches"].get("outlook") or "outlook" not in cfg["sendBuiltin"]:
        raise Fail("%s: the outlook switch is off (switches.outlook and send.builtin in %s), so nothing was opened or "
                   "staged; copy it instead (fleet outbox copy %s)" % (a.id, cfg["path"], a.id))
    if a.tab or getattr(a, "in_app", False):
        raise Fail("%s: an Outlook draft is staged in the kit's own new tab; --tab and --in-app are for Teams" % a.id)
    why = living.outlook.refusal(cfg["outlook"], m)
    if why:
        raise Fail("%s was not staged: %s" % (a.id, why))
    if not living.local(m):
        raise Fail("%s was not staged: only a draft added with fleet outbox add can be staged in Outlook" % a.id)
    try:
        text = Path(body_path(a.id)).read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        raise Fail("%s: cannot read its body to stage it" % a.id)
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != m.get("sha"):
        raise Fail("%s: its body differs from its ledger hash; refresh and verify it" % a.id)
    earlier = m.get("stagedTab") if m.get("stagedSurface") == "tab" else None  # never leave an old box with real addresses
    try:
        tab = living.outlook.stage(cfg["outlook"], m, text, earlier)
    except living.outlook.Refused as e:
        raise Fail("%s was not staged: %s" % (a.id, e))
    return _transition(a, "stage", "staged", seen=_already_staged(a, ran=True), stagedSha=m.get("sha"),
                       stagedAt=iso(), stagedTab=tab, stagedSurface="tab", unset=("stagedBy", "stagedWhy"))


def cmd_mark_staged(a):
    """Issue #711: record a stage done by hand (`whosaid drafts stage-file FILE --tab TARGET`) so send N can send it.
    Only for an agent's tab, only for the ledger's own text (--sha), and only after whosaid read that tab's compose box
    back and found exactly that text. Nothing is typed or pressed."""
    cfg = load_config()
    with Locked():
        m = get(load_ledger(), a.id)
    check(m, "stage")
    if a.sha != m.get("sha"):
        raise Fail("%s: --sha %s is not its text (sha %s); nothing was recorded" % (a.id, (a.sha or "-")[:12],
                                                                                    (m.get("sha") or "-")[:12]))
    tab = tabs.need_agent(a.id, a.tab, "record a stage in")
    readback(a.id, cfg, tab)
    return _transition(a, "stage", "staged", stagedSha=m.get("sha"), stagedAt=iso(), stagedTab=tab, stagedBy="hand")


def cmd_drop(a):
    def seen(m):
        if m.get("state") == UNCLEAR:
            hand.not_open({a.id: m}, a.id, "drop")
    rc = _transition(a, "drop", "dropped", seen=seen, droppedReason=a.reason or "dropped", reason=a.reason or "dropped")
    surface.forget(a.id)  # #843: the kept copy of its app stage
    return rc


# Issue #619: a person's word records a send only with proof. The human's own shell is the human; DECIDE relays a typed
# `sent N`, which can be a slip for `send N`, so from DECIDE it records on one post of the human's own in the chat, or on
# `confirm sent N` typed after the kit asked. Words that record a send stay undoable with mark-unsent.
ASK_TTL = 30 * 60
BY_WORD = ("decide", "human", "info-pane")  # sentBy values a person's word wrote; mark-unsent undoes only these


def sent_ask(m, version=None, ageless=False):
    """The open `sent N` question on this draft, or None. It holds only for the card it was asked on. A confirm is taken
    for ASK_TTL; past that the human types sent N again. ageless: the question still holds OUTBOX's send, and `not sent N`
    still withdraws it, however old, so an approval that outlives it can't send what the human may have sent by hand."""
    ask = m.get("sentAsk")
    if not isinstance(ask, dict) or m.get("state") not in OPEN + (UNCLEAR,):
        return None
    t = parse_iso(ask.get("at"))
    if t is None or not ageless and not 0 <= now() - t < ASK_TTL or ask.get("version") != (m.get("sendPreview") or {}).get("version"):
        return None
    return ask if version is None or ask.get("version") == version else None


def asked_label(m):
    """The label of the card a sent N question is about, as the human must type it (3, 3b)."""
    return desk.label(m.get("sendPreview") or {}) or "N"


def cmd_mark_sent(a):
    by = desk.recorder(a)
    proof = "human" if by == "human" else None
    if by in ("decide", "info-pane") and a.confirmed:
        def confirmed(m):
            if not sent_ask(m, a.version):
                raise Fail("mark-sent: no open sent N question for this card, so nothing was recorded; type sent N "
                           "again and answer its question")
        proof = "confirmed"
    elif by in ("decide", "info-pane"):
        # The human said it's out: OUTBOX's send waits from here on, also while the chat is read below.
        with Locked():
            d = load_ledger()
            m = d.get(a.id) or {}
            if (m.get("sendPreview") or {}).get("version") == a.version and allowed(m, "mark-sent"):
                open_ask(m)
                save_ledger(d)
        matched = living.posted_once(load_config(), only=a.id, version=a.version, relook=living.relook(),
                                     deadline=time.monotonic() + living.RELOOK_BOUND)
        with Locked():
            m = get(load_ledger(), a.id)
        if m["state"] == "sent" and m.get("sentProof") == "chat":
            print("OK %s sent (message %s is %s)" % (a.id, m.get("messageId"), "on the issue" if m.get("app") == "jira"
                                                     else "in the chat"))
            return 0
        for kind, mid, what in matched:
            if kind == "WARN":
                print("WARN %s: %s" % (mid, what))
        return ask_sent(a)

    def seen(m):
        desk.as_shown(a.version)(m)
        if proof == "confirmed":
            confirmed(m)
        if m["state"] in OPEN + (UNCLEAR,):
            m["sentPrior"] = m["state"]
        m.pop("sentAsk", None)
    rc = _transition(a, "mark-sent", "sent", seen=seen, messageId=a.message, sentAt=iso(), sentBy=by, sentProof=proof)
    living.close_in_whosaid(a.id, a.message)
    return rc


def open_ask(m):
    """Open the sent N question for the card shown. The caller holds the lock and saves."""
    shown = m["sendPreview"]
    m["sentAsk"] = {"version": shown["version"], "number": shown.get("number"), "at": iso()}


def ask_sent(a):
    """Record the open question and print it. Nothing is recorded as sent, and OUTBOX's send waits while it is open."""
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        desk.as_shown(a.version)(m)
        check(m, "mark-sent")
        shown = m.get("sendPreview") or {}
        # a copy card has no send N, and nor has a draft whose send is spent
        offered = shown.get("way") == "send" and m["state"] in READY
        pasted = desk.copied(m)
        open_ask(m)
        save_ledger(d)
        log("sent-ask", m, number=shown.get("number"))
    n = asked_label(m)
    print("ASK sent %s: %s Type confirm sent %s if %s, or not sent %s if %s%s. Nothing was recorded." % (
        n, "confirm you pasted and sent it yourself." if pasted else "is this message in the chat now?",
        n, "you did" if pasted else "it is", n, "you didn't" if pasted else "it isn't",
        " (send %s sends it)" % n if offered else ""))
    return 3


def cmd_mark_unsent(a):
    by = desk.recorder(a, "mark-unsent")
    reason = (a.reason or "").strip()
    if not reason:
        raise Fail("mark-unsent: --reason is required")
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        check(m, "mark-unsent")
        if m["state"] != "sent":
            if not m.get("sentAsk"):
                raise Fail("%s is %s and has no open sent N question; nothing to undo" % (a.id, m["state"]))
            m.pop("sentAsk")
            if m["state"] != UNCLEAR:
                hand.withdrawn(d, m, by)
            save_ledger(d)
            log("sent-ask-withdrawn", m, reason=reason, by=by)
            print("OK %s: the sent question is withdrawn; it stays %s" % (a.id, m["state"]))
            return 0
        if m.get("sentBy") not in BY_WORD:
            raise Fail("mark-unsent: %s was recorded sent by %s, not on a person's word; nothing was changed"
                       % (a.id, m.get("sentBy") or "an unknown recorder"))
        prior = m.get("sentPrior")
        if prior not in OPEN + (UNCLEAR,):  # recorded before #619 kept it
            prior = (("staged" if m.get("stagedSha") and m.get("stagedSha") == m.get("sha") else "verified")
                     if m.get("verifiedSha") and m.get("verifiedSha") == m.get("sha") else "drafted")
        was = {k: m.pop(k) for k in ("sentAt", "sentBy", "sentProof", "messageId", "sentPrior") if k in m}
        said, rows = hand.word(d, m), None
        try:
            rows = read_send_approvals(a.id)
            approved = any(r.get("id") == a.id for r in rows)
        except Fail:
            approved = True
        # His last word counts. A send from here that he had called sent is settled as not sent now, as his answer on the
        # unclear card would: left unclear, the next tick put the older `sent` back.
        pressed, settled, doubt = prior == UNCLEAR or rows is None or bool(living.unsettled(rows, a.id)), False, None
        if pressed:
            set_state(m, UNCLEAR)
            before = json.loads(json.dumps(m))
            try:
                if rows is None:
                    raise Fail("%s is damaged, so the kit can't tell what was sent" % APPROVALS)
                hand.answer_check(d, m)
                hand.answered(d, m, by)
                hand.written(d, m)
                living.not_sent(d, m, by)
                settled, prior = True, m["state"]
            except (Fail, OSError) as e:
                doubt, prior = str(e), UNCLEAR
                m.clear()
                m.update(before)
                m["answerUndone"] = {"attempt": m.get("approval"), "at": iso()}
        else:
            set_state(m, prior)
        if approved and not settled:
            # An earlier send N doesn't carry over the undo: a new send revision voids it, so OUTBOX sends nothing
            # until the human sees a new card and types a new send N.
            living.new_revision(m)
        m.setdefault("unsent", []).append({"at": iso(), "by": by, "reason": reason[:200], "sentBy": was.get("sentBy"),
                                           "sentAt": was.get("sentAt")})
        if not pressed:
            try:
                hand.withdrawn(d, m, by, recorded=True)
                hand.written(d, m)
            except (Fail, OSError) as e:
                doubt = str(e)
        hand.keep_word(m, said)  # the ledger holds the text while the record doesn't have his word
        save_ledger(d)
        log("unsent", m, reason=reason, by=by, was=was.get("sentBy"))
    print("OK %s %s (the send recorded on %s's word is undone%s)" % (
        a.id, prior, was.get("sentBy"), "; " + living.OTHER_TRY if settled and m["state"] == UNCLEAR else
        "; the earlier approval is void, so it needs a new card and send N" if approved else ""))
    if doubt:
        print("WARN %s: the not sent couldn't be recorded in full, so its text stays held for every draft: %s. %s"
              % (a.id, doubt, "DECIDE asks once more whether it arrived" if pressed else
                 "Once that is fixed, type not sent again"))
    adapter = load_config()["adapter"]
    if adapter["format"] == "whosaid" and m.get("source") == "adapter":
        # whosaid closed its copy when the send was recorded, unless that close failed; ask it which.
        try:
            row = json.loads(run_adapter("show", living.show_argv(adapter), mid=a.id))
            closed = isinstance(row, dict) and row.get("state") == "sent"
        except (ValueError, RecursionError, TypeError, Fail):
            closed = True  # can't tell: copying by hand is the safe way
        with Locked():
            d = load_ledger()
            if d.get(a.id) and d[a.id]["state"] in OPEN:
                d[a.id]["whosaidClosed"] = closed
                save_ledger(d)
        if closed:
            print("WARN %s: whosaid still lists it sent and nothing reopens it there, so it can't be sent from here: its "
                  "card says copy it (fleet outbox copy %s), paste it, then type sent NUMBER" % (a.id, a.id))
    return 0


def flags(m, d):
    out = []
    if m.get("orphan"):
        out.append("orphan-compose")
    if m.get("state") in OPEN and open_in_chat(d, living.app_of(m), living.thread_of(m), m.get("chat"), but=m["id"]):
        out.append("dup-chat")
    if m.get("state") == "staged" and m.get("stagedSha") and m.get("sha") and m["stagedSha"] != m["sha"]:
        out.append("changed-since-staged")
    if living.plain(m.get("flag")):
        out.append(living.plain(m["flag"]))
    if m.get("replied") and m.get("state") in OPEN:
        out.append("replied-since-staged")
    return sorted(set(out + living.flags(m) + delivered.flags(m)))


def rows(d, everything=False):
    rs = [m for m in d.values() if everything or m.get("state") in OPEN + (UNCLEAR,)]
    return sorted(rs, key=lambda m: (m.get("chat") or "", m.get("createdAt") or m.get("updatedAt") or ""))


# issue #777: what a lane sees of each draft in `ll --json`. An allowlist, so a field added to the ledger later stays
# hidden from lanes until it is listed here. `line` and `text` are filled only on the drafts the lane owns.
LANE_FIELDS = ("id", "state", "app", "chat", "topic", "createdAt", "updatedAt", "stagedAt", "sentAt", "messageId")


def ll_viewer():
    """Who reads a draft (`ll`, and every verb that prints its text, #999): (None, None) for DECIDE, OUTBOX and the
    human's own shell, which see whole rows; ("lane", NAME or None) for any other caller. NAME comes from the roster lane above the caller, never from
    FLEET_NAME. A FLEET_ROLE other than decide or outbox in the env, or a caller that can't be resolved, is a lane."""
    role = caller_role()
    try:
        kind, _, name = resolve_caller_lane()
    except (OSError, subprocess.SubprocessError):
        return "lane", None
    if kind in ("decide", "outbox", "human") and (not role or role.lower() == kind):
        return None, None
    return "lane", name if kind == "lane" else None


def lane_row(m, x, viewer):
    """One draft as a lane sees it: the allowlist, its owner, and its text only if the lane owns it."""
    row = {k: m.get(k) for k in LANE_FIELDS}
    owner = m.get("from")
    mine = bool(viewer) and owner == viewer
    row.update(owner=owner, age=x["age"], flags=x["flags"], mine=mine, line=x["line"] if mine else "", text=None,
               rec=x.get("rec", ""), snoozedUntil=x.get("snoozedUntil"), held=bool(x.get("held")))
    if mine and living.local(m):
        try:
            with open(body_path(m["id"]), encoding="utf-8") as f:
                row["text"] = f.read()
        except (OSError, ValueError):
            pass
    return row


def hides(viewer, *owners):
    """The viewer is a lane, and a draft (or a text merged into one) belongs to someone else (issue #999)."""
    kind, name = viewer
    return kind == "lane" and not (name and all(owner == name for owner in owners))


def detail_owner(a):
    """Whose draft the verb ran on, or None: no one draft (sync), or one that can't be read."""
    try:
        return load_ledger()[a.id].get("from")
    except (AttributeError, KeyError, Fail):
        return None


def own_text_only(verb, mid, *owners):
    if hides(ll_viewer(), *owners):
        raise Fail("%s: %s holds text of another lane's draft, and a lane reads only its own; fleet outbox show %s gives "
                   "what it may see. OUTBOX, DECIDE and the human read it in full" % (verb, mid, mid))


# issue #952: one line per draft saying what comes next, for `ll` and its --json. Derived from the status entry
# (fleet_decide_send.describe) and the ll flags, never written by anyone. Text only: a send is still the human's typed
# send N in DECIDE, and the table prints in OUTBOX's pane, so a send word is only ever named with DECIDE (#590).
RESTAGE = (("changed-since-staged", "hold: changed since staged; stage it again"),
           ("dup-chat", "hold: another draft is open in this chat"),
           ("replied-since-staged", "hold: a reply came in since staging; its owner re-checks it"))
DAMAGED_REC = "hold: damaged row; fleet outbox show ID says where"


def posted_copies(m):
    """N >= 2 when whosaid said this sent draft is there N times, else None. The flag goes with that very send."""
    n = m.get("copiesPosted")
    return n if type(n) is int and n > 1 and m.get("state") == "sent" and m.get("flag") == "posted %d copies" % n else None


def where(m):
    return "channel" if m.get("channelTarget") else "chat"


def rec_line(m, entry, fl):
    st = m.get("state")
    if posted_copies(m):  # a plain "sent" would hide a double post
        return "sent %d times: delete the extra copies" % posted_copies(m)
    if st == "sent":
        return "none: sent"
    if st == "dropped":
        return "none: dropped"
    if not entry:
        return "none: nothing to send"
    es = entry.get("state")
    n = desk.tag(entry)  # what the human types: 3, or 3b for a later version (#950)
    if es == "unreadable":
        return "hold: can't be read; fleet outbox show ID"
    if es == "sending":
        return "wait: sending now"
    if es == "unclear":
        return "hold: delivery unclear; check the chat, then sent N or not sent N in DECIDE"
    if entry.get("held"):  # before the snooze and the approval: neither answers whether it was posted
        return desk.held_line(entry)
    if entry.get("blocked"):
        return desk.blocked_line(entry)
    if es == "snoozed":
        return "wait: snoozed until %s" % snooze.local(entry["snoozedUntil"])
    if es == desk.COMBINE:
        return "hold: texts waiting to be combined"
    if st == "stale":
        return "hold: stale; its owner re-checks it"
    if es == "not verified":
        return "hold: not verified yet"
    for flag, text in RESTAGE:
        if flag in fl:
            return text
    if es == "copy":
        return "copy: the human pastes it, then sent %s in DECIDE" % n if n else "copy: waits on DECIDE's card"
    if es == "approved":
        return "wait: approved; OUTBOX sends it"
    if es == "expired":
        return "ready: approval expired; the human's send %s in DECIDE again" % n if n else "hold: approval expired"
    if es == desk.OLD:
        return "hold: old approval; waits on a new card in DECIDE"
    if entry.get("stopped"):
        return "hold: not sent, %s; it needs a new card" % entry["stopped"]
    if n and entry.get("stale"):  # the text, a file or the way it goes out changed after it
        return "hold: its card is out of date; needs a new card"
    if n and entry.get("unread"):  # issue #1047: approve refuses this card
        return "hold: chat not read; needs a new card"
    if n:
        return "ready: the human's send %s in DECIDE" % n
    return "hold: waits on DECIDE's card number"


def add_recs(rs, more, d):
    """Put `rec` and `number` on each listed row. `number` is what the human types after send or sent ("3", "3b"), None
    when no card is live or the text may already be posted; lane_row leaves it out. `held`: it may be, so it stays in the
    list while snoozed. Reads only: approvals and outbox.json are loaded once; one that can't
    be read blocks nothing here, it only makes the recs say less, as `fleet outbox status` does.
    Returns the ids of the drafts a hold keeps from going out."""
    stopped, trouble = set(), desk.NO_HOLDS
    try:
        approvals, damaged = approval_history()
        blocked = {owner for _, owner in damaged}
    except (Fail, RecursionError):
        approvals, blocked = [], {None}
    try:
        cfg = load_config()
    except (Fail, RecursionError, OSError, ValueError):
        cfg = None
    last = {(row["id"], row.get("version")): row for row in approvals}
    try:
        holds = [] if None in blocked else hand.listed({m["id"]: m for m in rs}, approvals)
        stops = {} if None in blocked else hand.blocked(d, approvals)  # the whole ledger: a joined draft is a dropped one
    except Fail:
        holds, stops = None, {}
    except Exception:  # a damaged row; every verb stops on it too
        holds, stops, trouble = None, {}, desk.DAMAGED_ROW
    for m, x in zip(rs, more):
        x["snoozedUntil"] = snooze.until(m)
        try:
            entry = desk.describe(m["id"], m, approvals, blocked, cfg)
        except Exception:  # whatever is wrong with this draft, the others still get their rec
            entry = {"state": "unreadable"}
        if entry:
            desk.put_holds([entry], [h for h in holds or [] if h["id"] == m["id"]] if entry.get("id") else [])
            if entry.get("id"):
                desk.put_blocked([entry], stops)
        waits = entry and entry.get("blocked")
        lacks = bool(entry and entry.get("lacks"))  # its card says less than the human did: no send takes its number
        x["held"] = bool(entry and entry.get("held") or waits and waits["asks"]) and m.get("state") in OPEN
        x["rec"] = rec_line(m, entry, x.get("flags") or [])
        if holds is None and m.get("state") in OPEN:  # nothing goes out until the file is right again
            x["rec"] = trouble
        if m.get("state") in OPEN and (x["held"] or waits or lacks or holds is None):
            stopped.add(m["id"])
        try:
            known = None not in blocked and m["id"] not in blocked  # can't tell whether its send was used: no number
            free = known and holds is not None and not x["held"] and not waits and not lacks
            x["number"] = numbers.current_label(m, numbers.last_of(m["id"], m, last)) if free else None
        except Exception:
            x["number"] = None
    return stopped


def cmd_ll(a):
    kind, viewer = ll_viewer()
    if a.json:
        if kind == "lane":
            # read-only: no lock (the ledger is replaced whole, so a read sees one version) and no snapshot cleanup
            d = load_ledger()
            rs = rows(d, a.all)
            more = [living.listed(m, d) for m in rs]
            add_recs(rs, more, d)
            print(json.dumps([lane_row(m, x, viewer) for m, x in zip(rs, more)]
                             + [{"id": mid, "state": "damaged", "flags": ["damaged"], "mine": False, "line": "",
                                 "text": None, "rec": DAMAGED_REC} for mid in sorted(d.damaged)], indent=1))
            return 0
    if a.read_only or kind == "lane":  # no lock and no cleanup: the fleet UI hub polls this, and a lane only reads
        d = load_ledger()
    else:
        with Locked():
            clean_snapshots()
            d = load_ledger()
    rs = rows(d, a.all)
    more = [living.listed(m, d) for m in rs]
    add_recs(rs, more, d)
    for m, x in zip(rs, more):
        if hides((kind, viewer), m.get("from")):
            x["line"] = ""
    if a.json:
        print(json.dumps([dict(m, **x) for m, x in zip(rs, more)]
                         + [{"id": mid, "chat": None, "state": "damaged", "flags": ["damaged"], "line": "", "age": "?",
                             "rec": DAMAGED_REC} for mid in sorted(d.damaged)], indent=1))
        return 0
    away = [] if a.all else [m for m, x in zip(rs, more) if x["snoozedUntil"] and not x["held"]]  # issue #1054: only counted
    shown = [(m, x) for m, x in zip(rs, more) if a.all or x["held"] or not x["snoozedUntil"]]
    aside = ", %d snoozed (fleet outbox ll --all lists them)" % len(away) if away else ""
    if not shown and not d.damaged:
        print("outbox: nothing unsent" + aside if not a.all else "outbox: empty")
        return 0
    row = "%-22s %-20s %-9s %5s  %-24s %-44s %s"
    print(row % ("ID", "CHAT", "STATE", "AGE", "FLAGS", "REC", "TEXT"))
    cell = living.cell
    for m, x in shown:
        print(row % (cell(m["id"], 22), cell(m.get("chat"), 20) or "?", m["state"], x["age"],
                     cell(",".join(x["flags"])) or "-", cell(x["rec"], 70 if x["held"] else 44), cell(x["line"], 60)))
    for mid in sorted(d.damaged):
        print(row % (cell(mid, 22), "?", "damaged", "?", "damaged", cell(DAMAGED_REC, 44), "set aside"))
    # issue #590: this prints in OUTBOX's pane, so it names no word for the human to type here
    print("%d unsent; each is approved or dropped in DECIDE, on its card%s"
          % (sum(1 for m, _ in shown if m["state"] in OPEN), aside))
    if d.damaged:
        print("%d damaged: the ledger row can't be read, so it can't be sent or changed" % len(d.damaged))
    return 0


def cmd_show(a):
    viewer = ll_viewer()
    if viewer[0] == "lane":
        d = load_ledger()
        m = get(d, a.id)
        if hides(viewer, m.get("from")):  # issue #999: the short row of `ll --json`, whatever was asked; writes nothing
            if a.body or a.version:
                own_text_only("show", a.id, m.get("from"))
            x = living.listed(m, d)
            add_recs([m], [x], d)
            return print_row(lane_row(m, x, viewer[1]), a.json)
    if a.body:
        if not a.version:
            raise Fail("show --body requires the preview --version")
        with checked_payload(a.id, load_config(), "show") as (_, m, (binding, text, _, fingerprint)):
            shown = m.get("sendPreview") or {}
            if shown.get("version") != a.version:
                raise Fail("show: preview version changed; get the current preview in DECIDE")
            if m["state"] in ("sent", UNCLEAR):
                spent = any(row.get("used") is True and row["id"] == a.id and row.get("approval") == m.get("approval")
                            and row.get("version") == a.version and row.get("bodyHash") == binding["bodyHash"]
                            for row in read_send_approvals(a.id))
                if not spent:
                    raise Fail("show: cannot verify the body of this spent version")
            elif shown.get("fingerprint") != fingerprint:
                raise Fail("show: draft changed; get the current preview in DECIDE")
        if sys.stdout.isatty():
            text = "".join(ascii(char)[1:-1] if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp")
                           and char != "\n" else char for char in text)
        sys.stdout.buffer.write(text.encode("utf-8"))
        return 0
    if a.version:
        raise Fail("show --version requires --body")
    with Locked():
        clean_snapshots()
        d = load_ledger()
    m = get(d, a.id)
    ap = [x for x in read_jsonl(APPROVALS) if isinstance(x, dict) and x.get("id") == a.id]
    out = dict(m, flags=flags(m, d), line=first_line(a.id, m), approvals=ap)
    if m.get("app") == "teams" and m["state"] in OPEN:
        try:  # issue #843: where the next stage of this draft goes, and why
            out["nextStage"] = surface.next_stage(load_config(), m)
        except Fail as e:
            out["nextStage"] = {"surface": "unknown", "why": str(e)}
    return print_row(out, a.json)


def print_row(row, as_json):
    if as_json:
        print(json.dumps(row, indent=1))
    else:
        for k in sorted(row):
            print("%-14s %s" % (k, row[k]))
    return 0


def cmd_sync(a):
    cfg = load_config()
    ad = cfg["adapter"]
    if not ad["list"] and not ad["posted"] and not ad["arrived"]:
        print("outbox sync: no adapter.list in %s; the ledger is the whole list" % cfg["path"])
        return 0
    changes, msgs = sync_once(cfg) if ad["list"] else ([], [])
    changes += living.posted_once(cfg)
    if a.json:
        print(json.dumps({"changes": [{"kind": k, "id": i, "what": w} for k, i, w in changes]}, indent=1))
    else:
        for k, i, w in changes:
            print("%-6s %s %s" % (k, i, w))
        print("OK outbox sync: %d change(s), %d adapter message(s)" % (len(changes), len(msgs)))
    return 0


def sync_once(cfg, timeout=None, wait=None):
    ad = cfg["adapter"]
    if ad["reconcile"]:
        run_adapter("reconcile", ad["reconcile"], timeout=timeout)
    msgs, compose = normalize(ad["format"], run_adapter("list", ad["list"], timeout=timeout))
    changes = []
    with Locked(wait):
        d = load_ledger()
        whosaid = ad["format"] == "whosaid"
        if whosaid:
            adapter_ids = {r["id"] for r in msgs}
            for mid, m in d.items():
                if mid not in adapter_ids and m.pop("whosaidCollision", None):
                    m["sendRevision"] = uuid.uuid4().hex
        # Consider the entire list and prior claims before applying adapter rows.
        drafts_by_message = {}
        for draft_id, row in chain(d.items(), ((row["id"], row) for row in msgs)):
            message_id = receipt_message_id(row.get("messageId"))
            if message_id is not None:
                drafts_by_message.setdefault(message_id, set()).add(draft_id)
        for r in msgs:
            if r["id"] in d.damaged:
                continue
            m = d.get(r["id"])
            if whosaid and m and m.get("source") != "adapter" and not m.get("whosaidCollision"):
                m.update(whosaidCollision=True, sendRevision=uuid.uuid4().hex)
            if m and r["state"] == "sent" and (
                    m["state"] == UNCLEAR or (m["state"] == "dropped" and m.get("approval")) or m.get("notSent")):
                message_id = receipt_message_id(r.get("messageId"))
                # whosaid also lists an unconfirmed press as sent, without a message ID.
                if whosaid and (m.get("whosaidCollision") or message_id is None):
                    continue
                if message_id is not None and len(drafts_by_message[message_id]) > 1:
                    continue
            if m and living.sync_skips(d, m, r, changes):
                continue
            if m and r["state"] != "sent" and (
                    m["state"] in (UNCLEAR, "sent") or (m["state"] == "dropped" and m.get("droppedReason"))):
                continue
            if m and r["state"] != "sent" and "whosaidClosed" in m:
                m.pop("whosaidClosed")  # whosaid holds it open again, so it can send it
            if not m:
                m = {"id": r["id"], "createdAt": r.get("updatedAt") or iso(), "state": r["state"], "source": "adapter"}
                d[r["id"]] = m
                changes.append(("new", m["id"], r["state"]))
                log("sync-new", dict(m, sha=r.get("sha")), state=r["state"])
            elif dispatch.holds(m, r["state"]):
                changes.append(("held", m["id"], "stale until verified again (refresh %s)" % m["refresh"]["id"]))
            elif r["state"] == "sent" and m.get("unsent") and m["state"] in OPEN:
                m["whosaidClosed"] = whosaid  # #619: whosaid can't send what it lists sent; the card says copy
                changes.append(("held", m["id"], "the chat app lists it sent; a person said it wasn't (mark-unsent)"))
            elif m["state"] != r["state"] and m["state"] != "sent":
                changes.append(("state", m["id"], "%s -> %s" % (m["state"], r["state"])))
                valid = receipt_message_id(r.get("messageId")) is not None  # anything else could be message text
                log("sync-" + r["state"], m, was=m["state"], messageId=r["messageId"] if valid else None)
                set_state(m, r["state"])
                if r["state"] == "sent":
                    m.setdefault("sentAt", iso())
                    m.setdefault("sentBy", "reconciled")
            thread_changed = whosaid and r.get("threadId") != m.get("threadId")
            # A text hash nobody can read may stand for another text, so it voids an approval like a changed one.
            if (thread_changed or r["shaUnreadable"]
                    or any(r.get(k) is not None and r[k] != m.get(k) for k in ("chat", "sha", "threadId"))):
                m["sendRevision"] = uuid.uuid4().hex
            if thread_changed:
                m["threadId"] = r.get("threadId")
            if r.get("chat") is not None and r["chat"] != m.get("chat"):
                m["chatFrom"] = "adapter"  # its own words, so they stay out of the log
            if r["state"] == "sent":
                m.pop("droppedReason", None)
            for k in ("chat", "topic", "sha", "stagedSha", "stagedAt", "threadId", "line", "messageId", "from",
                      "replied", "flag"):
                if r.get(k) is not None:
                    m[k] = r[k]
            if not r.get("flag"):
                m.pop("flag", None)
        # compose-box text no draft owns: one orphan row per chat, cleared once nothing sits there
        owned = {(m.get("chat"), m.get("sha")) for m in d.values()
                 if m.get("state") == "staged" and not m.get("orphan")}
        staged_chats = {chat for chat, _ in owned}
        live = set()
        known = compose is not None and all(c["chat"] for c in compose)
        for c in compose or []:
            if not c["chat"]:
                continue
            if ((c["chat"], c.get("sha")) in owned
                    or (not c.get("sha") and c["chat"] in staged_chats)):
                continue
            oid = "compose:%s" % re.sub(r"[^A-Za-z0-9._@-]", "_", c["chat"])[:100]
            if oid in d.damaged:
                continue
            live.add(oid)
            previous = d.get(oid)
            sha = c.get("sha")
            rediscovered = previous and previous.get("orphan") and (
                previous["state"] == "sent" or
                (sha != previous.get("sha") if sha else previous["state"] == "dropped"))
            if not previous or previous.get("composeCleared") or rediscovered:
                d[oid] = {"id": oid, "chat": c["chat"], "state": "staged", "orphan": True, "sha": c.get("sha"),
                          "line": (c.get("line") or "")[:80], "createdAt": iso(), "updatedAt": iso(),
                          "source": "compose"}
                changes.append(("orphan", oid, c["chat"]))
                log("sync-orphan", d[oid])
        for oid, m in d.items():
            if known and m.get("orphan") and m.get("state") in OPEN and oid not in live:
                set_state(m, "dropped")
                m["droppedReason"] = "compose box empty at sync"
                m["composeCleared"] = True
                log("drop", m, reason=m["droppedReason"])
        save_ledger(d)
    return changes, msgs


# Adapters are trusted local programs. Dispatch receives a private copy of
# the approved input, so later mutations to the source cannot change it.
def whosaid_payload(m, adapter, verb):
    if not adapter["show"]:
        raise Fail("whosaid preview requires adapter.show to read the current draft")
    try:
        row = json.loads(run_adapter("show", adapter["show"], mid=m["id"]))
    except (ValueError, RecursionError, Fail):
        raise Fail("cannot read the whosaid draft for preview")
    if not isinstance(row, dict) or row.get("id") != m["id"]:
        raise Fail("whosaid adapter.show returned the wrong draft")
    spent_view = verb == "show" and m["state"] in ("sent", UNCLEAR)
    # #619: a draft put back with mark-unsent stays closed in whosaid; its text can still be shown and copied, never sent.
    undone = verb not in ("send", "hand-sent") and m.get("whosaidClosed") and m["state"] in OPEN and row.get("state") == "sent"
    if row.get("state") not in ("verified", "staged") and not (spent_view and row.get("state") == "sent") and not undone:
        raise Fail("whosaid draft must be verified or staged")
    if verb == "send" and row["state"] != "staged":
        raise Fail("send: stage the draft in whosaid before sending it")
    chat, thread = row.get("to"), row.get("thread_id")
    if not isinstance(thread, str) or not thread.strip():
        raise Fail("whosaid draft has no thread; set it to the intended chat in whosaid, then sync and preview again")
    if not spent_view and (chat, thread, row.get("content_hash")) != (m.get("chat"), m.get("threadId"), m.get("sha")):
        raise Fail("whosaid draft changed; sync it and show a fresh preview in DECIDE")
    text, paths, mentions = row.get("text"), row.get("pages", []), row.get("mentions", [])
    if not (isinstance(text, str) and isinstance(paths, list) and all(isinstance(x, str) for x in paths)
            and isinstance(mentions, list) and all(isinstance(x, str) for x in mentions)
            and isinstance(row.get("content_hash"), str)):
        raise Fail("whosaid adapter.show must include text, the content hash and attachment paths")
    return "teams", chat, thread, text, paths, {"adapterHash": row["content_hash"], "mentions": mentions}


def check_attachment(path):
    try:
        if stat.S_ISREG(os.stat(path).st_mode):
            return
    except OSError:
        raise Fail("cannot read the draft attachment")
    raise Fail("outbox attachments must be regular files")


def read_attachment(path):
    check_attachment(path)
    # Nonblocking open also handles a symlink retargeted to a FIFO between stat and open.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise Fail("outbox attachments must be regular files")
        return f.read()


def content(app, chat, thread, digest, files, mentions=None, members=None, subject=None, target=None, mail=None):
    """What the human approves, apart from the draft's id and version. The fingerprint is made of it, and `add`
    compares it to see whether anything changed (living.facts). A new field in here counts in both.
    Issue #731: who gets @mentioned is part of what send N approves, so a draft's mentions are in here, in order, and
    reach the send receipt, where whosaid compares them with the compose box. Only when there are some: a draft with
    none keeps the fingerprint it had before, so an approval given before the upgrade still counts."""
    out = {"bodyHash": digest, "app": app, "destination": chat, "threadId": thread,
           "attachments": [{"name": name, "hash": data if data is None else hashlib.sha256(data).hexdigest()}
                           for name, data in files]}
    if mentions:
        out["mentions"] = list(mentions)
    if members:  # issue #948: who a new chat is made with is part of what send N approves; none keeps the old fingerprint
        out["members"] = list(members)
    if target:  # issue #1047: the team, the channel, and a new post or the one thread; only then, as for members
        out["channelTarget"] = dict(target)
    if mail:  # issue #1003: the account, To, Cc and the thread an email replies in; only then, as for members
        out["email"] = dict(mail)
    if app == "outlook" or mail:  # issue #944: an email's subject is part of what send N approves; only there, so others keep theirs
        out["subject"] = subject
    return out


def send_payload(m, cfg, verb):
    adapter = cfg["adapter"]
    if adapter["format"] == "whosaid" and m.get("whosaidCollision"):
        raise Fail("this ID belongs to a local draft and also exists in whosaid; use a new ID in whosaid, then sync")
    spent_view = verb == "show" and m["state"] in ("sent", UNCLEAR)
    if not spent_view:
        check(m, "preview" if verb == "show" else verb)
    if m.get("orphan"):
        raise Fail("send requires a verified or staged draft")
    extra = {}
    try:
        if m.get("source") == "adapter" and adapter["format"] == "whosaid":
            app, chat, thread, text, paths, extra = whosaid_payload(m, adapter, verb)
            body = text.encode("utf-8")
        else:
            app, chat, thread = m.get("app"), m.get("chat"), living.thread_of(m)  # issue #978: a Jira To names the issue
            if m.get("channelTarget"):  # issue #1047: its own field says where, and no thread id ever does
                thread = None
                if verb != "copy" and not spent_view:
                    channel.refusal(cfg, m)  # asks whosaid here, so the checks under the ledger lock find the answer
            if app == "jira" and not spent_view and living.jira.two_issues(m):
                raise Fail("%s: %s" % (m["id"], living.jira.two_issues(m)))
            # whosaid only knows Teams chats, and a copy needs no thread.
            if adapter["format"] == "whosaid" and app == "teams" and verb != "copy" and not m.get("channelTarget") and (not isinstance(thread, str) or not thread.strip()):
                if m.get("members") and not living.stages_on_send(cfg, m):  # issue #948
                    raise Fail("whosaid makes a new chat only when OUTBOX stages the draft with drafts stage-file and "
                               "sends it with drafts send --snapshot (whosaid 1.77.0 or later): set adapter.show to "
                               "whosaid's drafts show and send.command to its drafts send. Or give the draft its --thread "
                               "once the chat exists, or copy it (fleet outbox copy %s) and send it by hand" % m["id"])
                if not m.get("members"):
                    raise Fail("local draft has no whosaid thread; create it in whosaid, then sync and preview again")
            # A stager fed by {stage_file} fills the compose box; a sender that only presses (whosaid --snapshot)
            # finds it empty unless this exact text was staged, so refuse before the approval is spent. hand-sent
            # (#731) records a press already made, so it needs no stage here.
            if (verb == "send" and app not in cfg["sendBuiltin"]
                    and any("{stage_file}" in word for word in adapter.get("stage") or [])
                    and (m["state"] != "staged" or m.get("stagedSha") != m.get("sha"))):
                raise Fail("send: stage the draft (fleet outbox stage %s) before sending it" % m["id"])
            if (verb == "send" and app == "outlook"
                    and (m["state"] != "staged" or m.get("stagedSha") != m.get("sha") or not m.get("stagedTab"))):
                raise Fail("send: stage the draft (fleet outbox stage %s) before sending it" % m["id"])  # issue #944
            body = Path(body_path(m["id"])).read_bytes()
            text = body.decode("utf-8")
            paths = m.get("attachments", [])
        files = [] if spent_view else [(Path(path).name, read_attachment(path)) for path in paths]
    except (OSError, UnicodeError):
        raise Fail("cannot read the full draft and its attachments")
    if not (((isinstance(app, str) and app) or (verb == "copy" and app is None)) and isinstance(chat, str) and chat
            and (thread is None or isinstance(thread, str))):
        raise Fail("send requires an explicit app and destination")
    digest = hashlib.sha256(body).hexdigest()
    if not spent_view and not extra and digest != m.get("sha"):
        raise Fail("draft body differs from its ledger hash; refresh and verify it")
    binding = {
        "id": m["id"], "revision": m.get("sendRevision"), "hash": extra.get("adapterHash", digest),
        **content(app, chat, thread, digest, files, m.get("mentions") if not extra else None,
                  m.get("members") if not extra else None, subject=m.get("topic"),
                  target=m.get("channelTarget") if not extra else None,
                  mail=m.get("email") if not extra else None), **extra,
        **(living.bound_chat(cfg, app, m) if verb != "copy" and not spent_view else {}),
    }
    return binding, text, files, fingerprint_of(binding, cfg, app)


def fingerprint_of(binding, cfg, app):
    encoded = json.dumps([binding, living.for_app(cfg, app)["send"], cfg["adapter"]["show"]], sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


# What an approval row holds besides the binding the human approved. Any other field counts as part of it, so a row with a
# field this kit doesn't know sends nothing.
ROW_ONLY = ("approval", "number", "label", "version", "fingerprint", "words", "by", "decision_id", "at", "used", "maskedCount",
            "replies", "turn", "frontend", "typedLine", "retryOf", "takenOver")


def row_as_approved(d, m, ap, cfg):
    """The sender gets the approval row's own fields, so right before the press they must still hash to the fingerprint the
    human approved: where, to whom, from which account and what. A row that doesn't match voids the approval."""
    shown = m.get("sendPreview") or {}
    try:
        same = (fingerprint_of({k: v for k, v in ap.items() if k not in ROW_ONLY}, cfg, ap["app"]) == ap["fingerprint"]
                and (ap["number"], ap["words"]) == (shown.get("number"), "send %s" % desk.label(shown)))
    except (KeyError, TypeError, ValueError, RecursionError):
        same = False
    if not same:
        living.new_revision(m)
        save_ledger(d)
        log("approval-changed", m, approval=ap.get("approval"))
        raise Changed("send: the recorded approval of %s doesn't match what the human approved, so nothing was sent and it is "
                      "void; show a new card in DECIDE" % m["id"])


# First protect ordinary content. Context alone cannot turn it into a
# credential. Each candidate is a single run or the userinfo inside a URL.
CREDENTIAL = re.compile(
    r"(?i)\b(?:[a-z0-9]+_)*(?P<kind>password|passwd|pwd|passphrase|secret|token|api[ _-]?key|passcode|code|pin|otp)"
    r"(?:_[a-z0-9]+)*\b"
    r"(?:[ \t]*[:=]\s*|[ \t]+(?:-[ \t]+|(?:for[ \t]+[a-z0-9_-]+[ \t]+)?is(?:[ \t]*:\s*|[ \t]+))?)")
CODE_KIND = r"passcode|code|pin|otp"
CODE_CUE = r"(?P<kind>" + CODE_KIND + r")"
CODE_NAME = r"(?:[a-z][a-z'-]*[ \t]+){0,4}"
NUMBER_FIRST = (
    re.compile(r"(?i)[ \t]+is[ \t]+your[ \t]+" + CODE_NAME + CODE_CUE + r"\b"),
    re.compile(r"(?i)[ \t]+for[ \t]+your[ \t]+" + CODE_NAME + CODE_CUE + r"\b"),
)
NON_SECRET_CODE = re.compile(
    r"(?i)\b(?:zip|postal|area|country|dialing|product|promo|discount|source|dress|error|tax|building|"
    r"status|diagnostic|color|colour)[ \t]+code\b|\bcode[ \t]+(?:review|freeze|coverage|of[ \t]+conduct)\b")
ORDINARY_WORD = re.compile(r"[a-zA-Z'\[\](){}<>-]+")
# Only examine shaped numbers here. Unadorned short numbers can be codes.
ORDINARY_NUMBER = re.compile(
    r"(?:[+-]?(?:\d{1,3}(?:,\d{3})+|\d+[.,]\d{1,3})(?:\.\d{2})?|"
    r"\d{1,4}[-/.]\d{1,2}(?:[-/.]\d{1,4})?(?:T\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?)?|"
    r"\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:[aApP][mM]|[Zz])?|\d{1,2}[aApP][mM]|[+-]\d+|\d+%|"
    r"[+]?(?=(?:\D*\d){7})[\d().-]+)")
AMOUNT_UNIT = re.compile(r"(?i)[ \t]+(?:dollars?|euros?|pounds?|cents?|usd|eur|gbp|cad|aud)\b")
AMOUNT_CONTEXT = re.compile(r"(?i)\bpay\b|\b(?:usd|eur|gbp|cad|aud)\b")
TOKENS = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}|"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{8,}|xox[baprs]-[A-Za-z0-9-]{8,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
WEB_HOST = re.compile(
    r"(?i)(?:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})|"
    r"(?:[0-9]{1,3}\.){3}[0-9]{1,3})(?::[0-9]{1,5})?(?:[/?#].*)?")
URL_AUTH = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://(?P<value>[^\s/@:]+:[^\s/@]+)@")
TERMINAL = ".!?,;:"
WRAPPERS = "'\x22\x60([{<"
CODE_NUMBER = re.compile(r"[0-9]{4,8}")
RUN_EDGES = WRAPPERS + "*_~|])}>" + TERMINAL
TOKEN_RIGHT_EDGES = RUN_EDGES.replace("_", "")
LINK_JOIN = re.compile(r"\]\(|->")
TOKEN_JOIN = re.compile(r"\]\(|->|=|$")


def printable_ascii(value):
    return all("!" <= char <= "~" for char in value)


def ordinary_code(text, start, end):
    # Only nearby words can make this an ordinary use of "code".
    return any(match.start() <= start and match.end() >= end for match in
               NON_SECRET_CODE.finditer(text, max(0, start - 32), min(len(text), end + 28)))


def named_code(text, start, end):
    before = text[max(0, start - 12):start]
    for index, pattern in enumerate(NUMBER_FIRST):
        if index == 1 and not re.search(r"(?i)\buse[ \t]+$", before):
            continue
        match = pattern.match(text, end)
        if match and not ordinary_code(text, match.start("kind"), match.end("kind")):
            return match["kind"].lower()
    return None


def token_with_edges_removed(part):
    token = part.lstrip(RUN_EDGES)
    leading = len(part) - len(token)
    token = token.rstrip(TOKEN_RIGHT_EDGES)
    # Remove paired Markdown underscores without dropping a token suffix.
    underscores = "_" * part[:leading].count("_")
    if underscores and token.endswith(underscores):
        token = token[:-len(underscores)]
    return leading, token


def known_token(token):
    if not TOKENS.fullmatch(token):
        return False
    if WEB_HOST.fullmatch(token) and len(token.partition(".")[0]) < 16:
        return False
    return not (token.startswith("sk-") and ORDINARY_WORD.fullmatch(token))


def looks_like_link(part):
    # Normalize punctuation and wrapping in one pass so their order does
    # not matter.
    unwrapped = part.lstrip(RUN_EDGES)
    if unwrapped[:5].lower() == "link=":
        part = unwrapped[5:]
    core = part.strip(RUN_EDGES)
    return (core.lower().startswith(("www.", "//"))
            or (WEB_HOST.fullmatch(core) and not known_token(token_with_edges_removed(part)[1])))


def known_token_spans(run):
    start = 0
    for boundary in TOKEN_JOIN.finditer(run):
        leading, token = token_with_edges_removed(run[start:boundary.start()])
        if known_token(token):
            yield start + leading, start + leading + len(token)
        start = boundary.end()


def credential_spans(text):
    cues = {match.end(): match for match in CREDENTIAL.finditer(text)}
    payment_context = False
    prior_end = 0
    # Treat hidden separators as part of the run so visible fragments on
    # either side of them cannot be mistaken for standalone credentials.
    for match in re.finditer(r"[^ \t\r\n]+", text):
        start, end = match.span()
        token = match[0]
        if "\n" in text[prior_end:start] or "\r" in text[prior_end:start]:
            payment_context = False
        prior_end = end
        in_amount = (payment_context or bool(AMOUNT_CONTEXT.search(token))
                     or any(unicodedata.category(char) == "Sc" for char in token))
        payment_context = in_amount and token[-1] not in ".!?;"
        if not printable_ascii(token) or in_amount:
            continue
        if "://" in token:
            credentials = URL_AUTH.search(token)
            if credentials and len(credentials["value"]) <= 64:
                yield start + credentials.start("value"), start + credentials.end("value"), "URL credentials"
            continue

        if "@" in token:
            continue
        # A cue can end inside the run at a separator, as in
        # DB_PASSWORD=hunter2. Neither links nor known formats need a cue.
        cue_start = next((pos for pos in range(start, end) if pos in cues), None)
        cue = cues.get(cue_start)
        value = text[cue_start:end] if cue else token
        if looks_like_link(token) or (cue and looks_like_link(value)):
            continue
        kind = cue["kind"].lower() if cue else None
        kind = {"pwd": "password", "passwd": "password", "apikey": "api key"}.get(kind, kind)
        if kind:
            kind = kind.replace("_", " ").replace("-", " ")
        known = list(known_token_spans(token))
        if known:
            for left, right in known:
                yield start + left, start + right, kind or "token"
            continue
        if any(looks_like_link(part) for part in LINK_JOIN.split(value)):
            continue

        start = cue_start if cue else start
        trimmed = value.rstrip(TERMINAL)
        quoted = value[0] in "'\x22\x60"
        if quoted:
            if len(trimmed) < 3 or trimmed[-1] != value[0]:
                continue
            start += 1
            value = trimmed[1:-1]
        core = value.strip(RUN_EDGES)
        if not core or len(value) > 64 or ORDINARY_WORD.fullmatch(core):
            continue
        if ORDINARY_NUMBER.fullmatch(core) and not CODE_NUMBER.fullmatch(core):
            continue
        if core.isdecimal() and (AMOUNT_UNIT.match(text, end) or re.match(r"[ \t]+[0-9]", text[end:])):
            continue
        is_code_number = CODE_NUMBER.fullmatch(core)
        has_letter = any(char.isalpha() for char in core)
        shaped = has_letter or any(char.isdigit() for char in core)
        if kind in ("passcode", "code", "pin", "otp"):
            if (not (is_code_number or (has_letter and shaped))
                    or ordinary_code(text, cue.start("kind"), cue.end("kind"))):
                kind = None
        elif kind and (not shaped or (kind == "passphrase" and not quoted
                       and re.match(r"[ \t]+[^.!?\r\n\s]", text[end:]))):
            kind = None
        if not kind and is_code_number:
            kind = named_code(text, start, end)
        if not kind:
            continue
        if kind in ("passcode", "code", "pin", "otp") and is_code_number:
            start += value.index(core)
            value = core
        yield start, start + len(value), kind


MASK_SCAN_LIMIT = 16_384
MASK_SEPARATORS = " \t\r\n"


def mask_preview(value):
    scanned = value[:MASK_SCAN_LIMIT]
    if (len(value) > MASK_SCAN_LIMIT and scanned[-1] not in MASK_SEPARATORS
            and value[MASK_SCAN_LIMIT] not in MASK_SEPARATORS):
        # A run straddling the limit is left intact.
        scanned = scanned[:max(scanned.rfind(char) for char in MASK_SEPARATORS) + 1]
    parts, cursor, count = [], 0, 0
    for start, end, kind in credential_spans(scanned):
        secret = value[start:end]
        if start < cursor or not secret or any(char.isspace() for char in secret):
            continue
        parts.extend((value[cursor:start], "[masked %s, %d characters]" % (kind, len(secret))))
        cursor = end
        count += 1
    parts.append(value[cursor:])
    return "".join(parts), count


# Recheck the ledger version after slow reads. Preview metadata and the latest
# approval history are read only after reacquiring the lock.
PAYLOAD_FIELDS = ("state", "source", "whosaidCollision", "orphan", "app", "chat", "threadId",
                  "sha", "attachments", "mentions", "sendRevision", "topic", "channelTarget", "email")


@contextmanager
def checked_payload(mid, cfg, verb, *, on_locked=None):
    with checked_payloads([mid], cfg, verb, on_locked=on_locked) as (ledger, [(current, payload)]):
        yield ledger, current, payload


@contextmanager
def checked_payloads(mids, cfg, verb, blame=lambda mid: contextlib.nullcontext(), *, on_locked=None):
    """(ledger, [(draft, payload)]), every draft checked again and held under one lock. blame(id) wraps the checks of one
    draft, so a refusal can say which it is about (issue #896)."""
    befores, payloads, currents = [], [], []
    with Locked():
        ledger = load_ledger()
        for mid in mids:
            with blame(mid):
                before = get(ledger, mid)
                if verb == "preview":
                    hand.check_combination(ledger, before, verb)
                if on_locked:
                    on_locked(ledger, before)
                if verb != "show" and before.get("merge"):
                    check(before, verb)
                read_send_approvals(mid)
                if verb in ("send", "hand-sent", "hand-begin") and before["state"] == UNCLEAR:
                    raise Fail("%s: a previous attempt is spent; reconcile delivery before any further send" % verb)
            befores.append(before)
    for mid, before in zip(mids, befores):
        with blame(mid):
            payload = send_payload(before, cfg, verb)
        hand.remember(payload[0], payload[1])
        if verb == "preview":
            binding, text, files, fingerprint = payload
            payload = binding, mask_preview(text), files, fingerprint
        payloads.append(payload)
    with Locked():
        ledger = load_ledger()
        for mid, before in zip(mids, befores):
            with blame(mid):
                current = get(ledger, mid)
                if on_locked:
                    on_locked(ledger, current)
                if any(before.get(field) != current.get(field) for field in PAYLOAD_FIELDS):
                    raise (Changed if verb == "approve" else Fail)(
                        "%s: draft changed while reading it; show a fresh preview in DECIDE" % verb)
            currents.append(current)
        yield ledger, list(zip(currents, payloads))


def fresh(at):
    t = parse_iso(at)
    return t is not None and 0 <= now() - t < AUTHORITY_TTL


def save_preview_sequence(ledger, approvals, allocate):
    # Keep the high-water mark alongside the approval journal so replacing
    # or losing ledger.json cannot reuse a displayed number. The ledger and
    # approval maxima also migrate drafts from before this file existed.
    latest = max((max(row.get("sendNumber", 0), (row.get("sendPreview") or {}).get("number", 0))
                  for row in ledger.values()), default=0)
    latest = max(latest, max((row.get("number", 0) for row in approvals), default=0))
    try:
        try:
            sequence = PREVIEW_SEQUENCE.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            sequence = "0"
        if not re.fullmatch(r"[0-9]+", sequence):
            raise ValueError("invalid preview sequence")
        previous = int(sequence)
        number = max(latest, previous) + int(allocate)
        if number == previous:
            return number
        with tempfile.NamedTemporaryFile(dir=ODIR, prefix=".preview-sequence-", delete=False) as f:
            try:
                f.write(("%d\n" % number).encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
                os.replace(f.name, PREVIEW_SEQUENCE)
                directory = os.open(ODIR, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                Path(f.name).unlink(missing_ok=True)
    except (OSError, ValueError):
        raise Fail("cannot durably reserve a preview number in %s" % PREVIEW_SEQUENCE)
    return number


def mask_notice(mid, version, masked):
    command = shlex.join(["fleet", "outbox", "show", mid, "--body", "--version", version])
    return command, "%d %s masked. To read the full draft locally, run %s" % (
        masked, "piece" if masked == 1 else "pieces", command)


def cmd_preview(a):
    if getattr(a, "from_info_pane", False):
        pane_check(a, "preview")
    else:
        require_sender("preview")
    cfg = load_config()
    if a.card:
        done = desk.unclear_card(a, cfg)
        if done is not None:
            return done
    held, shown = preview_card(a.id, cfg, a.card, lambda: None if getattr(a, "from_info_pane", False)
                               else require_sender("preview"))
    if held:
        # on stdout, the summary last: DECIDE shows the whole output and the info pane its last line
        for why in held:
            print("HOLD %s: %s" % (a.id, why))
        print("HOLD %s: no send card until its owner has looked again at what it cites" % a.id)
        return 3
    result, m, way, reason = shown
    print(desk.card(result, m, way, reason) if a.card else json.dumps(result))
    return 0


def chat_key(binding):
    return [binding.get("app"), binding.get("threadId"), binding.get("chatId"), binding.get("channelTarget")]


def read_chat(mid, cfg):
    """Issue #890: the draft's chat as it is now, for the card. None when nothing is sent from here, else {"of", and
    "now" (what was read), "why" (it can't be read), or "unchecked" with "why" (the kit has no way to read it)}. It runs
    outside the lock, so the caller compares "of" with the draft it then locks."""
    with Locked():
        m = get(load_ledger(), mid)
    if m["state"] not in READY or m.get("merge"):
        return None
    binding = send_payload(m, cfg, "preview")[0]
    own = living.for_app(cfg, binding["app"])
    if desk.way(cfg, binding["app"], channel.unshown(m))[0] != "send":
        return None
    how, why = replies.source(own, binding["app"])
    if how is None:
        return {"of": chat_key(binding), "unchecked": True, "why": why}
    if binding.get("members") and not binding.get("threadId"):  # issue #948: a chat that may not exist yet
        try:
            thread = new_chat_thread(own, binding, mid) if how == "command" else None
            if how != "command":
                raise replies.Unread(why)
        except replies.Unread as e:
            return {"of": chat_key(binding), "why": str(e)}
        if thread is None:
            return {"of": chat_key(binding), "now": replies.new_chat_base(binding["members"])}
        with Locked():
            d = load_ledger()
            m = get(d, mid)
            if m.get("threadId") or replies.member_set(m.get("members") or []) != replies.member_set(binding["members"]):
                return {"of": None, "why": "the draft changed while its chat was looked for"}
            m.update(threadId=thread, chatFound=thread)
            save_ledger(d)
            log("chat-found", m, threadId=thread)
        binding = send_payload(m, cfg, "preview")[0]
    found = {"of": chat_key(binding)}
    try:
        # issue #950: a read that is only too old still gives the card a base; the send reads again, fresh
        now_ = replies.read(own, binding["app"], binding, mid, allow_old=True)
        by = now_.pop("newestBy", None)  # #949: shown on the card, never kept with the read
        return {**found, "now": now_, **({"newestBy": by} if by else {})}
    except replies.Unread as e:
        ask_auth_once(e)
        return {**found, "why": str(e)}


def new_chat_thread(cfg, binding, mid):
    """Issue #948: the thread of the chat with exactly the draft's members, else None (it is made on send). The ledger
    first: a chat this kit made is there before any lookup knows it, and a send to them that is still unclear may have
    made one, so nothing can be told until it is settled."""
    want = replies.member_set(binding["members"])
    with Locked():
        d = load_ledger()
    known = set()
    for o in d.values():
        if o["id"] == mid or living.app_of(o) != binding["app"] or replies.member_set(o.get("members") or []) != want:
            continue
        if o.get("createdChat"):
            known.add(o["createdChat"])
        elif o.get("state") == UNCLEAR and not o.get("threadId"):
            raise replies.Unread("the send of %s to these members is delivery-unclear, so it may have made the chat; "
                                 "settle it first" % o["id"])
    if len(known) > 1:
        raise replies.Unread("this kit made %d chats with exactly these members, so it isn't certain which one is "
                             "meant; give the draft --thread" % len(known))
    return known.pop() if known else replies.find_chat(cfg, binding["app"], binding["members"], mid)


def ask_auth_once(error):
    """A card can't be approved while the Jira token doesn't work, so no send ever asks AUTH for it: the card does, at
    most once an hour however often it is shown."""
    if not error.auth:
        return
    stamp = os.path.join(os.path.dirname(LEDGER), "read-auth-asked")
    try:
        if 0 <= now() - os.stat(stamp).st_mtime < 3600:
            return
    except OSError:
        pass
    with contextlib.redirect_stdout(sys.stderr), contextlib.suppress(OSError):
        Path(stamp).touch()
        living.ask_auth([living.jira.BUILTIN], json.dumps({"reason": error.auth}))


def preview_card(mid, cfg, card, caller):
    """One showing of a draft, the path preview and cards share (#835): with card, read its cites again first
    (send.recheck_before_card), then give the shown version its number: the same number and version while the text,
    the way out and the showing are unchanged and fresh, else a new version under the draft's same number with the
    next letter (#950). Returns (held, None) when the card must wait, else ([], (result, ledger row, way, reason)).
    caller() checks the caller once more under the ledger lock (#895): a desk that was taken over since this command
    started gives out no number."""
    if card:
        mode = cfg["send"]["recheck_before_card"]
        held = recheck_before_card(mid) if mode != "off" else []
        if held and mode == "warn":
            for why in held:
                print("WARN %s: %s" % (mid, why), file=sys.stderr)
        elif held:
            return held, None
    hand.watch(mid, cfg)
    cfg = living.checked_gateway(cfg, mid)
    chat = read_chat(mid, cfg)
    with checked_payload(mid, cfg, "preview") as (ledger, m, (binding, (text, masked), _, fingerprint)):
        caller()
        hand.refuse(ledger, m, binding, "preview")
        waits = hand.own(ledger, m, binding)
        said = [] if waits else hand.said_not_sent(ledger, binding, m)
        approvals = read_send_approvals(mid)
        shown = m.get("sendPreview") or {}
        base = shown.get("replies")
        seen = chat.get("now") if chat and chat["of"] == chat_key(binding) else None
        approved = next((r for r in reversed(approvals)
                         if r.get("id") == mid and r.get("version") == shown.get("version")), None)
        needs_turn = cfg["send"]["require_typed_turn"]
        way, reason = desk.way(cfg, binding["app"], channel.unshown(m))
        target = binding.get("channelTarget")
        blind = channel.unread(target, chat if seen is not None or (chat or {}).get("why") else None) \
            if way == "send" else None
        if blind:  # issue #1047: a channel that can't be read goes by copy, never on a send N that checks nothing
            way, reason = "copy", channel.cannot_read(target, blind)
        new_version = (shown.get("fingerprint") != fingerprint or shown.get("way") != way
                       or not fresh((approved or shown).get("at"))
                       or shown.get("maskedCount") != masked
                       # he called this text not sent since: the older card and its approval don't say so
                       or not {x[0] for x in said} <= set(hand.keys_on(shown))
                       or hand.sent_since(ledger, hand.keys_on(shown), said)  # or sent, and that card says not sent
                       # issue #890: a chat that moved since this card was shown needs another version
                       or (seen is not None and (not replies.usable(base) or replies.changes(base, seen) is not None))
                       or (approved is not None and needs_turn and not approved.get("turn")))
        # issue #950: a draft keeps its number across new versions, so the number the human remembers still names it.
        # Each new version adds a letter (Q1331: 3, 3b, 3c), so the words typed for one card never approve another.
        kept = shown.get("number") if type(shown.get("number")) is int and shown["number"] > 0 else None
        if waits and not kept and desk.label(waits["card"]):  # its card was voided: the hold is still named by that number
            kept, shown = waits["card"]["number"], {**shown, **{k: waits["card"].get(k) for k in ("number", "letter")}}
        # called either way: it writes the high-water mark when only the ledger holds it, so a lost ledger reuses none
        reserved = save_preview_sequence(ledger, approvals, allocate=new_version and not kept)
        number = kept or reserved
        if new_version:
            letter = desk.next_letter(shown.get("letter") if desk.label(shown) else "") if kept else ""
            if waits and kept and desk.label(shown):  # no send N counts for a held text: the label its hold was named by stays
                letter = shown.get("letter") or ""
            shown = {"number": number, "letter": letter, "fingerprint": fingerprint, "version": uuid.uuid4().hex,
                     "at": iso(), "maskedCount": masked, "way": way, "what": desk.what(m)}
            if seen is not None:
                shown["replies"] = seen
            if said:
                shown["saidNotSent"] = [x[0] for x in said]
            shown["about"] = hand.about(binding)
            m["sendPreview"] = shown
        was_blind = shown.pop("channelUnread", None)
        if blind:  # the list, the status and approve say the same until a new card reads it again
            shown["channelUnread"] = blind
        if card:
            shown.update(card=way, cardCopied=desk.copied(m))
        if not living.local(m):  # the lists compare it with the texts that may be posted
            shown["text"] = hand.kept_text(binding)
        stamp = numbers.stamp(m)
        moved = shown.get("stamp") != stamp or was_blind != blind
        shown["stamp"] = stamp
        if new_version or card or moved:
            save_ledger(ledger)
    result = {
        "id": mid, "number": shown["number"], "label": desk.label(shown), "version": shown["version"],
        "app": binding["app"], "destination": binding["destination"], "threadId": binding["threadId"],
        "text": text, "maskedCount": masked,
        "attachments": [item["name"] for item in binding["attachments"]],
    }
    if said:
        result["saidNotSent"] = hand.said_lines(said)
    if waits:
        result["held"] = {"reason": waits["reason"], "differs": hand.differs(waits, approvals)}
    if masked:
        result["fullTextCommand"], result["maskNotice"] = mask_notice(mid, shown["version"], masked)
    if binding.get("chatId"):
        result["chatId"] = binding["chatId"]
    if "mentions" in binding:
        result["mentions"] = binding["mentions"]
    if binding.get("members"):
        result["members"] = binding["members"]
    if target:
        result["channelTarget"] = target
    if binding.get("email"):
        result["email"] = binding["email"]
    if "subject" in binding:
        result["subject"] = binding["subject"]
    result["delivery"] = {"way": way, "reason": reason}
    if way == "send":
        result["chatRead"] = {**(chat or {"why": "the draft changed while its chat was read"}), "base": shown.get("replies")}
        for key in ("now", "of"):
            result["chatRead"].pop(key, None)
        if target:
            result["chatRead"]["in"] = channel.word(target)
    if m.get("copiedAt"):
        result["copiedAt"] = m["copiedAt"]
    if m.get("sentOutside"):
        result["earlierTextSent"] = sorted(m["sentOutside"])
    same = open_in_chat(ledger, binding["app"], channel.key(target) if target else binding["threadId"],
                        binding["destination"], but=mid)
    if same:
        result["sameChat"] = [o["id"] for o in same]
    return [], (result, m, way, reason)


def card_caller(verb, does="shows numbered cards"):
    """#835: the live DECIDE desk or the human's own shell, as for mark-unsent (fleet_decide_send.recorder)."""
    role = caller_role()
    try:
        kind, why = resolve_caller()
    except (OSError, subprocess.SubprocessError):
        raise Fail("%s: could not resolve the caller" % verb)
    if kind not in ("decide", "human") or (role and (role != "decide" or kind != "decide")):
        raise Fail("%s: only the live DECIDE desk or the human's own shell %s (%s)"
                   % (verb, does, why if kind not in ("decide", "human") else "FLEET_ROLE is " + role))
    return kind


def cmd_cards(a):
    """#835: every verified or staged draft's whole card, each numbered by its own showing, in one run. It never sends,
    approves, stages or copies; it records each shown version as preview --card does, and that path's cite re-check
    (#739) can turn a draft whose cite moved stale and ask its owner to look again, as any refresh pass does."""
    kind = card_caller("cards")

    def still():  # #895: what outlives a desk that was taken over looks like a shell of the human's own
        if card_caller("cards") != kind:
            raise Fail("cards: this runs no longer in the live DECIDE desk, so it shows no card")
    cfg = load_config()
    with Locked():
        d = load_ledger()
    ids = sorted(mid for mid, m in d.items()
                 if m.get("state") in READY and not m.get("merge") and not m.get("orphan"))
    away = [mid for mid in ids if snooze.until(d[mid])]  # issue #1054
    ids = [mid for mid in ids if mid not in away]
    shown, skipped = [], []
    for mid in ids:
        try:
            if snapshot_active(d[mid]):
                raise Fail("it is being sent right now; wait for the result")
            held, out = preview_card(mid, cfg, True, still)
        except Fail as e:
            skipped.append({"id": mid, "why": [str(e)]})
            continue
        if held:
            skipped.append({"id": mid, "why": held, "hold": True})
        else:
            shown.append(out)
    damaged = [{"id": mid, "why": ["the ledger row can't be read"]} for mid in sorted(d.damaged)]
    skipped += damaged
    if a.json:
        print(json.dumps({"cards": [dict(r, card=desk.card(r, m, way, why)) for r, m, way, why in shown],
                          "held": skipped, "snoozed": len(away)}, indent=1))
        return 3 if skipped else 0
    if not shown and not skipped:
        print("outbox: no verified or staged drafts" + (", %d snoozed" % len(away) if away else ""))
        return 0
    for i, (r, m, way, why) in enumerate(shown, 1):
        print("=== card %d of %d ===" % (i, len(shown)))
        print(desk.card(r, m, way, why))
        print()
    for s in skipped:
        for why in s["why"]:
            print("%s %s: %s" % ("HOLD" if s.get("hold") else "SKIP", s["id"], why))
    if away:
        print("%d snoozed, so no card: %s" % (len(away), ", ".join(away)))
    # the kit's own last line: the receipts DECIDE keeps for send N, which no draft's text can forge (#835)
    print("Send cards: " + ("; ".join("%s %s %s" % (r["label"], r["id"], r["version"]) for r, _, _, _ in shown)
                            or "none"))
    return 3 if skipped else 0


def approval_prefix_id(raw):
    # Read complete top-level fields from the prefix. An "id" inside a
    # nested value or quoted text cannot localize a damaged record.
    line = raw.decode("utf-8", errors="replace").lstrip()
    if not line.startswith("{"):
        return None
    decoder = json.JSONDecoder()
    pos = 1
    while True:
        try:
            key_text = line[pos:].lstrip()
            key, end = decoder.raw_decode(key_text)
            rest = key_text[end:].lstrip()
            if not rest.startswith(":"):
                return None
            value_text = rest[1:].lstrip()
            value, end = decoder.raw_decode(value_text)
        except ValueError:
            return None
        if key == "id":
            return value if isinstance(value, str) and ID_RE.fullmatch(value) else None
        rest = value_text[end:].lstrip()
        if not rest.startswith(","):
            return None
        pos = len(line) - len(rest) + 1


def approval_history():
    rows, damaged = [], []
    try:
        with open(APPROVALS, "rb") as f:
            for number, raw in enumerate(f, 1):
                try:
                    row = json.loads(raw)
                    if not (raw.endswith(b"\n") and isinstance(row, dict)
                            and isinstance(row.get("id"), str) and ID_RE.fullmatch(row["id"])
                            and isinstance(row.get("approval"), str) and type(row.get("used")) is bool):
                        raise ValueError("invalid approval row")
                    if "version" in row and not (
                            isinstance(row["version"], str) and isinstance(row.get("fingerprint"), str)
                            and type(row.get("number")) is int and row["number"] > 0):
                        raise ValueError("invalid numbered approval row")
                    rows.append(row)
                except (ValueError, RecursionError):
                    damaged.append((number, approval_prefix_id(raw)))
    except FileNotFoundError:
        return [], []
    except OSError:
        raise Fail("cannot read %s; reconcile delivery before sending" % APPROVALS)
    return rows, damaged


def read_send_approvals(mid):
    rows, damaged = approval_history()
    for number, owner in damaged:
        if owner is None or owner == mid:
            raise Fail("%s line %d is damaged; run fleet outbox repair-approvals and reconcile delivery"
                       % (APPROVALS, number))
    return rows


def approval_record(row):
    # Keep the draft ID first so a torn append can normally be localized.
    return (json.dumps({"id": row["id"], **row}) + "\n").encode("utf-8")


def record_approval(row):
    backup.before(APPROVALS)
    try:
        fd = os.open(APPROVALS, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a+b") as f:
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    # A newline alone could validate an unterminated row.
                    f.write(b"!\n")
            f.write(approval_record(row))
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        raise Fail("could not durably write %s; reconcile delivery before sending" % APPROVALS)


def record_approvals(rows):
    """Issue #896: the approvals of one typed line, all or none, also after a crash: the old lines are copied as they are
    and the file is replaced whole. The caller holds the lock, like every writer of this file."""
    if len(rows) < 2:
        for row in rows:
            record_approval(row)
        return
    path = os.path.realpath(APPROVALS)  # a link stays a link, as when one row is added
    try:
        try:
            with open(path, "r+b") as f:  # writable, or one row couldn't be added either
                old = f.read()
        except FileNotFoundError:
            old = b""
        if old and not old.endswith(b"\n"):
            old += b"!\n"  # as in record_approval
        new = old + b"".join(map(approval_record, rows))
        backup.before(APPROVALS, new)
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), prefix=".approval-line-", delete=False) as tmp:
            try:
                tmp.write(new)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        # without this a power loss can bring the old file back, and with it an approval that was used since
        directory = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        raise Fail("could not durably write %s; reconcile delivery before sending" % APPROVALS)


def cmd_repair_approvals(a):
    with Locked():
        rows, damaged = approval_history()
        if not damaged:
            print("OK approval history has no damaged records")
            return 0
        affected = {owner for _, owner in damaged}
        if None in affected:
            affected.update(row["id"] for row in rows)
        d = load_ledger()
        for mid in affected:
            m = d.get(mid)
            if m and allowed(m, "repair-approvals"):
                set_state(m, UNCLEAR)
        for row in rows:
            if row["id"] in affected and not row["used"]:
                row["voided"] = True
        # Save the conservative ledger first. A crash before the replace
        # leaves the damaged journal blocking each affected draft.
        save_ledger(d)
        backup.before(APPROVALS)
        try:
            with tempfile.NamedTemporaryFile(dir=ODIR, prefix=".approval-repair-", delete=False) as tmp:
                try:
                    for row in rows:
                        tmp.write(approval_record(row))
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(tmp.name, APPROVALS)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            raise Fail("cannot replace the damaged approval history %s" % APPROVALS)
    print("OK removed %d damaged approval record(s); reconcile affected drafts before sending again" % len(damaged))
    return 0


def void_for_takeover(name):
    """Issue #895: another session takes the DECIDE desk over, so nothing shown or typed before counts after it. Every
    open draft loses its card and gets a new revision (it keeps its text and its check, and the next card has a new
    version and number), a closed one gets the new revision too, in case it is opened again (mark-unsent), and every approval nobody used is voided. Each row is marked, so an attempt that was under way
    can't hand its approval on (living.not_sent). Damaged lines stay as they are and go on blocking. Returns the number
    of cards voided."""
    if not os.path.isdir(ODIR):
        return 0
    with Locked(30):
        d = load_ledger()
        rows, _damaged = approval_history()
        save_preview_sequence(d, rows, allocate=False)  # no number that was shown comes back
        gone = []
        for m in d.values():
            if not m.get("sendPreview") or m.get("state") == UNCLEAR:  # an unclear end drops its card: living.reopen
                continue
            living.new_revision(m)
            if m.get("state") in OPEN:
                gone.append(m)
                m.pop("sendPreview")
        used = {r["approval"] for r in rows if r["used"]}
        at, out = iso(), []
        try:
            with open(APPROVALS, "rb") as f:
                lines = f.readlines()
        except FileNotFoundError:
            lines = []
        for raw in lines:
            try:
                row = json.loads(raw)
                if not raw.endswith(b"\n") or not isinstance(row.get("id"), str) or not isinstance(row.get("approval"), str):
                    raise ValueError("damaged")
            except (ValueError, AttributeError, RecursionError):
                out.append(raw)
                continue
            row.setdefault("takenOver", at)
            if row["approval"] not in used:
                row["voided"] = True
            out.append(approval_record(row))
        save_ledger(d)
        if lines:
            backup.before(APPROVALS, b"".join(out))
            with tempfile.NamedTemporaryFile(dir=ODIR, prefix=".approval-takeover-", delete=False) as tmp:
                try:
                    tmp.writelines(out)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(tmp.name, APPROVALS)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        for m in gone:
            log("card-voided", m, reason="%s was taken over by another session" % name)
    return len(gone)


def verify_typed_turn(turn_id, words, shown, approvals, required, frontend=None):
    if not turn_id and not required:
        return
    if not turn_id or any(r.get("turn") == turn_id for r in approvals):
        raise Fail("approve: a fresh recorded human DECIDE turn is required")
    try:
        with open(DECIDE_TURNS, encoding="utf-8") as journal:
            turns = []
            for line in journal:
                row = json.loads(line)
                if not (line.endswith("\n") and isinstance(row, dict)
                        and isinstance(row.get("id"), str) and row["id"]
                        and isinstance(row.get("text"), str) and isinstance(row.get("human"), bool)
                        and parse_iso(row.get("at")) is not None):
                    raise ValueError("invalid turn record")
                if row["id"] == turn_id:
                    turns.append(row)
    except (OSError, ValueError, RecursionError):
        raise Fail("approve: cannot read the complete human DECIDE turn journal")
    if len(turns) == 1:
        turn = turns[0]
        seen_at, typed_at = parse_iso(shown["at"]), parse_iso(turn.get("at"))
        if (turn.get("human") is True and turn.get("text") == words and turn.get("frontend") == frontend
                and typed_at is not None and seen_at <= typed_at and fresh(turn.get("at"))):
            return
    raise Fail("approve: the recorded DECIDE turn does not match this displayed send")


def cmd_approve(a):
    if a.send_card:
        return approve_line(a, a.send_card)
    if not a.id:
        raise Fail("approve: name the draft, or give one --send-card NUMBER ID VERSION for each send NUMBER typed")
    pane = pane_check(a, "approve", a.words) if getattr(a, "from_info_pane", False) else None
    if not pane:
        require_sender("approve")
    cfg = load_config()
    desk.require_shown(a.id, a.version)
    cfg = living.checked_gateway(cfg, a.id)
    with checked_payload(a.id, cfg, "approve") as (d, m, (binding, _, _, fingerprint)):
        hand.refuse(d, m, binding, "approve")
        hand.told_on_card(d, m, binding, "approve")
        row, new = approval_row(a, m, binding, fingerprint, cfg, pane)
        if new:
            record_approval(row)
            log_approval(m, row)
    approval_done(row, new)
    return 0


def approve_line(a, cards):
    """Issue #896: one typed line of only `send N send M`, with the card shown for each N. Every draft passes the checks
    of a single approve, all under one lock, then every approval is recorded at once or none is."""
    if a.id or a.version or a.from_info_pane:
        raise Fail("approve: --send-card names the drafts and versions; leave out ID, --version and --from-info-pane")
    require_sender("approve")
    if any(not re.fullmatch(desk.LABEL, number) for number, _, _ in cards):
        raise Fail("approve: --send-card takes NUMBER ID VERSION of a displayed card; nothing was approved")
    if len({number for number, _, _ in cards}) < len(cards) or len({mid for _, mid, _ in cards}) < len(cards):
        raise Fail("approve: each number and each draft counts once; nothing was approved")
    line = " ".join("send " + number for number, _, _ in cards)
    if a.words != line:
        raise Fail("approve: the cards given need the words '%s'; nothing was approved" % line)
    cfg = load_config()
    if len(cards) > 1 and (a.turn or cfg["send"]["require_typed_turn"]):
        raise Fail("approve: a recorded typed turn counts for one send, so type each send NUMBER by itself; nothing was "
                   "approved")
    typed = {mid: number for number, mid, _ in cards}

    @contextmanager
    def blame(mid):
        try:
            yield
        except Fail as e:
            raise type(e)("send %s (%s): %s. Nothing on the line was approved" % (typed[mid], mid, e))

    for _, mid, version in cards:
        with blame(mid):
            desk.require_shown(mid, version)
    done = []
    cfg = living.checked_gateway(cfg, *(mid for _, mid, _ in cards))
    with checked_payloads([mid for _, mid, _ in cards], cfg, "approve", blame) as (d, drafts):
        for (number, mid, version), (m, (binding, _, _, fingerprint)) in zip(cards, drafts):
            one = argparse.Namespace(id=mid, version=version, words="send " + number, decision=a.decision, turn=a.turn)
            with blame(mid):
                hand.refuse(d, m, binding, "approve")
                hand.told_on_card(d, m, binding, "approve")
                row, new = approval_row(one, m, binding, fingerprint, cfg, None)
            if new and len(cards) > 1:
                row["typedLine"] = line
            done.append((m, row, new))
        record_approvals([row for _, row, new in done if new])
        for m, row, new in done:
            if new:
                log_approval(m, row)
    chats = {}
    for _, row, new in done:
        approval_done(row, new)
        first = chats.setdefault((row["app"], channel.key(row["channelTarget"]) if row.get("channelTarget")
                                  else row.get("threadId") or row["destination"]), row)
        if first is not row and "replies" in row:  # issue #890: the first one to land is a new message in that chat
            print("NOTE send %s goes to the same chat as send %s: once one of them is sent, the chat has a new message, "
                  "so the other stops and needs a new card" % (desk.tag(row), desk.tag(first)))
    return 0


def approval_row(a, m, binding, fingerprint, cfg, pane):
    """(the approval of the card shown for this draft, whether it is new), after every check. The caller holds the lock
    and records it."""
    shown = m.get("sendPreview") or {}
    approvals = read_send_approvals(a.id)
    # an approval a proven non-delivery handed on to its successor (living.not_sent) is that successor now
    handed = set(living.successors(approvals))
    earlier = [r for r in approvals if r.get("id") == a.id and r.get("version") == a.version
               and r["approval"] not in handed]
    if ("maskedCount" not in shown or shown["version"] != a.version
            or not fresh((earlier[-1] if earlier else shown).get("at"))):
        raise Changed("approve: %s; show the current preview in DECIDE first" % numbers.say(a.id, m, numbers.approvals(os.path.dirname(ODIR))))
    if type(shown.get("number")) is not int:
        raise Fail("approve: the card number of %s is damaged, so nothing was approved" % a.id)
    desk.require_way(cfg, binding["app"], m, shown, "approve")
    if shown["fingerprint"] != fingerprint:
        raise Changed("approve: draft changed; show a fresh preview in DECIDE")
    words = "send " + desk.label(shown)  # issue #950 (Q1331): the label names the version, not only the draft
    if a.words != words:
        raise Fail("approve: expected %s from the human in DECIDE; %s" % (words, numbers.say(a.id, m, numbers.approvals(os.path.dirname(ODIR)))))
    needs_turn = cfg["send"]["require_typed_turn"]
    if any(r["used"] or r.get("voided") or (needs_turn and not r.get("turn")) for r in earlier):
        raise Fail("approve: this version already has an approval that can't be used again")
    base, checked = shown.get("replies"), replies.source(living.for_app(cfg, binding["app"]), binding["app"])[0]
    if desk.unread(cfg, binding["app"], shown):  # issue #890: nothing to compare the chat with before the send
        raise Fail("approve: the chat wasn't read when card %s was shown, so a reply can't be ruled out; show a new "
                   "card in DECIDE (it says why the chat can't be read)" % desk.label(shown))
    if earlier:
        return earlier[-1], False
    verify_typed_turn(a.turn, words, shown, approvals, needs_turn or bool(pane), ips.FRONTEND if pane else None)
    aid = "ap-" + uuid.uuid4().hex
    decision = (a.decision or "").strip() or aid
    row = {"approval": aid, **binding, "number": shown["number"], "label": desk.label(shown), "version": a.version,
           "fingerprint": fingerprint, "words": words, "by": "human", "decision_id": decision,
           "at": iso(), "used": False, "maskedCount": shown["maskedCount"]}
    if checked is not None:
        row["replies"] = base
    if a.turn:
        row["turn"] = a.turn
    if pane:
        row["frontend"] = ips.FRONTEND
    return row, True


def log_approval(m, row):
    """The approval is recorded by now, so a log that can't be written must not read as a refusal."""
    try:
        log("approve", m, approval=row["approval"], words=row["words"], approvedBy=row["by"], typedLine=row.get("typedLine"))
    except OSError as e:
        print("WARN %s was approved, but %s couldn't be written: %s" % (row["id"], LOG, e.strerror), file=sys.stderr)


def approval_done(row, new):
    withdraw_ask(row["id"], "send %s" % desk.tag(row))
    print("OK %s %s for %s: %s" % ("approval" if new else "already approved,", row["approval"], row["id"], row["words"]))
    desk.tell_outbox(row)


def withdraw_ask(mid, words):
    """A send N typed for this card answers an open sent N question: the human wants it sent (#619)."""
    with Locked():
        d = load_ledger()
        m = d.get(mid)
        if m and m.pop("sentAsk", None) is not None:
            save_ledger(d)
            log("sent-ask-withdrawn", m, reason=words)


def live_approval(mid, shown, fingerprint, require_typed_turn):
    rows = [r for r in read_send_approvals(mid) if r.get("id") == mid and r.get("version")]
    if living.unsettled(rows):
        raise Fail("send: a previous attempt is spent; reconcile delivery before any further send")
    spent = {r["approval"] for r in rows if r["used"]}
    for row in reversed(rows):
        if not row.get("voided") and row["approval"] not in spent and row["version"] == shown["version"] and row["fingerprint"] == fingerprint:
            if not fresh(row.get("at")):
                raise Fail("send: approval expired; obtain a new preview and approval in DECIDE")
            if require_typed_turn and not row.get("turn"):
                raise Fail("send: obtain a new preview and approval with a recorded DECIDE turn")
            return row
    raise Fail("send: no current approval; show the current preview and obtain send in DECIDE")


SNAPSHOT_NAME = re.compile(r"send-[a-z0-9_]{8}")


def open_lease(snapshot):
    """A lease that isn't a file is an OSError here, like any other lease nobody can open."""
    fd = os.open(snapshot / ".lease", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a named pipe would wait for a writer
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("the lease isn't a regular file")
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise


def snapshot_active(m):
    name = m.get("sendSnapshot") or ""
    if not SNAPSHOT_NAME.fullmatch(name):
        return False
    try:
        lease = open_lease(Path(ODIR) / name)
    except FileNotFoundError:
        return False
    except OSError:
        raise Fail("cannot check the active send snapshot")
    with lease as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def clean_snapshots():
    # Called under the ledger lock, which also covers snapshot creation. A
    # live adapter inherits the lease even if the dispatching process dies.
    for path in Path(ODIR).glob("send-*"):
        if not SNAPSHOT_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
            continue
        try:
            lease = open_lease(path)
        except FileNotFoundError:
            shutil.rmtree(path, ignore_errors=True)
            continue
        except OSError:
            continue
        with lease as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(path, ignore_errors=True)


def prepare_snapshot(stack, ap, text, files):
    snapshot = Path(tempfile.mkdtemp(prefix="send-", dir=ODIR))
    try:
        lease = stack.enter_context((snapshot / ".lease").open("xb"))
        # Cleanup runs before releasing the lease, including on normal failure.
        stack.callback(shutil.rmtree, snapshot, ignore_errors=True)
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX)
        body = snapshot / "body"
        body.write_bytes(text.encode("utf-8"))
        attachments = []
        for index, (_, data) in enumerate(files):
            path = snapshot / ("attachment-%d" % index)
            path.write_bytes(data)
            attachments.append({**ap["attachments"][index], "path": str(path)})
        receipt = snapshot / "approval.json"
        # the read behind the card (#890) and the rest of a typed line (#896) are no sender's business
        kept = {k: v for k, v in ap.items() if k not in ("replies", "typedLine")}
        # issues #948, #1047: so the receipt echoes the members or the channel (whosaid drafts_sender.snapshot_approval)
        if new_chat(ap) or ap.get("channelTarget"):
            kept.setdefault("mentions", [])
        receipt.write_text(json.dumps({**kept, "body_file": str(body), "attachments": attachments}))
    except (OSError, UnicodeError):
        shutil.rmtree(snapshot, ignore_errors=True)
        raise Fail("send: could not prepare the private approval snapshot")
    return receipt, lease.fileno()


ERROR_PREFIX = re.compile(r"(?i)^(?:err(?:or)?|timeout|timed[-_ ]*out|fail(?:ed|ure)?|warn(?:ing)?)(?![a-z])")
ERROR_WORD = re.compile(
    r"(?i)(?<![a-z])(?:err(?:or)?|http|status|denied|unauthori[sz]ed|not[-_. ]*sent|"
    r"refused|rejected|forbidden|abort(?:ed)?|cancel(?:l?ed)?|exit|timeout|timed[-_. ]*out|"
    r"fail(?:ed|ure)?|warn(?:ing)?)(?![a-z])")


def error_id(value):
    return ERROR_PREFIX.match(value.lstrip()) or (any(c.isdigit() for c in value) and ERROR_WORD.search(value))


RECEIPT_IDS = {"messageId", "message_id", "mid"}
RECEIPT_STATE = {"status", "state", "result"}
RECEIPT_FLAGS = {"ok", "sent", "delivered"}
RECEIPT_THREAD = {"threadId", "thread_id"}  # issue #948: only a send that made a new chat names its thread


def new_chat(approval):
    return bool(approval.get("members")) and not approval.get("threadId")


def created_thread(out, approval):
    """The thread id a new-chat send's receipt names (confirmed_message has checked it), else None."""
    if not new_chat(approval):
        return None
    try:
        result = json.loads(out)
    except (ValueError, RecursionError):
        return None
    return next((v for k, v in result.items() if k in RECEIPT_THREAD), None) if isinstance(result, dict) else None
SENT_VALUES = ("sent", "delivered", "success", "succeeded")
MESSAGE_ID = re.compile(r"[A-Za-z0-9:@.#/_-]{1,200}")


def unique_receipt(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate receipt key")
    return result


def receipt_message_id(value):
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and MESSAGE_ID.fullmatch(value) and not error_id(value):
        return value
    return None


WHOSAID_RECEIPT_FIELDS = {
    "id", "chat", "thread_id", "hash", "target", "title", "ok", "result", "sent",
    "box_emptied", "message_shown", "mid", "attempt_at", "approval", "exit",
}
WHOSAID_APPROVAL_FIELDS = ("id", "hash", "by", "words", "decision_id")
WHOSAID_CHAT_APPROVAL_FIELDS = ("threadId", "app", "destination", "bodyHash", "mentions", "attachments")


def whosaid_thread(value):
    """Issue #948: a thread id whosaid names for a chat its send made: one line, no spaces, not a 19:preview- id (Teams
    gives a chat that isn't made yet one of those)."""
    return (isinstance(value, str) and MESSAGE_ID.fullmatch(value) is not None and not error_id(value)
            and "preview-" not in value)


def whosaid_confirmed(result, approval, approval_file):
    target = approval.get("channelTarget")  # issue #1047: the result names the very place that was approved
    if set(result) != WHOSAID_RECEIPT_FIELDS | ({"channelTarget"} if target else set()):
        return False
    if target and result["channelTarget"] != target:
        return False
    made = new_chat(approval)  # issue #948: the approved thread is null and the receipt names the chat the send made
    if made and not whosaid_thread(result["thread_id"]):
        return False
    if not (type(result["exit"]) is int and result["exit"] == 0
            and result["result"] == "sent"
            and (result["mid"] is None or isinstance(result["mid"], str) and receipt_message_id(result["mid"]) is not None)
            and all(result[key] is True for key in ("ok", "sent", "box_emptied", "message_shown"))
            and result["id"] == approval["id"] and result["chat"] == approval["destination"]
            and (made or result["thread_id"] == (target["channelId"] if target else approval["threadId"]))
            and result["hash"] == approval["hash"]
            and isinstance(result["target"], str) and result["target"]
            and isinstance(result["title"], str)
            and isinstance(result["attempt_at"], str) and parse_iso(result["attempt_at"]) is not None):
        return False
    echoed = result["approval"]
    if not isinstance(echoed, dict):
        return False
    if made or target:
        # A new chat or a channel takes only the whole echo: the chat binding with a null thread and exactly the approved
        # members, as whosaid 1.77.0 echoes a receipt with members and mentions (prepare_snapshot always writes mentions for it);
        # for a channel the approved channelTarget in their place
        session = echoed.get("session")
        if "session" not in echoed or session is not None and not (isinstance(session, str) and session):
            return False
        expected = {key: approval[key] for key in WHOSAID_APPROVAL_FIELDS}
        expected.update(file=os.path.abspath(approval_file), session=session, threadId=None, app=approval["app"],
                        destination=approval["destination"], bodyHash=approval["bodyHash"],
                        mentions=list(approval.get("mentions") or []), attachments=approval["attachments"],
                        **({"channelTarget": target} if target else {"members": list(approval["members"])}))
        return echoed == expected
    # Some wrappers forward only the original three approval fields. The
    # outer receipt still has to bind draft, destination, thread and hash.
    if echoed == {key: approval[key] for key in ("by", "words", "decision_id")}:
        return True
    if "session" not in echoed:
        return False
    session = echoed["session"]
    if session is not None and not (isinstance(session, str) and session):
        return False
    expected = {key: approval[key] for key in WHOSAID_APPROVAL_FIELDS}
    expected.update(file=os.path.abspath(approval_file), session=session)
    if echoed == expected:
        return True
    if not all(key in approval for key in WHOSAID_CHAT_APPROVAL_FIELDS):
        return False
    expected.update({key: approval[key] for key in WHOSAID_CHAT_APPROVAL_FIELDS})
    return echoed == expected


COPIES_POSTED = re.compile(r"(?:(?:Send|Post|Reply) )?posted ([1-9]\d*) copies(?: of the message\..*)?")


def whosaid_copies(out, approval, approval_file):
    """N when whosaid (1.66.0) says this approved send posted N >= 2 copies: exit 3, result unconfirmed, ok false, sent
    true, mid null, error "posted N copies" or "Send posted N copies of the message. ..." (Post or Reply for a channel),
    retry false when it is there, bound to this approval like a confirmed receipt. Else None. The message went
    out, so the draft is sent and never sent again; the extra copies are the human's to clean up."""
    try:
        result = json.loads(out, object_pairs_hook=unique_receipt)
    except (ValueError, RecursionError):
        return None
    fields = WHOSAID_RECEIPT_FIELDS | {"error"} | ({"channelTarget"} if approval.get("channelTarget") else set())
    if isinstance(result, dict) and result.get("retry") is False:
        del result["retry"]
    if not (isinstance(result, dict) and set(result) == fields):
        return None
    copies = isinstance(result["error"], str) and COPIES_POSTED.fullmatch(result["error"])
    if not (copies and int(copies[1]) >= 2 and type(result["exit"]) is int and result["exit"] == 3
            and result["result"] == "unconfirmed" and result["ok"] is False and result["sent"] is True
            and result["mid"] is None):
        return None
    rest = {key: value for key, value in result.items() if key != "error"}
    rest.update(exit=0, result="sent", ok=True, box_emptied=True, message_shown=True)
    return int(copies[1]) if whosaid_confirmed(rest, approval, approval_file) else None


TAB_WAYS = ("visible", "quiet", "front", "none")
TAB_FAILED = (None, "quiet", "front", "put-back")


def take_tab_step(out):
    """(The adapter's stdout without "tab_step", the step or None). A whosaid asked by tabs.send_env() says how the
    hidden tab got to work ("way") and which step failed. The key goes before any check of the receipt, so it can't
    change what counts as sent, not sent or unclear. An older whosaid has no such key: its stdout stays as it came.
    A receipt with the key twice stays as it came too, so it reads unclear."""
    class Twice(dict):
        """An object with a key twice: an unknown step, but never allowed in the receipt itself."""

    def twice(v):
        return isinstance(v, Twice) or any(map(twice, v.values() if isinstance(v, dict) else v if isinstance(v, list) else ()))
    try:
        result = json.loads(out, object_pairs_hook=lambda p: (dict if len(dict(p)) == len(p) else Twice)(p))
        if not (isinstance(result, dict) and "tab_step" in result):
            return out, None
        step = result.pop("tab_step")
        if twice(result):
            return out, None
        step = None if twice(step) else step
    except (TypeError, ValueError, RecursionError):
        return out, None
    known = (isinstance(step, dict) and set(step) - {"idle"} == {"way", "failed"}
             and step.get("idle", "unread") == "unread" and isinstance(step["way"], str) and step["way"] in TAB_WAYS
             and (step["failed"] is None or isinstance(step["failed"], str)) and step["failed"] in TAB_FAILED)
    # one line stays one line, more stay more: the check for "not delivered" reads the last line only
    lines = [x for x in out.splitlines() if x.strip()]
    return json.dumps(result, indent=2 if len(lines) > 1 else None), step if known else None


def tab_note(step, refused=False):
    """What to tell about the tab step: the one that failed, an idle time it could not read; else ''. A way that failed
    and was made up for by the next one is no news. refused: the refusal itself names the step that kept it hidden."""
    if not step:
        return ""
    failed, notes = step["failed"], []
    if "idle" in step:
        notes.append("Before the tab came forward the idle time could not be read, so it did not wait for a pause in typing")
    if failed == "put-back":
        notes.append("The human's tab or app did not come back to the front (failed step: put-back)")
    elif failed and step["way"] in ("none", failed) and not refused:
        notes.append("%s (failed step: %s)" % (
            "The tab stayed hidden" if step["way"] == "none" else "It stopped while the tab was awake", failed))
    return ". ".join(notes)


def confirmed_message(out, adapter_format, approval, approval_file):
    try:
        result = json.loads(out, object_pairs_hook=unique_receipt)
    except (ValueError, RecursionError):
        result = None
    if isinstance(result, dict):
        # whosaid's sender confirms a press by the emptied box and the shown message and names no message id. It
        # prints this receipt for a whosaid draft and, with --snapshot, for a draft that lives only in this ledger
        # (format fleet), so both formats take it (issue #593).
        if whosaid_confirmed(result, approval, approval_file):
            # From whosaid 1.66.0 mid names the one posted copy (issue #595); before, it is null.
            return receipt_message_id(result["mid"])
        if approval.get("channelTarget"):  # issue #1047: only the receipt that names the approved place counts
            raise Fail("send adapter did not confirm delivery to the approved channel")
        ids = set()
        confirmed = False
        threads = [v for k, v in result.items() if k in RECEIPT_THREAD]
        if new_chat(approval) and not (len(threads) == 1 and isinstance(threads[0], str) and threads[0].strip()
                                       and threads[0] == threads[0].strip() and threads[0].isprintable()):
            raise Fail("send adapter did not name the thread of the new chat")
        for key, value in result.items():
            if key in RECEIPT_THREAD and new_chat(approval):
                continue
            if key in RECEIPT_IDS:
                ids.add(receipt_message_id(value))
            elif (key in RECEIPT_STATE and value in SENT_VALUES) or (key in RECEIPT_FLAGS and value is True):
                confirmed = True
            else:
                break
        else:
            if confirmed and len(ids) == 1 and None not in ids:
                return ids.pop()
    raise Fail("send adapter did not confirm delivery")


STDERR_TAIL = 200
STDERR_WINDOW = 2000  # masked before the final cut, so the cut never leaves a piece of the message behind
MASK_MIN = 8  # a shorter run shared with the message is too common to hide (a word like "message")
MASK = "[message text]"


def flat(x):
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", x or "").split())


def mask_message(err, text):
    """err with every run of MASK_MIN or more characters that also occurs in the message replaced by MASK, plus each
    @mention of the message. A chat app's refusal can quote a cut piece of the draft, a link or a name (issue #600)."""
    body = flat(text)
    out, i = [], 0
    while i < len(err):
        k = 0
        while i + k < len(err) and err[i:i + k + 1] in body:
            k += 1
        if k >= MASK_MIN:
            if not out or out[-1] != MASK:
                out.append(MASK)
            i += k
        else:
            out.append(err[i])
            i += 1
    err = "".join(out)
    for name in sorted(set(re.findall(r"@\w[\w.-]*", body)), key=len, reverse=True):
        err = err.replace(name, MASK)
    # A token or key an adapter printed: 32 or more key-like characters in a row (#444 kept stderr out for this).
    return re.sub(r"[A-Za-z0-9_+=-]{32,}", "[redacted]", err)


def stderr_tail(err, text):
    """The end of the adapter's stderr on one line, at most STDERR_TAIL characters, for a failed send (issue #600).
    Never stdout (it can echo the body) and never the approval file; the message text is masked before the cut."""
    tail = mask_message(flat(err)[-STDERR_WINDOW:], text)
    return "..." + tail[-(STDERR_TAIL - 3):] if len(tail) > STDERR_TAIL else tail


def stage_for_send(a, cfg):
    """Issue #629: put a ledger-only Teams draft in whosaid's compose box before its send, with `drafts stage-file`.
    It runs only for a live approval of the card shown (the same checks cmd_send makes again under the lock before it
    spends anything), outside the lock, and never sends. A failed stage raises before the approval is spent, so the
    same send N still counts. Returns (staged, tab): staged true means the send must take --snapshot.
    Issue #711: it stages into an agent's tab only (the recorded stagedTab, else the only agent Teams tab), with
    --replace there, so an earlier try's text in that agent's box is replaced, never doubled; a box in a tab no agent
    opened is never cleared. A draft already staged with this text in that tab (or, #768, with no agent tab, staged
    with no tab) is not staged again: the read-back before the send checks the box."""
    with Locked():
        m = get(load_ledger(), a.id)
        if not living.stages_on_send(cfg, m):
            return False, None
    with checked_payload(a.id, cfg, "send") as (_, m, (binding, _text, _files, fingerprint)):
        shown = m.get("sendPreview")
        if not shown:
            raise Fail("send: show the current preview in DECIDE first")
        desk.require_way(cfg, binding["app"], m, shown, "send")
        if sent_ask(m, ageless=True):
            raise Fail("send: the human was asked whether they sent %s by hand (sent %s); it waits for confirm sent "
                       "or not sent in DECIDE" % (a.id, asked_label(m)))
        if shown["fingerprint"] != fingerprint:
            raise Fail("send: draft changed; show a fresh preview in DECIDE")
        live_approval(a.id, shown, fingerprint, cfg["send"]["require_typed_turn"])
    argv = living.stage_file_argv(cfg["adapter"])
    # issue #843: a draft already staged in the app with this text is sent from there; else the app first, the agent's
    # tab as the fallback, as fleet outbox stage does
    fresh = m["state"] == "staged" and m.get("stagedSha") == m.get("sha")
    if fresh and m.get("stagedSurface") == "app" and m.get("stagedTab"):
        return True, tabs.valid(m["stagedTab"])
    fell = None
    try:
        where, _why = surface.plan(cfg, argv)
        if where == "app" and not (fresh and m.get("stagedSurface") == "tab"):
            tab, fell = surface.stage_in_app(a.id, m, argv, True, False)
            if tab:
                _record_stage(a.id, m, tab, "app", None)
                return True, tab
        tab = tabs.choose(a.id, None, m.get("stagedTab") if m.get("stagedSurface") != "app" else None, "stage into",
                          open_tab=True)
        if fell and not tab:
            raise Fail("%s was not staged in the app: %s, and there is no agent Teams tab to fall back to" % (a.id, fell))
    except Fail as e:
        raise Fail("send: %s; nothing was staged or sent and the approval still counts" % e)
    if fell:
        print("%s: not staged in the app: %s; staging in the agent's tab %s instead" % (a.id, fell, tab),
              file=sys.stderr)
    # issue #768: with no agent tab too, a draft already staged with this text (OUTBOX ran fleet outbox stage first) is
    # not staged again into its full compose box; the --snapshot send's compare gate checks the box before the press
    if m["state"] == "staged" and m.get("stagedSha") == m.get("sha") and m.get("stagedTab") == tab:
        return True, tab
    if tab:
        argv = tabs.with_tab(tabs.with_replace(argv), tab, "whosaid", "the stage-file command")
    try:
        with stage_file(m) as path:
            out = run_adapter("stage", argv, mid=a.id, stage_file=path)
        result = json.loads((out.strip().splitlines() or [""])[-1])
    except (Fail, ValueError) as e:
        if chat_exists(getattr(e, "stdout", "")):
            raise Fail(CHAT_EXISTS % (a.id, a.id))
        # whosaid's stager refuses a compose box that holds any text, the text of an earlier try included: clearing a
        # box the human may have typed in is theirs to do, never this send's. An agent's own tab is replaced (#711).
        raise Fail("send: %s was not staged in whosaid, so nothing was sent and the approval still counts (%s). If "
                   "the chat's compose box still holds text, from an earlier try too, clear it in Teams, then send "
                   "again" % (a.id, e))
    if not (isinstance(result, dict) and result.get("staged") is True and result.get("bodyHash") == m.get("sha")):
        raise Fail("send: whosaid did not confirm it staged this exact text of %s; nothing was sent and the approval "
                   "still counts" % a.id)
    _record_stage(a.id, m, tab, "tab" if tab else None, fell)
    return True, tab


CHAT_EXISTS = ("send: Teams shows a chat that %s's members already have, so its messages were never read; nothing was "
               "sent and the approval still counts, but it can't go out as a new chat. Show a fresh card (fleet outbox "
               "preview %s), which reads that chat")


def chat_exists(out):
    """Issue #948: whosaid 1.77.0's stager stopped before the compose box because Teams has a chat with exactly these
    people (its last line: reason chat_exists)."""
    try:
        r = json.loads(((out or "").strip().splitlines() or [""])[-1])
    except ValueError:
        return False
    return isinstance(r, dict) and r.get("reason") == "chat_exists" and r.get("staged") is not True


def _record_stage(mid, m, tab, where, why):
    """The page and surface a stage on send used (issues #711, #843), kept for the read-back and the press."""
    if where != "app":
        surface.forget(mid)
    with Locked():
        d = load_ledger()
        cur = get(d, mid)
        for k, v in (("stagedTab", tab), ("stagedSurface", where), ("stagedWhy", why)):
            if v:
                cur[k] = v
            else:
                cur.pop(k, None)
        save_ledger(d)
    log("whosaid-staged", m, **({"stagedTab": tab} if tab else {}), **({"stagedSurface": where} if where else {}))


def asked_by_hand(mid, m):
    return ("send: the human was asked whether they sent %s by hand (sent %s); it waits for confirm sent or not sent in "
            "DECIDE" % (mid, asked_label(m)))


def send_readback_approval(a, cfg):
    """The live approval send N will spend, read under the lock with the checks cmd_send makes again before spending."""
    with checked_payload(a.id, cfg, "send") as (d, m, (binding, _text, _files, fingerprint)):
        shown = m.get("sendPreview")
        if not shown:
            raise Fail("send: show the current preview in DECIDE first")
        desk.require_way(cfg, binding["app"], m, shown, "send")
        if sent_ask(m, ageless=True):
            raise Fail(asked_by_hand(a.id, m))
        if shown["fingerprint"] != fingerprint:
            raise Fail("send: draft changed; show a fresh preview in DECIDE")
        ap = live_approval(a.id, shown, fingerprint, cfg["send"]["require_typed_turn"])
        row_as_approved(d, m, ap, cfg)  # before its fields say which chat is read, and once more right before the press
        return ap


def check_replies(a, cfg, staged=False):
    """Issue #890: the last step before the approval is spent, in the kit and not in the desk's hands. Read the chat
    again and compare it with the one behind the card the human approved. Anything that changed, or a chat that can't be
    read, uses up the approval and sends nothing. staged: this run put the text in the compose box. Returns (approval id,
    when the read ended); raises after a stop."""
    ap = send_readback_approval(a, cfg)
    stop = reply_stop(ap, cfg, a.id)
    if stop is None:
        return ap["approval"], time.time()
    with checked_payload(a.id, cfg, "send") as (d, m, (_binding, _text, _files, fingerprint)):
        # Another send may have spent it meanwhile: then its own message is what looks new here, and this raises.
        shown = m.get("sendPreview") or {}
        now_ = live_approval(a.id, shown, fingerprint, cfg["send"]["require_typed_turn"]) if shown else {}
        if now_.get("approval") != ap["approval"]:
            raise Fail("send: the approval of %s changed meanwhile; nothing was sent by this run" % a.id)
        if staged or m["state"] == "staged":
            stop["staged"] = True
        living.stop_for_reply(d, m, ap, stop)
    why = replies.told(stop)
    desk.tell_decide(ap, "not sent", living.stop_line(stop))
    raise Fail("STOPPED %s: not sent, %s. The approval is used up: it needs a new card and a new send" % (a.id, why))


def reply_stop(ap, cfg, mid):
    """What changed in the chat since the card behind approval ap, or why it can't be told; None when nothing did, or when
    no reader is set for the app. It only reads."""
    how, missing = replies.source(cfg, ap["app"])
    if how is None:
        return None
    if how == "missing":
        stop = {"unread": missing}
    elif not replies.usable(ap.get("replies")):
        stop = {"unread": "its card was shown without a read of the chat"}
    elif ap["replies"].get("source") == replies.NEW_CHAT:  # issue #948: look again for a chat with exactly them
        try:
            stop = None if not ap.get("threadId") and new_chat_thread(cfg, ap, mid) is None else {"exists": True}
        except replies.Unread as e:
            stop = {"unread": str(e)}
    else:
        try:
            seen = replies.read(cfg, ap["app"], ap, mid, ap["replies"]["since"])
            stop = ({"unread": "what was read is older than what the card saw"} if replies.went_back(ap["replies"], seen)
                    else replies.changes(ap["replies"], seen))
        except replies.Unread as e:
            ask_auth_once(e)
            stop = {"unread": str(e)}
    if stop is not None and ap.get("channelTarget"):
        stop["in"] = channel.word(ap["channelTarget"])
    return stop


def readback(mid, cfg, tab, ap=None, sent=False, command=None, verb="copy"):
    """Issue #711: whosaid reads the compose box in tab back (`drafts send ... --dry-run --tab TAB`: every check the real
    send makes, no input, nothing written, the decision id stays unused) and must find exactly the text of the
    ledger's sha. With no approval yet (mark-staged) the receipt it reads is one that approves nothing: words "send",
    by "readback", a fresh decision id, and a dry run never presses. A failure raises before anything is spent."""
    after = "nothing was sent and the approval still counts" if sent else "nothing was recorded"
    with checked_payload(mid, cfg, verb) as (_, m, (binding, text, files, _fingerprint)):
        sha = m.get("sha")
    if command is None:  # the command send N would run: a draft staged from a stage file is sent with --snapshot
        command = cfg["send"]["command"] or []
        if command and living.stages_on_send(cfg, m):
            command = living.snapshot_command(command)
    argv = tabs.readback_argv(command, tab)
    if not argv:
        raise Fail("%s: send.command can't read tab %s back (only whosaid's drafts send can, with send.enabled); %s"
                   % (mid, tab, after))
    if ap is None:
        token = uuid.uuid4().hex[:16]
        ap = {"approval": "readback-" + token, **binding, "number": 0, "version": "readback", "words": "send",
              "by": "readback", "decision_id": "readback-" + token}
    with ExitStack() as stack:
        with Locked():  # clean_snapshots runs under the lock and removes a snapshot dir that has no lease yet
            receipt, lease_fd = prepare_snapshot(stack, ap, text, files)
        try:
            rc, out, _err = run_adapter("readback", argv, mid=mid, approval=ap["approval"], approval_file=str(receipt),
                                        with_rc=True, ok=tuple(range(256)), pass_fds=(lease_fd,))
        except Fail as e:
            raise Fail("%s: could not read tab %s back (%s); %s" % (mid, tab, e, after))
    why = tabs.check_readback(mid, out, sha, tab)
    if why:
        raise Fail("%s: the compose box in tab %s is not its staged text (%s); %s. Stage it again there "
                   "(fleet outbox stage %s --replace --tab %s)" % (mid, tab, why, after, mid, tab))
    log("readback", m, stagedTab=tab)


def not_while_paused(verb="send"):
    """Issue #1053: a send that has not started waits for the resume. Nothing sends it then: OUTBOX runs it again, and
    the approval's age and the chat's newer messages are checked as for any send."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fleet_mesh
    if fleet_mesh.paused():
        raise Fail("%s: %s; nothing was sent and the approval still counts, so run it again after fleet resume (ROUTE or "
                   "the human runs it)" % (verb, fleet_mesh.PAUSED))


def sendable(a, m, binding, fingerprint, cfg, checked, read_at, verb="send"):
    """The checks right before a send or a hand press spends the approval, under the lock. (card shown, approval)."""
    # Read again under the lock: a switch turned off since the approval stops a send that hasn't started.
    current = load_config()
    not_while_paused(verb)
    shown = m.get("sendPreview")
    if not shown:
        raise Fail("send: show the current preview in DECIDE first")
    desk.require_way(current, binding["app"], m, shown, "send")  # first, so the refusal names the setting
    if sent_ask(m, ageless=True):  # issue #619: the human may have sent it by hand; one answer in DECIDE settles which
        raise Fail(asked_by_hand(a.id, m))
    if living.for_app(current, binding["app"]) != cfg:
        raise Fail("send: %s changed just now; run it again" % cfg["path"])
    if shown["fingerprint"] != fingerprint:
        raise Fail("send: draft changed; show a fresh preview in DECIDE")
    ap = live_approval(a.id, shown, fingerprint, cfg["send"]["require_typed_turn"])
    # issue #890; wall time, since the monotonic clock stands still while a Mac sleeps
    if ap["approval"] != checked or not 0 <= time.time() - read_at <= replies.STALE_CHECK:
        raise Fail("send: the chat was read too long ago or for another approval; nothing was sent and the "
                   "approval still counts, so run it again")
    return shown, ap


def cmd_send(a):
    require_sender("send")
    not_while_paused()
    cfg = load_config()
    settings = cfg["send"]
    if not settings["enabled"]:
        raise Fail("send is off: set send.enabled to true in %s, or use fleet outbox copy %s and have the human send it "
                   "in the chat app" % (cfg["path"], a.id))
    if cfg["sendBuiltin"]:
        with Locked():
            cfg = living.for_app(cfg, get(load_ledger(), a.id).get("app"))
        settings = cfg["send"]
    if not living.takes_snapshot(settings):
        raise Fail("send adapter must accept the approved snapshot via {approval_file}")
    unconfirmed = tuple(settings["unconfirmed_exit"])
    timeout = adapter_timeout()
    staged_now, tab = stage_for_send(a, cfg)
    command = living.snapshot_command(settings["command"]) if staged_now else settings["command"]
    with Locked():
        outlook_draft = get(load_ledger(), a.id).get("app") == "outlook"
    if not staged_now and not outlook_draft:  # issue #711: a draft staged earlier is sent from the tab it was staged in, an agent's
        with Locked():
            row = get(load_ledger(), a.id)
        recorded = row.get("stagedTab")
        try:
            if row.get("stagedSurface") == "app" and recorded:  # issue #843: staged in the app, sent from the app
                tab = tabs.valid(recorded)
            else:
                tab = tabs.choose(a.id, None, recorded, "press Send in", auto=tabs.is_whosaid_send(command))
        except Fail as e:
            raise Fail("send: %s; nothing was sent and the approval still counts" % e)
    if tab:
        try:
            pressing = tabs.with_tab(command, tab, cfg["adapter"]["format"], "send.command")
        except Fail as e:
            raise Fail("send: %s; the approval still counts" % e)
        readback(a.id, cfg, tab, send_readback_approval(a, cfg), sent=True, command=command)
        command = pressing
    gateway = living.checked_gateway(cfg, a.id).get("jiraGateway")
    if gateway:  # before the approval is spent; the sender checks once more by itself
        raise Changed("send: this draft now goes out by copy (%s); show a new card in DECIDE" % living.jira.REASONS[gateway])
    checked, read_at = check_replies(a, cfg, bool(staged_now))
    with ExitStack() as snapshot:
        with checked_payload(a.id, cfg, "send") as (d, m, (binding, text, files, fingerprint)):
            clean_snapshots()
            shown, ap = sendable(a, m, binding, fingerprint, cfg, checked, read_at)
            row_as_approved(d, m, ap, cfg)
            hand.refuse(d, m, binding, "send")
            hand.told_on_card(d, m, binding, "send")
            try:
                replies.first_alone(d, binding.get("chatId"), a.id)  # issue #1228: two at once would both make the chat
            except replies.Unread as e:
                raise Fail("send: %s; nothing was sent and the approval still counts" % e)
            receipt, lease_fd = prepare_snapshot(snapshot, ap, text, files)
            # issue #778: the sent text for the read-back, written before the approval is spent
            check = None if binding.get("channelTarget") else delivered.plan(  # #1047: it reads chats only
                cfg, binding["app"], a.id, text, binding.get("mentions"), now())
            if check is not None:
                check["thread"] = binding.get("threadId")
            hand.put(d, m, "send", binding, binding["bodyHash"], attempt=ap["approval"], since=ap["at"])  # before the spend
            record_approval({**ap, "used": True})
            set_state(m, UNCLEAR)
            m["approval"] = ap["approval"]
            noted = dict(m.get("sentOutside") or {})
            m["sendSnapshot"] = receipt.parent.name
            save_ledger(d)
            log("send-start", m, approval=ap["approval"], words=ap["words"])
        rc = err = step = None
        try:
            try:
                rc, out, err = run_adapter("send", living.sender_argv(command), mid=a.id,
                                           approval=ap["approval"], approval_file=str(receipt), with_rc=True,
                                           ok=(0,) + unconfirmed + tuple(cfg["notDeliveredExit"])
                                           + living.handoff_exit(settings["command"]), pass_fds=(lease_fd,),
                                           timeout=timeout, env=tabs.send_env())
                out, step = take_tab_step(out)
            except AdapterFail as e:  # issue #630: no send.not_delivered_exit, but the receipt itself may prove it
                e.stdout, step = take_tab_step(getattr(e, "stdout", ""))
                if not living.confirmed_not_delivered(e.rc, getattr(e, "stdout", ""), cfg):
                    raise
                rc, out, err = e.rc, e.stdout, e.stderr
            mid = copies = unverified = made = None
            if rc == 0:
                if err.strip():
                    raise Fail("send adapter did not confirm delivery")
                mid = confirmed_message(out, cfg["adapter"]["format"], ap, receipt)
                made = created_thread(out, ap)
                if made and check is not None:
                    check["thread"] = made
                unverified = living.unverified(settings["command"], receipt)  # issue #724: the read-back said otherwise
            elif rc in unconfirmed:
                copies = whosaid_copies(out, ap, receipt)
                if copies:  # issue #948: copies still made the chat, so later drafts to them go there
                    made = created_thread(out, ap)
            undelivered = living.confirmed_not_delivered(rc, out, cfg)
            if rc in cfg["notDeliveredExit"] and not undelivered:
                raise Fail("send adapter did not confirm that nothing was sent")
        except Fail as e:
            if isinstance(e, AdapterFail):
                rc, err = e.rc, e.stderr
            tail, tabbed = stderr_tail(err, text), tab_note(step)
            why = "%s (%s%s)" % (e, "no exit code" if rc is None else "exit %d" % rc,
                                 ", stderr: " + tail if tail else ", no stderr")
            with Locked():
                d = load_ledger()
                m = get(d, a.id)
                notice = hand.concurrent_notice(d, m)
                log("send-failed", m, approval=ap["approval"], reason=str(e), exit=rc, stderr=tail,
                    **({"tabStep": step} if step else {}))
                late = living.late_ids(m, noted)
                for message in late:
                    log("maybe-sent-twice", m, approval=ap["approval"], messageId=message)
            double = "It may have gone out twice: message %s was found meanwhile" % ", ".join(late) if late else ""
            desk.tell_decide(ap, "unclear", ". ".join(x for x in (tabbed, double, notice) if x))
            raise Fail("send adapter failed; approval is spent. Check whether the message arrived. Why: %s." % why
                       + (tabbed and " %s." % tabbed) + (double and " " + double) + (notice and " " + notice))
        if undelivered:
            why = living.why_not_sent(settings["command"], out, text, err)
            if step and step["failed"] in ("quiet", "front") and step["way"] in ("none", step["failed"]) and (
                    "failed step: " + step["failed"] not in why):
                why += " (failed step: %s)" % step["failed"]
            if tab_note(step, refused=True):
                why += ". " + tab_note(step, refused=True)
            again = not living.refused_every_time(why) and living.may_go_again(settings["command"], out) and (not ap.get("channelTarget") or channel.may_retry(out))
            kept, notice = living.record_not_delivered(a.id, ap["approval"], noted, reason=why, retry=again)
            living.ask_auth(settings["command"], out)  # issue #709: a Jira token that didn't resolve or was refused
            if notice:
                desk.tell_decide(ap, "unclear", notice)
                raise Fail("%s: the adapter sent nothing, but %s" % (a.id, notice))
            if kept:
                desk.tell_decide(ap, "not sent", "Not sent, nothing typed: %s. The approval still counts for one retry, "
                                 "so OUTBOX can send it again with no new card" % why)
                raise Fail("%s: not sent, nothing typed (%s). The approval still counts for one retry: send it again "
                           "(fleet outbox send %s)" % (a.id, why, a.id))
            if kept is not None:
                look = " It may already be in the channel, so look there first." if ap.get("channelTarget") else ""
                desk.tell_decide(ap, "not sent", "Not sent, nothing typed: %s.%s It needs a new card and a new send"
                                 % (why, look))
                raise Fail("%s: not sent, nothing typed (%s).%s It needs a new preview and a new send" % (a.id, why, look))
            desk.tell_decide(ap, "not sent", "That is what the adapter says, but the draft was settled meanwhile")
            raise Fail("the adapter says %s wasn't sent, but it was settled meanwhile; see fleet outbox show %s"
                       % (a.id, a.id))
        if living.handoff(settings["command"], rc, out, a.id, ap):  # issue #724: OUTBOX posts it through the Jira MCP
            return 0
        try:
            with Locked():
                d = load_ledger()
                m = get(d, a.id)
                notice = hand.concurrent_notice(d, m)
                # Ids the chat app named while this send ran: they belong to an earlier attempt or an earlier text.
                twice = living.late_ids(m, noted, mid)
                earlier = receipt_message_id(m.get("messageId")) if m["state"] == "sent" else None
                if earlier not in (None, mid, *twice):
                    twice.append(earlier)
                    if mid:
                        m.setdefault("sentOutside", {})[a.id] = earlier
                if rc == 0 or copies:
                    set_state(m, "sent")
                    m.update(messageId=mid or m.get("messageId"), sentAt=iso(), sentBy="outbox")
                    if made:  # issue #948: later drafts to these members go to this chat
                        m.update(threadId=made, createdChat=made)
                    m.pop("flag", None)
                    m.pop("droppedReason", None)
                    if unverified:
                        m["flag"] = "sent-unverified: " + unverified
                    elif rc == 0 and living.read_back_proven(settings["command"], receipt):
                        m["sentProof"] = "readback"  # issue #945: the comment read back by its id said the card
                    m.pop("delivery", None)
                    if rc == 0 and check is not None and not unverified:
                        m["delivery"] = check  # the read-back below fills it in (issue #778)
                    else:
                        check = None
                    if copies:
                        m.update(flag="posted %d copies" % copies, copiesPosted=copies)
                    if mid and (m.get("sentOutside") or {}).get(a.id) == mid:
                        del m["sentOutside"][a.id]  # the app had named this very message before the adapter did
                    save_ledger(d)
                    log("sent", m, approval=ap["approval"], words=ap["words"], messageId=m.get("messageId"),
                        **({"createdChat": made} if made else {}),
                        **({"copies": copies} if copies else {}), **({"tabStep": step} if step else {}))
                else:
                    log("send-unconfirmed", m, approval=ap["approval"], **({"tabStep": step} if step else {}))
                for message in twice:
                    certain = mid and message != "unknown"
                    log("sent-twice" if certain else "maybe-sent-twice", m, approval=ap["approval"], messageId=message)
        except OSError as e:
            raise Fail("%s; but that couldn't be written down (%s). Don't send %s again: check fleet outbox show %s"
                       % ("the adapter says the message was sent" if rc == 0 else "the delivery is unclear", e.strerror,
                          a.id, a.id))
    if rc == 0 or copies:
        living.close_in_whosaid(a.id, mid)
    tabbed = tab_note(step)
    if tabbed:
        print("WARN %s: %s" % (a.id, tabbed))
    if notice:
        print("WARN " + notice)
    if copies:
        print("WARN sent %s, but it went out %d times; it is not sent again, so delete the extra copies in the %s"
              % (a.id, copies, where(m)))
        desk.tell_decide(ap, "sent", ". ".join(
            ["It went out %d times; delete the extra copies in the %s" % (copies, where(m))] + ([tabbed] if tabbed else []) + ([notice] if notice else [])))
        return 0
    landed, seen = None, rc != 0 and living.why_unclear(settings["command"], out) or ""
    if rc == 0 and check is not None:  # issue #778: ask the chat app whether it really landed
        try:
            landed, rec, note = delivered.after_send(cfg, a.id, ap, mid)
            mid = rec.get("message_id") or mid
        except Exception as e:  # the press is recorded; a check that broke never fails the send, the tick asks
            print("WARN %s: the delivery check couldn't run (%s); the tick asks DECIDE whether it landed"
                  % (a.id, living.reason(e)), file=sys.stderr)
    if rc == 0 and unverified:
        print("WARN sent %s (message %s), unverified: %s. It is never sent again" % (a.id, mid or "?", unverified))
    elif rc == 0 and landed is False:
        print("WARN sent %s (message %s) on approval %s, but %s: it is never sent again; DECIDE asks whether it "
              "landed" % (a.id, mid or "?", ap["approval"], delivered.line(a.id, rec)))
    elif rc == 0:
        print("OK sent %s (message %s) on approval %s: %s%s" % (a.id, mid or "?", ap["approval"], ap["words"],
                                                            ", " + delivered.line(a.id, rec) if landed else ""))
    elif not twice:
        print("WARN %s delivery unclear; check whether the message arrived%s" % (a.id, seen and ". " + seen))
    known = [message for message in twice if message != "unknown"]
    double = "%s: message %s of an earlier attempt or text was found while this one was being sent" % (
        "went out twice" if mid else "may have gone out twice", ", ".join(known)) if known else ""
    if twice and not known:
        double = "may have gone out twice. An earlier send was reported during this send. Check the chat"
    notes = (["Sent unverified: %s; check it, it is never sent again" % unverified] if rc == 0 and unverified else []) \
        + ([note] if landed is not None else []) + (["It " + double] if double else []) + ([tabbed] if tabbed else [])
    if seen:
        notes.append(seen)
    if notice:
        notes.append(notice)
    desk.tell_decide(ap, "sent" if rc == 0 else "unclear", ". ".join(notes))
    if twice:
        print("WARN %s %s" % (a.id, double))
    return 0


def cmd_tell(a):
    """Issue #891: tell DECIDE a draft is ready. The kit writes the line, with the number the ledger has right now."""
    if caller_role() not in (None, "", "outbox", "human"):
        raise Fail("tell: only OUTBOX tells DECIDE about a draft")
    note = " ".join((a.note or "").split())
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        check(m, "tell")
        old = numbers.wrong(a.id + " " + note, os.path.dirname(ODIR))
        if old:
            raise Fail("tell: %s; leave the number out of --note" % old)
        try:
            unread = desk.unread(load_config(), living.app_of(m), m.get("sendPreview") or {})
        except Fail:
            unread = False
        now = living.listed(m, d)
        stopped = add_recs([m], [now], d)
        text = numbers.line(a.id, m, note, numbers.approvals(os.path.dirname(ODIR)), unread=unread,
                            held=now["rec"] if stopped else "")
    key = hashlib.sha256(("%s %s" % (a.id, text)).encode()).hexdigest()[:16]
    print("%s\nDECIDE: %s" % (text, desk.tell("OUTBOX", None, text, "outbox-ready-%s-%s" % (a.id, key))))
    return 0


def cmd_read_check(a):
    """Issue #890: prove that a chat can be read the way the reply check reads it. It only reads: no draft, no approval,
    nothing staged, sent or recorded, and it prints counts and times, never a name or a text."""
    cfg = load_config()
    own = living.for_app(cfg, a.app)
    note = ""
    if a.app == "teams" and replies.source(own, a.app)[0] == "missing" and replies.suggested(cfg):
        form = {**replies.suggested(cfg), "max_age": replies.MAX_AGE["whosaid"]}
        own = {**own, "replies": {**own["replies"], a.app: form}}
        note = "\nThis tried the suggested setting, which outbox.json doesn't have yet: " + replies.fix(cfg, a.app)
    how, why = replies.source(own, a.app)
    try:
        if how is None:
            raise replies.Unread(why)
        chat = messages_chat(a.thread) if how == "messages" else a.thread
        if how == "messages" and living.messages.first_number(chat):  # issue #1228: no chat, so nothing was read
            raise replies.Unread("Messages has no chat with this number; a draft to it would be a first message")
        got = replies.read(own, a.app, {"threadId": a.thread, "chatId": chat}, "read-check")
    except replies.Unread as e:
        print("FAIL the %s chat can't be read: %s%s" % (a.app, e, note))
        return 1
    print("OK the %s chat can be read: %s%s, complete up to %s. Nothing was sent, staged or recorded.%s" % (
        a.app, replies.some(len(got["ids"]), "message"),
        ", the newest at %s, %s" % (iso(got["ids"][0][2]), replies.author(got.get("newestBy"), named=False))
        if got["ids"] else "", got["asOf"], note))
    return 0


def messages_chat(thread):
    return living.messages.chat_of(thread)


@contextmanager
def press_not_recorded(mid, said=None):
    """OUTBOX reports a press it already made, so every refusal says what that means: the message is out. Its text is held
    (fleet_outbox_hand) until the human answers or the post is found, whatever made the refusal; while the approval still
    counts, the sent N question is opened too, which holds OUTBOX's send."""
    checked = {}
    try:
        yield checked
    except Fail as e:
        held = "" if checked.get("held") else hold_after_press(mid, said, checked.get("text"))
        e.args = ("%s. The message is already posted, so do not send it again%s" % (e, held),)
        raise


def hold_after_press(mid, said=None, verified_text=None):
    """Hold the text of a press that couldn't be recorded, and say how the hold ends; "" when nothing needs or takes one."""
    try:
        with Locked():
            d = load_ledger()
            m = d.get(mid) or {}
            if not m or m.get("state") == "sent":
                return ""
            if m.get("state") == UNCLEAR:
                # The payload lookup may have failed while another process started sending.
                if snapshot_active(m) or living.mcp_pending(m):
                    hand.report(d, m, said, during=m["approval"])
                    return ". " + hand.concurrent_notice(d, m)
                return ""  # already held by its own spent approval
            label, both = hand.report(d, m, said, verified_text)
            live = m.get("state") in READY and living.live_approval(m, read_send_approvals(mid))
            if live and fresh(live.get("at")):
                if not sent_ask(m, ageless=True):
                    open_ask(m)
                    save_ledger(d)
                    log("sent-ask", m, number=m["sentAsk"]["number"], reason="a hand press wasn't recorded")
            return "; its text is held and its send waits until the human types sent %s%s in DECIDE" % (
                label, " or not sent %s" % label if both else "")
    except (Fail, OSError):
        return ""


def pressed_approval(a, m, binding, fingerprint, cfg, after):
    """The live approval a press reported without hand-begin is covered by, checked under the lock."""
    shown = m.get("sendPreview")
    if not shown:
        raise Fail("hand-sent: %s has no card the human saw; %s" % (a.id, after))
    how, why = desk.way(cfg, binding["app"], m)
    if how != "send":  # issue #1047: no send N to spend, and "copy it" would invite a second post
        label = desk.label(shown)
        raise Fail("hand-sent: this draft goes by copy (%s), so there is no send N to spend and it isn't "
                   "recorded as sent. If it is already posted, don't post it again: tell DECIDE, and the human types sent "
                   "%s, then confirm sent %s" % (why, label, label))
    try:
        desk.require_way(cfg, binding["app"], m, shown, "send")
    except Fail as e:
        raise Fail("hand-sent: %s; %s" % (e, after))
    if shown["fingerprint"] != fingerprint:
        raise Fail("hand-sent: %s changed after its card was shown, so that send N doesn't cover it; %s"
                   % (a.id, after))
    try:
        return live_approval(a.id, shown, fingerprint, cfg["send"]["require_typed_turn"])
    except Fail as e:
        raise Fail("hand-sent: no live send N for the card shown (%s); %s" % (e, after))


def cmd_hand_sent(a):
    """Issue #731: OUTBOX pressed Send by hand, in its own tab, for the card the human approved with send N. Never a
    way to send: it records a press already made, and only one the human's live send N for the shown card covers,
    which it spends. With no matching readback (below) the draft goes to delivery-unclear (never sent on OUTBOX's bare
    word, since recorder() keeps OUTBOX from declaring a send delivered), so the card says unclear, not expired; then the chat is read once (adapter.posted
    or arrived), and a post of the text settles it sent. Else the tick looks again and DECIDE asks the human. That
    look only settles sent: a chat read seconds after the press may not show the post yet, so "not there" is left to
    the tick's later looks, never a reopen that would invite a second send.
    Issue #949: --readback-file F (- for stdin) is the post as OUTBOX read it back from the chat after the press, never
    the compose box. When it says what the approved text says (the words and links in order, as jira-posted compares),
    the send is recorded sent on that readback (--message-id names the post when the chat shows one), with no sent N or confirm sent N from the human. A readback that differs or is empty changes
    nothing above: the draft goes to delivery-unclear and the chat look runs.
    An open sent N question doesn't stop any of this: the press is recorded and the question is closed with it, so
    not sent N can't leave the approval live for a second post. A report that is refused while the approval still
    counts opens that question (press_not_recorded), so the send waits for the human."""
    require_sender("hand-sent")
    said = None
    if a.readback_file:
        try:
            said = sys.stdin.read() if a.readback_file == "-" else Path(a.readback_file).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            said = ""
    def check_running(d, m):
        # The sender can spend its approval while the report reads the payload outside the lock.
        # Record at the first observation, before releasing that same lock to the adapter result.
        if m["state"] == UNCLEAR and (snapshot_active(m) or living.mcp_pending(m)):
            hand.report(d, m, said, during=m["approval"])
            checked["held"] = True
            raise Fail("hand-sent: a send is running. " + hand.concurrent_notice(d, m))

    with press_not_recorded(a.id, said) as checked:
        with Locked():
            d = load_ledger()
            m = get(d, a.id)
            check_running(d, m)
            opened = hand.open_row(d, a.id)
        cfg = load_config()
        if cfg["sendBuiltin"]:
            cfg = living.for_app(cfg, m.get("app"))
    after = ("it isn't recorded as sent. A send no live send N covers is the human's to record: tell DECIDE, and the "
             "human types sent N for its card")
    with press_not_recorded(a.id, said) as checked, checked_payload(
            a.id, cfg, "show" if opened else "hand-sent", on_locked=check_running) as (
            d, m, (binding, approved_text, _files, fingerprint)):
        checked["text"] = approved_text  # adapter drafts have no local body when the approval is refused
        if opened:  # hand-begin made the checks and spent the approval before the press
            opened, ap = hand.begun(d, a.id)
        else:
            ap = pressed_approval(a, m, binding, fingerprint, cfg, after)
        matched, why = readback_matches(said, approved_text)
        # a post with other words was read back: a later look that misses the approved text proves nothing then
        other = {"readback": "differs"} if not matched and (said or "").strip() else {}
        hold = opened or hand.put(d, m, "send", binding, binding["bodyHash"], attempt=ap["approval"], since=ap["at"])
        if other:
            hand.keep_readback(d, hold["key"], said)
        record_approval({**ap, "used": True, "handSent": True, **other})
        if opened:
            hand.close(d, a.id, opened["key"])
        m["approval"] = ap["approval"]
        m["handSentAt"] = iso()
        m.pop("sentAsk", None)
        if matched:
            set_state(m, "sent")
            m.update(sentAt=iso(), sentBy="outbox", sentProof="readback",
                     **({"messageId": a.message_id} if a.message_id else {}))
            for key in ("flag", "droppedReason"):
                m.pop(key, None)
        else:
            set_state(m, UNCLEAR)
        save_ledger(d)
        log("hand-sent", m, approval=ap["approval"], words=ap["words"])
        if matched:
            log("sent", m, approval=ap["approval"], words=ap["words"], reason="readback")
    if matched:
        living.close_in_whosaid(a.id, a.message_id)
        desk.tell_decide(ap, "sent", "OUTBOX pressed Send by hand and read the post back; it matches the approved text")
        print("OK sent %s on approval %s: the hand send's readback matches the approved text, so it is recorded sent "
              "and never sent again" % (a.id, ap["approval"]))
        return 0
    if why:
        print("WARN %s: %s, so the readback doesn't record it; it goes delivery-unclear and the chat look decides"
              % (a.id, why))
    desk.tell_decide(ap, "unclear", "OUTBOX pressed Send by hand in its own tab; it is recorded only once the chat "
                     "shows the post, or the human says")
    try:
        changes = living.posted_once(cfg, pick=lambda c: c["id"] == a.id, settle_absent=False)
    except Fail as e:
        changes = [("WARN", a.id, "the chat couldn't be checked: %s" % e)]
    for kind, mid, what in changes:
        print("%s %s: %s" % ("WARN" if kind == "WARN" else "OK", mid, what))
    with Locked():
        m = get(load_ledger(), a.id)
    if m["state"] == "sent":
        desk.tell_decide(ap, "sent", "The chat shows the post (message %s)" % m.get("messageId"))
        return 0
    print("OK %s delivery-unclear: the hand send on approval %s is recorded and the approval is spent. The chat "
          "doesn't show it yet; the tick looks again, and DECIDE asks the human" % (a.id, ap["approval"]))
    return 0


def readback_matches(said, text):
    """Issue #949: (True, None) when the hand send's readback says what the approved text says, else (False, why), why
    None when no readback was given."""
    if said is None:
        return False, None
    if not said.strip():
        return False, "the post could not be read back (the readback is empty)"
    if not living.jira.same_text(text, said):
        return False, "the post read back differs from the approved text"
    return True, None


def cmd_log(a):
    rs = read_jsonl(LOG)
    if a.json:
        print(json.dumps(rs, indent=1))
    else:
        for r in (x for x in rs if isinstance(x, dict)):
            extra = " ".join("%s=%s" % (k, r[k]) for k in ("reason", "approval", "words", "messageId") if r.get(k))
            print("%s %-12s %-22s %-16s %s %s" % (r.get("at"), r.get("event"), r.get("id"), r.get("chat") or "-",
                                                str(r.get("sha") or "-")[:12], extra))
    return 0


def cmd_config(a):
    cfg = load_config()
    print(json.dumps(cfg, indent=1))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="fleet outbox", description=__doc__.split("\n\n")[0])
    sp = p.add_subparsers(dest="verb")
    x = sp.add_parser("add")
    x.add_argument("id")
    x.add_argument("--chat", required=True)
    x.add_argument("--topic")
    x.add_argument("--text-file")
    x.add_argument("--app")
    x.add_argument("--thread", help="the exact thread or chat id in the app")
    x.add_argument("--member", action="append",
                   help="a Teams chat that doesn't exist yet: each member but the human, by the id the chat lists; "
                        "repeat for each, and leave out --thread (#948)")
    x.add_argument("--channel-id", help="a Teams channel instead of a chat (#1047): the channel's id (19:...@thread.tacv2), "
                                        "with --team, --channel, --chat \"TEAM > CHANNEL\", and --new-post or --reply-to")
    x.add_argument("--team", help="the channel's team, as Teams shows it")
    x.add_argument("--channel", help="the channel's name, as Teams shows it")
    where = x.add_mutually_exclusive_group()
    where.add_argument("--new-post", action="store_true", help="start a new post in the channel")
    where.add_argument("--reply-to", metavar="ROOT-ID", help="reply in the thread under this post: the root post's message id")
    x.add_argument("--account", help="an email the kit can send (#1003): the Gmail account it goes out from, with --app email, "
                                     "--to, --topic SUBJECT and --chat \"TO, TO\"")
    x.add_argument("--to", action="append", help="one To address of the email; repeat for each")
    x.add_argument("--cc", action="append", help="one Cc address of the email; repeat for each")
    x.add_argument("--bcc", action="append", help="refused: everybody an email goes to is on its card")
    x.add_argument("--reply-thread", metavar="THREAD-ID", help="the Gmail thread the email replies in, with --reply-message")
    x.add_argument("--reply-message", metavar="MESSAGE-ID", help="the Message-ID of the email it answers, with its < and >")
    attachments = x.add_mutually_exclusive_group()
    attachments.add_argument("--attachment", action="append")
    attachments.add_argument("--clear-attachments", action="store_true")
    mentions = x.add_mutually_exclusive_group()
    mentions.add_argument("--mention", action="append",
                          help="a person to @mention, by full name as the chat's @ list shows it; repeat in order (#731). "
                               "A Jira draft: \"Full Name=accountid:ID\" (#945)")
    mentions.add_argument("--clear-mentions", action="store_true")
    x.add_argument("--sha")
    x.add_argument("--from", dest="from_")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--join")
    g.add_argument("--separate", action="store_true")
    sp.add_parser("verify").add_argument("id")
    x = sp.add_parser("stage")
    x.add_argument("id")
    x.add_argument("--replace", action="store_true",
                   help="the draft is already staged: run the adapter's replace command to put it back in its chat; "
                        "a draft kept here is replaced in an agent's tab whatever its state (#711)")
    x.add_argument("--tab", help="the browser tab (target id) to stage into; it must be one an agent opened (#711)")
    x.add_argument("--in-app", action="store_true",
                   help="stage in the Teams desktop app only: refused, with nothing staged, when that chat's app "
                        "compose box holds text or the app is down, never moved to an agent's tab (#843)")
    x = sp.add_parser("mark-staged", help="record a stage done by hand in an agent's tab, after a read-back (#711)")
    x.add_argument("id")
    x.add_argument("--tab", required=True)
    x.add_argument("--sha", required=True)
    x = sp.add_parser("drop")
    x.add_argument("id")
    x.add_argument("--reason")
    x.add_argument("--with-merged", action="store_true", help="also drop texts that wait to be combined")
    x = sp.add_parser("mark-sent")
    x.add_argument("id")
    x.add_argument("--message")
    x.add_argument("--version", help="the version on the card DECIDE showed; DECIDE must pass it")
    x.add_argument("--confirmed", action="store_true",
                   help="the human typed confirm sent N after the kit asked (DECIDE only)")
    x.add_argument("--by", help="ignored; the checked caller is recorded")
    x.add_argument("--from-info-pane", action="store_true", help="run by the info pane for the human's words (#683)")
    x.add_argument("--turn", help="the info pane's turn id for the typed words")
    x = sp.add_parser("mark-unsent")
    x.add_argument("id")
    x.add_argument("--reason", required=True)
    x.add_argument("--from-info-pane", action="store_true", help="run by the info pane for the human's words (#683)")
    x.add_argument("--turn", help="the info pane's turn id for the typed words")
    x = sp.add_parser("ll")
    x.add_argument("--all", action="store_true")
    x.add_argument("--json", action="store_true")
    x.add_argument("--read-only", action="store_true", help="take no lock and clean up nothing, for a program that polls")
    x = sp.add_parser("show")
    x.add_argument("id")
    output = x.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--body", action="store_true", help="print the full text of the specified preview version")
    x.add_argument("--version", help="opaque preview version for --body")
    sp.add_parser("sync").add_argument("--json", action="store_true")
    sp.add_parser("status").add_argument("--json", action="store_true")
    sp.add_parser("cards", help="DECIDE or the human's shell: every verified or staged draft's numbered card (#835)"
                  ).add_argument("--json", action="store_true")
    x = sp.add_parser("preview")
    x.add_argument("id")
    x.add_argument("--card", action="store_true", help="print the draft as plain text for the human")
    x.add_argument("--from-info-pane", action="store_true", help="run by the info pane's view 3 (#683)")
    x = sp.add_parser("approve")
    x.add_argument("id", nargs="?")
    x.add_argument("--words", required=True)
    x.add_argument("--version")
    x.add_argument("--send-card", nargs=3, action="append", metavar=("NUMBER", "ID", "VERSION"),
                   help="in place of ID and --version: one for each send NUMBER of a line of only those, all or nothing (#896)")
    x.add_argument("--decision", help="optional local decision reference")
    x.add_argument("--turn", help="reference to a recorded human DECIDE turn")
    x.add_argument("--from-info-pane", action="store_true",
                   help="run by the info pane for send N the human typed there; needs its --turn (#683)")
    sp.add_parser("send").add_argument("id")
    x = sp.add_parser("read-check", help="prove that a chat can be read for the reply check; it only reads (#890)")
    x.add_argument("--app", choices=replies.APPS, default="teams")
    x.add_argument("--thread", required=True, help="the exact thread or chat id in the app")
    x = sp.add_parser("tell", help="tell DECIDE a draft is ready; the kit writes the line with its current number (#891)")
    x.add_argument("id")
    x.add_argument("--note", help="one more sentence for DECIDE, without a draft number")
    x = sp.add_parser("hand-sent", help="OUTBOX only: record that it pressed Send by hand for the approved card (#731); "
                      "the draft goes to delivery-unclear and the chat is checked, or sent when --readback-file matches "
                      "the approved text (#949)")
    x.add_argument("id")
    x.add_argument("--readback-file", help="the post as read back from the chat after the press, never the compose box "
                   "(- for stdin, #949)")
    x.add_argument("--message-id", help="with --readback-file: the id of the post read back, when the chat shows one")
    sp.add_parser("repair-approvals")
    sp.add_parser("log").add_argument("--json", action="store_true")
    sp.add_parser("config")
    more = living.add_parsers(sp)
    more.update(refresh.add_parsers(sp))
    more.update(dispatch.add_parsers(sp))
    more.update(delivered.add_parsers(sp))
    more.update(fulltext.add_parsers(sp))
    more.update(hand.add_parsers(sp))
    more.update(snooze.add_parsers(sp))
    more.update(backup.add_parsers(sp))
    a = p.parse_args(argv)
    for out in (sys.stdout, sys.stderr):
        if hasattr(out, "reconfigure"):
            out.reconfigure(errors="backslashreplace")  # half an emoji in one row must not end a whole list
    if not a.verb:
        print(__doc__)
        return 2
    fn = {"add": cmd_add, "verify": cmd_verify, "stage": cmd_stage, "mark-staged": cmd_mark_staged, "drop": cmd_drop, "mark-sent": cmd_mark_sent,
          "mark-unsent": cmd_mark_unsent,
          "ll": cmd_ll, "show": cmd_show, "cards": cmd_cards, "sync": cmd_sync, "preview": cmd_preview, "approve": cmd_approve, "send": cmd_send,
          "hand-sent": cmd_hand_sent, "tell": cmd_tell, "read-check": cmd_read_check, "repair-approvals": cmd_repair_approvals, "log": cmd_log, "config": cmd_config,
          "status": desk.cmd_status, **more}[a.verb]
    try:
        living.check_words(a)
        return fn(a)
    except Fail as e:
        detail = getattr(e, "detail", "") if a.verb != "tick" else ""
        if detail and hides(ll_viewer(), detail_owner(a)):  # issue #999: it can hold any draft's text
            detail = "what it printed can hold another lane's draft text, so run it as OUTBOX, DECIDE or the human to see it"
        print("FAIL %s%s" % (e, ": " + detail if detail else ""), file=sys.stderr)
        return e.code
    except OSError as e:
        print("FAIL %s: %s" % (e.strerror or type(e).__name__, e.filename or ODIR), file=sys.stderr)
        return 1


living.bind(globals())
channel.bind(globals())
ips.bind(globals())
delivered.bind(globals())
replies.bind(globals())
refresh.bind(globals())
dispatch.bind(globals())
fulltext.bind(globals())
hand.bind(globals())
snooze.bind(globals())
backup.bind(globals())

if __name__ == "__main__":
    sys.exit(main())
