#!/usr/bin/env python3
"""The PR ledger (issue #213): which lane session opened (or linked) each PR, kept on this box only.

    fleet who-opened <pr-url | owner/repo#N | host/owner/repo#N> [--json]
    fleet pr-ledger hook                       Claude Code PostToolUse Bash hook body (stdin: the hook JSON)
    fleet pr-ledger shim <stdout-file>         the lane gh shim's recorder (lib/pr-shim/gh), silent
    fleet pr-ledger record <pr-url> [--lane NAME] [--cli C] [--session ID] [--transcript PATH]
    fleet pr-ledger backfill [--projects DIR] [--budget SECS] [--json]
    fleet pr-ledger tick                       the daily backfill `fleet tick` runs (prints a line only on news)
    fleet pr-ledger path | ls [--json]

The ledger is $FLEET_STATE/pr-ledger.jsonl (mode 0600), one JSON row per (PR, session, source), where
hook and shim count as one source and a backfill adds nothing to a PR the hook or shim already gave that session:
    {"at", "host", "repo", "number", "url", "lane", "cli", "session_id", "transcript", "source"}
It is private and local: nothing here pushes it, and it never goes into a repo. Rows let a PR be traced to the agent
session and transcript behind it without writing a session id into any public commit or PR text.

Sources, strongest first:
  shim      a lane's `gh pr create` (or `glab mr create`) exited 0 and printed the PR URL
            (issue #232): every lane's wrapper puts lib/pr-shim first on PATH, and that gh runs the next gh on PATH
            (a user's own gh wrapper included) with stdout, stderr and the exit code passed through. The lane is
            FLEET_NAME, the CLI and session id its roster entry; in a claude lane the session id is the one Claude gives
            its commands (CLAUDE_CODE_SESSION_ID). The shim runs until gh ends, so it also records a command that Claude
            moved to the background, whatever became of the turn or the session meanwhile (issue #1094).
  hook      a claude lane's create printed the PR URL and the shim did not run (gh called by its full path, say):
            roles/<role>.claude.json, PostToolUse matcher Bash; session id and transcript path come from the hook JSON,
            the lane from FLEET_NAME. For a command moved to the background it runs too early and finds no URL.
  manual    `fleet pr-ledger record URL`: by hand, for a PR the hook or shim missed; the lane is FLEET_NAME (or --lane)
            and the session id comes from the roster (or --session)
  backfill  Claude Code's own transcript records, {"type":"pr-link","sessionId","prNumber","prUrl","prRepository",
            "timestamp"} in <projects>/<project>/<sessionId>.jsonl. Claude Code writes one whenever a session links a PR,
            which is usually the session that opened it but not always (a review session can link it too), so a backfill
            row says "linked", and who-opened ranks hook and manual rows first, then the earliest link.
            A create that ran in the background, moved there or started there, has no pr-link record: its PR URL is
            taken from the command's output file (issue #1094). A subagent's transcript is read for these too.

Backfill is incremental: $FLEET_STATE/pr-ledger-scan.json keeps a byte offset per transcript file, only complete
lines are read, a line is parsed only when its raw bytes hold "type":"pr-link", "pr create", or the result of a create
that is waited for, and a run stops at its time budget (the next run continues). "wait" in there holds a file's
background creates that have not ended, for WAIT_DAYS at most. A file that shrank is read again from the start. The lane of a backfill row is the roster
entry ($FLEET_STATE/roster.json, then archive/roster-*.json) with that session id, else empty.

Projects dir: --projects, else FLEET_CLAUDE_PROJECTS, else $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects.
Tick: at most once per FLEET_PR_LEDGER_EVERY seconds (default 86400) after the last complete scan, budget
FLEET_PR_LEDGER_BUDGET seconds (default 20); FLEET_PR_LEDGER=off turns it off. Clock: FLEET_NOW (epoch seconds).
"""
import calendar
import fcntl
import glob
import json
import os
import re
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PR_LINK = b'"type":"pr-link"'
# github style owner/repo/pull/N, gitlab group/sub/repo/-/merge_requests/N, bitbucket owner/repo/pull-requests/N
URL_RE = re.compile(r"https?://([A-Za-z0-9.-]+(?::\d+)?)/((?:[\w.-]+/)+?[\w.-]+?)(?:/-)?/(?:pull|pulls|merge_requests|pull-requests)/(\d{1,15})(?!\d)")
REF_RE = re.compile(r"^(?:([A-Za-z0-9.-]+\.[A-Za-z]{2,})/)?([\w.-]+(?:/[\w.-]+)+)#(\d+)$")
EXISTS_RE = re.compile(r"already exists:\s*" + URL_RE.pattern)  # gh's words for a create that failed: the older PR
_REPO = r"(?:[\s\\]+(?:-R|--repo)[\s\\=]*[^\s;&|]+)?"
CREATE_RE = re.compile(r"\b(?:gh%s[\s\\]+pr|glab%s[\s\\]+mr)%s[\s\\]+(?:create|new)\b" % (_REPO, _REPO, _REPO))
RAW_CREATE_RE = re.compile(rb"[pm]r[ \\nt]+(?:-(?:R|-repo).{1,120}?)?(?:create|new)\b")  # the same in a raw JSON line, roughly
# The shell text a backfill reads (tracked). It is a list of what is known, not of what is dangerous: a character or a
# form that is not here (a comment, a loop, $'..', a backslash, a heredoc of its own) means the command is not read.
GAP_RE = re.compile(r"(?:[ \t]|\\\n)+")
OP_RE = re.compile(r"&&|\|(?![|&])|;(?!;)|\n")
REDIRECT_RE = re.compile(r"2>&1(?![\w&])|2>/dev/null(?![\w./-])")
WORD_RE = re.compile(r"""(?:[\w./:=@%+,~-]+|'[^']*'|"(?:[^"\\`$]|\\.|\$[A-Za-z_]\w*|\$\{\w+\})*"|\$[A-Za-z_]\w*"""
                     r"""|\$\(gh[ ]auth[ ]token(?:[ ][\w.-]+)*\)"""
                     r"""|"\$\(cat[ ]<<[ ]?(['"]?)(?P<tag>\w+)\1\n(?:(?!(?P=tag)\n)[^\n]*\n)*(?P=tag)\n[ \t]*\)")+""", re.S | re.A)
OPEN_HEREDOC_RE = re.compile(r"<<[ ]?\w")  # without quotes on its marker the shell runs what is in it
# a variable that changes only who runs the create and where, never what git, gh or the shell print
ASSIGN_RE = re.compile(r"(?:(?:GH|GITHUB|GITLAB|GLAB)_(?:TOKEN|REPO|HOST)|GH_CONFIG_DIR|GH_PROMPT_DISABLED)=.*", re.S)
NOT_OPENED_RE = re.compile(r"--(?:dry-run|web|help)\b.*|-[A-Za-z]*[wh].*", re.S)  # create opens nothing, or only a browser
EXIT_RE = re.compile(r"\[exited with code (\d+)\]\s*\Z")  # how Claude Code ends a background command's output file
WAIT_DAYS = 7  # how long a backfill keeps looking at a background create that has not ended
OPENED = ("hook", "shim")
RANK = {"hook": 0, "shim": 0, "manual": 1, "backfill": 2}


# ---- paths and small helpers -----------------------------------------------------------------------------------

def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def ledger_path():
    return os.path.join(state_dir(), "pr-ledger.jsonl")


def cursor_path():
    return os.path.join(state_dir(), "pr-ledger-scan.json")


def projects_dir(arg=None):
    if arg:
        return arg
    if os.environ.get("FLEET_CLAUDE_PROJECTS"):
        return os.environ["FLEET_CLAUDE_PROJECTS"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects")
    return os.path.expanduser("~/.claude/projects")


def now():
    return float(os.environ.get("FLEET_NOW") or time.time())


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse_url(text):
    """First PR URL in text -> (host, repo, number, url) with host lowercased, else None."""
    m = URL_RE.search(text or "")
    if not m:
        return None
    return pr_tuple(m.group(1), m.group(2), m.group(3), m.group(0))


def pr_tuple(host, repo, number, url=None):
    host = host.lower()
    repo = repo.strip("/")
    n = int(number)
    if not url:
        url = "https://%s/%s/pull/%d" % (host, repo, n)
    else:  # lowercase the host, drop a /files tail or query: the PR page itself
        url = re.sub(r"^(https?://)[^/]+", lambda m: m.group(1) + host, url, count=1)
    return host, repo, n, url


def all_urls(text):
    seen, out = set(), []
    for m in URL_RE.finditer(text or ""):
        t = pr_tuple(m.group(1), m.group(2), m.group(3), m.group(0))
        k = key(t[0], t[1], t[2])
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out


def created_urls(text):
    """The PR URLs in a create's output, without a PR that gh names there because it already exists."""
    text = text or ""
    old = {key(*pr_tuple(m.group(1), m.group(2), m.group(3))[:3]) for m in EXISTS_RE.finditer(text)}
    return [t for t in all_urls(text) if key(*t[:3]) not in old]


def parse_ref(ref):
    """A PR URL, owner/repo#N or host/owner/repo#N -> (host, repo, number); host defaults to github.com."""
    ref = (ref or "").strip()
    t = parse_url(ref)
    if t:
        return t[:3]
    m = REF_RE.match(ref)
    if not m:
        return None
    return (m.group(1) or "github.com").lower(), m.group(2), int(m.group(3))


def key(host, repo, number):
    return (host.lower(), repo.lower(), int(number))


# ---- ledger I/O ------------------------------------------------------------------------------------------------

class Locked:
    """Exclusive lock on $FLEET_STATE/pr-ledger.lock (blocking unless nonblock, or up to wait seconds; .ok False when
    it was held)."""

    def __init__(self, nonblock=False, wait=None):
        self.nonblock = nonblock
        self.wait = wait
        self.ok = False
        self.fd = None

    def __enter__(self):
        os.makedirs(state_dir(), exist_ok=True)
        self.fd = os.open(os.path.join(state_dir(), "pr-ledger.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        if self.wait is not None:  # poll: a backfill can hold the lock for its whole time budget
            end = time.monotonic() + self.wait
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.ok = True
                    break
                except OSError:
                    if time.monotonic() >= end:
                        break
                    time.sleep(0.1)
            return self
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if self.nonblock else 0))
            self.ok = True
        except OSError:
            self.ok = False
        return self

    def __exit__(self, *a):
        if self.fd is not None:
            os.close(self.fd)


def read_rows():
    rows = []
    try:
        with open(ledger_path()) as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("repo") and d.get("number") is not None:
                    rows.append(d)
    except OSError:
        pass
    return rows


def row_id(r, source=None):
    source = source or r.get("source") or ""
    return key(r.get("host") or "github.com", r["repo"], r["number"]) + (
        r.get("session_id") or "", "opened" if source in OPENED else source)


def append_rows(rows):
    """Append rows not already in the ledger (same PR, session and source; hook and shim are one, and a backfill row
    is not needed next to either). Caller holds the lock. Returns the count."""
    have = set(row_id(r) for r in read_rows())
    new = []
    for r in rows:
        rid = row_id(r)
        if rid in have or (r.get("source") == "backfill" and row_id(r, "shim") in have):
            continue
        have.add(rid)
        new.append(r)
    if not new:
        return 0
    p = ledger_path()
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as f:
        for r in new:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return len(new)


def make_row(t, lane, cli, session_id, transcript, source, at):
    host, repo, n, url = t
    return {"at": at, "host": host, "repo": repo, "number": n, "url": url, "lane": lane or "", "cli": cli or "",
            "session_id": session_id or "", "transcript": transcript or "", "source": source}


# ---- roster ----------------------------------------------------------------------------------------------------

def roster_entries():
    """Roster entries, live roster first then archived ones (newest archive first)."""
    st = state_dir()
    files = [os.path.join(st, "roster.json")] + sorted(glob.glob(os.path.join(st, "archive", "roster-*.json")), reverse=True)
    out = []
    for p in files:
        try:
            with open(p) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            for name, e in d.items():
                if isinstance(e, dict):
                    out.append((e.get("name") or name, e))
    return out


def lane_by_session():
    m = {}
    for name, e in roster_entries():
        sid = e.get("session_id")
        if sid and sid not in m:
            m[sid] = (name, e.get("cli") or "")
    return m


def lane_entry(name):
    for n, e in roster_entries():
        if n == name:
            return e
    return {}


# ---- hook ------------------------------------------------------------------------------------------------------

def cmd_hook(_args):
    """PostToolUse Bash hook: a `gh pr create` whose output holds a PR URL becomes a hook row. Never fails, prints nothing."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return 0
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not CREATE_RE.search(cmd):
        return 0
    resp = data.get("tool_response")
    if isinstance(resp, dict):
        out = "%s\n%s" % (resp.get("stdout") or "", resp.get("stderr") or "")
    else:
        out = resp if isinstance(resp, str) else json.dumps(resp or "")
    urls = created_urls(out)
    if not urls:
        return 0
    lane = os.environ.get("FLEET_NAME") or ""
    rows = [make_row(t, lane, "claude", data.get("session_id"), data.get("transcript_path"), "hook", iso(now()))
            for t in urls]
    with Locked():
        append_rows(rows)
    return 0


# ---- shim (every lane: lib/pr-shim/gh) ---------------------------------------------------------------------------

def cmd_shim(args):
    """The lane gh shim's recorder (issue #232). args[0] is a file holding the stdout of a `gh pr create` (or `glab mr
    create`) that exited 0 in the lane FLEET_NAME. One shim row per PR URL in it; the CLI and session id are the lane's
    roster entry at this moment (codex and opencode ids reach the roster only after the launch proof). In a claude lane
    CLAUDE_CODE_SESSION_ID, which Claude sets for each command, is the exact session and wins over the roster.
    With --last (issue #238: a terminal run's typescript, which also holds stderr, echoed typing and an editor's
    screen) only the last PR URL counts: gh prints the new PR's URL last. Never fails, prints nothing."""
    try:
        lane = os.environ.get("FLEET_NAME") or ""
        args = list(args)
        last = "--last" in args
        if last:
            args.remove("--last")
        if not lane or len(args) != 1:
            return 0
        with open(args[0], errors="replace") as f:
            text = f.read(1 << 20) if not last else f.read()[-(1 << 20):]
        if last:
            ms = list(URL_RE.finditer(text))
            urls = [pr_tuple(ms[-1].group(1), ms[-1].group(2), ms[-1].group(3), ms[-1].group(0))] if ms else []
        else:
            urls = all_urls(text)
        if not urls:
            return 0
        e = lane_entry(lane)
        cli = e.get("cli") or ""
        sid = e.get("session_id") or ""
        tr = ""
        if cli in ("", "claude"):  # no roster entry: Claude's own variable still says whose command this is
            cli = cli or ("claude" if os.environ.get("CLAUDE_CODE_SESSION_ID") else "")
            sid = os.environ.get("CLAUDE_CODE_SESSION_ID") or sid
            tr = (find_transcript(sid) if sid and cli else None) or ""
        rows = [make_row(t, lane, cli, sid, tr, "shim", iso(now())) for t in urls]
        with Locked(wait=10):
            append_rows(rows)  # a lock timeout appends anyway: O_APPEND keeps a line whole, a repeat row is harmless
    except Exception:  # bookkeeping: never reaches the caller of gh
        pass
    return 0


# ---- record (manual, any CLI) ----------------------------------------------------------------------------------

def opt(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            v = args[i + 1]
            del args[i:i + 2]
            return v
        die("%s needs a value" % name)
    return default


def die(msg, rc=2):
    print("FAIL %s" % msg, file=sys.stderr)
    sys.exit(rc)


def cmd_record(args):
    args = list(args)
    lane = opt(args, "--lane", os.environ.get("FLEET_NAME") or "")
    cli = opt(args, "--cli")
    sid = opt(args, "--session")
    tr = opt(args, "--transcript")
    if len(args) != 1:
        die("usage: fleet pr-ledger record <pr-url> [--lane NAME] [--cli C] [--session ID] [--transcript PATH]")
    t = parse_url(args[0])
    if not t:
        die("not a PR URL: %s" % args[0])
    e = lane_entry(lane) if lane else {}
    cli = cli or e.get("cli") or ""
    sid = sid or e.get("session_id") or ""
    if not tr and sid and cli == "claude":
        tr = find_transcript(sid) or ""
    r = make_row(t, lane, cli, sid, tr, "manual", iso(now()))
    with Locked():
        n = append_rows([r])
    print("recorded %s#%d lane=%s session=%s%s" % (t[1], t[2], lane or "-", sid or "-", "" if n else " (already there)"))
    return 0


# ---- backfill --------------------------------------------------------------------------------------------------

def load_cursor():
    try:
        with open(cursor_path()) as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("files", {})
            return d
    except (OSError, ValueError):
        pass
    return {"files": {}}


def save_cursor(c):
    p = cursor_path()
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(c, f)
    os.replace(tmp, p)


def transcripts(pdir):
    """Each session's transcript, and those of its subagents (<session id>/subagents/), which have no pr-link records."""
    d = glob.escape(pdir)
    return sorted(glob.glob(os.path.join(d, "*", "*.jsonl"))
                  + glob.glob(os.path.join(d, "*", "*", "subagents", "**", "*.jsonl"), recursive=True))


def main_transcript(p):
    """The session's own transcript for a file of transcripts()."""
    head, sep, _ = p.partition(os.sep + "subagents" + os.sep)
    return head + ".jsonl" if sep else p


def find_transcript(sid, pdir=None):
    hits = glob.glob(os.path.join(glob.escape(projects_dir(pdir)), "*", glob.escape(sid) + ".jsonl"))
    return sorted(hits)[0] if hits else None


def shell_steps(cmd):
    """The steps of a plain command: [(joint before it, [words], [words without quotes])], or None for any text that
    is not surely read the way a shell does."""
    text, i, steps = cmd.strip(" \t\n"), 0, [("", [], [])]
    while i < len(text):
        m = GAP_RE.match(text, i) or REDIRECT_RE.match(text, i)
        if m:
            i = m.end()
            continue
        m = OP_RE.match(text, i)
        if m:
            i = m.end()
            if steps[-1][1]:
                steps.append((m.group(0), [], []))
            elif m.group(0) != "\n":
                return None
            continue
        m = WORD_RE.match(text, i)
        # a word ends at a blank, an operator or the end
        if not m or not (m.end() == len(text) or GAP_RE.match(text, m.end()) or OP_RE.match(text, m.end())):
            return None
        i, word = m.end(), m.group(0)
        if OPEN_HEREDOC_RE.search(word) and (word.count("$(") > 1 or "`" in word):
            return None
        steps[-1][1].append(word)
        steps[-1][2].append(re.sub(r"['\"\\]", "", word))
    return steps if steps[-1][1] else None


def is_create(raw, words):
    """True for one plain `gh pr create` or `glab mr create` that does open a PR when it works."""
    n = next((n for n, w in enumerate(words) if not ASSIGN_RE.fullmatch(w)), len(words))
    raw, words = raw[n:], words[n:]
    if words[:1] == ["timeout"]:
        raw, words = raw[2:], words[2:]
    name, names = os.path.basename(words[0]) if words else "", []
    k = 1
    while k < len(words) and len(names) < 2:
        if words[k] in ("-R", "--repo"):
            k += 1
        else:
            names.append(words[k])
        k += 1
    if (name, *names) not in {(n, t, c) for n, t in (("gh", "pr"), ("glab", "mr")) for c in ("create", "new")}:
        return False
    # a variable can hold any flag; the text of a heredoc is only a text
    return not any(NOT_OPENED_RE.fullmatch(w) or ("$" in r and not r.startswith('"$(cat ')) for r, w in zip(raw, words))


def one_line(raw):
    """True for a word that can't put an address on a line of its own: no line break in it, and none written as $'\\n'."""
    return "\n" not in raw and "$'" not in raw


def builds_address(cmd):
    """True when an address in the command has a variable, a quote or a backslash inside, so that `said` can't know it."""
    for word in cmd.split():
        rest = word[word.find("://"):] if "://" in word else ""
        path = rest[:max(rest.rfind("/pull/"), rest.rfind("/merge_requests/"), 0)]
        if "$" in rest or any(c in path for c in "\"'`\\"):
            return True
    return False


def is_quiet(raw, words):
    """True for a step before the create that never prints an address on a line of its own: cd, and the assignments of
    ASSIGN_RE. An error prints the words again, with what a variable in them holds, so each is on one line."""
    sets = words[words[0] == "export":]  # `export` alone prints every variable
    return all(map(one_line, raw)) and (words[0] == "cd" or bool(sets) and all(ASSIGN_RE.fullmatch(w) for w in sets))


def tracked(cmd):
    """How to find the PR that this command's one create opened in its output (see opened_by), or "" when that is not sure.
    Before the create run only cd, assignments and git. After it, && alone goes on, so a create that failed ends the
    command; or the output goes through `tail -3` or more, last, which keeps both lines of gh's `already exists`.
    "first": nothing before the create prints an address. A git step can (a hook prints what it likes: the commit message, the
    PR this one is stacked on), and `glab mr create --fill` pushes, so after one the command's end must tell: "last" when the create is the last step, "only"
    when more steps follow, "end" when tail hides how the create ended. The gh shim knows exactly what a lane opened, so a
    missing row here is better than a wrong one."""
    if len(cmd) > 1 << 17 or builds_address(cmd):
        return ""
    steps, git = shell_steps(cmd) or [], False
    for i, (joint, raw, words) in enumerate(steps):
        if is_create(raw, words):
            rest, glab = steps[i + 1:], any(os.path.basename(w) == "glab" for w in words)
            git = git or glab
            if rest and rest[0][0] == "|":
                m = re.fullmatch(r"tail (?:-n ?|-)(\d{1,6})", " ".join(rest[0][2]))
                if len(rest) > 1 or not m or int(m.group(1)) < 3:
                    return ""
                # glab's own push is in the pipe; its error is too only with 2>&1, else the hook's address comes after it
                if glab and not re.search(r"2>&1[\s\\]*\|[\s\\]*tail\b[^|]*$", cmd):
                    return ""
                # a create that fails without a word leaves a hook's address as the last line
                return "first" if not git else "" if "2>/dev/null" in cmd or "timeout" in words else "end"
            if not all(j in ("&&", "|") for j, _, _ in rest):
                return ""
            return "first" if not git else "only" if rest else "last"
        if joint == "|" or not (words[0] == "git" or is_quiet(raw, words)):
            return ""
        git = git or words[0] == "git"
    return ""


def note_call(d, wait):
    """Keep in wait each background create that has not been looked at yet: {tool_use id: {"at", "sid", "out", "how", "said"}}.
    how is tracked()'s answer; said has the addresses in the command itself: an error or a trace can print them again. A
    create that ran in the foreground is dropped again when its result comes."""
    msg = d.get("message")
    parts = msg.get("content") if isinstance(msg, dict) else None
    for c in parts if isinstance(parts, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "tool_use" and c.get("name") == "Bash" and c.get("id") and isinstance(d.get("sessionId") or "", str):
            cmd = str((c.get("input") or {}).get("command") or "")
            how = tracked(cmd)
            if how:
                said = [key(*t[:3]) for t in all_urls(cmd)]
                wait[c["id"]] = dict({"at": d.get("timestamp") or "", "sid": d.get("sessionId") or "", "how": how}, **({"said": said} if said else {}))
        elif c.get("type") == "tool_result" and c.get("tool_use_id") in wait:
            r = d.get("toolUseResult")
            out = r.get("backgroundOutputPath") if isinstance(r, dict) else None
            if isinstance(out, str) and out:
                wait[c["tool_use_id"]].update(out=out, at=d.get("timestamp") or "")
            else:
                del wait[c["tool_use_id"]]


def output_ends(path):
    """An output file without its middle: gh prints the URL early, and Claude Code writes how the command ended last."""
    with open(path, "rb") as f:
        text = f.read(1 << 20)
        size = os.fstat(f.fileno()).st_size
        if size > len(text):
            f.seek(max(len(text), size - (1 << 16)))
            text += b"\n" + f.read(1 << 16)
    return text.decode("utf-8", "replace")


def opened_by(text, said=(), how="first"):
    """The PR a tracked create opened, from its output: an address alone on its line, which is how gh and glab print the PR
    they just opened, and not one the command itself names (said). how is tracked()'s answer:
    first: the first such line. What became of the rest does not matter: a later step failed, it was killed, or Claude was,
    and nobody wrote how it ended.
    The others need a recorded exit 0. last: the create worked, so the last address is its. only: it worked, but which
    address is its is sure only when there is one. end: tail's exit code says nothing about the create, but its address is
    then the last line, and an error's never is (created_urls leaves out the PR of `already exists`)."""
    said = {tuple(k) for k in said}
    urls = {t[3]: t for t in created_urls(text) if key(*t[:3]) not in said}
    # gh and glab indent nothing here, so an indented address is a line of a file or a diff
    lines = [x.rstrip() for x in text.split("\n")]
    if how == "first":
        return next(([urls[x]] for x in lines if x in urls), [])
    m = EXIT_RE.search(text)
    if not m or m.group(1) != "0":
        return []
    body = text[:m.start()]
    if how == "end":
        x = (body.rstrip().rsplit("\n", 1) or [""])[-1]
        return [urls[x]] if x in urls else []
    if how == "last":
        found = [t for line in body.split("\n") for t in all_urls(line)][-1:]
    else:  # output_ends leaves out the middle of an output with more bytes
        rest = {t[3]: t for t in all_urls(text) if key(*t[:3]) not in said}
        found = list(rest.values()) if len(text.encode("utf-8", "replace")) <= 1 << 20 else []
    return found if len(found) == 1 and found[0][3] in urls and found[0][3] in lines else []


def ended_calls(wait):
    """Take the creates that are through out of wait; return [(pr tuple, at, session id)] of those that opened a PR. A
    create stays in wait until its end is known (append_rows drops a repeat); one whose
    output file is gone, or without an end after WAIT_DAYS, is dropped."""
    done = []
    for i, w in list(wait.items()):
        try:
            old = now() - calendar.timegm(time.strptime(w["at"][:19], "%Y-%m-%dT%H:%M:%S")) > WAIT_DAYS * 86400
            text = ""
            if w.get("out"):
                try:
                    text = output_ends(w["out"])
                except OSError:
                    old = True
            done += [(t, w["at"], w["sid"]) for t in opened_by(text, w.get("said") or (), w.get("how"))]
        except (KeyError, TypeError, ValueError, AttributeError):  # odd times, paths or numbers: nothing to follow
            del wait[i]
            continue
        if old or EXIT_RE.search(text[-200:]) or text.rstrip().endswith("[killed]"):
            del wait[i]
    return done


def scan_file(path, off, wait):
    """Read complete lines from byte off; return (new_off, [pr-link dicts]) and note background creates in wait."""
    found = []
    with open(path, "rb") as f:
        f.seek(off)
        buf = f.read()
    end = buf.rfind(b"\n")
    if end < 0:
        return off, found
    for line in buf[:end].split(b"\n"):
        link = PR_LINK in line
        if not link and not (RAW_CREATE_RE.search(line) or (wait and b'"tool_use_id"' in line)):
            continue
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "pr-link":
            found.append(d)
        else:
            try:
                note_call(d, wait)
            except (AttributeError, TypeError):  # a record of another shape: no create to follow
                pass
    return off + end + 1, found


def backfill(pdir=None, budget=None):
    """One incremental pass under the lock. Returns {"files", "scanned", "rows", "complete"}; None when another run holds it."""
    pdir = projects_dir(pdir)
    t0 = time.monotonic()
    with Locked(nonblock=True) as lk:
        if not lk.ok:
            return None
        cur = load_cursor()
        files = transcripts(pdir)
        lanes = lane_by_session()
        earliest = {}

        def seen(t, at, sid, p):
            k = key(t[0], t[1], t[2]) + (sid,)
            if k not in earliest or (at and at < earliest[k][1]):
                earliest[k] = (t, at, sid, p)

        scanned, complete = 0, True
        for p in files:
            if budget is not None and time.monotonic() - t0 > budget:
                complete = False
                break
            try:
                st = os.stat(p)
            except OSError:
                continue
            c = cur["files"].get(p) or {}
            off, wait = c.get("off", 0), c.get("wait") or {}
            if st.st_size < off or c.get("ino") not in (None, st.st_ino):
                off, wait = 0, {}  # rewritten or replaced: read it again from the start
            if st.st_size == off and not wait:
                continue
            recs = []
            if st.st_size != off:
                try:
                    off, recs = scan_file(p, off, wait)
                except OSError:
                    continue
                scanned += 1
            sid_file = os.path.basename(p)[:-len(".jsonl")]
            for t, at, sid in ended_calls(wait):
                main = main_transcript(p)
                seen(t, at, sid or os.path.basename(main)[:-len(".jsonl")], main)
            cur["files"][p] = dict({"off": off, "ino": st.st_ino}, **({"wait": wait} if wait else {}))
            for d in recs:
                if not all(isinstance(d.get(k) or "", str) for k in ("sessionId", "prUrl", "timestamp", "prRepository")):
                    continue
                t = parse_url(d.get("prUrl") or "")
                if not t and d.get("prRepository") and d.get("prNumber") is not None:
                    try:
                        t = pr_tuple("github.com", d["prRepository"], d["prNumber"])
                    except (TypeError, ValueError, OverflowError):
                        continue
                if not t:
                    continue
                seen(t, d.get("timestamp") or "", d.get("sessionId") or sid_file, p)
        rows = []
        for t, at, sid, p in earliest.values():
            lane, cli = lanes.get(sid, ("", "claude"))
            rows.append(make_row(t, lane, cli or "claude", sid, p, "backfill", at))
        rows.sort(key=lambda r: r["at"])
        n = append_rows(rows)
        if complete:
            cur["at"] = iso(now())
        save_cursor(cur)
    return {"files": len(files), "scanned": scanned, "rows": n, "complete": complete}


def cmd_backfill(args):
    args = list(args)
    pdir = opt(args, "--projects")
    b = opt(args, "--budget")
    as_json = "--json" in args
    res = backfill(pdir, float(b) if b else None)
    if res is None:
        print("pr-ledger: another backfill holds the lock; try again", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(res))
    else:
        print("pr-ledger backfill: %d new row(s), %d of %d transcript file(s) read, %s" % (
            res["rows"], res["scanned"], res["files"], "complete" if res["complete"] else "partial (run again to continue)"))
    return 0


def cmd_tick(_args):
    """Called by `fleet tick`: one backfill a day (a partial scan continues on the next tick). Never fails."""
    try:
        if (os.environ.get("FLEET_PR_LEDGER") or "").lower() in ("off", "0", "no"):
            return 0
        every = float(os.environ.get("FLEET_PR_LEDGER_EVERY") or 86400)
        budget = float(os.environ.get("FLEET_PR_LEDGER_BUDGET") or 20)
        last = load_cursor().get("at")
        if last:
            try:
                last_t = calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                last_t = 0
            if now() - last_t < every:
                return 0
        if not os.path.isdir(projects_dir()):
            return 0
        res = backfill(None, budget)
        if res and (res["rows"] or not res["complete"]):
            print("pr-ledger: backfill +%d row(s)%s" % (res["rows"], "" if res["complete"] else ", partial (continues next tick)"))
    except Exception as e:  # bookkeeping: never breaks the tick
        print("WARN pr-ledger tick: %s" % e, file=sys.stderr)
    return 0


# ---- who-opened ------------------------------------------------------------------------------------------------

def matches(ref):
    host, repo, n = ref
    k = key(host, repo, n)
    rows = [r for r in read_rows() if key(r.get("host") or "github.com", r["repo"], r["number"]) == k]
    rows.sort(key=lambda r: (RANK.get(r.get("source"), 9), r.get("at") or ""))
    out, seen = [], set()
    for r in rows:  # one line per session: its strongest row
        s = r.get("session_id") or ("<%s>" % len(out))
        if s in seen:
            continue
        seen.add(s)
        if not r.get("transcript") and r.get("session_id") and (r.get("cli") or "claude") == "claude":
            r["transcript"] = find_transcript(r["session_id"]) or ""
        out.append(r)
    return out


def cmd_who_opened(args):
    args = list(args)
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if len(args) != 1:
        die("usage: fleet who-opened <pr-url | owner/repo#N | host/owner/repo#N> [--json]")
    ref = parse_ref(args[0])
    if not ref:
        die("not a PR reference: %s (want a PR URL or owner/repo#N)" % args[0])
    rows = matches(ref)
    if not rows and os.path.isdir(projects_dir()):
        backfill(None, float(os.environ.get("FLEET_PR_LEDGER_BUDGET") or 60))  # catch up once before saying no
        rows = matches(ref)
    if as_json:
        print(json.dumps(rows))
        return 0 if rows else 1
    name = "%s#%d" % (ref[1], ref[2])
    if not rows:
        print("%s: not in the PR ledger (%s)" % (name, ledger_path()))
        return 1
    top = rows[0]
    verb = "linked by" if top.get("source") == "backfill" else "opened by"
    print("%s  %s" % (name, top.get("url")))
    for i, r in enumerate(rows):
        head = verb if i == 0 else "also linked"
        print("%s: lane %s (%s)  session %s  [%s %s]" % (
            head, r.get("lane") or "-", r.get("cli") or "-", r.get("session_id") or "-", r.get("source"), r.get("at") or "-"))
        print("  transcript: %s" % (r.get("transcript") or "-"))
    return 0


def cmd_ls(args):
    rows = read_rows()
    if "--json" in args:
        print(json.dumps(rows))
        return 0
    for r in rows:
        print("%s  %s#%s  %s  lane=%s cli=%s session=%s" % (
            r.get("at") or "-", r["repo"], r["number"], r.get("source"), r.get("lane") or "-", r.get("cli") or "-",
            r.get("session_id") or "-"))
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    table = {"who-opened": cmd_who_opened, "hook": cmd_hook, "shim": cmd_shim, "record": cmd_record, "backfill": cmd_backfill,
             "tick": cmd_tick, "ls": cmd_ls}
    if cmd == "path":
        print(ledger_path())
        return 0
    if cmd not in table:
        die("unknown pr-ledger command: %s (who-opened|hook|shim|record|backfill|tick|ls|path)" % cmd)
    return table[cmd](rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
