"""fleet auth claude-login (#77): sign the Claude CLI back in to the Claude subscription with no human step, and never as
the wrong account.

  fleet auth claude-login [--expect-account EMAIL [--expect-org UUID]] [--reauth-wait SECS] [--ask A<n>]
                          [--json]
        AUTH or the human only, and only inside the begin/end sign-in slot. A freeze, an end of this sign-in or a
        slot past FLEET_AUTH_SLOT_SECS stops it at any step before the code is typed, and so does SIGTERM or SIGHUP.
        1. The expected account is fixed BEFORE anything starts. It is --expect-account (the caller picks it, for
           example the account a subscription switcher made active), else the Claude config's current
           oauthAccount.emailAddress. The expected organization is --expect-org, else the config's current
           oauthAccount.organizationUuid when the expected email is the config's own account. With no expected email,
           or no expected organization, the login is refused: there is no "any account" mode.
        2. `claude auth login --claudeai` runs on a pty the kit holds, with ANTHROPIC_API_KEY (and friends) removed and
           BROWSER set to a no-op, so the CLI prints its authorize URL instead of opening a browser. The URL's host must
           be on the allowlist (claude.ai, claude.com, *.claude.com, *.anthropic.com; FLEET_AUTH_CLAUDE_HOSTS overrides).
           The URL is handed to the browser step in its env, never in argv, and is never logged.
        3. Browser step `whoami`: opens the URL in the signed-in browser and reports the page's "Logged in as" text.
           The kit parses it (parse_logged_in) and compares it, masked (first 3 characters and the domain), with the
           expected email; a whole address on the page must be the whole expected one. On a mismatch or
           anything unreadable it aborts before Authorize is ever clicked.
        4. Browser step `authorize`: clicks Authorize with a trusted click and writes the callback code into the
           0600 file named by FLEET_AUTH_CODE_FILE. The kit reads it, types it plus CR into the CLI's pty, and wipes
           and removes the file. The code never reaches stdout, argv or the auth log.
           Right before the click the step reads the page again: it must still be the approval page of an allowed host,
           for this same request (client_id, state, code_challenge), show the same account, and have one single approve
           button.
        3b. Claude can answer the URL with its own sign-in page (claude.ai/login with a reauth key) although the
           browser is signed in. Browser step `signin` then signs in there by itself through the browser's account
           picker (#901): it picks an account only when the whole expected email is in the picker exactly once, else the
           login ends with nothing picked. When it can't do it at all (no button, no picker), the login prints REAUTH
           NEEDED with the tab id and waits --reauth-wait seconds (default 480, at most 600, less when the slot has less
           left) while AUTH signs in again in that tab. Either way it goes back to step 3's account check. Run it in the
           background, so the line can be read while it waits. The step's own try (up to 2 minutes) comes on top.
           --reauth-wait 0 does neither and fails at once.
        5. After the CLI exits, the Claude config is read again: its email and organization must be the expected ones,
           or the login is reported failed (exit 4) for the human to put right. The kit does not try to repair it.
           A CLI that exits non-zero, doesn't finish or ends early has its own last error line in the reason
           (last_error, #1084): secrets masked, or left out when one could remain.
        Exits: 0 signed in as the expected account; 1 refused or a step failed; 3 the browser is signed in as another
        account (nothing authorized); 4 signed in, but the account or organization changed.

Config (optional) $FLEET_STATE/auth/claude-login.json: {"driver": [argv]}; FLEET_AUTH_CLAUDE_DRIVER (a JSON argv) wins.
The default driver is bin/fleet-auth-claude-cdp (the CDP browser at CDP_BASE). Paths: FLEET_AUTH_CLAUDE (the claude
binary, or a JSON argv list), FLEET_AUTH_CLAUDE_JSON (the config, else $CLAUDE_CONFIG_DIR/.claude.json, else
~/.claude.json).

A Claude CLI on another machine (a VM, a container): set both, and name the account, since its config has none yet.
  FLEET_AUTH_CLAUDE='["orb","-m","VM","-u","USER","env","-u","ANTHROPIC_API_KEY","BROWSER=true",
                      "/home/USER/.local/bin/claude"]' \\
  FLEET_AUTH_CLAUDE_JSON=<that machine's .claude.json, at a path this machine can read> \\
  fleet auth claude-login --expect-account EMAIL --expect-org UUID
The argv must give the CLI a terminal (ssh needs -tt). Unset the API key and set BROWSER in it as above: the
environment set here does not cross to the other machine. Steps 1 to 5 are the same, the account checks included.

Browser step contract: run with no shell, stdin closed, env FLEET_AUTH_CLAUDE_URL (the authorize URL),
FLEET_AUTH_STEP_DIR (a 0700 dir it may keep its tab id in) and, for authorize, FLEET_AUTH_CODE_FILE. The last stdout
line is JSON: whoami -> {"loggedInAs": "<the page's text>"}; authorize -> {"ok": true|false, "reason"?}. Either may say
{"ok": false, "reauth": true, "tab": "<target id>"}; the kit then calls signin (env FLEET_AUTH_CLAUDE_EMAIL, the whole
expected email, never to be printed) -> {"ok": true|false, "picked"?: true, "stop"?: true, "reason"?}, where stop
ends the login and any other failure, an unknown action included, means by hand; after a signin killed at its time limit
reset (clear what it left pending, output ignored); then reauth (env FLEET_AUTH_REAUTH_WAIT), which
answers like whoami. authorize also gets FLEET_AUTH_CLAUDE_EMAIL and FLEET_AUTH_CLAUDE_ACCOUNT, the account the kit
accepted (first 3 characters @ domain), and must not click when the page shows another. Output shaped like a secret fails the step unread. Once whoami has run, every exit calls close (best effort, output ignored), so an
aborted login never leaves the consent page open.
"""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import unicodedata
import time
import urllib.parse

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:  # loaded by file path too
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_cdp_front  # noqa: E402  the idp-front records a browser step reports

A = None  # lib/fleet_auth.py, set by bind()

URL_SECS = 60
LOGIN_SECS = 120
STEP_SECS = 120
CHECK_SECS = 20  # to read the account after the step's own fresh sign-in, before asking for a hand after all
REAUTH_WAIT, REAUTH_WAIT_MAX = 480, 600  # s; cut to what the sign-in slot has left (_fresh_sign_in)
HOSTS_DEFAULT = ("claude.ai", "claude.com", ".claude.com", ".anthropic.com")
STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(\x07|\x1b\\)")
_URL = re.compile(r"https?://[^\s\"'<>]+/oauth/authorize\?[^\s\"'<>]+")
_EMAIL = re.compile(r"([A-Za-z0-9._%+*•·-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")

SAID_MAX = 160  # of the CLI's own line in a failure reason (#1084)
TAIL_MAX = 20000
DROPPED = "its last line was dropped: it could hold a secret"
_ROW = re.compile(r"\x1b\[[\d;]*[HfBEd]")  # a TUI starts another row here
_CURSOR = re.compile(r"\x1b\[\d*[CG]")  # and moves the cursor where a space would be
_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b.")
_PROMPT = re.compile(r"Paste code here[^>\r\n]*>")
_NOISE = re.compile(r"at .*[:)]\d*\)?$|\"?\w+\"?: (true|false),?$")  # a stack frame, a flag in an error dump
_ERRWORD = re.compile(r"error|fail|invalid|denied|expired|reject|forbidden|unauthori|unable|could not|cannot|refused|"
                      r"timed? ?out|status( code)? \d{3}|(?-i:\bE[A-Z]{4,})", re.I)
# errnos and error codes (ERR_X, ECONNRESET, invalid_grant): why it failed, never a secret
_CONSTANT = re.compile(r"(E[A-Z]{3,}|[A-Z]+(_[A-Z0-9]+)+|[a-z]+(_[a-z]+)+)[.,:;]?$")
_KEYWORD = r"(?:token|secret|state|key|password|verifier|challenge|authorization|cookie|session)"
_MASKS = [(re.compile(p, re.I), to) for p, to in (
    (r"\b[a-z][a-z0-9+.-]*://[^\s?#@]*[?#@]\S*", "[url]"),
    (r"\?[^\s?]{4,}", "[query]"),
    (r"[&#][\w%.-]+=\S*", "[query]"),
    (r"\b(bearer|basic)\s+[^\s\"']{8,}", r"\1 [hidden]"),
    (r"\b(?:sk|gh[pousr]|xox[abposr])[-_][^\s\"']{6,}", "[hidden]"),
    (r"\b(" + _KEYWORD + r"\s+)(?=[^\s\"']*\d)(?=[^\s\"']*[a-z])[^\s\"']{8,}", r"\1[hidden]"),
)]
_VALUE = re.compile(r"(" + _KEYWORD + r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;{}\[\]]{6,})", re.I)
_RUN = re.compile(r"[A-Za-z0-9_+=~%-]{16,}")
_SLASHED = re.compile(r"(?<![\w.:/-])[A-Za-z0-9+=]+(/[A-Za-z0-9+=]+)+(?![\w.-])")


def _opaque(m):
    """A long run that reads like a token or an id, not like words or an error code."""
    s = m.group(0)
    if _CONSTANT.match(s):
        return s
    mixed = len(s) >= 20 and re.search(r"[a-z]", s) and re.search(r"[A-Z]", s)
    return "[hidden]" if mixed or len(s) >= 32 or re.search(r"\d", s) else s


def _slashed(m):
    s = m.group(0)
    return "[hidden]" if len(s) >= 24 and all(re.search(c, s) for c in (r"\d", r"[a-z]", r"[A-Z]")) else s


def _plain(before, value):
    """An errno or error code, or an ordinary word of a sentence (never one in quotes)."""
    return bool(_CONSTANT.match(value) or before[-1] not in "\"'" and re.match(r"[a-z]+[.,:;]?$", value))


def _squash(text):
    return re.sub(r"[^A-Za-z0-9]", "", text).lower()


def last_error(text, code=""):
    """(line, dropped): the last error line in what `claude auth login` printed, safe to print and log, or ("", False)
    when it printed none. `code` is what was typed into it: the terminal echoes that back, and an echo is no error
    line. dropped: there was a line, but it could still hold a secret."""
    code = code or ""
    parts = sorted({p for p in [code] + code.split("#") if p}, key=len, reverse=True)
    text = _ESCAPE.sub("", _CURSOR.sub(" ", _ROW.sub("\n", text or "")))
    rubbed = 1
    while rubbed:  # a backspace takes back the character before it
        text, rubbed = re.subn(r"[^\x08\r\n]\x08", "", text)
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub(r"\\+([\"'])", r"\1", text)  # JSON inside JSON
    found = []
    for raw in re.split(r"[\r\n]+", _PROMPT.sub("\n", text)):
        line = "".join(c for c in raw.replace("\t", " ") if not unicodedata.category(c).startswith("C"))
        line = " ".join(line.split())
        bare = _squash(line)
        if not bare or _NOISE.match(line) or (code and bare in _squash(code)):  # the last: part of the echo
            continue
        if re.match(r"[*•·]{4,}[\w#-]{0,8}$", line):  # a masked echo
            continue
        for p in parts:
            line = line.replace(p, "[code]")
        rest = line.replace("[code]", "")
        if _squash(rest) and ("[code]" not in line or _ERRWORD.search(rest)):
            found.append(line)
    if not found:
        return "", False
    errors = [ln for ln in found if _ERRWORD.search(ln)]
    said = [ln for ln in found if re.match(r"\"(message|error_description)\"\s*:", ln)]  # a JSON body's own words
    line = (said or errors or found)[-1]
    squashed = _squash(line.replace("[code]", " "))
    for p in (_squash(p) for p in code.split("#")):  # a piece of the code: cut off, spaced out, punctuated, recased
        n = min(len(p), 6)
        if n >= 4 and any(p[i:i + n] in squashed for i in range(len(p) - n + 1)):
            return "", True
    # whole words with an @: no address pattern knows every shape of one
    line = " ".join("[email]" if "@" in w or "%40" in w else w for w in line.split(" "))
    for pattern, to in _MASKS:
        line = pattern.sub(to, line)
    line = _VALUE.sub(lambda m: m.group(0) if _plain(m.group(1), m.group(2)) else m.group(1) + "[hidden]", line)
    line = _SLASHED.sub(_slashed, _RUN.sub(_opaque, line))
    if A.is_secret(line):
        return "", True
    return line if len(line) <= SAID_MAX else line[:SAID_MAX - 3] + "...", False


def _with_said(note, cli, code=""):
    """`note` plus the CLI's own reason, when it printed one."""
    line, dropped = last_error(cli.said(), code)
    if line and not A.is_secret("%s; it said: %s" % (note, line)):  # A.end refuses such a note and keeps the slot
        return "%s; it said: %s" % (note, line)
    return "%s; %s" % (note, DROPPED) if line or dropped else note


def bind(mod):
    global A
    A = mod


def claude_argv():
    """The claude to sign in: FLEET_AUTH_CLAUDE, a path or a JSON argv list (a CLI on another machine), else
    `claude`."""
    raw = os.environ.get("FLEET_AUTH_CLAUDE") or "claude"
    if not raw.lstrip().startswith("["):
        return [raw]
    try:
        argv = json.loads(raw)
    except ValueError:
        argv = None
    if not (isinstance(argv, list) and argv and all(isinstance(x, str) and x for x in argv)):
        raise A.Refused("FLEET_AUTH_CLAUDE must be the claude binary or a JSON argv list of strings")
    return argv


def config_path():
    if os.environ.get("FLEET_AUTH_CLAUDE_JSON"):
        return os.environ["FLEET_AUTH_CLAUDE_JSON"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json")
    return os.path.expanduser("~/.claude.json")


def driver():
    raw = os.environ.get("FLEET_AUTH_CLAUDE_DRIVER")
    if raw:
        try:
            d = json.loads(raw)
        except ValueError:
            raise A.Refused("FLEET_AUTH_CLAUDE_DRIVER must be a JSON argv list")
    else:
        d = (A._read_json(os.path.join(A.auth_dir(), "claude-login.json")) or {}).get("driver")
    if not d:
        d = [os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "fleet-auth-claude-cdp")]
    if not (isinstance(d, list) and all(isinstance(x, str) for x in d)):
        raise A.Refused("the claude-login driver must be an argv list of strings")
    return [os.path.expanduser(x) for x in d]


def mask(email):
    """first 3 characters and the domain: abc***@example.com. Never more of an address goes in a log row."""
    local, _, dom = str(email or "").partition("@")
    return "%s***@%s" % (local[:3], dom) if dom else "(none)"


def account():
    """(email, orgUuid) from the Claude config, or ("", "")."""
    try:
        with open(config_path()) as f:
            a = (json.load(f) or {}).get("oauthAccount") or {}
    except (OSError, ValueError, AttributeError):
        return "", ""
    return str(a.get("emailAddress") or ""), str(a.get("organizationUuid") or "")


def parse_logged_in(text):
    """The account a consent page says it is signed in as: (first 3 characters, domain), lower case, or None.
    Reads the email after "Logged in as" (or "Signed in as"), full or masked (abc***@x.com, a•••@x.com). The first 3
    characters must be real characters: a mask that hides any of them reads as None, so it never matches."""
    e = _address(text)
    if not e:
        return None
    head = e.group(1)[:3]
    if len(head) < 3 or re.search(r"[*•·]", head):
        return None
    return head.lower(), e.group(2).lower().rstrip(".")


def _address(text):
    """The match of the address (local part, domain) right after "Logged in as", or None."""
    t = " ".join(str(text or "").split())
    m = re.search(r"(?:logged|signed) in as\s*:?\s*(.{0,120})", t, re.I)
    if not m:
        return None
    e = _EMAIL.search(m.group(1))
    if not e:
        return None
    before = m.group(1)[:e.start()]  # a masked or accented first part, or other words, is not this account
    if re.search(r"[^\s<(\[\"']$|\w'$", before) or re.search(r"\w\w[.?!] ", before):
        return None
    return e


def other_full_address(text, email):
    """True when the page shows a whole address, with nothing masked, and it is not `email`: the first 3 characters
    and the domain can be the same for two accounts."""
    e = _address(text)
    if not e or re.search(r"[*•·…]|\.\.", e.group(1)):
        return False
    return ("%s@%s" % e.groups()).lower().rstrip(".") != email.lower()


def matches(page, email):
    """True only when the page's account has the expected first 3 characters and domain."""
    local, _, dom = email.partition("@")
    return bool(page) and len(local) >= 3 and page == (local[:3].lower(), dom.lower())


def url_ok(url):
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    allow = [h.strip().lower() for h in (os.environ.get("FLEET_AUTH_CLAUDE_HOSTS") or "").split(",") if h.strip()] \
        or list(HOSTS_DEFAULT)
    if u.scheme == "http" and host in ("127.0.0.1", "localhost") and host in allow:  # a fixture page, named outright
        return True
    return u.scheme == "https" and any(host == h or (h.startswith(".") and host.endswith(h)) for h in allow)


def _log(event, **kw):
    with A._Locked():
        row = {"id": A._next_id(A.read_log()), "at": A.now_iso(), "event": event, "by": A.me(), "for": A.me(),
               "what": "claude subscription login"}
        for k, v in kw.items():
            if v not in (None, ""):
                try:
                    row[k] = A._clean(k, v) if isinstance(v, str) else v
                except A.Refused:
                    row[k] = "[withheld: looked like a secret]"
        A._append(row)
    return row


class _Stopped(BaseException):
    """SIGTERM or SIGHUP: raised so the finally of login() cleans up and the running step is killed."""


def _catch_signals():
    def stop(num, frame):
        raise _Stopped(signal.Signals(num).name)
    old = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            if signal.getsignal(sig) != signal.SIG_IGN:  # nohup stays nohup
                old[sig] = signal.signal(sig, stop)
        except ValueError:  # not the main thread
            pass
    return old


def _held(sign_in, cli):
    """Why this login must not go on ("" when it may): the slot is the human's and DECIDE's way to stop a sign-in."""
    if A.read_freeze():
        return "sign-ins were frozen"
    slot = A.read_slot() or {}
    if slot.get("id") != sign_in:
        return "this sign-in was ended or its slot was taken over"
    if A._age(slot.get("at")) > A.slot_secs():
        return "this sign-in held its slot longer than %ds" % A.slot_secs()
    cli.drain()
    return "claude auth login ended early" if cli.done() else ""


def _step(argv, action, env_extra, secs=STEP_SECS, stop=None):
    """Run one browser step. stop(): asked before it starts and every second; a reason it returns kills the step."""
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
    env.update(env_extra, FLEET_AUTH_STEP_ACTION=action)
    _step.lines = []
    end, why = time.time() + secs, stop() if stop else ""
    if why:
        return {"ok": False, "reason": why, "stopped": True}
    try:
        p = subprocess.Popen(argv + [action], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, universal_newlines=True)
    except OSError as ex:
        return {"ok": False, "reason": "%s could not run (%s)" % (action, ex.strerror or type(ex).__name__)}
    try:
        while True:
            try:
                stdout, stderr = p.communicate(timeout=max(0.01, min(1.0, end - time.time())))
                break
            except subprocess.TimeoutExpired:
                why = stop() if stop else ""
                if why:
                    return {"ok": False, "reason": why, "stopped": True}
                if time.time() >= end:
                    return {"ok": False, "timed_out": True,
                            "reason": "%s timed out after %ds" % (action, secs)}
    finally:  # a stop, a timeout or a signal: the step never outlives this call
        if p.returncode is None:
            p.kill()
            p.wait()
        for f in (p.stdout, p.stderr):
            f.close()
    lines = [ln for ln in ((stdout or "") + "\n" + (stderr or "")).splitlines() if ln.strip()]
    _step.lines = lines  # kept in memory only, so the caller can check the code never showed up in them
    if any(A.is_secret(ln) for ln in lines):
        return {"ok": False, "reason": "%s output looked like a secret; discarded unread" % action}
    out = [ln for ln in (stdout or "").splitlines() if ln.strip()]
    try:
        res = json.loads(out[-1]) if out else None
    except ValueError:
        res = None
    if not isinstance(res, dict):
        return {"ok": False, "reason": "%s exit %d with no JSON result line" % (action, p.returncode)}
    email = env_extra.get("FLEET_AUTH_CLAUDE_EMAIL")
    if email and res.get("reason"):  # a custom step's own words
        res["reason"] = re.sub(re.escape(email), lambda _: mask(email), str(res["reason"]), flags=re.I)
    res["ok"] = bool(res.get("ok", action in ("whoami", "reauth"))) and p.returncode == 0
    return res


class _Login:
    """`claude auth login --claudeai` on a pty the kit owns. Its output is read, never echoed."""

    def __init__(self, argv=None, env_extra=None):
        argv = argv or claude_argv() + ["auth", "login", "--claudeai"]
        env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
        env["BROWSER"] = "/usr/bin/true" if os.path.exists("/usr/bin/true") else "true"
        env["COLUMNS"], env["LINES"] = "4000", "50"  # one long line: the URL never wraps
        env.update(env_extra or {})
        self.buf = ""
        self.tail, self.cut = "", False  # what it printed since mark(), for the reason of a failure
        # The kit keeps the CLI's end of the pty open too. Without that, macOS throws away what the CLI printed right
        # before it ended, the reason of a failure, when nobody reads it within a second.
        self.fd, self.theirs = pty.openpty()
        self.pid = os.fork()
        if self.pid == 0:  # child
            try:
                os.setsid()
                fcntl.ioctl(self.theirs, termios.TIOCSCTTY, 0)
                for n in (0, 1, 2):
                    os.dup2(self.theirs, n)
                if self.theirs < 3:  # started without a stdin and stdout: dup2 onto itself leaves it to close at the exec
                    os.set_inheritable(self.theirs, True)
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))
        except OSError:
            pass

    def read(self, secs):
        end = time.time() + secs
        while time.time() < end:
            r, _, _ = select.select([self.fd], [], [], min(0.5, max(0.0, end - time.time())))
            if not r:
                if self.done():
                    return False
                continue
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                return False
            if not chunk:
                return False
            self._take(chunk)
            return True
        return True

    def _take(self, chunk):
        text = chunk.decode("utf-8", "replace")
        self.buf = (self.buf + _ANSI.sub("", text))[-200000:]
        self.cut = self.cut or len(self.tail) + len(text) > TAIL_MAX
        self.tail = (self.tail + text)[-TAIL_MAX:]

    def mark(self, partial=False):
        """Forget what was printed so far. partial: the line being printed goes too."""
        self.tail, self.cut = "", partial

    def drain(self, quiet=0.0):
        """Read what is waiting on the pty, until nothing comes for `quiet` seconds (a second at most). On macOS a CLI
        that prints and exits does not end until its output is read."""
        end = time.time() + 1
        while time.time() < end and select.select([self.fd], [], [], quiet)[0]:
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._take(chunk)

    def said(self):
        """Everything printed since mark()."""
        self.drain(0.1)
        # a cut tail starts mid-line, where a mask may no longer see what the line began with
        return re.sub(r"^[^\r\n]*", "", self.tail) if self.cut else self.tail

    def url(self, secs):
        end = time.time() + secs
        while time.time() < end:
            m = _URL.search(self.buf.replace("\r", "").replace("\n", " "))
            if m:
                return m.group(0)
            if not self.read(end - time.time()) and not _URL.search(self.buf):
                return ""
        return ""

    def send(self, text):
        os.write(self.fd, text.encode())

    def done(self):
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid:
            self.status = status
            return True
        return False

    def wait(self, secs):
        end = time.time() + secs
        while time.time() < end and not self.done():
            self.read(0.5)
        if not self.done():
            return None
        st = getattr(self, "status", 0)
        return os.waitstatus_to_exitcode(st) if hasattr(os, "waitstatus_to_exitcode") else st >> 8

    def kill(self):
        try:
            os.close(self.theirs)  # first: with it open, a CLI with unread output never ends on macOS
        except OSError:
            pass
        if not self.done():
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.pid, sig)
                except OSError:
                    try:
                        os.kill(self.pid, sig)
                    except OSError:
                        pass
                time.sleep(0.3)
                if self.done():
                    break
        try:
            os.close(self.fd)
        except OSError:
            pass


def _wipe(path):
    try:
        n = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.write(b"\0" * n)
            f.flush()
            os.fsync(f.fileno())
        os.unlink(path)
    except OSError:
        pass


def expected(expect_account="", expect_org=""):
    """(email, org) the login must end as; raises Refused when either can't be fixed before the login starts."""
    cur_email, cur_org = account()
    email = (expect_account or "").strip() or cur_email
    if not email:
        raise A.Refused("no --expect-account and %s has no oauthAccount emailAddress to check the login against; "
                        "refusing (there is no 'any account' login)" % config_path())
    if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", email):
        raise A.Refused("--expect-account must be a full email address")
    org = (expect_org or "").strip()
    if not org and email.lower() == cur_email.lower():
        org = cur_org
    if not org:
        raise A.Refused("no expected organization for %s: pass --expect-org (the config has %s); refusing"
                        % (mask(email), "no organizationUuid" if email.lower() == cur_email.lower()
                           else "another account"))
    return email, org


def _fresh_sign_in(argv, w, env, wait, email, sign_in, stop):
    """Claude sent the tab to its own sign-in page: the step signs in there as `email` (#901). When it can't, say so
    and wait while AUTH does. Returns the step's result, read like whoami's, so the caller checks the account again
    from scratch."""
    if not wait:
        return {"ok": False, "reason": w.get("reason")}
    why = stop()
    if why:
        return {"ok": False, "reason": why, "stopped": True}

    def left(most):  # what the slot has left, less authorize and the CLI; a slot gone this instant has minus infinity
        n = A.slot_secs() - A._age((A.read_slot() or {}).get("at")) - STEP_SECS - LOGIN_SECS
        return int(min(most, n)) if n >= 1 else 0
    none_left = {"ok": False, "reason": "%s; the sign-in slot has no time left to wait for it" % w.get("reason")}
    secs = left(STEP_SECS)
    if not secs:
        return none_left
    s = _step(argv, "signin", dict(env, FLEET_AUTH_CLAUDE_EMAIL=email), secs=secs, stop=stop)
    if s.get("stopped") or s.get("stop") is True:
        return s
    if s.get("ok"):
        _log("claude-login", step="signin", result="signed-in", sign_in=sign_in,
             note="did Claude's fresh sign-in as %s through the browser's account picker" % mask(email)
             if s.get("picked") else "the fresh sign-in was done in the tab before the step pressed anything")
        secs = left(min(wait, CHECK_SECS))
        s = _step(argv, "reauth", dict(env, FLEET_AUTH_REAUTH_WAIT=str(secs)), secs=secs + 20, stop=stop) if secs \
            else none_left
        if s.get("ok") or s.get("stopped"):
            return s
    elif s.get("timed_out"):  # killed, so it could not clear a picker it had open; before anyone is told to sign in
        _step(argv, "reset", env, secs=20, stop=stop)
    wait = left(wait)
    if not wait:
        return none_left
    want, hand = mask(email), str(s.get("reason") or "failed")
    tab = w.get("tab") if re.fullmatch(r"[0-9A-Fa-f]{16,64}", str(w.get("tab") or "")) else "?"
    _log("claude-login", step="reauth", result="reauth-needed", sign_in=sign_in,
         note="Claude asks for a fresh sign-in before its approval page; waiting up to %ds in the same tab. Not done by "
              "itself: %s" % (wait, hand))
    print("REAUTH NEEDED: Claude asks for a fresh sign-in before its approval page. Sign in as %s in tab %s, the one "
          "this login opened, inside this sign-in (%s); waiting up to %ds. Leave Authorize alone: this login checks the "
          "account again and clicks it. It could not sign in by itself: %s."
          % (want, tab, sign_in, wait, hand), file=sys.stderr, flush=True)
    return _step(argv, "reauth", dict(env, FLEET_AUTH_REAUTH_WAIT=str(wait)), secs=wait + 20, stop=stop)


def login(ask_id="", expect_account="", expect_org="", reauth_wait=REAUTH_WAIT):
    """Returns (rc, summary dict). Every exit path removes the code file and the step dir and ends the CLI."""
    if not 0 <= reauth_wait <= REAUTH_WAIT_MAX:
        raise A.Refused("--reauth-wait is 0 to %d seconds" % REAUTH_WAIT_MAX)
    A._guard_signin("run a claude subscription login")
    email, org = expected(expect_account, expect_org)
    argv = driver()
    claude_argv()  # a malformed one is refused before anything starts
    want = mask(email)
    row, _, _ = A.begin("claude subscription login as %s" % want, ask_id=ask_id, flow="session")
    sdir = tempfile.mkdtemp(prefix="fleet-claude-login.")
    os.chmod(sdir, 0o700)
    code_file = os.path.join(sdir, "code")
    cli = None
    opened = False
    result, note, rc = "failed", "", 1
    typed = False
    code = None
    wrong = False  # another account was read: DECIDE hears of it (#1194)

    def ended(note):
        return _with_said(note, cli) if "claude auth login ended early" in note else note
    caught = _catch_signals()
    try:
        cli = _Login()

        def stop():
            return _held(row["id"], cli)
        url = cli.url(URL_SECS)
        if not url:
            note = _with_said("claude auth login printed no authorize URL within %ds" % URL_SECS, cli)
            return 1, {"result": "failed", "reason": note}
        if not url_ok(url):
            note = "the authorize URL's host %s is not on the allowlist" % (urllib.parse.urlsplit(url).hostname or "?")
            return 1, {"result": "failed", "reason": note}
        cli.mark(partial=True)  # the URL, any of it still to come and what was before are no reason for a failure
        env = {"FLEET_AUTH_CLAUDE_URL": url, "FLEET_AUTH_STEP_DIR": sdir}
        opened = True
        w = _step(argv, "whoami", env, stop=stop)
        for f in fleet_cdp_front.clean_records(w):  # a login page fronted because it drew nothing while hidden
            _log("idp-front", step="whoami", sign_in=row["id"], **f)
        fd = os.open(code_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        fresh = False  # one fresh sign-in per login
        while True:
            if not w.get("ok") and w.get("reauth") is True:
                w = {"ok": False, "reason": "Claude asked for a second fresh sign-in"} if fresh else \
                    _fresh_sign_in(argv, w, env, reauth_wait, email, row["id"], stop)
                fresh = True
                if not w.get("ok") and not w.get("stopped"):
                    note = ended("reauth: %s; nothing authorized" % (w.get("reason") or "failed"))
                    return 1, {"result": "failed", "reason": note}
            if w.get("stopped"):
                note = ended("%s; nothing authorized" % w.get("reason"))
                return 1, {"result": "failed", "reason": note}
            page = parse_logged_in(w.get("loggedInAs")) if w.get("ok") else None
            longer = matches(page, email) and other_full_address(w.get("loggedInAs"), email)
            if longer or not matches(page, email):
                note = "browser is signed in as another account that starts like %s; nothing authorized" % want \
                    if longer else "browser is signed in as %s***@%s, expected %s; nothing authorized" % (page + (want,)) if page \
                    else "no account confirmed, expected %s; nothing authorized: %s" % (
                        want, w.get("reason") or "no readable 'Logged in as'")
                _log("claude-login", step="whoami", result="mismatch", note=note, sign_in=row["id"])
                # no account read (or one masked with dots) is a failed step; a whole other address too short to parse
                # is still another account
                shown = _address(w.get("loggedInAs")) if page else None
                dots = shown and re.search(r"\.\.|…", shown.group(1))
                masked = bool(dots) and dots.start() < 3  # a mask further on leaves the account readable
                rc, wrong = 3, (bool(page) and not masked) or other_full_address(w.get("loggedInAs"), email)
                return 3, {"result": "mismatch", "reason": note}
            a = _step(argv, "authorize", dict(env, FLEET_AUTH_CODE_FILE=code_file,
                                              FLEET_AUTH_CLAUDE_ACCOUNT="%s@%s" % page,
                                              FLEET_AUTH_CLAUDE_EMAIL=email), stop=stop)
            if a.get("ok") or a.get("reauth") is not True:
                break
            w = a
        if not a.get("ok"):
            note = ended("authorize: %s" % (a.get("reason") or "failed"))
            return 1, {"result": "failed", "reason": note}
        with open(code_file) as f:
            code = f.read().strip()
        _wipe(code_file)
        if not code or "\n" in code or len(code) > 4096:
            note = "authorize wrote no usable code"
            return 1, {"result": "failed", "reason": note}
        if any(code in ln or code.split("#")[0] in ln for ln in getattr(_step, "lines", [])):
            code = None
            note = "authorize output looked like a secret (it held the code); discarded unread"
            return 1, {"result": "failed", "reason": note}
        cli.read(1)
        why = stop()
        try:
            if not why:
                typed = True
                cli.mark()
                cli.send(code + "\r")
        except OSError:
            why = "claude auth login ended early"
        if why:
            note = ended("%s; the code was not used" % why)
            return 1, {"result": "failed", "reason": note}
        ex = cli.wait(LOGIN_SECS)
        if ex is None:
            note = _with_said("claude auth login did not finish within %ds after the code" % LOGIN_SECS, cli, code)
            return 1, {"result": "failed", "reason": note}
        if ex != 0:
            note = _with_said("claude auth login exited %d" % ex, cli, code)
            return 1, {"result": "failed", "reason": note}
        email2, org2 = account()
        if email2.lower() != email.lower() or org2 != org:
            note = "signed in, but as %s in %s organization; expected %s in the expected one. Put it right by hand" % (
                mask(email2), "the expected" if org2 == org else "another", want)
            _log("claude-login", step="verify", result="account-changed", note=note, sign_in=row["id"])
            rc, wrong = 4, bool(email2)  # a config that can't be read names no account
            return 4, {"result": "account-changed", "reason": note}
        result, rc = "ok", 0
        note = "signed in as %s, organization as expected" % want
        _log("claude-login", step="verify", result="ok", note=note, sign_in=row["id"])
        return 0, {"result": "ok", "account": want}
    except _Stopped as ex:
        note = "stopped by %s; %s" % (ex, "the code was already typed, check claude auth status" if typed
                                      else "the code was not used")
        return 1, {"result": "failed", "reason": note}
    finally:
        for sig in caught:
            signal.signal(sig, signal.SIG_IGN)  # nothing cuts the cleanup short
        if opened:
            try:
                _step(argv, "close", {"FLEET_AUTH_STEP_DIR": sdir})
            except Exception:  # best effort: the login result stands either way
                pass
        if cli is not None:
            cli.kill()
        _wipe(code_file)
        shutil.rmtree(sdir, ignore_errors=True)
        if rc not in (0, 3, 4):
            _log("claude-login", step="login", result="failed", note=note, sign_in=row["id"])
        try:
            # verify above already checked the account (#714)
            A.end(row["id"], "ok" if rc == 0 else "failed", note=note,
                  verified={"identity": email, "identityMatch": "match", "site": "claude"} if rc == 0 else None)
        except A.Refused:  # someone ended it already: the result above still stands
            pass
        if wrong:
            A.tell_desk_wrong_account(row["id"], "claude", row["for"], row.get("ask"), changed=rc == 4)
        for sig, was in caught.items():
            signal.signal(sig, was)
