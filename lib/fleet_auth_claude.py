"""fleet auth claude-login (#77): sign the Claude CLI back in to the Claude subscription with no human step, and never as
the wrong account.

  fleet auth claude-login [--expect-account EMAIL [--expect-org UUID]] [--ask A<n>] [--json]
        AUTH or the human only, and only inside the begin/end sign-in slot (a freeze stops it like any sign-in).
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
           expected email. On a mismatch or anything unreadable it aborts before Authorize is ever clicked.
        4. Browser step `authorize`: clicks Authorize with a trusted click and writes the callback code into the
           0600 file named by FLEET_AUTH_CODE_FILE. The kit reads it, types it plus CR into the CLI's pty, and wipes
           and removes the file. The code never reaches stdout, argv or the auth log.
        5. After the CLI exits, the Claude config is read again: its email and organization must be the expected ones,
           or the login is reported failed (exit 4) for the human to put right. The kit does not try to repair it.
        Exits: 0 signed in as the expected account; 1 refused or a step failed; 3 the browser is signed in as another
        account (nothing authorized); 4 signed in, but the account or organization changed.

Config (optional) $FLEET_STATE/auth/claude-login.json: {"driver": [argv]}; FLEET_AUTH_CLAUDE_DRIVER (a JSON argv) wins.
The default driver is bin/fleet-auth-claude-cdp (the CDP browser at CDP_BASE). Paths: FLEET_AUTH_CLAUDE (the claude
binary, or a JSON argv list), FLEET_AUTH_CLAUDE_JSON (the config, else $CLAUDE_CONFIG_DIR/.claude.json, else
~/.claude.json).

A Claude CLI on another machine (a VM, a container): set both, and name the account, since its config has none yet.
  FLEET_AUTH_CLAUDE='["orb","-m","VM","-u","USER","env","BROWSER=true","/home/USER/.local/bin/claude"]' \\
  FLEET_AUTH_CLAUDE_JSON=<that machine's .claude.json, at a path this machine can read> \\
  fleet auth claude-login --expect-account EMAIL --expect-org UUID
The argv must give the CLI a terminal (ssh needs -tt). Put BROWSER=true in it as above: the environment set here does
not cross to the other machine. Steps 1 to 5 are the same, the account checks included.

Browser step contract: run with no shell, stdin closed, env FLEET_AUTH_CLAUDE_URL (the authorize URL),
FLEET_AUTH_STEP_DIR (a 0700 dir it may keep its tab id in) and, for authorize, FLEET_AUTH_CODE_FILE. The last stdout
line is JSON: whoami -> {"loggedInAs": "<the page's text>"}; authorize -> {"ok": true|false, "reason"?}. Output shaped
like a secret fails the step unread. Once whoami has run, every exit calls close (best effort, output ignored), so an
aborted login never leaves the consent page open.
"""
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:  # loaded by file path too
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_cdp_front  # noqa: E402  the idp-front records a browser step reports

A = None  # lib/fleet_auth.py, set by bind()

URL_SECS = 60
LOGIN_SECS = 120
STEP_SECS = 120
HOSTS_DEFAULT = ("claude.ai", "claude.com", ".claude.com", ".anthropic.com")
STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(\x07|\x1b\\)")
_URL = re.compile(r"https?://[^\s\"'<>]+/oauth/authorize\?[^\s\"'<>]+")
_EMAIL = re.compile(r"([A-Za-z0-9._%+*•·-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def bind(mod):
    global A
    A = mod


def claude_argv():
    """The claude to sign in: FLEET_AUTH_CLAUDE, a path or a JSON argv list (a CLI on another machine), else `claude`."""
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
    t = " ".join(str(text or "").split())
    m = re.search(r"(?:logged|signed) in as\s*:?\s*(.{0,120})", t, re.I)
    if not m:
        return None
    e = _EMAIL.search(m.group(1))
    if not e:
        return None
    head = e.group(1)[:3]
    if len(head) < 3 or re.search(r"[*•·]", head):
        return None
    return head.lower(), e.group(2).lower().rstrip(".")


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


def _step(argv, action, env_extra):
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
    env.update(env_extra, FLEET_AUTH_STEP_ACTION=action)
    try:
        p = subprocess.run(argv + [action], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=env, timeout=STEP_SECS, universal_newlines=True)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "%s timed out after %ds" % (action, STEP_SECS)}
    except OSError as ex:
        return {"ok": False, "reason": "%s could not run (%s)" % (action, ex.strerror or type(ex).__name__)}
    lines = [ln for ln in ((p.stdout or "") + "\n" + (p.stderr or "")).splitlines() if ln.strip()]
    _step.lines = lines  # kept in memory only, so the caller can check the code never showed up in them
    if any(A.is_secret(ln) for ln in lines):
        return {"ok": False, "reason": "%s output looked like a secret; discarded unread" % action}
    out = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    try:
        res = json.loads(out[-1]) if out else None
    except ValueError:
        res = None
    if not isinstance(res, dict):
        return {"ok": False, "reason": "%s exit %d with no JSON result line" % (action, p.returncode)}
    res["ok"] = bool(res.get("ok", action == "whoami")) and p.returncode == 0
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
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # child
            try:
                os.setsid()
            except OSError:
                pass
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        try:
            import fcntl
            import struct
            import termios
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))
        except (ImportError, OSError):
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
            self.buf = (self.buf + _ANSI.sub("", chunk.decode("utf-8", "replace")))[-200000:]
            return True
        return True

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


def login(ask_id="", expect_account="", expect_org=""):
    """Returns (rc, summary dict). Every exit path removes the code file and the step dir and ends the CLI."""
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
    try:
        cli = _Login()
        url = cli.url(URL_SECS)
        if not url:
            note = "claude auth login printed no authorize URL within %ds" % URL_SECS
            return 1, {"result": "failed", "reason": note}
        if not url_ok(url):
            note = "the authorize URL's host %s is not on the allowlist" % (urllib.parse.urlsplit(url).hostname or "?")
            return 1, {"result": "failed", "reason": note}
        env = {"FLEET_AUTH_CLAUDE_URL": url, "FLEET_AUTH_STEP_DIR": sdir}
        opened = True
        w = _step(argv, "whoami", env)
        for f in fleet_cdp_front.clean_records(w):  # a login page fronted because it drew nothing while hidden
            _log("idp-front", step="whoami", sign_in=row["id"], **f)
        page = parse_logged_in(w.get("loggedInAs")) if w.get("ok") else None
        if not matches(page, email):
            seen = ("%s***@%s" % page) if page else (w.get("reason") or "no readable 'Logged in as'")
            note = "browser is signed in as %s, expected %s; nothing authorized" % (seen, want)
            _log("claude-login", step="whoami", result="mismatch", note=note, sign_in=row["id"])
            rc = 3
            return 3, {"result": "mismatch", "reason": note}
        fd = os.open(code_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        a = _step(argv, "authorize", dict(env, FLEET_AUTH_CODE_FILE=code_file))
        if not a.get("ok"):
            note = "authorize: %s" % (a.get("reason") or "failed")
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
        cli.send(code + "\r")
        code = None
        ex = cli.wait(LOGIN_SECS)
        if ex is None:
            note = "claude auth login did not finish within %ds after the code" % LOGIN_SECS
            return 1, {"result": "failed", "reason": note}
        if ex != 0:
            note = "claude auth login exited %d" % ex
            return 1, {"result": "failed", "reason": note}
        email2, org2 = account()
        if email2.lower() != email.lower() or org2 != org:
            note = "signed in, but as %s in %s organization; expected %s in the expected one. Put it right by hand" % (
                mask(email2), "the expected" if org2 == org else "another", want)
            _log("claude-login", step="verify", result="account-changed", note=note, sign_in=row["id"])
            rc = 4
            return 4, {"result": "account-changed", "reason": note}
        result, rc = "ok", 0
        note = "signed in as %s, organization as expected" % want
        _log("claude-login", step="verify", result="ok", note=note, sign_in=row["id"])
        return 0, {"result": "ok", "account": want}
    finally:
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
        A.end(row["id"], "ok" if rc == 0 else "failed", note=note,  # verify above already checked the account (#714)
              verified={"identity": email, "identityMatch": "match", "site": "claude"} if rc == 0 else None)
