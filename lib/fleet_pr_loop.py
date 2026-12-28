#!/usr/bin/env python3
"""fleet pr-loop: PR loops as a first-class fleet loop (issue #115).

A PR loop is a standing worker lane per pull request that loops until nothing on the PR waits on us. It does the
read-only work (re-review, verify a claimed fix at its sha, draft the exact reply / stamp / resolve) and opens one
DECIDE call per post with the draft attached; it never posts, approves or resolves on the code host by itself.

  fleet pr-loop start <repo>#<n> --as reviewer|author [--cli claude|codex|opencode] [--dir D] [--tools ANSWER] [--no-proof] [--dry-run]
        register the loop and launch its lane through the goal-lane path (fleet-goal new + condition, then
        fleet launch --cli C <lane> goal <condition file>). An existing live or parked loop is not launched twice.
        Only ROUTE or the human's shell (bin/fleet role_guard). No --cli: roles.toml [cli] worker (issue #316), or
        claude when that default is kiro or agy (pr-loop runs claude, codex, opencode) or unset.
  fleet pr-loop sweep [FILE|-] [--as reviewer|author] [--cli C] [--dir D] [--tools ANSWER] [--no-proof] [--ticket-re RE]
        read PR snapshots (JSONL, one per PR), evaluate each, start a loop for every PR that waits on us and has no
        loop; wake a parked one. One line per PR: START | LIVE | WAKE | SKIP | OWNED | FAIL. No prompt, no rollup to
        DECIDE. OWNED (issue #277): a live worker lane opened the PR (the PR ledger's opener), so no loop starts.
        Issue #817: else the one live worker lane whose own goal file names the PR owns it the same way.
        SKIP ... idle (issue #344): the PR is unchanged since the lane's last `update` (same fingerprint) and the lane
        is on GOAL WAIT with every waiting call still open, so it is not reopened; a change or an answer wakes it.
        SKIP ... draft (issue #842): prSweep.reviewDrafts false and a reviewer PR the host reports as a draft
        (draft-hold): no lane starts or wakes until it is marked ready for review.
  fleet pr-loop eval [FILE|-] [--as reviewer|author] [--ticket-re RE] [--json]
        the waiting-on-us predicate on one snapshot: state, reasons, next action. Exit 0 on valid input.
  fleet pr-loop ls [--json]          one line per loop: key as lane state "next action" updated
  fleet pr-loop update <repo>#<n> [FILE|-] [--ticket-re RE]
        the loop lane records its latest snapshot evaluation (state, reasons, next) and the snapshot's fingerprint
        (seenFingerprint, issue #344) in the registry
  fleet pr-loop ack <repo>#<n> FILE [<thread-id>...] [--task TEXT|N]... [--stamp] [--call Qn]
        record threads as seen, nothing to post, at their current last comment (issue #265; local, posts nothing);
        eval, update and sweep read it, and a new comment on the thread raises it again. Reviewer loops (issue #551):
        --task acks an open PR-body task at its text, --stamp records a stamp the human declined at the head sha;
        both re-evaluate into the registry, and an edited task or a new head raises them again
  fleet pr-loop check-ack <repo>#<n> FILE <check-name>... [--call Qn]
        record red checks the human chose to leave red at the head sha (issue #350; local, posts nothing), then
        re-evaluate into the registry; a new head sha raises them again. No pr.checks: the aggregate is `build`
  fleet pr-loop wake <repo>#<n> [--why TEXT]
        message the loop lane through `fleet send` (which reopens a parked lane first)
  fleet pr-loop snapshot github <owner/repo>#<n> [--me LOGIN] [--ticket-re RE]
        a snapshot from GitHub through `gh api` (read-only)
  fleet pr-loop snapshot bitbucket|gitlab|ado <repo path>#<n> [--me ID] [--config F] [--host-name N]
        the same from Bitbucket Cloud, with the host entry (api, auth refs) from watch.json prSweep.hosts
  fleet pr-loop discover [--config F] [--out F] [--json] [--ticket-re RE]
        WATCH's sweep (issue #206): every open PR where the human is the author or a reviewer on each prSweep host
        (github, bitbucket, gitlab, ado), snapshotted into one JSONL file; one PENDING line per PR that waits on us (OWNED
        instead when a live lane opened it, issue #277, or the one live goal lane names it, issue #817), one TASK-CANDIDATE line per assigned ticket. Read-only. ROUTE starts the loops: fleet pr-loop sweep <file>.
  fleet pr-loop find-new
        the 1.x timer's job (part of issue #505): while PR lanes are on, one PR-SWEEP line to DECIDE for the PRs in
        prSweep.repos that newly wait on us and have no lane. Starts no lane, posts nothing. lib/fleet_pr_finder.py.
  fleet pr-loop repos ls|accept|drop [repo...]
        issue #354: prSweep.repos, the only repos the sweep and every loop act on (missing or [] = none), and
        prSweep.suggestedRepos, the sweep's proposal; accept/drop are the human's (agent roles but DECIDE refused).
        discover reads only PRs in listed repos; sweep, start and wake refuse a PR off the list (REFUSED, exit 3);
        an event wakes only listed loops. lib/fleet_pr_repos.py.
  fleet pr-loop repos suggest [--json] [--days N] [--min-share P] ...
        issue #369: rank repos by how much lands through merged PRs (read-only); the sweep's repo call offers the
        qualifying ones first. lib/fleet_pr_repos_rank.py.
  fleet pr-loop babysit [FILE|-] [--ticket-re RE]
        WATCH's own pass (issue #355, prSweep.watchBabysits on): per PR one line WORK | SKIP | HEAVY | LANE | OWNED |
        QUIET; WORK claims the loop for WATCH (registry lane WATCH). WATCH or the human only. Posts nothing.
  fleet pr-loop update ... --call Qn  records a call WATCH opened on the PR; babysit skips the PR while it is unchanged
        and every recorded call is still open
  fleet pr-loop migrate [--apply]   existing loop lanes -> WATCH: MOVE a loop whose lane is parked or gone with no
        open call (registry only), KEEP the rest, RETIRE <lane> hints for ROUTE. Dry run by default; --apply is ROUTE
        or the human
  fleet pr-loop lane-state <lane>    internal (fleet-lifecycle park guard): "<state> <key>" of the lane's loop

States: waiting-on-us | waiting-on-them | done. Registry: $FLEET_STATE/pr-loops.json (flock + tmp/rename).
Snapshot schema: INTERFACES.md "PR loops". Env: FLEET_PR_LOOP_TICKET_RE (default [A-Z][A-Z0-9]+-\\d+|#\\d+),
FLEET_BIN (the fleet command; default bin/fleet next to this lib).
Python 3.9+ stdlib only.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATES = ("waiting-on-us", "waiting-on-them", "done")
ROLES = ("reviewer", "author")
CLIS = ("claude", "codex", "opencode")


class DefaultCli(str):
    """issue #754: a CLI that came from roles.toml, not a --cli flag. source is "roles.toml", "kit" or "fallback";
    reason says why a fallback happened. launch_argv hands both to fleet launch (--cli-source, --cli-reason), so the
    lane's row says where its CLI came from instead of looking like a flag."""
    def __new__(cls, value, source, reason=None):
        o = str.__new__(cls, value)
        o.source, o.reason = source, reason
        return o


def default_cli(err=None):
    """issue #316: no --cli means roles.toml [cli] worker, the box's worker default. A default outside CLIS (kiro, agy:
    pr-loop has never run them) falls back to claude with one note on stderr; a bad or missing file is the kit
    default claude. Returns a DefaultCli carrying its source (issue #754)."""
    try:
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_roles
        v, src = fleet_roles.resolve("cli", "worker")
    except Exception as e:
        return DefaultCli("claude", "fallback", "could not resolve roles.toml [cli] worker (%s)" % type(e).__name__)
    if v in CLIS:
        return DefaultCli(v, "roles.toml" if src == "file" else "kit")
    (err or sys.stderr).write("note: roles.toml [cli] worker is %s, which pr-loop does not run (it runs claude, "
                              "codex or opencode); this loop uses claude. Pass --cli to choose.\n" % v)
    return DefaultCli("claude", "fallback", "pr-loop does not run %s (roles.toml [cli] worker)" % v)


TICKET_RE = r"[A-Z][A-Z0-9]+-\d+|#\d+"
KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)$")
FIX_RE = re.compile(r"\b(fixed|fixes|addressed|implemented|resolved|done|pushed|updated)\b", re.I)
SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b")
GOAL_TURNS = 300
WAITING = "waiting-on-us"
SNAPSHOT_HOSTS = ("github", "bitbucket", "gitlab", "ado")
DESK = "WATCH"  # issue #355: the desk that holds a loop it babysits itself (registry lane), never a worker lane
HEAVY_CODES = ("build-failing", "needs-work")  # issue #355: on our own PR these need code work, so a lane


# ---------------------------------------------------------------- paths, time, keys

def state_dir():
    s = os.environ.get("FLEET_STATE")
    if s:
        return s
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fleet")


def registry_path():
    return os.path.join(state_dir(), "pr-loops.json")


def loop_dir():
    return os.path.join(state_dir(), "pr-loops")


def fleet_bin():
    return os.environ.get("FLEET_BIN") or os.path.join(ROOT, "bin", "fleet")


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_key(key):
    m = KEY_RE.match(key or "")
    if not m:
        raise ValueError("a PR key is <owner/repo>#<number>, got %r" % key)
    return m.group(1), int(m.group(2))


def lane_for(key, taken=None):
    """prl-<repo>-<n>, sanitized to [a-z0-9-]; prl-<owner>-<repo>-<n> when another key already holds that name."""
    repo, n = parse_key(key)
    parts = repo.split("/")

    def clean(s):
        return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]", "-", s.lower())).strip("-")
    lane = "prl-%s-%d" % (clean(parts[-1]), n)
    if taken and taken.get(lane) not in (None, key):
        lane = "prl-%s-%d" % (clean("-".join(parts)), n)
    return lane


# ---------------------------------------------------------------- ownership

def _ids(snap):
    return {str(i).casefold() for i in ((snap.get("me") or {}).get("ids") or []) if i}


def _is_me(who, ids):
    return bool(who) and str(who).casefold() in ids


def ticket_re():
    return os.environ.get("FLEET_PR_LOOP_TICKET_RE") or TICKET_RE


def ticket_id(snap, regex=None):
    """The ticket id: snapshot ticket.id, else the first match of the ticket regex in the PR title, then branch."""
    t = snap.get("ticket") or {}
    if t.get("id"):
        return str(t["id"])
    pr = snap.get("pr") or {}
    rx = re.compile(regex or ticket_re())
    for text in (pr.get("title"), pr.get("branch")):
        m = rx.search(text or "")
        if m:
            return m.group(0)
    return None


def ownership(snap, regex=None):
    """author: PR author is us, OR the ticket named in the PR (title/branch) is assigned to us (bot-opened PRs);
    else reviewer when we are in pr.reviewers; else None."""
    ids = _ids(snap)
    pr = snap.get("pr") or {}
    if _is_me(pr.get("author"), ids):
        return "author"
    t = snap.get("ticket") or {}
    who = t.get("assignee")
    who = who if isinstance(who, list) else [who]
    tid = ticket_id(snap, regex)
    if tid and any(_is_me(w, ids) for w in who):
        return "author"
    mine = {str(x).casefold() for x in ((snap.get("me") or {}).get("tickets") or [])}
    if tid and tid.casefold() in mine:
        return "author"
    if any(_is_me(r, ids) for r in pr.get("reviewers") or []):
        return "reviewer"
    return None


# ---------------------------------------------------------------- the waiting-on-us predicate

def _short(sha):
    return (sha or "")[:12] or "the head"


BOT_LOGIN_RE = re.compile(r"\[bot\]$|^(?:project|group)_\d+_bot(?:_\w+)?$", re.I)


def is_bot(c):
    """A comment from a bot account: the producer's flag (GitHub author __typename Bot, Bitbucket app_user), an
    authorType of Bot, or a bot login (GitHub REST's name[bot], GitLab's project_N_bot_x / group_N_bot_x)."""
    if c.get("bot") is True or str(c.get("authorType") or "").casefold() == "bot":
        return True
    return bool(BOT_LOGIN_RE.search(str(c.get("author") or "")))


def issue_level(th):
    """The PR's issue-level comments: the conversation thread (GitHub, GitLab) or a general, non-inline thread."""
    return str(th.get("id")) == "conversation" or th.get("general") is True


# Reason codes that are notes: shown by eval, but they never make the state waiting-on-us (issue #265).
NOTE_CODES = ("thread-others", "thread-acked", "check-optional", "check-acked", "task-answered", "task-acked",
              "stamp-declined", "stamp-comment", "draft-hold")  # issue #786: draft-hold is a note too
CHECK_STATES = ("passing", "failing", "pending")


def check_list(pr):
    """pr.checks (issue #350) as [{name, state, required}], or [] when the snapshot has none. required is True, False
    or None (unknown, read as required: fail closed)."""
    out = []
    for c in pr.get("checks") or [] if isinstance(pr.get("checks"), list) else []:
        if isinstance(c, dict) and str(c.get("name") or ""):
            st = str(c.get("state") or "").lower()
            req = c.get("required")
            out.append({"name": str(c["name"]), "state": st if st in CHECK_STATES else "pending",
                        "required": req if isinstance(req, bool) else None})
    return out


def check_ack_sha(v):
    """The head sha a check ack is pinned at: a plain sha or {"sha": sha, "call": "Qn"}."""
    return str(v.get("sha") or "") if isinstance(v, dict) else str(v or "")


def build_verdict(pr, acked_checks=None):
    """Issue #350: (failing [(name, why)], notes [(code, name, why)]) for an author loop's build.
    With no pr.checks, the aggregate pr.build is one check named `build`. With pr.checks: when any check is required
    (or unknown), only a red required one fails the build and a red non-required one is a note (check-optional); when
    none is required (no branch protection), every red check fails it, as before #350. A red check acked at the
    current head sha (fleet pr-loop check-ack) is a note (check-acked). pr.build failing with no red check in the list
    (a truncated list) still fails, closed. pr.build not failing is never failing, whatever the list says."""
    head = pr.get("headSha") or ""
    acked = acked_checks if isinstance(acked_checks, dict) else {}
    checks = check_list(pr)
    agg = (pr.get("build") or "unknown").lower() == "failing"
    if not agg:
        # the checks only refine a failing aggregate: a PR the host calls green is never made red by its check list
        return [], []
    if not checks:
        checks = [{"name": "build", "state": "failing" if agg else "passing", "required": None}]
    red = [c for c in checks if c["state"] == "failing"]
    any_required = any(c["required"] is not False for c in checks)
    failing, notes = [], []
    for c in red:
        pin = acked.get(c["name"])
        if pin is not None and head and check_ack_sha(pin) == head:
            q = ack_call(pin)
            notes.append(("check-acked", c["name"], ("waived by human (%s)" % q) if q else "acked"))
        elif any_required and c["required"] is False:
            notes.append(("check-optional", c["name"], "not a required check"))
        else:
            failing.append((c["name"], "required" if c["required"] else (
                "required status unknown" if c["required"] is None and any_required else "no check is required")))
    if agg and not red and check_list(pr):
        failing.append(("build", "the rollup is failing but no listed check is red"))
    return failing, notes


def _names_us(cs, ids):
    """True when a comment in the thread @mentions one of our ids (a whole login, any case)."""
    for c in cs:
        body = str(c.get("body") or "")
        for i in ids:
            if re.search(r"(?<![\w-])@" + re.escape(i) + r"(?![\w-])", body, re.I):
                return True
    return False


def comment_key(c):
    """What an ack pins a thread to: its last comment's id, else that comment's time."""
    return str(c.get("id") if c.get("id") is not None else c.get("at") or "")


def last_comment(th):
    """The thread's last comment as _thread_status picks it (issue-level bot comments dropped), else None."""
    cs = [c for c in th.get("comments") or [] if isinstance(c, dict)]
    if issue_level(th) or th.get("trackedComments"):
        cs = [c for c in cs if not is_bot(c)]
    cs = sorted(cs, key=lambda c: str(c.get("at") or ""))
    return cs[-1] if cs else None


def ack_at(v):
    """The comment an ack is pinned at: a plain comment key (#265) or {"at": key, "call": "Qn"} (#276)."""
    return str(v.get("at")) if isinstance(v, dict) else str(v)


def ack_call(v):
    """The human's call that declined the thread (issue #276), or ''."""
    return str(v.get("call") or "") if isinstance(v, dict) else ""


def norm_text(text):
    """Task text for matching (issue #551): case-folded, whitespace collapsed."""
    return " ".join(str(text or "").casefold().split())


QUOTE_LEAD = re.compile(r"^(?:>\s*)+")
# a table row's bars (with a checkbox cell), a heading, a list item, a checkbox, a `re:` lead
TASK_LEAD = re.compile(r"^(?:\|\s*(?:\[[ xX]\]\s*\|\s*)?)?(?P<head>#+\s+)?(?:(?:[-*+]|[0-9]+[.)])\s+)?"
                       r"(?P<box>\[[ xX]\]\s*)?(?:re:?\s+)?", re.I)
# after the task's text: `:`, `=`, `?`, `->`, an arrow, a dash, a table cell bar or an opening parenthesis, then a
# verdict; a plain hyphen needs a space before it, so `docs-related` never answers `docs`
TASK_SEP = re.compile(r"^\s*(?::|=|\?|->|→|–|\u2014|\()\s*\S|^\s*\|\s*[^|\s]|^\s+-\s*\S")
EMPHASIS = re.compile(r"[*_`~]+")


def task_key(text):
    """A task's or an answer line's text for matching: emphasis marks and a trailing colon dropped, case and spacing
    folded (#551)."""
    return norm_text(EMPHASIS.sub("", str(text or ""))).rstrip(":").rstrip()


def answer_lines(body):
    """Our comment's lines as (quoted, box, heading, text), box being "", "[ ]" or "[x]", with the quote, table, heading, list, checkbox and `re:` leads and
    emphasis stripped (issue #551); blank lines are dropped."""
    out = []
    for raw in str(body or "").splitlines():
        line = raw.strip()
        quoted = bool(QUOTE_LEAD.match(line))
        line = QUOTE_LEAD.sub("", line)
        lead = TASK_LEAD.match(line)
        box = (lead.group("box") or "").strip().lower() if lead else ""
        text = task_key(line[lead.end():] if lead else line)
        if text:
            out.append((quoted, box, bool(lead and lead.group("head")), text))
    return out


def answers_task(task, lines):
    """Our own answer to a PR-body task (issue #551), fail closed:
    - a line of ours that starts with the task's text (task_key), then a separator and a verdict: `docs updated: not
      needed`, `1. docs updated - n/a`, `| docs updated | n/a |`, `docs updated (not needed)`, `docs updated? no`;
    - the box quoted, or set as a heading, and our verdict on the next line (not a quote, a checkbox or a heading);
    - the box ticked in our own reply (`- [x] docs updated`).
    A quoted line is never our verdict, an unticked list repeated back is no answer, and neither are the words inside
    a sentence."""
    def verdict_after(i):
        # the next line is ours, and neither another checkbox nor a heading
        return i + 1 < len(lines) and not lines[i + 1][0] and not lines[i + 1][1] and not lines[i + 1][2]

    for i, (quoted, box, heading, text) in enumerate(lines):
        if quoted:
            if text == task and verdict_after(i):
                return True
            continue
        if text == task and (box == "[x]" or (heading and verdict_after(i))):
            return True
        if text.startswith(task) and TASK_SEP.match(text[len(task):]):
            return True
    return False


def task_status(snap, ids, role):
    """Issue #551: the open PR-body tasks as (open, answered, acked) lists of task dicts. Only a reviewer splits them:
    a task one of our own non-bot comments (any thread) or review bodies (`myReviewBodies`) answers on a line of its
    own (answers_task) is answered; one acked at its text (`fleet pr-loop ack --task`) is acked. The author's open
    tasks always stay open."""
    tasks = [t for t in snap.get("tasks") or [] if isinstance(t, dict) and t.get("open")]
    if role != "reviewer":
        return tasks, [], []
    bodies = [c.get("body") for th in snap.get("threads") or [] if isinstance(th, dict)
              for c in th.get("comments") or [] if isinstance(c, dict) and not is_bot(c)
              and str(c.get("author") or "").casefold() in ids]
    bodies += [b for b in snap.get("myReviewBodies") or [] if isinstance(b, str)]
    ours = [line for b in bodies for line in answer_lines(b)]
    pins = snap.get("ackedTasks") if isinstance(snap.get("ackedTasks"), dict) else {}
    pinned = {norm_text(k) for k in pins}
    left, answered, acked = [], [], []
    for t in tasks:
        n = norm_text(t.get("text"))
        if n and n in pinned:
            acked.append(t)
        elif task_key(t.get("text")) and answers_task(task_key(t.get("text")), ours):
            answered.append(t)
        else:
            left.append(t)
    return left, answered, acked


def _thread_status(th, ids, role="author", acked=None):
    """None when the thread waits on nobody we care about, else (code, last comment, fix-claim-sha-or-'').
    In an issue-level thread a bot's comment (a deploy preview, a CI notice) is no reply: it is dropped before the
    last word is picked. Review threads keep every author, so a review bot's open finding still counts for the
    author. Issue #265: as reviewer, a thread we never joined and that never names us is the author's
    (thread-others, a note); a thread acked at its current last comment is thread-acked (a note) for either role."""
    if th.get("resolved"):
        return None
    cs = [c for c in th.get("comments") or [] if isinstance(c, dict)]
    if issue_level(th) or th.get("trackedComments"):
        cs = [c for c in cs if not is_bot(c)]
    cs = sorted(cs, key=lambda c: str(c.get("at") or ""))
    if not cs:
        return None
    last = cs[-1]
    if _is_me(last.get("author"), ids):
        return None
    ours = {str(c.get("id")) for c in cs[:-1] if _is_me(c.get("author"), ids) and c.get("id") is not None}
    rt = last.get("replyTo")
    reply = any(_is_me(c.get("author"), ids) for c in cs[:-1]) or (rt is not None and (
        str(rt) in ours or _is_me(rt, ids)))
    body = str(last.get("body") or "")
    fix = None
    if reply and FIX_RE.search(body):
        m = SHA_RE.search(body)
        fix = m.group(1) if m else ""
    tid = str(th.get("id") or "?")
    if acked and tid in acked and ack_at(acked[tid]) == comment_key(last):
        return "thread-acked", last, None
    if not reply and role == "reviewer" and not _names_us(cs, ids):
        return "thread-others", last, None
    return ("reply-to-us" if reply else "thread-theirs"), last, fix


def evaluate(snap, as_=None, regex=None, review_drafts=None):
    """Snapshot -> {key, as, state, reasons [{code, text}], next, actions [..], headSha, branch, url}.
    Each action is one item: one DECIDE call when it ends in a post. REVIEW_DRAFTS: the prSweep.reviewDrafts value of
    the config the caller runs with; None reads the box's watch.json (draft_hold)."""
    pr = snap.get("pr") or {}
    ids = _ids(snap)
    role = as_ or snap.get("registeredRole") or ownership(snap, regex)
    head = pr.get("headSha") or ""
    out = {"key": pr.get("key"), "as": role, "url": pr.get("url") or "", "branch": pr.get("branch") or "",
           "headSha": head, "ticket": ticket_id(snap, regex), "host": pr.get("host") or "github",
           **{k: pr[k] for k in ("hostName", "serverKey") if pr.get(k)}}
    reasons, actions = [], []

    def why(code, text):
        reasons.append({"code": code, "text": text})

    wake_reasons = snap.get("wakeReasons") or []
    for code in wake_reasons:
        why(code, wake_next(code))
    st = (pr.get("state") or "open").lower()
    if st not in ("merged", "declined", "closed"):
        reasons = [reason for reason in reasons if reason["code"] != "closed"]
        wake_reasons = [code for code in wake_reasons if code != "closed"]
    if st in ("merged", "declined", "closed"):
        code = "merged" if st == "merged" else "declined"
        why(code, "the PR is %s: nothing waits on us" % code)
        out.update(state="done", reasons=reasons, actions=[], next="nothing: the PR is %s; end the loop" % code)
        return out
    if role is None:
        why("not-ours", "not our PR: we are neither its author (nor its ticket's assignee) nor a reviewer")
        out.update(state="waiting-on-them", reasons=reasons, actions=[], next="nothing: not our PR")
        return out

    tasks, answered, acked_tasks = task_status(snap, ids, role)
    for t in tasks:
        why("open-task", "open task: %s" % (t.get("text") or "(no text)"))
    for t in answered:
        why("task-answered", "task %r: answered in our own comment; the author ticks it (a note, not waiting on us)"
            % t.get("text"))
    task_pins = {norm_text(k): v for k, v in (snap.get("ackedTasks") or {}).items()} if isinstance(
        snap.get("ackedTasks"), dict) else {}
    for t in acked_tasks:
        q = ack_call(task_pins.get(norm_text(t.get("text"))))
        why("task-acked", "task %r: %s (fleet pr-loop ack --task); a new or edited box raises it again"
            % (t.get("text"), ("declined by human (%s)" % q) if q else "acked"))
    replies, theirs, fixes = [], [], []
    acked = snap.get("acked") if isinstance(snap.get("acked"), dict) else {}
    for th in snap.get("threads") or []:
        if not isinstance(th, dict):
            continue
        r = _thread_status(th, ids, role, acked)
        if not r:
            continue
        code, last, fix = r
        tid = str(th.get("id") or "?")
        if code == "thread-others":
            why(code, "thread %s: open, last word is %s's; we never joined it and it doesn't name us: the author's "
                "to answer (a note, not waiting on us)" % (tid, last.get("author")))
            continue
        if code == "thread-acked":
            q = ack_call(acked.get(tid))
            why(code, "thread %s: %s at its last comment (fleet pr-loop ack); a new comment raises it again"
                % (tid, ("declined by human (%s)" % q) if q else "acked"))
            continue
        if code == "reply-to-us":
            replies.append(tid)
            why(code, "thread %s: %s replied to our comment and it is unresolved" % (tid, last.get("author")))
        else:
            theirs.append(tid)
            why(code, "thread %s: open, last word is %s's" % (tid, last.get("author")))
        if fix is not None:
            fixes.append((tid, fix))
            why("fix-claimed", "thread %s: %s claims a fix%s" % (tid, last.get("author"), " in " + fix if fix else ""))

    if role == "reviewer":
        last_rev = snap.get("lastReviewedSha")
        stamp = snap.get("myStamp")
        held = draft_hold(pr, role, review_drafts)
        if snap.get("voteHeadUnknown") and not held:
            why("vote-head-unknown", "the host did not identify the commit covered by our vote")
        # Issue #551: a stamp the human declined at this head (fleet pr-loop ack --stamp), or our COMMENT review at
        # this head, covers the head: no new-commits, no-stamp or stale-stamp until a new commit
        declined = snap.get("ackedStamp") if isinstance(snap.get("ackedStamp"), dict) else {}
        commented = snap.get("myCommentReview") if isinstance(snap.get("myCommentReview"), dict) else {}
        current = bool(stamp and head and stamp.get("sha") == head)
        if held:
            # issue #786: prSweep.reviewDrafts false: no review on a draft, so its head or our stamp never waits on
            # us (lane-state, the park guard and tick read this state); a thread or task still does
            why("draft-hold", "a draft: no review until it is ready (prSweep.reviewDrafts false)")
        elif head and not current and declined.get("sha") == head:
            q = ack_call(declined)
            why("stamp-declined", "no stamp at %s: %s (fleet pr-loop ack --stamp); a new commit raises it again" % (
                _short(head), ("declined by human (%s)" % q) if q else "acked"))
        elif (head and not current and commented.get("sha") == head
              and (not stamp or (stamp.get("value") or "") == "approved")):
            # a stale needs-work stamp still blocks the author on the host, so a COMMENT review never covers it
            why("stamp-comment", "our COMMENT review at %s counts as our stamp; a new commit raises it again"
                % _short(head))
        else:
            if last_rev and head and last_rev != head:
                why("new-commits", "commits since our last review: %s -> %s" % (_short(last_rev), _short(head)))
            if not stamp:
                why("no-stamp", "no stamp from us (approve or needs-work)%s" % (
                    "" if last_rev else "; never reviewed"))
            elif head and stamp.get("sha") and stamp.get("sha") != head:
                why("stale-stamp", "our %s stamp is on %s, the head is %s" % (
                    stamp.get("value") or "stamp", _short(stamp.get("sha")), _short(head)))
        codes = {r["code"] for r in reasons}
        if codes & {"reply-to-us", "fix-claimed", "new-commits", "no-stamp", "stale-stamp", "vote-head-unknown"}:
            # one review pass = one item = one DECIDE call: re-review, verify claimed fixes, stamp + resolve together
            text = "re-review %s" % _short(head)
            if fixes:
                text += " (verify the fix claimed%s on thread %s)" % (
                    "".join(" in " + f for _t, f in fixes if f), ", ".join(t for t, _f in fixes))
            if replies:
                text += " and draft stamp + resolve %s as one DECIDE call" % ", ".join(replies)
            else:
                text += " and draft a stamp (approve or needs-work) as one DECIDE call"
            actions.append(text)
        for tid in theirs:
            actions.append("reply on thread %s: read it at %s and draft the reply (one DECIDE call)" % (
                tid, _short(head)))
        if tasks:
            actions.append("check the %d open task(s) at %s and draft their tick or a comment (one DECIDE call)" % (
                len(tasks), _short(head)))
    else:
        failing, notes = build_verdict(pr, snap.get("ackedChecks"))
        for code, name, text in notes:
            why(code, "check %s: red at %s, %s (a note, not waiting on us%s)" % (
                name, _short(head), text, "; a new commit raises it again" if code == "check-acked" else ""))
        if failing:
            why("build-failing", "our PR's build is failing at %s: %s" % (
                _short(head), ", ".join("%s (%s)" % f for f in failing)))
            actions.append("fix the failing build at %s: find the cause, draft the fix, and ask DECIDE before "
                           "pushing it (a red check the human chose to leave: `fleet pr-loop check-ack`)" % _short(head))
        if (pr.get("reviewState") or "").lower() in ("needs-work", "changes-requested", "changes_requested"):
            why("needs-work", "a needs-work review is on our PR")
            actions.append("address the needs-work review: draft the change and the reply (one DECIDE call)")
        for tid in replies + theirs:
            actions.append("reply on thread %s: draft the reply%s (one DECIDE call)" % (
                tid, " and the resolve" if tid in replies else ""))
        if tasks:
            actions.append("do the %d open task(s), then draft their tick (one DECIDE call)" % len(tasks))

    for code in wake_reasons:
        step = wake_next(code)
        if step not in actions and (code == "ready" or not actions):
            actions.append(step)
    if any(r["code"] not in NOTE_CODES for r in reasons):
        out.update(state=WAITING, reasons=reasons, actions=actions, next=actions[0] if actions else "look at it")
    else:
        why("waiting-on-them", "every thread's last word is ours%s%s" % (
            " (or the thread is the author's, or acked; a red check is not required or acked)" if reasons else "",
            " and our stamp is current" if role == "reviewer" else ""))
        out.update(state="waiting-on-them", reasons=reasons, actions=[],
                   next="wait for a pr-loop wake (new commit, comment or reply)")
    return out


def wake_next(code):
    from fleet_pr_poller import REASON_NEXT
    return REASON_NEXT.get(code, "refresh the PR and review the pending wake")


def eval_lines(ev):
    lines = ["%s as=%s state=%s" % (ev.get("key"), ev.get("as") or "none", ev["state"])]
    for r in ev["reasons"]:
        lines.append("  reason %s: %s" % (r["code"], r["text"]))
    lines.append("  next: %s" % ev["next"])
    for a in ev.get("actions", [])[1:]:
        lines.append("  then: %s" % a)
    return lines


# ---------------------------------------------------------------- registry

@contextlib.contextmanager
def _locked():
    os.makedirs(state_dir(), exist_ok=True)
    with open(os.path.join(state_dir(), "pr-loops.json.lock"), "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read(strict=False):
    try:
        with open(registry_path()) as f:
            d = _lanes().parse(f.read()) if _lanes().checks_on() else json.load(f)
    except FileNotFoundError:
        d = {"loops": {}}
    except (OSError, ValueError):
        if strict:
            raise
        d = {}
    if strict and (not isinstance(d, dict) or not isinstance(d.get("loops"), dict)):
        raise ValueError("invalid PR loop registry")
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("loops"), dict):
        d["loops"] = {}
    d.setdefault("version", 1)
    return d


def _write(d):
    p = registry_path()
    fd, tmp = tempfile.mkstemp(prefix=".pr-loops.", suffix=".tmp", dir=os.path.dirname(p))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(_lanes().dump(d) + "\n")
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


ACK_KEYS = ("acked", "ackedChecks", "ackedTasks", "ackedStamp")


def with_acks(snap, loops=None):
    """The snapshot with its loop's acked threads (issue #265), acked checks (issue #350), acked tasks and declined
    stamp (issue #551) from the registry; a snapshot that carries its own copy of one keeps that one."""
    if not isinstance(snap, dict) or all(k in snap for k in ACK_KEYS):
        return snap
    key = (snap.get("pr") or {}).get("key")
    e = (loops if loops is not None else _read()["loops"]).get(key)
    add = {}
    for k in ACK_KEYS:
        v = e.get(k) if isinstance(e, dict) else None
        if k not in snap and isinstance(v, dict) and v:
            add[k] = v
    return dict(snap, **add) if add else snap


def load_registry(strict=False):
    return _read(strict=strict)


def edit_registry(fn, strict=False):
    """Read-modify-write under an exclusive flock; fn(d) mutates d. Returns fn's result."""
    strict = strict or _lanes().checks_on()  # issue #496: never write an empty registry over an unreadable one
    with _locked():
        d = _read(strict=strict)
        res = fn(d)
        _write(d)
        return res


def put_loop(entry):
    entry = dict(entry)
    entry.setdefault("updated", now_iso())

    def f(d):
        cur = d["loops"].get(entry["key"]) or {}
        if _lanes().checks_on():  # issue #496: turned on while this start was launching
            raise ValueError("pr-lanes was turned on meanwhile; run the sweep again")
        cur.update(entry)
        d["loops"][entry["key"]] = cur
        return cur
    return edit_registry(f)


def lane_waiting(lane):
    """The key of a loop owned by lane whose state is waiting-on-us, else None (the park guard)."""
    if lane == DESK:  # issue #355: WATCH holding loops is never a reason to keep or refuse parking the desk
        return None
    for k, e in sorted(_read()["loops"].items()):
        if isinstance(e, dict) and e.get("lane") == lane and e.get("state") == WAITING:
            return k
    return None


def loops_for_event(ref, url=""):
    """Keys of loops (not done) an event names: its ref is the key (owner/repo#n), or <owner/repo>@<loop branch>
    (a push), or its url starts with the loop's PR url. Only loops whose repo is on prSweep.repos (issue #354).
    Read-only, never raises on a bad registry."""
    ref, url = ref or "", url or ""
    hits = []
    cfg = _repos().sweep_block(state_dir()) or {}
    for k, e in sorted(_read()["loops"].items()):
        if not isinstance(e, dict) or e.get("state") == "done" or not e.get("lane"):
            continue
        if not _repos().is_allowed(cfg, k):  # issue #354: an event never wakes a loop off prSweep.repos
            continue
        try:
            repo, _n = parse_key(k)
        except ValueError:
            continue
        pu = (e.get("url") or "").rstrip("/")
        if ref.casefold() == k.casefold() or (
                e.get("branch") and ref.casefold() == ("%s@%s" % (repo, e["branch"])).casefold()) or (
                pu and url and (url == pu or url.startswith(pu + "/") or url.startswith(pu + "#"))):
            hits.append(k)
    return hits


def _roster(strict=False):
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
        if not isinstance(r, dict):
            raise ValueError("invalid roster")
        return r
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def lane_status(lane):
    e = _roster().get(lane)
    return (e.get("status") or "live") if isinstance(e, dict) else None


def owner_lane(ev):
    """The live worker lane that owns this PR by its own work, else None: the lane that opened it (ledger_owner, issue
    #277), else the one live lane whose own goal names it (goal_owner, issue #817). Nobody, when the PR was handed back
    to its shared lane and that still holds: only ROUTE moves it then."""
    return None if handed_back(ev) else ledger_owner(ev) or goal_owner(ev)


def handed_back(ev):
    """Is a `return` of this PR in force (PR lanes on only). One that is over is dropped from the row here."""
    try:
        key = (ev.get("key") or "").casefold()
        cur = next((e for k, e in _read()["loops"].items() if k.casefold() == key), None)
        if not isinstance(cur, dict) or "returned" not in cur or not _lanes().checks_on():
            return False
        if _lanes().returned(cur):
            return True
        _lanes().forget_return(key)
        return False
    except Exception:  # noqa: BLE001  never fail the sweep on it
        return False


def claimants(key, url):
    """The lanes that owner_lane could give this PR to: its live opener and every live lane whose own goal names it."""
    ev = {"key": key, "url": url}
    opener = ledger_owner(ev)
    return ([opener] if opener else []) + goal_namers(ev)


def goal_lanes():
    """Issue #817: roster lanes that run a goal of their own (not a loop goal). They stay goal lanes while they hold a
    PR, so a PR they opened is still theirs."""
    try:
        return {n for n, e in _roster().items() if isinstance(e, dict) and _lanes().own_goal(n, e)}
    except Exception:  # noqa: BLE001  never fail the sweep on it
        return set()


def goal_namers(ev):
    """The live worker lanes whose own goal file names this PR, as goal_owner reads them. It never raises."""
    try:
        import fleet_items
        key = (ev.get("key") or "").casefold()
        if not key:
            return []
        want = {key} | {r for r in fleet_items.refs(ev.get("url") or "") if not r.startswith("#")}
        found = []
        for name, e in sorted(_roster().items()):
            if not isinstance(e, dict) or (e.get("role") or "worker") != "worker" or name == DESK \
                    or (e.get("status") or "live") != "live" or name in _lanes().SHARED.values():
                continue
            gf = e.get("goalFile")
            if not isinstance(gf, str) or not gf or not _lanes().own_goal(name, e):
                continue
            goal = fleet_items.load_goal(os.path.expanduser(gf)) or {}
            parent = goal.get("parent") if isinstance(goal.get("parent"), str) else ""
            refs = fleet_items.refs(fleet_items.goal_statement(goal)) + fleet_items.refs(parent)
            if any(r in want for r in refs if not r.startswith("#")):
                found.append(name)
        return found
    except Exception:  # noqa: BLE001  the sweep must never fail on a goal file
        return []


def goal_owner(ev):
    """Issue #817: the one live worker lane whose own goal file names this PR (owner/repo#N or its URL, in the goal
    statement or `parent`), else None. A goal with a prLoop or prLanes marker is a loop's and never counts, nor a bare
    #N. Two lanes that name it: no owner. A registry row another live or parked loop lane holds keeps that owner.
    Read-only, and it never raises: any trouble means not owned."""
    try:
        key = (ev.get("key") or "").casefold()
        found = goal_namers(ev)
        if len(found) != 1:
            return None
        lane = found[0]
        cur = next((e for k, e in _read()["loops"].items() if k.casefold() == key and isinstance(e, dict)), None)
        holder = (cur or {}).get("lane")
        if cur and cur.get("state") != "done" and holder and holder != lane and holder != DESK \
                and holder not in _lanes().SHARED.values() and not cur.get("goalLane") \
                and lane_status(holder) in ("live", "parked"):
            return None  # a loop lane works on it: `fleet pr-lanes dedicate KEY --lane NAME` moves it
        return lane
    except Exception:  # noqa: BLE001  the sweep must never fail on a goal file
        return None


def ledger_owner(ev):
    """Issue #277: the live worker lane that opened this PR, else None. The opener is the PR ledger's top row (#213,
    what `fleet who-opened` prints first: hook, shim, then manual rows, then the earliest backfill link) that names a
    lane. It owns the PR only while that lane is in roster.json and not parked or done; a pr-loop lane (the registry's
    lane for any loop) never counts, so a loop that linked its own PR still gets LIVE or WAKE. Read-only, no backfill,
    and it never raises: any trouble means not owned."""
    try:
        import fleet_pr_ledger as L
        ref = L.parse_url(ev.get("url") or "")
        k = L.key(*ref[:3]) if ref else None
        if not k:
            r = L.parse_ref(ev.get("key") or "")
            if not r or (ev.get("host") or "github") != "github":
                return None
            k = L.key(*r)
        rows = []
        for r in L.read_rows():
            try:
                if L.key(r.get("host") or "github.com", r["repo"], r["number"]) == k and r.get("lane"):
                    rows.append(r)
            except (KeyError, TypeError, ValueError):
                continue
        if not rows:
            return None
        rows.sort(key=lambda r: (L.RANK.get(r.get("source"), 9), r.get("at") or ""))
        loops = {e.get("lane") for e in _read()["loops"].values() if isinstance(e, dict)}
        for e in _read()["loops"].values():  # issue #496: a lane that handed its PR over is a loop lane too
            loops |= set(e["pastLanes"]) if isinstance(e, dict) and isinstance(e.get("pastLanes"), dict) else set()
        loops -= goal_lanes()  # issue #817: a goal lane that holds a PR is no loop lane
        if _lanes().checks_on():
            loops |= set(_lanes().SHARED.values())
        lane = next((r["lane"] for r in rows if r["lane"] not in loops), None)
        if not lane:
            return None
        e = _roster().get(lane)
        if not isinstance(e, dict) or (e.get("status") or "live") != "live":
            return None
        return lane
    except Exception:  # noqa: BLE001  the sweep must never fail on the ledger
        return None


def poller_context(key, entry):
    """Use tracked facts from a valid checkpoint and preserve a verified server across checkpoint loss."""
    if not isinstance(entry, dict) or not entry.get("lane"):
        return {}, False
    from fleet_pr_poller import checkpoint, record_for_entry
    record = record_for_entry(checkpoint(key), entry)
    return record, bool(record or entry.get("serverKey") or entry.get("bindingRevision"))


def _apply_eval(entry, ev, *, bound=None):
    if bound is None:
        _, bound = poller_context(ev["key"], entry)
    if bound:
        require_same_server(entry, ev)
    entry.update({"state": ev["state"], "reasons": ev["reasons"], "next": ev["next"], "actions": ev["actions"],
                  "updated": now_iso()})
    for k in ("headSha", "branch", "ticket"):
        if ev.get(k):
            entry[k] = ev[k]
    for k in ("url", "host"):
        if ev.get(k) and (not bound or not entry.get(k)):
            entry[k] = ev[k]
    return entry


def fingerprint(snap, *, tracked=False):
    """Hash the lane's observed facts. The WATCH sweep uses the original #344 shape."""
    pr = snap.get("pr") or {}
    threads = []
    for th in snap.get("threads") or []:
        if isinstance(th, dict):
            last = last_comment(th)
            row = [str(th.get("id") or ""), bool(th.get("resolved"))]
            if tracked:
                row += [[[comment_key(c), c.get("body") or ""] for c in th.get("comments") or []
                         if isinstance(c, dict)], comment_key(last) if last else None]
            else:
                row += [[str(last.get("id") or ""), str(last.get("at") or ""), str(last.get("author") or "")]
                        if last else None, len(th.get("comments") or [])]
            threads.append(row)
    stamp = snap.get("myStamp") if isinstance(snap.get("myStamp"), dict) else {}
    doc = {"head": pr.get("headSha") or "", "state": (pr.get("state") or "open").lower(),
           "build": (pr.get("build") or "").lower(), "review": (pr.get("reviewState") or "").lower(),
           "checks": sorted([c["name"], c["state"], c["required"]] for c in check_list(pr)),
           "stamp": [stamp.get("value") or "", stamp.get("sha") or ""], "lastReviewed": snap.get("lastReviewedSha") or "",
           "threads": sorted(threads, key=lambda t: t[0]),
           "tasks": sorted(str(t.get("text") or "") for t in snap.get("tasks") or []
                           if isinstance(t, dict) and t.get("open"))}
    # issue #551: only where they can change the outcome, so fingerprints recorded before the upgrade stay valid
    # (a COMMENT review counts only at the head; a review body only answers an open task)
    if isinstance(snap.get("myCommentReview"), dict) and snap["myCommentReview"].get("sha") == pr.get("headSha"):
        doc["commentReview"] = snap["myCommentReview"].get("sha") or ""
    if snap.get("myReviewBodies") and any(isinstance(t, dict) and t.get("open") for t in snap.get("tasks") or []):
        doc["reviewBodies"] = [str(b) for b in snap["myReviewBodies"]]
    if tracked:
        doc.update(merge=[pr.get("draft"), pr.get("reviewDecision"), pr.get("mergeBlocked")],
                   reviewRevision=pr.get("reviewRevision"), vote=snap.get("myVoteRevision"),
                   voteHeadUnknown=snap.get("voteHeadUnknown"), checksPending=pr.get("checksPending"))
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]


def sweep_facts(snap, *, keep_bot_flags=False):
    """Project tracked-only fields out of the legacy discover/update comparison."""
    ids = _ids(snap)
    threads = [th for th in snap.get("threads") or [] if isinstance(th, dict)
               and not th.get("reviewBody")
               and (th.get("id") != "conversation"
                    or any(_is_me(c.get("author"), ids) for c in th.get("comments") or []))]
    pr, stamp = snap["pr"], snap.get("myStamp")
    legacy = dict(snap, threads=threads)
    if stamp and pr.get("host") in {"gitlab", "bitbucket", "ado"}:
        legacy["myStamp"] = dict(stamp, sha=pr.get("headSha"))
        legacy["lastReviewedSha"] = snap.get("sweepLastReviewedSha", pr.get("headSha"))
    if pr.get("host") == "ado":
        # Legacy Azure discovery does not attach the poller's bot flag to comments.
        if not keep_bot_flags:
            legacy["threads"] = [
                dict(thread, comments=[{k: v for k, v in comment.items() if k != "bot"}
                                       for comment in thread.get("comments") or []])
                for thread in threads
            ]
        if pr.get("build") == "pending":
            legacy["pr"] = dict(pr, build="unknown")
    return legacy


def drafts_quiet():
    """Issue #786: does this fleet set prSweep.reviewDrafts to false? Any read error means no (today's behavior)."""
    try:
        return (_repos().sweep_block(state_dir()) or {}).get("reviewDrafts") is False
    except (OSError, ValueError, AttributeError):
        return False


def draft_hold(pr, role, review_drafts=None):
    """Issue #786, #842: the one draft-hold rule, for the eval, the sweep and the poller. A reviewer has no review to
    do on a PR the host reports as a draft while prSweep.reviewDrafts is false. REVIEW_DRAFTS: the setting from the
    caller's own config; None reads the box's watch.json (drafts_quiet)."""
    if role != "reviewer" or (pr or {}).get("draft") is not True:
        return False
    return review_drafts is False if review_drafts is not None else drafts_quiet()


def idle_wait(entry, fp):
    """Issue #344: the open call ids a parked loop lane waits on when a wake would find nothing new, else None. All
    must hold: fp equals the fingerprint the lane recorded at its last `update`; the lane's goal-wait marker
    ($FLEET_STATE/goal-wait/<lane>.json, written by `fleet-goal wait`) names this loop and at least one call, and its
    goal file is not edited since; every one of those calls is still open in decisions.jsonl. Any doubt wakes."""
    try:
        lane, key = entry.get("lane"), entry.get("key")
        if not fp or entry.get("seenFingerprint") != fp or not lane or not re.match(r"^[A-Za-z0-9_.-]+$", lane):
            return None
        with open(os.path.join(state_dir(), "goal-wait", lane + ".json")) as f:
            m = json.load(f)
        calls = [c for c in m.get("calls") or [] if isinstance(c, str) and c]
        shared = bool(m.get("prLanes")) and m["prLanes"] == lane  # issue #496: one marker for all its PRs
        if not shared and (m.get("prLoop") != key or not calls):
            return None
        g = m.get("goal") or ""
        if not g or m.get("goalMtime") is None or os.path.getmtime(g) > float(m["goalMtime"]) + 1:
            return None
        if shared:
            return _lanes().idle_calls(entry)
        if open_calls(calls) != calls:
            return None
        return calls
    except Exception:  # noqa: BLE001  never skip a wake on a bad marker or log
        return None


def call_rows():
    """The calls in decisions.jsonl, none when it can't be read. This takes the store's lock, and a handoff locks the
    store before the registry: never call it with the registry or the store locked."""
    import fleet_mesh
    try:
        return fleet_mesh.decisions(path=os.path.join(state_dir(), "decisions.jsonl"), repair=False, strict=False)
    except OSError:
        return []


def open_calls(ids, calls=None):
    """The ids (in order) whose call is still open in CALLS, else in decisions.jsonl; the last row for an id or alias
    wins, as in fleet_mesh._find_row. A missing log means none is open. Raises nothing."""
    ids = [i for i in ids or [] if isinstance(i, str) and i]
    if not ids:
        return []
    rows = {}
    for row in call_rows() if calls is None else calls:
        if isinstance(row, dict):
            aliases = row.get("aliases")
            for cid in [row.get("id")] + (aliases if isinstance(aliases, list) else []):
                if isinstance(cid, str) and cid:
                    rows[cid] = row
    return [c for c in ids if (rows.get(c) or {}).get("status") == "open"]


# ---------------------------------------------------------------- WATCH babysits (issue #355)

def heavy(ev):
    """True when the PR needs code work: our own PR with a failing required check or a needs-work review."""
    return ev.get("as") == "author" and any(
        (r or {}).get("code") in HEAVY_CODES for r in ev.get("reasons") or [])


def lane_holder(entry):
    """The worker lane that holds this loop (live or parked, loop not done), else None. WATCH's own hold is not a
    lane."""
    if not isinstance(entry, dict) or entry.get("state") == "done":
        return None
    lane = entry.get("lane")
    if not lane or lane == DESK:
        return None
    return lane if lane_status(lane) in ("live", "parked") else None


def split_pending(evs, loops=None):
    """Pending evals -> (cheap, lanes): lanes are heavy PRs and PRs a worker lane already holds (its open calls
    answer to that lane), cheap is the rest, for WATCH to babysit itself."""
    loops = loops if loops is not None else _read()["loops"]
    cheap, lanes = [], []
    for ev in evs:
        (lanes if heavy(ev) or lane_holder(loops.get(ev.get("key"))) else cheap).append(ev)
    return cheap, lanes


def pending_mark(ev):
    """What makes a pending PR news: a sweep reports it again only when its role, head or next action changed."""
    return hashlib.sha256(("%s|%s|%s" % (ev.get("as"), ev.get("headSha"), ev.get("next"))).encode()).hexdigest()[:16]


def pending_report(evs, path, again=()):
    """The line DECIDE's intake passes to ROUTE, for `fleet pr-loop sweep PATH`. AGAIN: keys an earlier line had."""
    return "PR-SWEEP %d pending: %s%s file=%s" % (len(evs), " ".join(
        "%s(as=%s,host=%s)" % (ev["key"], ev["as"], ev.get("host") or "github") for ev in evs),
        " (reported before and still without a lane, look at the cause: %s)" % " ".join(again) if again else "", path)


def write_subset(src, keys, suffix):
    """Copy the snapshots of keys from the JSONL file src to <src stem>-<suffix>.jsonl (atomic); returns its path."""
    keys = set(keys)
    out = re.sub(r"\.jsonl$", "", src) + "-%s.jsonl" % suffix
    fd, tmp = tempfile.mkstemp(prefix=".sweep.", dir=os.path.dirname(os.path.abspath(out)))
    with os.fdopen(fd, "w") as f, open(src) as inp:
        for ln in inp:
            try:
                k = (json.loads(ln).get("pr") or {}).get("key")
            except (ValueError, AttributeError):
                continue
            if k in keys:
                f.write(ln if ln.endswith("\n") else ln + "\n")
    os.replace(tmp, out)
    return out


def babysit(snaps, regex=None, cfg=None):
    """WATCH's pass over snapshots: one (verb, key, detail) per PR. WORK claims the loop for WATCH (lane DESK) and
    names the next action; SKIP: WATCH saw this PR unchanged at its last update and every call it recorded is still
    open, or its repo is off prSweep.repos (#354; CFG, else the box's watch.json); HEAVY: code work, the sweep's
    PR-SWEEP line takes it to a lane; LANE: a worker lane holds it; OWNED: a live lane opened it (#277) or its goal names it (#817); QUIET:
    nothing waits on us."""
    res = []
    cfg = cfg if cfg is not None else (_repos().sweep_block(state_dir()) or {})
    for s in snaps:
        ev = evaluate(with_acks(s), None, regex)
        key = ev["key"]
        if not _repos().is_allowed(cfg, key):
            res.append(("SKIP", key, "off-list repo=%s (not on prSweep.repos)" % _repos().repo_of(key), ev))
            continue
        cur = _read()["loops"].get(key)
        try:
            _, bound = poller_context(key, cur)
            if bound:
                require_same_server(cur, s["pr"])
            if ev["as"] is None:
                res.append(("QUIET", key, "as=none state=%s" % ev["state"], ev))
                continue
            held = lane_holder(cur)
            if held:
                res.append(("LANE", key, "lane=%s as=%s state=%s" % (held, ev["as"], ev["state"]), ev))
                continue
            mine = isinstance(cur, dict) and cur.get("lane") == DESK
            if not mine and _lanes().checks_on():  # issue #496: the sweep gives it a lane
                res.append(("LANE", key, "lane=pr-lanes as=%s state=%s" % (ev["as"], ev["state"]), ev))
                continue
            if ev["state"] != WAITING:
                if mine:
                    edit_registry(lambda d, ev=ev: _apply_eval(d["loops"][ev["key"]], ev))
                res.append(("QUIET", key, "as=%s state=%s" % (ev["as"], ev["state"]), ev))
                continue
            owner = owner_lane(ev)
            if owner:
                res.append(("OWNED", key, "lane=%s as=%s" % (owner, ev["as"]), ev))
                continue
            if heavy(ev):
                res.append(("HEAVY", key, "as=%s next=%s" % (ev["as"], json.dumps(ev["next"])), ev))
                continue
            before = list((cur or {}).get("calls") or [])
            fp, calls = fingerprint(s), call_rows()

            def claim(d, ev=ev, fp=fp, calls=calls, before=before):
                e = d["loops"].get(ev["key"])
                on = _lanes().checks_on()
                if not isinstance(e, dict) or e.get("lane") != DESK:
                    if on:
                        raise _lanes().NotOwner("%s moved to a lane meanwhile" % ev["key"])
                    e = {"key": ev["key"], "as": ev["as"], "lane": DESK, "createdAt": now_iso()}
                    if isinstance(d["loops"].get(ev["key"]), dict) and d["loops"][ev["key"]].get("lane"):
                        e["prevLane"] = d["loops"][ev["key"]]["lane"]
                    d["loops"][ev["key"]] = dict(d["loops"].get(ev["key"]) or {}, **e)
                    e = d["loops"][ev["key"]]
                listed = [c for c in e.get("calls") or [] if c]
                still = set(open_calls(listed, calls))
                was_open = [c for c in listed if c in still or c not in before]  # CALLS may be older than a new id
                idle = bool(was_open) and was_open == listed and e.get("seenFingerprint") == fp
                if not on:  # issue #496: while on, an answered call stays until its owner settles it
                    e["calls"] = was_open
                _apply_eval(e, ev)
                return was_open if idle else None
            waiting = edit_registry(claim)
            if waiting:
                res.append(("SKIP", key, "idle as=%s waiting=%s next=%s" % (
                    ev["as"], ",".join(waiting), json.dumps("unchanged since WATCH's last update; it waits on the open "
                                                            "call(s)")), ev))
                continue
            res.append(("WORK", key, "as=%s next=%s" % (ev["as"], json.dumps(ev["next"])), ev))
        except _lanes().NotOwner as error:
            res.append(("LANE", key, "lane=pr-lanes %s" % error, ev))
        except ServerMismatch as error:
            res.append(("FAIL", key, str(error), ev))
    return res


def goal_open_calls(path, calls=None):
    """Open call ids in a loop lane's goal file (openCalls with status open), checked against CALLS or decisions.jsonl."""
    try:
        with open(path) as f:
            g = json.load(f)
    except (OSError, ValueError, TypeError):
        return []
    ids = [str(c.get("id") or "") for c in g.get("openCalls") or []
           if isinstance(c, dict) and (c.get("status") or "open") == "open"]
    return open_calls(ids, calls)


def forget_swept(keys):
    """Drop keys from the WATCH sweep's sent map ($FLEET_STATE/watch/pr-sweep.json), so its next pass hands those PRs
    to WATCH as news even when nothing on them changed (a moved loop is otherwise never announced). Atomic; a missing or
    bad file is left alone."""
    path = os.path.join(state_dir(), "watch", "pr-sweep.json")
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return
    sent = st.get("sent") if isinstance(st, dict) else None
    if not isinstance(sent, dict) or not any(k in sent for k in keys):
        return
    st["sent"] = {k: v for k, v in sent.items() if k not in keys}
    fd, tmp = tempfile.mkstemp(prefix=".pr-sweep.", dir=os.path.dirname(path))
    with os.fdopen(fd, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, path)


def migrate(apply=False):
    """Existing worker loop lanes -> WATCH. Per loop not done and not WATCH's: KEEP when its lane is live or has an
    open call (the answer goes to that lane), else MOVE (registry only, with --apply). Then RETIRE <lane> once per
    lane none of whose loops stays. Never touches tmux, the roster or a lane; --apply also drops the moved keys from
    the WATCH sweep's sent map, so its next pass hands them to WATCH."""
    loops = _read()["loops"]
    plan, keep_lanes, moved_lanes = [], set(), set()
    for k, e in sorted(loops.items()):
        if not isinstance(e, dict) or e.get("state") == "done" or not e.get("lane") or e["lane"] == DESK:
            continue
        lane = e["lane"]
        st = lane_status(lane)
        calls = goal_open_calls(e.get("goal")) if e.get("goal") else []
        if st == "live":
            plan.append(("KEEP", k, "lane=%s live (it moves once parked with no open call)" % lane))
            keep_lanes.add(lane)
        elif calls:
            plan.append(("KEEP", k, "lane=%s open-calls=%s" % (lane, ",".join(calls))))
            keep_lanes.add(lane)
        else:
            plan.append(("MOVE", k, "lane=%s (%s) -> %s" % (lane, st or "gone", DESK)))
            moved_lanes.add(lane)
    if apply:
        movers = {k for v, k, _d in plan if v == "MOVE"}

        def f(d):
            for k in movers:
                e = d["loops"].get(k)
                if isinstance(e, dict) and e.get("lane") and e["lane"] != DESK:
                    e["prevLane"] = e["lane"]
                    e["lane"] = DESK
                    e.pop("seenFingerprint", None)  # WATCH has not looked yet: its first pass works the PR
                    e["calls"] = []
                    e["updated"] = now_iso()
        if movers:
            edit_registry(f)
            forget_swept(movers)
    for lane in sorted(moved_lanes - keep_lanes):
        plan.append(("RETIRE", lane, "no loop left on it: ROUTE may fleet park / fleet forget it"))
    return plan


# ---------------------------------------------------------------- the loop lane's goal

def goal_doc(key, role, lane, url="", host="github", host_name=None):
    """The living goal JSON for a loop lane (fleet-goal schema). The gate id names the exit, so its PASS line can
    only honestly be printed once `fleet pr-loop eval` says done."""
    repo, n = parse_key(key)
    host = host if host in SNAPSHOT_HOSTS else "github"
    # On a PR we only review, a review bot's threads are the author's: when the lane does want to reply on them,
    # they go to the human as ONE call per PR, not one per thread (the human's ask, 12-02)
    bots = (" On this PR we only review: every review-bot thread reply goes in ONE DECIDE call per PR, a table of "
            "the threads (thread id, the bot's point, the draft reply or 'post nothing', a rec each) with option "
            "`a: take every rec` first, then per-thread picks; each picked reply is still posted only on that answer, "
            "and each 'post nothing' thread is acked (`fleet pr-loop ack`). When the human's answer is to post no "
            "review at this head, run `fleet pr-loop ack %s SNAP.json --stamp --call <call id>` (pinned at the head "
            "sha; a new commit raises it again); our COMMENT review at the head counts as our stamp unless an older "
            "request-changes stamp of ours still stands. An unticked PR-body checkbox counts as answered when one "
            "line of our posted comment or review body is the box's text, then `:` and the verdict (`docs updated: "
            "not needed`; a list or table row works too, or the quoted box with the verdict on the next line; a sentence "
            "that only mentions it, or a quote of someone else's claim, does not); one the human "
            "said to leave is `fleet pr-loop ack %s SNAP.json --task <text or n> --call <call id>` (pinned at its text)."
            % (key, key)) if role == "reviewer" else ""
    batch = ("never batch posts into one DECIDE call, except the reviewer's one call per PR for review-bot thread "
             "replies (a table with a rec per thread and `a: take every rec`); never send DECIDE a rollup or a "
             "report instead of the call") if role == "reviewer" else (
             "never batch several posts into one DECIDE call, and never send DECIDE a rollup or a report instead of "
             "the call")
    import shlex
    host_arg = " --host-name " + shlex.quote(host_name) if host_name else ""
    gh = "fleet pr-loop snapshot %s %s%s > SNAP.json" % (host, key, host_arg)
    return {
        "goal": ("PR loop for %s as %s (%s). Keep this PR moving until `fleet pr-loop eval SNAP.json` says done "
                 "(merged or declined). This is a standing loop: it is never achieved while the state is "
                 "waiting-on-us or waiting-on-them." % (key, role, url or "url in the snapshot")),
        "phases": [
            {"id": "P1-snapshot", "title": "Refresh the snapshot: `%s` (%s), or if that host has no "
             "producer, fill the host-neutral schema (INTERFACES.md, PR loops) from the code host's CLI into SNAP.json"
             % (gh, host)},
            {"id": "P2-eval", "title": "Run `fleet pr-loop eval SNAP.json`, then `fleet pr-loop update %s SNAP.json`"
             % key},
            {"id": "P3-work", "title": "For each action, do the read-only work: re-review the head sha, verify a "
             "claimed fix at that sha, read the thread; then draft the exact post (approve, needs work, reply, "
             "resolve)"},
            {"id": "P4-decide", "title": "Open exactly ONE DECIDE call per item (decision_open) with the draft "
             "text attached and `subject: {ref: \"<owner/repo>#<n>\", headSha: \"<the sha you reviewed>\"%s}`, so a "
             "pick is refused if the PR moves before the answer (#140); record it in openCalls with status open and blocks "
             "[\"P4-decide\", \"P5-wait\", \"G1-pr-loop-eval-done\"]; post on the code host "
             "only after the human's answer. "
             "Pass the PR facts you know as `pr` (ask, role, draft, findings, severe, build, reviewState, openThreads, botThreads, processOnly, state, headMoved) and tag each option with its `action` (approve, request-changes, comment, merge, reply-resolve, close-overtaken, refresh), so DECIDE's PR action policy can prefill the rec (#552; it never posts); after a re-review revise with the new `pr`. A `[refresh Qn]` message means the PR moved or the call went stale: "
             "re-check, then decision_refresh (still holds) or decision_revise (it changed). When the answer is to "
             "post nothing on a thread, run `fleet pr-loop ack %s SNAP.json <thread-id> --call <call id>`: the "
             "thread reads as declined by the human, never as pending work (local, posts nothing; a new comment "
             "raises it again)." % (", host: \"%s\"" % host if host in ("bitbucket", "gitlab", "ado") else "", key) + bots + (
                 " Only a red REQUIRED check fails the build (a non-required red check is a check-optional note); "
                 "when the human's answer is to leave a red check as is, run `fleet pr-loop check-ack %s SNAP.json "
                 "<check-name> --call <call id>`: it reads as waived at this head sha (a new commit raises it "
                 "again) and the loop re-evaluates." % key if role == "author" else "")},
            {"id": "P5-wait", "title": "When only openCalls remain, run `fleet-goal wait` on this goal file as the "
             "turn's last command and end the turn: the answer re-arms the goal. When the state is "
             "waiting-on-them, say so once, run `fleet-goal wait` on this goal file the same way and end the turn; a "
             "`fleet pr-loop wake %s` message (new commit, comment or reply) re-arms it for the next pass" % key},
        ],
        "gates": {
            "G1-pr-loop-eval-done": "the last `fleet pr-loop eval` on a fresh snapshot printed state=done; never "
                                    "while waiting-on-us or waiting-on-them",
        },
        "mustNot": [
            "never post, comment, approve, request changes, resolve or push on the code host without the human's "
            "answer to a DECIDE call",
            batch,
            "never answer 'are there todo items?' from task checkboxes alone: use `fleet pr-loop eval`",
            "never treat the goal as achieved while the state is waiting-on-us (a GOAL WAIT on open calls is a "
            "pause the answer re-arms, not achieved)",
        ],
        "nextAction": "P1-snapshot: refresh the snapshot of %s (%s), evaluate it, and record it with "
                      "`fleet pr-loop update %s`." % (key, url or "%s/pull/%d" % (repo, n), key),
        "prLoop": {"key": key, "as": role, "lane": lane, "url": url, "host": host,
                   **({"hostName": host_name} if host_name else {})},
    }


def _run(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, **kw)


def _write_goal(key, role, lane, url, host="github", host_name=None, doc=None):
    """Create (or reuse) the goal file and the condition file. Returns (goal path, condition path). DOC replaces the
    loop goal's text (fleet_pr_lanes, issue #496)."""
    os.makedirs(loop_dir(), exist_ok=True)
    goal = os.path.join(loop_dir(), lane + ".goal.json")
    cond = os.path.join(loop_dir(), lane + ".cond.txt")
    fg = os.path.join(ROOT, "bin", "fleet-goal")
    doc = doc or goal_doc(key, role, lane, url, host, host_name)
    if not os.path.exists(goal):
        r = _run(["bash", fg, "new", goal, "--goal", doc["goal"], "--report-to", "ROUTE"])
        if r.returncode != 0:
            raise RuntimeError("fleet-goal new: %s" % (r.stderr.strip() or r.stdout.strip()))
        with open(goal) as f:
            d = json.load(f)
        for k in ("phases", "gates", "mustNot", "nextAction", "prLoop", "prLanes"):
            if k in doc:
                d[k] = doc[k]
        d["changelog"].append({"at": now_iso(), "change": "pr-loop goal", "why": "fleet pr-loop start %s" % key})
        fd, tmp = tempfile.mkstemp(prefix=".goal.", dir=loop_dir())
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=2)
            f.write("\n")
        os.replace(tmp, goal)
    r = _run(["bash", fg, "check", goal])
    if r.returncode != 0:
        raise RuntimeError("fleet-goal check: %s" % r.stdout.strip())
    r = _run(["bash", fg, "condition", goal, "--report-to", "ROUTE", "--turns", str(GOAL_TURNS)])
    if r.returncode != 0:
        raise RuntimeError("fleet-goal condition: %s" % (r.stdout.strip() or r.stderr.strip()))
    with open(cond, "w") as f:
        f.write(r.stdout.strip() + "\n")
    return goal, cond


def launch_argv(lane, cli, cond, dir_=None, no_proof=False, yes=False, tools=None, kept=False, unanswered=False):
    a = [fleet_bin(), "launch", "--cli", cli]
    src = getattr(cli, "source", None)  # issue #754: a default (DefaultCli) is not a flag
    if src in ("roles.toml", "kit", "fallback"):
        a += ["--cli-source", src]
        if src == "fallback":
            a += ["--cli-reason", cli.reason or "pr-loop fallback"]
    a += ["--role", "worker"]
    if dir_:
        a += ["--dir", dir_]
    if no_proof:
        a.append("--no-proof")
    if yes:  # issue #147: past the cost-mode spend cap a launch needs --yes
        a.append("--yes")
    if tools:  # issue #1135
        a += ["--tools", ",".join(tools)] + (["--tools-saved"] if kept else [])
    elif unanswered:  # issue #1168: start() has asked whoever can answer
        a.append("--tools-unanswered")
    return a + [lane, "goal", cond]


def tool_answer(key, row, lane):
    """(the tool answer the registry keeps for this PR's lane, what to say when it can't be read). No answer, no --tools."""
    import fleet_launch_tools as T
    saved = (row or {}).get("tools")
    if saved is None:
        return None, None
    if not isinstance(saved, list) or T.damaged({"answer": saved}):
        return None, "%s: the saved tools of %s can't be read in the registry, so it starts with everything" % (key, lane)
    return saved, None


def _repos():
    import fleet_pr_repos
    return fleet_pr_repos


def _lanes():
    import fleet_pr_lanes  # issue #496: shared and dedicated PR lanes, off unless prSweep.lanes is set
    return fleet_pr_lanes


def allow_gate(key, cfg=None):
    """Issue #354: raise PermissionError unless KEY's repo is on prSweep.repos (CFG, else the box's watch.json).
    A missing or empty list refuses every PR."""
    why = _repos().refusal(key, cfg, state_dir())
    if why:
        raise PermissionError("REFUSED %s: %s" % (key, why))


def _guard(verb):
    role = os.environ.get("FLEET_ROLE") or ""
    if role not in ("", "route"):
        raise PermissionError("role %s can't pr-loop %s" % (role, verb))


def tool_notes(r):
    """What a launch said about names of the answer it could not follow. Its output is read only when it fails."""
    return [ln for ln in (r.stderr or "").splitlines() if ln.startswith(("note: tools: dropped: ", "note: tools: can't read "))]


def asked_cli(cli):
    """The CLI somebody asked for, None for the box's default: that one never replaces the CLI a PR's row keeps."""
    return None if isinstance(cli, DefaultCli) else cli


def check_tools(cli, tools, dir_):
    import fleet_launch_tools
    return fleet_launch_tools.check_kept(cli, tools, dir_)


class NoAnswer(ValueError):
    """ROUTE started a PR's own lane without a tool answer (issue #1168). Nothing was launched or written."""


def need_answer(key, cur, lane):
    """Raise NoAnswer when starting LANE, a lane of this PR's own, takes an answer that nobody gave."""
    import fleet_launch_tools as T
    if tool_answer(key, cur, lane) == (None, None) and T.asked_by_route():
        raise NoAnswer("its lane %s was not started: it has no tool answer (--tools)" % lane)


def how_to_answer(argv):
    """What ROUTE reads after a NoAnswer: the names, and the whole command to run again. argv: without --tools."""
    import fleet_launch_tools as T
    return "\n".join(["say what the lane may need:"] + T.answer_table("worker") + [
        "then run this, with your names for base,agents:",
        "  " + shlex.join(["fleet", "pr-loop"] + argv + ["--tools", "base,agents"]), "not sure? --tools all"] + (
            ["The snapshots came on stdin: pipe the same ones in again."] if "-" in argv else []))


def options(*names):
    """The options that were given, as words of a command."""
    out = []
    for flag, v in names:
        # a value that starts with a dash is only read as one behind the equals sign
        out += [flag] if v is True else ["%s=%s" % (flag, v)] if str(v or "").startswith("-") else [flag, str(v)] if v else []
    return out


NOT_USED = "note %s: %s has its tools already, so --tools is not used"


def tools_for(key, cli, tools, dir_, lane, say):
    """The names of --tools, checked for CLI. A PR's own LANE that nothing launches again (live or parked, and any
    that is there while PR lanes are on) gets none of them, so names that its CLI doesn't have are no reason to refuse:
    they are dropped here, with a note."""
    try:
        return check_tools(cli, tools, dir_)
    except ValueError:
        status = lane_status(lane)
        if not (status in ("live", "parked") or status and _lanes().checks_on()) or _lanes().shared_role(lane):
            raise
        say(NOT_USED % (key, lane))
        return None


def start(key, role, cli=None, dir_=None, no_proof=False, dry_run=False, ev=None, out=print, yes=False, cfg=None,
          tools=None):
    """Register and launch a loop. Returns (verb, lane): START, LIVE (exists, not relaunched), DRY. Raises on
    failure; a failed launch registers nothing. A PR off prSweep.repos raises PermissionError (issue #354)."""
    parse_key(key)
    allow_gate(key, cfg)
    if role not in ROLES:
        raise ValueError("--as must be reviewer or author")
    given, cli = asked_cli(cli), cli or default_cli()  # given: None when it is only the box's default
    if cli not in CLIS:
        raise ValueError("--cli must be claude, codex or opencode")
    lanes = _lanes() if _lanes().checks_on() else None  # issue #496
    reg = _read(strict=bool(lanes))
    cur = lanes.find(reg["loops"], key)[1] if lanes else reg["loops"].get(key)
    # issue #1157: an unfinished handoff is finished first, with what was given here, and the rest from its row
    finishes = bool(lanes and cur and cur.get("handoff") and cur.get("state") != "done")
    has = (cur or {}).get("cli")
    if not given and has in CLIS and has != cli:  # the PR keeps its CLI; the same one stays the default, with its source
        cli = has
    if lanes:
        if not dry_run:
            _guard("start")
        key, cur = lanes.find(reg["loops"], key)[0] or key, lanes.find(reg["loops"], key)[1]
        verb, lane = lanes.place(key, role, cur, reg["loops"], True)
        if tools is not None:
            tools = tools_for(key, cli, tools, dir_, cur["handoff"]["to"] if finishes else lane, out)
        elif not finishes:  # an unfinished move has its answer, or nobody who could give one
            if verb not in ("LIVE", "PARKED") and not lanes.shared_role(lane) and not lane_status(lane):
                need_answer(key, cur, lane)
        verb, lane = lanes.place(key, role, cur, reg["loops"], dry_run, start_dir=dir_, cli=given, no_proof=no_proof,
                                 yes=yes, tools=tools, say=out)
        shared = lanes.shared_role(lane)
        if tools and shared:
            out("note %s: %s is a shared lane, so --tools is only kept for a lane of this PR's own" % (key, lane))
        if verb in ("LIVE", "PARKED"):
            if tools and not shared:
                if not finishes:  # the handoff's own launch had it, or finish() said that there was none
                    out(NOT_USED % (key, lane))
            elif tools and not dry_run:
                edit_registry(lambda d: d["loops"][key].update(tools=tools))
            return verb, lane
        if verb:
            if dry_run:
                out("would %s %s: %s -> %s" % (verb.lower(), key, cur["lane"], lane))
                return "DRY", lane
            if ev:
                edit_registry(lambda d: _apply_eval(d["loops"][key], ev))
            # its lane is started from the row, now or at a later try; one that runs already doesn't change a kept answer
            if tools and (shared or not lane_status(lane) or not cur.get("tools")):
                edit_registry(lambda d: d["loops"][key].update(tools=tools))
            return "START", lanes.take(key, verb, lane, start_dir=dir_, cli=given, no_proof=no_proof, yes=yes, tools=tools,
                                       say=out)
    else:
        taken = {e.get("lane"): k for k, e in reg["loops"].items() if isinstance(e, dict)}
        lane = (cur or {}).get("lane")
        if not lane or lane == DESK:  # issue #355: a loop WATCH holds goes to a new lane when the work is heavy
            lane = lane_for(key, taken)
        if tools is not None:
            tools = tools_for(key, cli, tools, dir_, lane if cur and cur.get("state") != "done" else None, out)
    status = lane_status(lane)
    _, bound = poller_context(key, cur)
    if bound and ev:
        require_same_server(cur, ev)
    if cur and cur.get("state") != "done" and status in ("live", "parked"):
        if tools:
            out(NOT_USED % (key, lane))
        return ("LIVE" if status == "live" else "PARKED"), lane
    if tools is None and not lanes:  # a lane of an earlier round that is over is no answer: what starts here is new
        need_answer(key, cur, lane)
    url = (ev or {}).get("url") or (cur or {}).get("url") or ""
    host = (ev or {}).get("host") or (cur or {}).get("host") or "github"
    host_name = server_key = None
    if bound:
        url = cur.get("url") or url
        host = cur.get("host") or host
        host_name = cur.get("hostName")
        server_key = cur.get("serverKey")
        source = _hosts().TrackedSnapshots(cfg or sweep_config() or {}, state_dir(), {}, lambda: None)
        try:
            binding = source.config_for(key, {"host": host, "url": url, "hostName": host_name,
                                              "serverKey": server_key})
            host_name = binding.get("name")
            server_key = _hosts().server_key(binding)
        except _hosts().HostError as error:
            raise ValueError(str(error)) from error
    kept = tools is None
    if kept:
        tools, lost = tool_answer(key, cur, lane)
        if lost and not (lanes and lanes.shared_role(lane)):
            out(lost)
    if dry_run:
        out("would run: fleet-goal new %s/%s.goal.json --goal <pr-loop goal for %s> --report-to ROUTE" % (
            loop_dir(), lane, key))
        out("would run: fleet-goal condition %s/%s.goal.json --report-to ROUTE --turns %d" % (
            loop_dir(), lane, GOAL_TURNS))
        out("would run: %s" % " ".join(["fleet"] + launch_argv(lane, cli, "%s/%s.cond.txt" % (
            loop_dir(), lane), dir_, no_proof, yes, None if lanes and lanes.shared_role(lane) else tools, kept)[1:]))
        out("goal: %s" % goal_doc(key, role, lane, url, host, host_name)["goal"])
        return "DRY", lane
    _guard("start")
    if lanes:
        launched = lanes.open_lane(key, {"as": role, "url": url, "host": host, "hostName": host_name, "tools": tools},
                                   lane, dir_, cli, no_proof, yes, kept)
        _goal = lanes.goal_path(lane)
        if not lanes.shared_role(lane):  # what the lane has is what the row says, also when it ran already
            cli = lanes.runs_on(lane) or cli
            if not launched:
                lanes.say_unused(out, key, lane, given, dir_, no_proof, yes, None if kept else tools)
                tools = lanes.lane_answer(lane) or (cur or {}).get("tools")
    else:
        _goal, cond = _write_goal(key, role, lane, url, host, host_name)
        r = _run(launch_argv(lane, cli, cond, dir_, no_proof, yes, tools, kept, True), stdin=subprocess.DEVNULL, timeout=900)
        if r.returncode != 0:
            raise RuntimeError("fleet launch %s: %s" % (lane, (r.stderr.strip() or r.stdout.strip())[-400:]))
        for ln in tool_notes(r):
            out("%s: %s" % (key, ln))
    entry = {"key": key, "as": role, "lane": lane, "cli": cli, "host": host, "goal": _goal, "createdAt": now_iso(),
             "state": WAITING, "next": "refresh the snapshot and run one loop pass",
             "reasons": [{"code": "started", "text": "loop started; first pass pending"}], "actions": []}
    if bound and url:
        entry["url"] = url
    if tools:
        entry["tools"] = tools
    if host_name:
        entry["hostName"] = host_name
    if server_key:
        entry["serverKey"] = server_key
    if ev:
        _apply_eval(entry, ev, bound=bound)
        if ev["state"] != WAITING:  # started by hand on a quiet PR: still run the first pass before parking
            entry["state"] = WAITING
    if lanes:
        return "START", lanes.register(entry, launched)
    put_loop(entry)
    return "START", lane


def wake(key, why="", cfg=None):
    allow_gate(key, cfg)  # issue #354
    e = _read()["loops"].get(key)
    if not e or not e.get("lane"):
        raise KeyError("no pr-loop for %s (fleet pr-loop ls)" % key)
    text = "PR-LOOP WAKE %s%s: refresh the snapshot and run one loop pass (fleet pr-loop eval / update)." % (
        key, " (%s)" % why if why else "")
    # the schedule runs the sweep with no lane name, so the wake names itself (issue #1029)
    env = dict(os.environ, FLEET_NAME=os.environ.get("FLEET_NAME") or "pr-loop")
    r = _run([fleet_bin(), "send", e["lane"], text], stdin=subprocess.DEVNULL, timeout=300, env=env)
    if r.returncode != 0:
        raise RuntimeError("fleet send %s: %s" % (e["lane"], (r.stderr.strip() or r.stdout.strip())[-300:]))
    return e["lane"], (r.stdout.strip() or "sent")


# ---------------------------------------------------------------- snapshots in

def read_snaps(src, many):
    text = sys.stdin.read() if src in (None, "-") else open(src).read()
    text = text.strip()
    if not text:
        return []
    if not many:
        return [json.loads(text)]
    try:
        one = json.loads(text)
        return one if isinstance(one, list) else [one]
    except ValueError:
        return [json.loads(ln) for ln in text.splitlines() if ln.strip()]


def check_snap(s):
    if not isinstance(s, dict) or not isinstance(s.get("pr"), dict):
        raise ValueError("a snapshot is an object with a pr object")
    parse_key(s["pr"].get("key"))
    st = (s["pr"].get("state") or "open").lower()
    if st not in ("open", "merged", "declined", "closed"):
        raise ValueError("pr.state must be open, merged or declined, got %r" % st)
    if "checks" in s["pr"] and not isinstance(s["pr"]["checks"], list):
        raise ValueError("pr.checks must be a list of {name, state, required}")
    return s


# ---------------------------------------------------------------- GitHub producer (gh api, read-only)

# issue #350: a CheckRun conclusion or StatusContext state -> passing | failing | pending
_RUN_FAIL = ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR")
_RUN_PASS = ("SUCCESS", "NEUTRAL", "SKIPPED")


def _check_state(node):
    if node.get("__typename") == "StatusContext" or "context" in node:
        v = str(node.get("state") or "").upper()
    else:
        if str(node.get("status") or "COMPLETED").upper() != "COMPLETED":
            return "pending"
        v = str(node.get("conclusion") or "").upper()
    return "failing" if v in _RUN_FAIL else ("passing" if v in _RUN_PASS else "pending")


def github_checks(roll):
    """Issue #350: the rollup's contexts as pr.checks [{name, state, required}], one row per name. A name seen twice
    (a re-run, a cancelled run superseded by a new one) keeps its latest run's state, by completedAt/startedAt
    (CheckRun) or createdAt (StatusContext); with no time to order by, the worst state (fail closed). required when any
    row is. A list GitHub truncated (totalCount above the rows read) marks every row's required unknown (None), so eval
    fails closed. [] when the rollup lists no contexts."""
    ctx = (roll or {}).get("contexts") if isinstance(roll, dict) else None
    nodes = [n for n in ((ctx or {}).get("nodes") or []) if isinstance(n, dict)]
    truncated = isinstance((ctx or {}).get("totalCount"), int) and ctx["totalCount"] > len(nodes)
    rank = {"passing": 0, "pending": 1, "failing": 2}
    by = {}
    for n in nodes:
        name = str(n.get("name") or n.get("context") or "")
        if not name:
            continue
        req = n.get("isRequired")
        req = None if truncated or not isinstance(req, bool) else req
        st = _check_state(n)
        at = str(n.get("completedAt") or n.get("startedAt") or n.get("createdAt") or "")
        cur = by.get(name)
        if cur is None:
            by[name] = {"name": name, "state": st, "required": req, "_at": at}
            continue
        if at and cur["_at"] and at != cur["_at"]:
            if at > cur["_at"]:
                cur["state"], cur["_at"] = st, at
        elif rank[st] > rank[cur["state"]]:
            cur["state"] = st
        if req is True or cur["required"] is True:
            cur["required"] = True
        elif req is None or cur["required"] is None:
            cur["required"] = None
    return [{k: v for k, v in by[n].items() if k != "_at"} for n in sorted(by)]

GQL = """query($owner:String!,$name:String!,$n:Int!){viewer{login} repository(owner:$owner,name:$name){pullRequest(number:$n){
url state merged title body headRefName headRefOid isDraft author{login}
reviewRequests(first:50){nodes{requestedReviewer{... on User{login} ... on Team{slug}}}}
reviews(last:100){nodes{state body author{login} commit{oid} submittedAt comments(first:20){nodes{replyTo{id}}}}}
reviewThreads(first:100){nodes{id isResolved comments(first:100){nodes{databaseId author{__typename login} createdAt body replyTo{databaseId}}}}}
comments(last:100){nodes{databaseId author{__typename login} createdAt body}}
commits(last:1){nodes{commit{oid statusCheckRollup{state} checks:statusCheckRollup{contexts(first:100){totalCount
nodes{__typename ... on CheckRun{name status conclusion startedAt completedAt isRequired(pullRequestNumber:$n)}
... on StatusContext{context state createdAt isRequired(pullRequestNumber:$n)}}}}}}}}}}"""
# issue #350: the contexts come through their own alias, because GitHub answers statusCheckRollup.state differently
# (it counts superseded runs, so a cancelled-then-passed check reads FAILURE) when the same selection asks for contexts



TRACKED_GQL = """query($owner:String!,$name:String!,$n:Int!){viewer{login} repository(owner:$owner,name:$name){pullRequest(number:$n){
url state merged title body headRefName headRefOid isDraft mergeStateStatus reviewDecision author{login}
reviewRequests(first:50){totalCount nodes{requestedReviewer{... on User{login} ... on Team{slug}}}}
reviews(last:100){totalCount nodes{id state body author{__typename login} commit{oid} submittedAt comments(first:20){nodes{replyTo{id}}}}}
reviewThreads(first:100){totalCount nodes{id isResolved comments(first:100){totalCount nodes{databaseId author{__typename login} createdAt body replyTo{databaseId}}}}}
comments(last:100){totalCount nodes{databaseId author{__typename login} createdAt body}}
commits(last:1){nodes{commit{oid statusCheckRollup{state} checks:statusCheckRollup{contexts(first:100){totalCount
nodes{__typename ... on CheckRun{name status conclusion startedAt completedAt isRequired(pullRequestNumber:$n)}
... on StatusContext{context state createdAt isRequired(pullRequestNumber:$n)}}}}}}}}}}"""
# issue #350: the contexts come through their own alias, because GitHub answers statusCheckRollup.state differently
# (it counts superseded runs, so a cancelled-then-passed check reads FAILURE) when the same selection asks for contexts


def _gh(args, token=None):
    r = _run(["gh"] + args, timeout=120, **({"env": dict(os.environ, GH_TOKEN=token)} if token else {}))
    if r.returncode != 0:
        full = "%s\n%s" % (r.stderr or "", r.stdout or "")
        H = _hosts()
        if H.LIMIT_RE.search(full):  # issue #281: GitHub's long limit message puts its name at the head
            raise RuntimeError("gh %s: %s (wait before the next GitHub read)"
                               % (" ".join(args[:2]), "secondary rate limit" if H.SECONDARY_RE.search(full)
                                  else "rate limit"))
        raise RuntimeError("gh %s: %s" % (" ".join(args[:2]), (r.stderr.strip() or r.stdout.strip())[-300:]))
    return r.stdout



def _login(o):
    return ((o or {}).get("login") or (o or {}).get("slug") or "") if isinstance(o, dict) else ""


def _bot_author(o):
    """GraphQL names a GitHub App's account by its bare slug (no [bot] suffix); only __typename tells it apart."""
    return isinstance(o, dict) and o.get("__typename") == "Bot"


def github_tracked_rows(connection):
    if connection is None:
        return False
    nodes = _hosts().checked_rows(connection.get("nodes"), "GitHub GraphQL page")
    return (connection.get("totalCount") or 0) > len(nodes)


def snapshot_github(key, me=None, regex=None, token=None, cfg=None, pin_me=False, gh=None, tracked=False):
    """One GitHub snapshot. Issue #258: with no explicit token, CFG (a prSweep block) maps the repo's owner to the
    account every read runs as (fleet_pr_hosts.github_auth_for_repo); `me` is the given one, else that entry's, else
    the viewer of the same graphql call, so identity and access always come from one account. Every login the
    github entries name counts as us too, unless PIN_ME (`--me`): then ids is exactly [me]. The graphql variables
    are named owner/name so an argv-routing gh wrapper sees the owner. GH = the gh runner (the sweep passes its
    rate-limit-aware one, issue #281); default _gh."""
    run = gh or _gh
    repo, n = parse_key(key)
    owner, name = repo.split("/", 1)
    H = _hosts()
    pinned = bool(me) and pin_me
    if token is None and cfg and not tracked:
        token, mapped_me = H.github_auth_for_repo(cfg, repo)
        me = me or mapped_me
    d = json.loads(run(["api", "graphql", "-f", "query=" + (TRACKED_GQL if tracked else GQL), "-f", "owner=" + owner, "-f", "name=" + name,
                        "-F", "n=%d" % n], token=token))
    p = ((d.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not p:
        raise RuntimeError("gh api graphql: no pull request %s" % key)
    st = "merged" if p.get("merged") or p.get("state") == "MERGED" else (
        "declined" if p.get("state") == "CLOSED" else "open")
    partial = False
    if tracked:
        if d.get("errors") or p.get("state") not in ("OPEN", "CLOSED", "MERGED"):
            raise RuntimeError("gh api graphql: incomplete pull request response")
        if p["state"] in ("CLOSED", "MERGED"):
            return {"pr": {"key": key, "state": st, "headSha": p.get("headRefOid") or ""}}
        for field in ("reviewRequests", "reviews", "reviewThreads", "comments", "commits"):
            if not isinstance(p.get(field), dict):
                raise ValueError("GitHub GraphQL connection missing")
            partial |= github_tracked_rows(p[field])
        for thread in (p.get("reviewThreads") or {}).get("nodes") or []:
            partial |= github_tracked_rows(thread.get("comments"))
    if not me:
        me = _login((d.get("data") or {}).get("viewer"))
        if tracked and not me:
            raise ValueError("GitHub GraphQL viewer missing")
        me = me or run(["api", "user", "--jq", ".login"], token=token).strip()
    me_ids = [me] + ([] if pinned else [x for x in H.github_logins(cfg) if x.casefold() != me.casefold()])
    ids = {x.casefold() for x in me_ids}
    reviews = sorted((r for r in (p.get("reviews") or {}).get("nodes") or [] if r),
                     key=lambda r: r.get("submittedAt") or "")
    latest, needs_work = {}, {}
    for r in reviews:
        who = _login(r.get("author"))
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[who] = r["state"]
            if tracked:
                needs_work.pop(who, None)
                if r["state"] == "CHANGES_REQUESTED":
                    needs_work[who] = [r.get("id"), r.get("submittedAt"), (r.get("commit") or {}).get("oid")]
    states = set(latest.values())
    review_state = "needs-work" if "CHANGES_REQUESTED" in states else ("approved" if "APPROVED" in states
                                                                        else "pending")
    mine = [r for r in reviews if _login(r.get("author")).casefold() in ids]
    stamps = [r for r in mine if r.get("state") in ("APPROVED", "CHANGES_REQUESTED")]
    my_stamp = None
    if stamps and latest.get(_login(stamps[-1].get("author"))) != "DISMISSED":
        s = stamps[-1]
        my_stamp = {"value": "approved" if s["state"] == "APPROVED" else "needs-work",
                    "sha": (s.get("commit") or {}).get("oid")}
    # issue #551: our latest COMMENT review that is a review pass: it has a body, or it starts at least one new inline
    # thread (an inline-only review). A lone reply in an existing thread makes a bodyless one too, never a stamp.
    def review_pass(r):
        if (r.get("body") or "").strip():
            return True
        nodes = ((r.get("comments") or {}).get("nodes") or [])
        return any(isinstance(c, dict) and not c.get("replyTo") for c in nodes)
    commented = [r for r in mine if r.get("state") == "COMMENTED" and review_pass(r)]
    my_comment_review = ({"sha": (commented[-1].get("commit") or {}).get("oid"), "at": commented[-1].get("submittedAt")}
                         if commented else None)
    # submitted reviews only: our unsubmitted (PENDING) draft is not visible to the author
    review_bodies = [r["body"] for r in mine if (r.get("body") or "").strip()
                     and r.get("state") in ("COMMENTED", "APPROVED", "CHANGES_REQUESTED")]
    reviewers = []
    for rr in (p.get("reviewRequests") or {}).get("nodes") or []:
        who = _login((rr or {}).get("requestedReviewer"))
        if who and who not in reviewers:
            reviewers.append(who)
    for r in reviews:
        who = _login(r.get("author"))
        if who and who not in reviewers and who != _login(p.get("author")):
            reviewers.append(who)
    threads = []
    for t in (p.get("reviewThreads") or {}).get("nodes") or []:
        cs = []
        for c in (t.get("comments") or {}).get("nodes") or []:
            item = {"id": str(c.get("databaseId")), "author": _login(c.get("author")), "at": c.get("createdAt"),
                    "body": c.get("body") or ""}
            if c.get("replyTo"):
                item["replyTo"] = str(c["replyTo"].get("databaseId"))
            if _bot_author(c.get("author")):
                item["bot"] = True
            cs.append(item)
        threads.append({"id": t.get("id"), "resolved": bool(t.get("isResolved")), "comments": cs})
    if tracked:
        for review in reviews:
            if review.get("body") and review.get("state") in ("COMMENTED", "APPROVED", "CHANGES_REQUESTED"):
                threads.append({"id": "review-" + str(review.get("id")), "resolved": False, "reviewBody": True,
                                "comments": [{"id": str(review.get("id")), "author": _login(review.get("author")),
                                              "at": review.get("submittedAt"), "body": review["body"],
                                              "bot": _bot_author(review.get("author"))}]})
    conv = [dict({"id": str(c.get("databaseId")), "author": _login(c.get("author")), "at": c.get("createdAt"),
                  "body": c.get("body") or ""}, **({"bot": True} if _bot_author(c.get("author")) else {}))
            for c in (p.get("comments") or {}).get("nodes") or [] if c]
    if conv and (tracked or any(c["author"].casefold() in ids for c in conv)):
        # the conversation tab counts as one thread once we have spoken in it: a later comment is a reply to us
        threads.append({"id": "conversation", "resolved": False, "comments": conv})
    commits = (p.get("commits") or {}).get("nodes") or []
    roll = (((commits[-1] or {}).get("commit") or {}).get("statusCheckRollup") or {}).get("state") if commits else None
    build = {"SUCCESS": "passing", "FAILURE": "failing", "ERROR": "failing"}.get(roll or "", "unknown")
    checks = github_checks(((commits[-1] or {}).get("commit") or {}).get("checks") if commits else None)
    tasks = [{"open": m.group(1) == " ", "text": m.group(2).strip()}
             for m in re.finditer(r"^\s*[-*] \[( |x|X)\] (.*)$", p.get("body") or "", re.M)]
    snap = {"pr": {"key": key, "url": p.get("url") or "", "state": st, "author": _login(p.get("author")),
                   "title": p.get("title") or "", "branch": p.get("headRefName") or "", "reviewers": reviewers,
                   "build": build, "reviewState": review_state, "headSha": p.get("headRefOid") or "",
                   **({"checks": checks} if checks else {}),
                   # issue #786: the sweep's untracked snapshot names a draft too (prSweep.reviewDrafts)
                   **({"draft": True} if p.get("isDraft") and not tracked else {})},
            "me": {"ids": me_ids}, "threads": threads, "tasks": tasks,
            "lastReviewedSha": ((mine[-1].get("commit") or {}).get("oid") if mine else None), "myStamp": my_stamp,
            **({"myCommentReview": my_comment_review} if my_comment_review else {}),
            **({"myReviewBodies": review_bodies} if review_bodies else {})}
    if tracked:
        if roll in {"PENDING", "EXPECTED"}:
            snap["pr"]["checksPending"] = True
        merge = p.get("mergeStateStatus")
        truncated_checks = commits and github_tracked_rows(
            (((commits[-1] or {}).get("commit") or {}).get("checks") or {}).get("contexts"))
        partial |= bool(truncated_checks)
        unknown = merge in (None, "UNKNOWN") or truncated_checks
        snap["pr"].update(reviewRevision=needs_work, draft=bool(p.get("isDraft")),
                          mergeBlocked=None if unknown else merge not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"))
        if partial:
            snap["partialRead"] = True
            snap["pr"]["partialRead"] = True
        if p.get("reviewDecision"):
            snap["pr"]["reviewDecision"] = {"APPROVED": "approved", "CHANGES_REQUESTED": "needs-work"}.get(
                p["reviewDecision"], "pending")
        return snap  # the tracked registry already knows ownership, so skip ticket lookup
    tid = ticket_id(snap, regex)
    if tid and tid.startswith("#"):
        try:
            iss = json.loads(run(["api", "repos/%s/issues/%s" % (repo, tid[1:])], token=token))
            snap["ticket"] = {"id": tid, "assignee": [_login(a) for a in iss.get("assignees") or []]}
        except (RuntimeError, ValueError):
            pass
    return snap


# ---------------------------------------------------------------- CLI

def _die(msg, code=1):
    msg = str(msg)
    sys.stderr.write(("%s\n" if msg.startswith("REFUSED ") else "FAIL %s\n") % msg)
    sys.exit(code)


def cmd_eval(a):
    """One snapshot, or the same JSONL (or JSON list) a sweep reads: one block per snapshot. --json prints one object
    for one snapshot, else a list."""
    try:
        snaps = [check_snap(x) for x in read_snaps(a.file, True)]
        if not snaps:
            raise ValueError("no snapshot on input")
    except (ValueError, OSError) as e:
        _die("eval: %s" % e, 2)
    loops = _read()["loops"]
    evs = [evaluate(with_acks(x, loops), a.as_, a.ticket_re) for x in snaps]
    if a.json:
        print(json.dumps(evs[0] if len(evs) == 1 else evs, indent=1))
    else:
        print("\n".join(ln for ev in evs for ln in eval_lines(ev)))


def cmd_update(a):
    try:
        parse_key(a.key)
        snaps = [check_snap(x) for x in read_snaps(a.file, True)]
    except (ValueError, OSError) as e:
        _die("update: %s" % e, 2)
    mine = [x for x in snaps if x["pr"]["key"] == a.key]
    if not mine:
        _die("update: no snapshot for %s on input (got %s)" % (
            a.key, ", ".join(x["pr"]["key"] for x in snaps) or "none"), 2)
    s = mine[-1]

    def f(d):
        _lanes().require_owner(d, a.key)
        e = d["loops"].get(a.key)
        if not e:
            return None
        record, bound = poller_context(a.key, e)
        if bound:
            require_same_server(e, s["pr"])
        normalized = with_acks(s, d["loops"])
        if record:
            from fleet_pr_poller import lane_facts, visible_events, review_pin
            # A snapshot can filter resolved threads only while it still refers to this observation.
            observed = s if s.get("pollObservation") == record.get("observation") else None
            visible = visible_events(record, e, observed)
            acknowledged = set(s.get("wakeEvents") or []) & visible.keys()
            if acknowledged:
                live_ids = {event["id"] for event in record.get("pending", []) + record.get("delivered", [])}
                e["seenWakeEvents"] = sorted((set(e.get("seenWakeEvents") or []) & live_ids) | acknowledged)
            pin = review_pin(s, record)
            settled_vote = (pin and not pin[1] and s.get("voteHeadUnknown") and s["pr"].get("headSha")
                            and s["pr"]["headSha"] == record.get("head") and e.get("as") == "reviewer"
                            and any(visible[eid] == "new-commit-after-approval" for eid in acknowledged))
            if settled_vote:
                e["recheckedVote"] = [pin[0], s["pr"]["headSha"]]
            normalized = lane_facts(normalized, record, e)
            if e.get("state") == "done" and record.get("terminalState") and "closed" in visible.values():
                normalized = dict(normalized, pr=dict(normalized["pr"], state=record["terminalState"]))
            normalized = dict(normalized, wakeReasons=sorted({reason for eid, reason in visible.items() if not (
                settled_vote and eid in acknowledged and reason == "new-commit-after-approval")}))
        elif s.get("pollObservation"):
            # A retained snapshot may outlive its checkpoint. Ignore its old event annotations.
            normalized = dict(sweep_facts(normalized), wakeReasons=[], voteHeadUnknown=False)
        ev = evaluate(normalized, e.get("as"), a.ticket_re)
        if record and e.get("host"):
            ev["host"] = e["host"]
        _apply_eval(e, ev, bound=bound)
        e["seenFingerprint"] = s.get("sweepFingerprint", fingerprint(s))
        if record:
            e["seenPollFingerprint"] = fingerprint(normalized, tracked=True)
            e["seenPollObservation"] = s.get("pollObservation", record.get("observation"))
            if ev["state"] == "done":
                e.setdefault("closedAt", e["updated"])
            else:
                e.pop("closedAt", None)
        else:
            e.pop("seenPollFingerprint", None)
            e.pop("seenPollObservation", None)
        if getattr(a, "call", None):  # issue #355: the calls WATCH opened on this PR, for babysit's idle skip
            e["calls"] = list(dict.fromkeys([c for c in e.get("calls") or [] if c] + a.call))
        return ev, bool(record)
    try:
        result = edit_registry(f)
    except (OSError, ValueError, KeyError) as error:
        _die("update: %s" % error, getattr(error, "code", 1))
    if result is None:
        _die("no pr-loop for %s (fleet pr-loop start)" % a.key)
    ev, tracked = result
    print("OK updated %s state=%s next: %s" % (a.key, ev["state"], ev["next"]))
    if tracked:
        from fleet_pr_poller import REASON_NEXT
        for reason in ev["reasons"]:
            if reason["code"] in REASON_NEXT:
                print("  reason " + reason["code"])


def cmd_ack(a):
    """Record threads as seen-with-nothing-to-post at their current last comment (issue #265). Local only: it
    posts nothing on the code host. A new comment on the thread voids the ack, so the next eval raises it again.
    Issue #551, reviewer loops only: --task acks an open PR-body task at its text (an edited or new box raises it
    again) and --stamp records that the human declined to stamp this head (a new head raises it again); either
    re-evaluates the snapshot into the registry, as check-ack does."""
    tasks_in = list(getattr(a, "task", None) or [])
    want_stamp = bool(getattr(a, "stamp", False))
    if not (a.threads or tasks_in or want_stamp):
        _die("ack: name a thread id, --task TEXT|N or --stamp", 2)
    try:
        parse_key(a.key)
        snaps = [check_snap(x) for x in read_snaps(a.file, True)]
    except (ValueError, OSError) as e:
        _die("ack: %s" % e, 2)
    mine = [x for x in snaps if x["pr"]["key"] == a.key]
    if not mine:
        _die("ack: no snapshot for %s on input" % a.key, 2)
    s = mine[-1]
    call = getattr(a, "call", None)
    by_id = {str(t.get("id")): t for t in s.get("threads") or [] if isinstance(t, dict)}
    pins = {}
    for tid in a.threads:
        th = by_id.get(tid)
        last = last_comment(th) if th else None
        if not last:
            _die("ack: no thread %s with a comment in the snapshot of %s (threads: %s)" % (
                tid, a.key, ", ".join(sorted(by_id)) or "none"), 2)
        pins[tid] = {"at": comment_key(last), "call": call} if call else comment_key(last)
    open_tasks = [str(t.get("text") or "").strip() for t in s.get("tasks") or []
                  if isinstance(t, dict) and t.get("open")]  # numbered as eval lists them
    task_pins = {}
    for want in tasks_in:
        hit = [t for t in open_tasks if norm_text(t) and norm_text(t) == norm_text(want)]
        if not hit and re.fullmatch(r"[0-9]+", want.strip()) and 1 <= int(want) <= len(open_tasks):
            hit = [open_tasks[int(want) - 1]] if norm_text(open_tasks[int(want) - 1]) else []
        if not hit:
            _die("ack: no open task %r in the snapshot of %s (open tasks: %s)" % (
                want, a.key, "; ".join("%d %s" % (i + 1, t) for i, t in enumerate(open_tasks)) or "none"), 2)
        task_pins[hit[0]] = {"call": call} if call else True
    head = s["pr"].get("headSha") or ""
    if want_stamp and not head:
        _die("ack: the snapshot of %s has no pr.headSha to pin the stamp at" % a.key, 2)
    stamp_pin = dict({"sha": head}, **({"call": call} if call else {})) if want_stamp else None
    reeval = bool(task_pins or stamp_pin)

    def f(d):
        _lanes().require_owner(d, a.key)
        e = d["loops"].get(a.key)
        if not e:
            return None
        if reeval and e.get("as") != "reviewer":
            return "author"
        _, bound = poller_context(a.key, e)
        if bound:
            require_same_server(e, s["pr"])
        if pins:
            acked = e.get("acked") if isinstance(e.get("acked"), dict) else {}
            acked.update(pins)
            e["acked"] = acked
        if task_pins:
            acked = e.get("ackedTasks") if isinstance(e.get("ackedTasks"), dict) else {}
            acked.update(task_pins)
            e["ackedTasks"] = acked
        if stamp_pin:
            e["ackedStamp"] = stamp_pin
        if not reeval:
            return {}
        ev = evaluate(with_acks(s, d["loops"]), e.get("as"), getattr(a, "ticket_re", None))
        _apply_eval(e, ev)
        return ev
    try:
        result = edit_registry(f)
    except (ServerMismatch, OSError, ValueError) as error:
        _die("ack: %s" % error, getattr(error, "code", 1))
    if result is None:
        _die("ack: no pr-loop for %s (fleet pr-loop start)" % a.key)
    if result == "author":
        _die("ack: --task and --stamp are for a reviewer loop; %s is an author loop, whose open tasks are its own "
             "to do (nothing recorded)" % a.key, 2)

    def by(k):
        q = ack_call(k) if isinstance(k, dict) else None
        return (", declined by human (%s)" % q) if q else ""
    for tid, k in sorted(pins.items()):
        print("OK acked %s thread %s at comment %s%s" % (a.key, tid, ack_at(k), by(k)))
    for text, k in sorted(task_pins.items()):
        print("OK acked %s task %r%s" % (a.key, text, by(k)))
    if stamp_pin:
        print("OK acked %s stamp at %s%s" % (a.key, _short(head), by(stamp_pin)))
    if reeval:
        print("OK updated %s state=%s next: %s" % (a.key, result["state"], result["next"]))


def cmd_check_ack(a):
    """Issue #350: record red checks the human chose to leave red (waived) at the snapshot's head sha. Local only: it
    posts nothing on the code host. A new head sha voids the ack. With no pr.checks in the snapshot the aggregate build
    is one check named `build`. Then it re-evaluates the snapshot into the registry, as `update` does, so
    `fleet-goal wait` and the park guard see the new state at once."""
    try:
        parse_key(a.key)
        snaps = [check_snap(x) for x in read_snaps(a.file, True)]
    except (ValueError, OSError) as e:
        _die("check-ack: %s" % e, 2)
    mine = [x for x in snaps if x["pr"]["key"] == a.key]
    if not mine:
        _die("check-ack: no snapshot for %s on input" % a.key, 2)
    s = mine[-1]
    pr = s["pr"]
    head = pr.get("headSha") or ""
    if not head:
        _die("check-ack: the snapshot of %s has no pr.headSha to pin the ack at" % a.key, 2)
    names = {c["name"]: c["state"] for c in check_list(pr)} or {"build": (pr.get("build") or "unknown").lower()}
    call = getattr(a, "call", None)
    pins = {}
    for name in a.checks:
        if name not in names:
            _die("check-ack: no check %r in the snapshot of %s (checks: %s)" % (
                name, a.key, ", ".join(sorted(names)) or "none"), 2)
        pins[name] = {"sha": head, "call": call} if call else head

    def f(d):
        _lanes().require_owner(d, a.key)
        e = d["loops"].get(a.key)
        if not e:
            return None
        acked = e.get("ackedChecks") if isinstance(e.get("ackedChecks"), dict) else {}
        acked.update(pins)
        e["ackedChecks"] = acked
        ev = evaluate(with_acks(s, d["loops"]), e.get("as"), a.ticket_re)
        _apply_eval(e, ev)
        return ev
    try:
        ev = edit_registry(f)
    except (ServerMismatch, OSError, ValueError) as error:
        _die("check-ack: %s" % error, getattr(error, "code", 1))
    if ev is None:
        _die("check-ack: no pr-loop for %s (fleet pr-loop start)" % a.key)
    for name, k in sorted(pins.items()):
        q = ack_call(k)
        print("OK acked %s check %s (%s) at %s%s" % (a.key, name, names[name], _short(head),
                                                    (", waived by human (%s)" % q) if q else ""))
    print("OK updated %s state=%s next: %s" % (a.key, ev["state"], ev["next"]))


def cmd_ls(a):
    loops = [e for _k, e in sorted(_read()["loops"].items()) if isinstance(e, dict)]
    if a.json:
        print(json.dumps(loops, indent=1))
        return
    if not loops:
        print("no pr-loops")
        return
    print("KEY AS LANE STATE NEXT UPDATED")
    for e in loops:
        print("%s %s %s %s %s %s" % (e.get("key"), e.get("as") or "-", e.get("lane") or "-", e.get("state") or "-",
                                     json.dumps(e.get("next") or "-"), e.get("updated") or "-"))


def cmd_start(a):
    ev = None
    if a.file is not None:  # a snapshot seeds the entry and, with --as absent, the role
        try:
            mine = [x for x in (check_snap(y) for y in read_snaps(a.file, True)) if x["pr"]["key"] == a.key]
        except (ValueError, OSError) as e:
            _die("start: %s" % e, 2)
        if not mine:
            _die("start: no snapshot for %s on input" % a.key, 2)
        ev = evaluate(with_acks(mine[-1]), a.as_, a.ticket_re)
        if ev["as"] is None:
            _die("start: %s is not ours (neither its author, its ticket's assignee, nor a reviewer); pass --as to "
                 "start it anyway" % a.key)
    elif not a.as_:
        _die("start: --as reviewer|author is required without a snapshot (FILE or -)", 2)
    try:
        verb, lane = start(a.key, a.as_ or ev["as"], a.cli, a.dir, a.no_proof, a.dry_run, ev=ev, yes=a.yes, tools=a.tools)
    except PermissionError as e:
        _die(str(e), 3 if str(e).startswith("REFUSED") else 1)
    except NoAnswer as e:
        _die("pr-loop start %s: %s\n%s" % (a.key, e, how_to_answer(["start", a.key] + ([a.file] if a.file else []) + options(
            ("--as", a.as_), ("--ticket-re", a.ticket_re), ("--cli", a.cli), ("--dir", a.dir), ("--no-proof", a.no_proof),
            ("--yes", a.yes), ("--dry-run", a.dry_run)))))
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
        _die("pr-loop start %s: %s" % (a.key, e))
    if verb == "DRY":
        return
    print({"START": "OK started %s lane=%s", "LIVE": "OK loop %s exists, lane %s is live: not launched again",
           "PARKED": "OK loop %s exists, lane %s is parked: not launched again (fleet pr-loop wake reopens it)"}[verb]
          % (a.key, lane))


def cmd_sweep(a):
    a.cli = a.cli or default_cli()  # issue #316: resolved once, so a kiro default notes once per sweep
    try:
        snaps = [check_snap(s) for s in read_snaps(a.file, True)]
    except (ValueError, OSError) as e:
        _die("sweep: %s" % e, 2)
    try:  # issue #354: only PRs in prSweep.repos; no list = refuse the whole sweep, start nothing
        cfg = sweep_config(a.config) if a.config else (_repos().sweep_block(state_dir()) or {})
    except (OSError, ValueError) as e:
        _die("sweep: --config: %s" % e, 2)
    if not _repos().allow_list(cfg):
        print("REFUSED sweep: %s" % _repos().NO_LIST)
        sys.exit(3)
    fails, unanswered = 0, 0
    for s in snaps:
        ev = evaluate(with_acks(s), a.as_, a.ticket_re, review_drafts=cfg.get("reviewDrafts"))
        key = ev["key"]
        reg = _read()["loops"]
        cur = reg.get(key)
        if not _repos().is_allowed(cfg, key):
            print("SKIP %s off-list repo=%s (not on prSweep.repos)" % (key, _repos().repo_of(key)))
            continue
        if ev["as"] is None:
            print("SKIP %s not-ours" % key)
            continue
        try:
            if ev["state"] != WAITING:
                if cur:
                    edit_registry(lambda d, ev=ev: _apply_eval(d["loops"][ev["key"]], ev))
                if any(r["code"] == "draft-hold" for r in ev["reasons"]):  # issue #842: wakes once it is ready
                    print("SKIP %s draft as=%s state=%s next=%s" % (key, ev["as"], ev["state"], json.dumps(
                        "nothing until the PR is marked ready for review (prSweep.reviewDrafts false)")))
                    continue
                print("SKIP %s %s as=%s next=%s" % (key, ev["state"], ev["as"], json.dumps(ev["next"])))
                continue
            owner = owner_lane(ev)
            if owner and _lanes().checks_on():  # issue #817: a row the shared lane holds moves to it, or its gh is refused
                has = _lanes().find(reg, key)[1] or {}
                to, on = (has.get("handoff") or {}).get("to") or owner, has.get("cli")
                on = to == owner and _lanes().runs_on(owner) or asked_cli(a.cli) or (on if on in CLIS else a.cli)
                tools = a.tools and tools_for(key, on, a.tools, a.dir, to, print)
                owner = _lanes().adopt_for_goal(key, owner, start_dir=a.dir, cli=asked_cli(a.cli), no_proof=a.no_proof,
                                                yes=a.yes, tools=tools, say=print) or owner
            if owner:  # issue #277: the lane that opened it lands it; a loop lane would race it on the same branch
                print("OWNED %s lane=%s as=%s state=%s next=%s" % (key, owner, ev["as"], ev["state"],
                                                                   json.dumps(ev["next"])))
                continue
            verb, lane = start(key, ev["as"], a.cli, a.dir, a.no_proof, False, ev=ev, yes=a.yes, cfg=cfg, tools=a.tools)
            if verb != "START":
                was = (cur or {}).get("state")
                edit_registry(lambda d, ev=ev: _apply_eval(d["loops"][ev["key"]], ev))
                if verb == "PARKED" or was != WAITING:
                    calls = idle_wait(cur or {}, fingerprint(s))
                    if calls:  # issue #344: nothing new on the PR and the lane waits on open calls: no reopen
                        print("SKIP %s idle lane=%s as=%s state=%s waiting=%s next=%s" % (
                            key, lane, ev["as"], ev["state"], ",".join(calls),
                            json.dumps("unchanged since the lane's last pass; it waits on the open call(s)")))
                        continue
                    wake(key, "sweep: " + ev["next"], cfg=cfg)
                    verb = "WAKE"
            print("%s %s lane=%s as=%s state=%s next=%s" % (verb, key, lane, ev["as"], ev["state"],
                                                            json.dumps(ev["next"])))
        except PermissionError as e:
            if not isinstance(e, _lanes().NotOwner):
                _die(str(e))
            fails += 1
            print("FAIL %s %s" % (key, e))
        except NoAnswer as e:
            fails, unanswered = fails + 1, unanswered + 1
            print("FAIL %s %s" % (key, e))
        except (ValueError, KeyError, RuntimeError, OSError, subprocess.SubprocessError) as e:
            fails += 1
            print("FAIL %s %s" % (key, e))
    if unanswered:
        both = options(("--as", a.as_), ("--ticket-re", a.ticket_re), ("--cli", asked_cli(a.cli)), ("--dir", a.dir),
                       ("--no-proof", a.no_proof), ("--yes", a.yes))
        print(how_to_answer(["sweep", a.file or "-"] + both + options(("--config", a.config))))
        print("It starts only the PRs that have no lane yet, all with these names, and changes no shared lane." + (
            "" if a.config else " For one PR alone: fleet pr-loop start KEY %s --tools NAMES" % shlex.join([a.file or "-"] + both)))
    sys.exit(1 if fails else 0)


def cmd_wake(a):
    try:
        lane, res = wake(a.key, a.why)
    except PermissionError as e:
        _die(str(e), 3)
    except (KeyError, RuntimeError, OSError, subprocess.SubprocessError) as e:
        _die("pr-loop wake %s: %s" % (a.key, e.args[0] if e.args else e))
    print("OK woke %s lane=%s: %s" % (a.key, lane, res))


class ServerMismatch(ValueError):
    pass


def require_same_server(entry, pr, *, allowed_origins=None):
    H = _hosts()
    kind = entry.get("host") or pr.get("host")
    if entry.get("host") and pr.get("host") and pr["host"] != kind:
        raise ServerMismatch("registered PR server kind cannot change")
    if entry.get("serverKey") and pr.get("serverKey") and pr["serverKey"] != entry["serverKey"]:
        raise ServerMismatch("registered PR API endpoint cannot change")
    # All supported GitHub accounts use github.com. Their configuration names identify credentials.
    if kind != "github" and entry.get("hostName") and pr.get("hostName") and pr["hostName"] != entry["hostName"]:
        raise ServerMismatch("registered PR server name cannot change")
    if entry.get("url"):
        origins = allowed_origins
        if origins is None and pr.get("url"):
            origins = {H.origin(pr["url"])}
        if origins is not None and H.origin(entry["url"]) not in origins:
            raise ServerMismatch("registered PR server URL cannot change")


def rebound_goal(a, row):
    """The lane's living goal with the new server's instructions and its evidence kept. ValueError when it is damaged."""
    try:
        with open(row["goal"]) as f:
            goal = json.load(f)
        phases = goal.get("phases") if isinstance(goal, dict) else None
        if not (isinstance(goal, dict) and (goal.get("prLanes") or (
                isinstance(phases, list) and phases and all(isinstance(p, dict) for p in phases)
                and isinstance(goal.get("mustNot") or [], list)))):
            raise ValueError("it is not a goal file")
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("can't use the goal file %s (%s); nothing was changed, so repair it and run rebind again"
                         % (row["goal"], error)) from error
    if not _lanes().rebind_goal(goal, a.key, row):
        doc = goal_doc(a.key, row["as"], row["lane"], a.url, a.host, a.host_name)
        goal["prLoop"] = doc["prLoop"]
        goal["phases"][0] = doc["phases"][0]
        goal["nextAction"] = doc["nextAction"]
    return json.dumps(goal, indent=2) + chr(10)


def cmd_rebind(a):
    """Explicit ROUTE operation for relocating a registry entry to a configured server."""
    import uuid
    try:
        _guard("rebind")
        cfg = sweep_config(a.config) or {}
        allow_gate(a.key, cfg)
        H = _hosts()
        proposed = {"host": a.host, "url": a.url}
        source = H.TrackedSnapshots(cfg, state_dir(), {}, lambda: None)
        selected = source.config_for(a.key, proposed, name=a.host_name)
        proposed.update(H.server_binding(selected))
        name = proposed.get("hostName")
        if name in SNAPSHOT_HOSTS and name != a.host:
            raise ValueError("the %s entry in prSweep.hosts is named %s, which is another kind of host; rename it, then "
                             "rebind" % (a.host, name))
        text = None

        def replace(registry):
            nonlocal text
            entry = registry["loops"].get(a.key)
            if not isinstance(entry, dict):
                raise ValueError("no pr-loop for " + a.key)
            entry.pop("hostName", None)  # an unnamed entry has none
            entry.update(proposed, bindingRevision=uuid.uuid4().hex, state=WAITING,
                         updated=now_iso(), reasons=[], actions=[],
                         next="refresh the snapshot on the registered server")
            for field in ("headSha", "seenFingerprint", "seenPollFingerprint", "seenPollObservation",
                          "seenWakeEvents", "recheckedVote", "closedAt", "acked", "ackedChecks", "ackedTasks",
                          "ackedStamp", "calls"):
                entry.pop(field, None)
            if entry.get("goal"):
                text = rebound_goal(a, entry)  # before the row is written: a damaged goal changes nothing
            return entry

        rebound = edit_registry(replace, strict=True)
        if text:
            from fleet_mesh import _atomic_write
            _atomic_write(rebound["goal"], text)
        print("OK rebound %s host=%s" % (a.key, a.host_name))
    except (OSError, ValueError, RuntimeError, _hosts().HostError) as error:
        _die("rebind: %s" % error)


def cmd_snapshot(a):
    if a.host not in SNAPSHOT_HOSTS:
        _die("snapshot: producers ship for %s; fill the schema by hand for other hosts" % ", ".join(SNAPSHOT_HOSTS), 2)
    try:
        entry = load_registry()["loops"].get(a.key)
        record, bound = poller_context(a.key, entry)
        if bound:
            require_same_server(entry, {"host": a.host, "hostName": a.host_name})
            try:
                cfg = sweep_config(a.config)
            except (OSError, ValueError):
                if a.config or a.host != "github":
                    raise
                cfg = None
            H = _hosts()
            source = H.TrackedSnapshots(cfg or {}, state_dir(), {}, lambda: None)
            binding = dict(entry, host=entry.get("host") or a.host)
            name = a.host_name
            if cfg is None and a.host == "github":
                # An existing github.com loop can still use the built-in endpoint without watch.json.
                if name and name != entry.get("hostName"):
                    raise ServerMismatch("requested host is not the registered PR server")
                name = None
            selected = source.config_for(a.key, binding, name=name)
            snap = source.snapshot(a.key, entry, cfg=selected, me=a.me, tracked=bool(record))
            if snap is None:
                raise ValueError("registered PR server is rate limited")
            require_same_server(entry, snap["pr"])
            if record:
                from fleet_pr_poller import lane_facts, observed_snapshot, visible_events
                snap = observed_snapshot(snap, a.key, entry.get("host") or a.host)
                sweep_hash = fingerprint(sweep_facts(snap))
                snap["threads"] = [dict(thread, trackedComments=True) for thread in snap.get("threads") or []]
                snap = lane_facts(with_acks(snap), record, entry)
                visible = visible_events(record, entry, snap)
                snap.update(wakeReasons=sorted(set(visible.values())), wakeEvents=sorted(visible),
                            registeredRole=entry.get("as"), sweepFingerprint=sweep_hash,
                            pollObservation=record.get("observation"))
            else:
                # A saved binding constrains the read while the lane still sees legacy facts.
                for field in ("hostName", "serverKey"):
                    snap["pr"].pop(field, None)
        elif a.host == "github":
            try:  # issue #258: use the repo's configured account when one exists
                cfg = sweep_config(a.config)
            except (OSError, ValueError):
                if a.config:
                    raise
                cfg = None
            snap = snapshot_github(a.key, a.me, a.ticket_re, cfg=cfg if isinstance(cfg, dict) else None,
                                   pin_me=bool(a.me))
            snap["pr"]["host"] = "github"
        else:
            H = _hosts()
            repo, _n = parse_key(a.key)
            hosts = [h for h in (sweep_config(a.config).get("hosts") or []) if isinstance(h, dict)
                     and h.get("kind") == a.host and (not a.host_name or H.host_name(h) == a.host_name)]
            if not hosts:
                raise ValueError("no %s host in prSweep.hosts of %s" % (a.host, a.config or "watch.json"))
            if a.host == "ado":  # issue #262: the key is org/project/repo
                cfg = H.ado_entry_for(hosts, repo)
            else:
                cfg = next((h for h in hosts if isinstance(h.get("repos"), list) and repo in h["repos"]), hosts[0])
            host = H.host_for(cfg, state=state_dir())
            snap = host.snapshot(a.key, [a.me] if a.me else host.me())
        print(json.dumps(snap))  # one line: appends to JSONL
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
        _die("snapshot: %s" % e)
    except Exception as e:  # noqa: BLE001  HostError: the host's message, never a credential
        _die("snapshot: %s" % e)


# ---------------------------------------------------------------- discover (WATCH's sweep, issue #206)

def _hosts():
    import fleet_pr_hosts
    return fleet_pr_hosts


def sweep_config(path=None):
    """The prSweep block: from FILE (a whole watch.json or the bare block), else $FLEET_STATE/watch.json."""
    p = path or os.path.join(state_dir(), "watch.json")
    with open(p) as f:
        text = f.read()
    try:
        import fleet_watch_contract as C
        d = json.loads(C.strip_jsonc(text))
    except ImportError:
        d = json.loads(text)
    if not isinstance(d, dict):
        raise ValueError("%s is not an object" % p)
    return d.get("prSweep") if "prSweep" in d else d


def sweep_dir():
    return os.path.join(state_dir(), "pr-sweep")


def pending_line(ev):
    return "PENDING %s host=%s as=%s next=%s %s" % (ev["key"], ev.get("host") or "github", ev["as"],
                                                     json.dumps(ev["next"]), ev.get("url") or "-")


def discover(cfg, out_path=None, regex=None, env=None, keep=20, ask=True, asker=None):
    """One sweep over cfg's hosts and ticket sources. Writes every snapshot to one JSONL file (the input of
    `fleet pr-loop sweep`) and returns {file, evals, pending, tickets, errors, ...}. Read-only on every host.

    Issue #354: only PRs in cfg["repos"] are read (missing or [] = none, `noList` true, no host error, so WATCH
    stays quiet). `offList` counts PRs skipped, `suggested` lists repos holding the human's PRs that are not on the
    list. With ASK (WATCH's pass and a plain `discover`; not --config), the suggestion is written to the box's
    watch.json prSweep.suggestedRepos and one DECIDE call offers it (fleet_pr_repos.reconcile); `repoAsk` says what
    happened, ASKER who opens that call (fleet_pr_repos.reconcile)."""
    R = _repos()
    res = _hosts().sweep(cfg or {}, env, state_dir(), regex)
    os.makedirs(sweep_dir(), exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = out_path or os.path.join(sweep_dir(), "sweep-%s.jsonl" % stamp)
    fd, tmp = tempfile.mkstemp(prefix=".sweep.", dir=os.path.dirname(os.path.abspath(path)))
    with os.fdopen(fd, "w") as f:
        for snap in res["snaps"]:
            f.write(json.dumps(snap, sort_keys=True) + "\n")
    os.replace(tmp, path)
    if not out_path:  # keep the newest few sweep files
        old = sorted(x for x in os.listdir(sweep_dir()) if x.startswith("sweep-") and x.endswith(".jsonl"))
        for x in old[:-keep]:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(sweep_dir(), x))
    pending, owned = [], []
    for ev in res["evals"]:
        if ev["state"] == WAITING and ev.get("as"):
            ev["owner"] = owner_lane(ev)  # issue #277: decided now, never baked into the snapshot file
            (owned if ev["owner"] else pending).append(ev)
    seen = res.get("seen") or []
    return {"file": path, "evals": res["evals"], "pending": pending, "owned": owned, "tickets": res["tickets"],
            "errors": res["errors"], "limited": res.get("limited") or [], "backoff": res.get("backoff") or [],
            "failures": res.get("failures") or [], "down": res.get("down") or [],
            "noList": not R.allow_list(cfg), "offList": res.get("offList") or 0,
            "suggested": R.suggest(cfg or {}, seen), "seen": seen,
            "repoAsk": R.reconcile(state_dir(), cfg or {}, seen, asker=asker) if ask else None}


def cmd_find_new(a):
    import fleet_pr_finder  # lazy: it imports this module
    return fleet_pr_finder.command(a)


def cmd_discover(a):
    try:
        cfg = sweep_config(a.config)
    except (OSError, ValueError) as e:
        _die("discover: no prSweep config: %s" % e, 2)
    r = discover(cfg, a.out, a.ticket_re, ask=not a.config)
    if a.json:
        print(json.dumps({k: (v if k != "errors" else [{"host": h, "error": m} for h, m in v])
                          for k, v in r.items()}, indent=1))
    else:
        H = _hosts()
        for ev in r["evals"]:
            if ev in r["pending"]:
                print(pending_line(ev))
            elif ev in r["owned"]:
                print("OWNED %s host=%s as=%s lane=%s next=%s %s" % (
                    ev["key"], ev.get("host") or "github", ev["as"], ev["owner"], json.dumps(ev["next"]),
                    ev.get("url") or "-"))
            else:
                print("QUIET %s host=%s as=%s state=%s" % (ev["key"], ev.get("host"), ev.get("as") or "none",
                                                          ev["state"]))
        if r["noList"]:  # issue #354
            print("NOLIST %s" % _repos().NO_LIST)
        if r["offList"]:
            print("OFFLIST %d PR(s) in repos not on prSweep.repos, not read" % r["offList"])
        for repo in r["suggested"]:
            print("SUGGEST %s" % repo)
        if r["repoAsk"]:
            print("REPOS %s" % r["repoAsk"])
        for t in r["tickets"]:
            print(H.task_candidate(t))
        for h, m in r["errors"]:
            print("ERROR %s: %s" % (h, m))
        for b in r["backoff"]:  # issue #281: an account in a rate-limit backoff got no call this pass
            print("BACKOFF %s: no call until %s" % (b["host"], H.hhmm(b["until"])))
        owned = (" %d owned," % len(r["owned"])) if r["owned"] else ""
        print("OK %d PRs, %d pending,%s %d tickets, %d errors; snapshots in %s (fleet pr-loop sweep %s)" % (
            len(r["evals"]), len(r["pending"]), owned, len(r["tickets"]), len(r["errors"]), r["file"], r["file"]))
    sys.exit(1 if r["errors"] else 0)


def cmd_babysit(a):
    r = os.environ.get("FLEET_ROLE") or ""
    if r not in ("", "watch"):
        _die("role %s can't pr-loop babysit (WATCH or the human only)" % r)
    try:
        snaps = [check_snap(s) for s in read_snaps(a.file, True)]
    except (ValueError, OSError) as e:
        _die("babysit: %s" % e, 2)
    n = 0
    failed = False
    for verb, key, detail, ev in babysit(snaps, a.ticket_re):
        failed |= verb == "FAIL"
        print("%s %s %s" % (verb, key, detail))
        if verb == "WORK":
            n += 1
            for x in ev.get("actions", [])[1:]:
                print("  then: %s" % x)
    if failed:
        _die("babysit: %d PRs, %d to work; some rows failed" % (len(snaps), n))
    print("OK %d PRs, %d to work (fleet pr-loop update <key> FILE --call Qn after each call)" % (len(snaps), n))


def cmd_migrate(a):
    if _lanes().checks_on():
        _die("migrate: pr-lanes assigns the PRs while it is on (fleet pr-lanes adopt, or off)")
    if a.apply:
        try:
            _guard("migrate --apply")
        except PermissionError as e:
            _die(str(e))
    plan = migrate(a.apply)
    for verb, k, detail in plan:
        print("%s %s %s" % (verb, k, detail))
    moves = sum(1 for v, _k, _d in plan if v == "MOVE")
    print("OK %d to move, %d kept%s" % (moves, sum(1 for v, _k, _d in plan if v == "KEEP"),
                                         "" if a.apply or not moves else " (dry run: --apply moves them)"))


def cmd_lane_state(a):
    k = lane_waiting(a.lane)
    if k:
        print("%s %s" % (WAITING, k))


def main(argv):
    ap = argparse.ArgumentParser(
        prog="fleet pr-loop", description="PR loops (issue #115)",
        epilog="watch.json prSweep.reviewDrafts (default true): false keeps a reviewer loop on a draft PR asleep "
               "through pushes: its state is waiting-on-them (reason draft-hold), so poll records the head without a "
               "wake and sweep (SKIP <key> draft, issue #842), lane-state, park and tick all let it sleep; it wakes on "
               "ready, merge, close or a reply on our thread (issue #786)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, as_=True, tre=True):
        if as_:
            p.add_argument("--as", dest="as_", choices=ROLES)
        if tre:
            p.add_argument("--ticket-re")
    p = sub.add_parser("start")
    p.add_argument("key")
    p.add_argument("file", nargs="?", default=None)
    common(p)
    p.add_argument("--cli", default=None, choices=CLIS)
    p.add_argument("--dir")
    p.add_argument("--no-proof", action="store_true")
    p.add_argument("--tools", metavar="ANSWER", help="as in fleet launch --tools; kept for every later start (issue #1135)")
    p.add_argument("--yes", action="store_true", help="launch past the cost-mode spend cap (issue #147)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_start)
    p = sub.add_parser("sweep")
    p.add_argument("file", nargs="?", default="-")
    common(p)
    p.add_argument("--cli", default=None, choices=CLIS)
    p.add_argument("--dir")
    p.add_argument("--no-proof", action="store_true")
    p.add_argument("--tools", metavar="ANSWER", help="as in fleet launch --tools; kept for every later start (issue #1135)")
    p.add_argument("--yes", action="store_true", help="launch past the cost-mode spend cap (issue #147)")
    p.add_argument("--config", help="watch.json or a bare prSweep block for prSweep.repos (default "
                                    "$FLEET_STATE/watch.json; issue #354)")
    p.set_defaults(fn=cmd_sweep)
    p = sub.add_parser("eval")
    p.add_argument("file", nargs="?", default="-")
    common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_eval)
    p = sub.add_parser("ls")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ls)
    p = sub.add_parser("update")
    p.add_argument("key")
    p.add_argument("file", nargs="?", default="-")
    p.add_argument("--call", action="append", help="a DECIDE call opened on this PR (issue #355; repeatable)")
    common(p, as_=False)
    p.set_defaults(fn=cmd_update)
    p = sub.add_parser("ack")
    p.add_argument("key")
    p.add_argument("file")
    p.add_argument("threads", nargs="*")
    p.add_argument("--task", action="append", help="reviewer: an open PR-body task, by text or 1-based number among "
                   "the open ones, the human said to leave (issue #551; repeatable)")
    p.add_argument("--stamp", action="store_true", help="reviewer: the human declined to stamp this head (issue #551)")
    p.add_argument("--call", help="the human's call that said post nothing on these threads (issue #276)")
    common(p, as_=False)
    p.set_defaults(fn=cmd_ack)
    p = sub.add_parser("check-ack")
    p.add_argument("key")
    p.add_argument("file")
    p.add_argument("checks", nargs="+")
    p.add_argument("--call", help="the human's call that said leave these checks red (issue #350)")
    common(p, as_=False)
    p.set_defaults(fn=cmd_check_ack)
    p = sub.add_parser("wake")
    p.add_argument("key")
    p.add_argument("--why", default="")
    p.set_defaults(fn=cmd_wake)
    p = sub.add_parser("rebind")
    p.add_argument("key")
    p.add_argument("host", choices=SNAPSHOT_HOSTS)
    p.add_argument("--host-name", required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--config")
    p.set_defaults(fn=cmd_rebind)
    p = sub.add_parser("snapshot")
    p.add_argument("host")
    p.add_argument("key")
    p.add_argument("--me")
    p.add_argument("--config", help="watch.json (or a bare prSweep block): the host entry (bitbucket, gitlab, ado) or "
                   "the per-owner github account mapping (default $FLEET_STATE/watch.json)")
    p.add_argument("--host-name", help="which prSweep host entry, by name")
    common(p, as_=False)
    p.set_defaults(fn=cmd_snapshot)
    p = sub.add_parser("discover")
    p.add_argument("--config", help="watch.json or a bare prSweep block (default $FLEET_STATE/watch.json)")
    p.add_argument("--out", help="write the snapshots here (default $FLEET_STATE/pr-sweep/sweep-<utc>.jsonl)")
    p.add_argument("--json", action="store_true")
    common(p, as_=False)
    p.set_defaults(fn=cmd_discover)
    p = sub.add_parser("find-new", help="report PRs that wait on us and have no lane (the 1.x timer runs it)")
    p.set_defaults(fn=cmd_find_new)
    p = sub.add_parser("babysit")
    p.add_argument("file", nargs="?", default="-")
    common(p, as_=False)
    p.set_defaults(fn=cmd_babysit)
    p = sub.add_parser("migrate")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(fn=cmd_migrate)
    p = sub.add_parser("lane-state")
    p.add_argument("lane")
    p.set_defaults(fn=cmd_lane_state)
    if argv[:1] == ["repos"]:  # issue #354: the allowlist and its suggestion (lib/fleet_pr_repos.py)
        return _repos().main(argv[1:])
    import fleet_pr_poller
    fleet_pr_poller.add_commands(sub.add_parser("poll", help="check tracked pull requests and wake their owners"))
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
