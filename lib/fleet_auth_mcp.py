"""fleet auth mcp-login (#108): renew an HTTP MCP server's OAuth grant with no human step.

  fleet auth mcp-login SERVER [--cli claude|codex|opencode] [--ask A<n>] [--json]
        AUTH or the human only, inside the begin/end sign-in slot (a freeze stops it like any sign-in).
        The kit owns the generic half; the per-provider browser half is the human's own hook.
        1. The hook comes from $FLEET_STATE/auth/helpers.json: the entry whose "mcp" is SERVER and that has a "hook"
           argv. No entry, no login: it is refused before the slot is taken. The kit ships no provider hook.
        2. The CLI's own login verb runs on a pty the kit holds (`claude mcp login SERVER`,
           `codex mcp login --no-browser SERVER`, or `opencode mcp auth SERVER`), with BROWSER set to a no-op and
           `open`/`xdg-open` shadowed on PATH, so it prints its authorize URL instead of opening the human's browser.
           The URL is the first non-localhost URL carrying client_id= or response_type=. When the entry lists "hosts",
           the URL's host must be one of them.
        3. The URL goes into a 0600 file in a 0700 step dir. The hook gets the file's PATH in its env
           (FLEET_AUTH_MCP_URL_FILE), never the URL in argv, env or the auth log. `hook consent` drives the consent
           page in the signed-in browser (check the account, provider quirks, Accept), so the browser redirects to the
           CLI's localhost callback. For a CLI that asks for the redirect URL instead, the hook writes it to
           FLEET_AUTH_MCP_REDIRECT_FILE (0600) and the kit types it into the pty, then wipes the file.
        4. The CLI must finish within FLEET_AUTH_MCP_SECS (default 180): exit 0, plus its success text when the CLI
           has one (opencode prints "Authentication successful" and exits 0 on errors too). Prompts on the way are
           answered from the entry's "answers" ([[regex, text]]); opencode's "Re-authenticate?" gets "y" by default.
        5. The entry's optional "verify" argv (one read call through the server) must exit 0.
        Every exit runs `hook close` (best effort) once consent has started, kills the CLI's whole process group
        (never a pkill -f), wipes the URL and redirect files and removes the step dir.
        Exits: 0 renewed (and verified); 1 refused or a step failed; 3 the hook found the browser signed in as another
        account (nothing consented); 4 the CLI finished but verify failed.

helpers.json entry (written by the human; "{server}" in any argv is replaced by SERVER):
  {"name": "...", "ref": "...", "use": "...", "mcp": "SERVER", "hook": [argv], "cli"?: "claude"|"codex"|"opencode",
   "login"?: [argv], "success"?: "regex", "answers"?: [["regex", "text"]], "hosts"?: ["host"], "verify"?: [argv]}

Hook contract: run with no shell, stdin closed, argv + [consent|close], env FLEET_AUTH_MCP_SERVER,
FLEET_AUTH_MCP_URL_FILE, FLEET_AUTH_MCP_REDIRECT_FILE, FLEET_AUTH_STEP_DIR (a 0700 dir it may keep its tab id in) and
FLEET_AUTH_STEP_ACTION. The last stdout line is JSON {"ok": true|false, "reason"?, "mismatch"?: true}. Output shaped
like a secret fails the step unread.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse

A = None  # lib/fleet_auth.py, set by bind()
C = None  # lib/fleet_auth_claude.py: the pty login and the step runner

URL_SECS = 60
VERIFY_SECS = 60
CLIS = {
    "claude": {"login": ["claude", "mcp", "login", "{server}"], "success": "", "answers": []},
    "codex": {"login": ["codex", "mcp", "login", "--no-browser", "{server}"], "success": r"Successfully logged in",
              "answers": []},
    "opencode": {"login": ["opencode", "mcp", "auth", "{server}"], "success": r"Authentication successful",
                 "answers": [[r"Re-authenticate\?", "y\r"]]},
}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_ANYURL = re.compile(r"https?://[^\s\"'<>]+")


def bind(mod, claude_mod):
    global A, C
    A, C = mod, claude_mod


def url_secs():
    try:
        return max(1, int(os.environ.get("FLEET_AUTH_MCP_URL_SECS") or URL_SECS))
    except ValueError:
        return URL_SECS


def login_secs():
    try:
        return max(1, int(os.environ.get("FLEET_AUTH_MCP_SECS") or 180))
    except ValueError:
        return 180


def entry(server):
    """The helpers.json entry for SERVER, normalized; raises Refused when there is none or it is malformed."""
    p = A.helpers_path()
    try:
        with open(p) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = None
    except ValueError:
        raise A.Refused("%s is not valid JSON" % p)
    hits = [h for h in (data if isinstance(data, list) else []) if isinstance(h, dict) and h.get("mcp") == server]
    if not hits:
        raise A.Refused("no hook for MCP server %s: add {\"mcp\": \"%s\", \"hook\": [argv], ...} to %s "
                        "(the kit ships no provider hook)" % (server, server, p))
    e = hits[0]

    def argv(k, required=False):
        v = e.get(k)
        if v is None and not required:
            return None
        if not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)):
            raise A.Refused("%s: the %s entry's \"%s\" must be a non-empty argv list of strings" % (p, server, k))
        return [os.path.expanduser(x.replace("{server}", server)) for x in v]

    cli = e.get("cli") or "claude"
    if cli not in CLIS:
        raise A.Refused("%s: \"cli\" must be one of %s" % (p, ", ".join(sorted(CLIS))))
    d = CLIS[cli]
    answers = e.get("answers", d["answers"])
    if not (isinstance(answers, list) and all(isinstance(a, list) and len(a) == 2 and all(isinstance(x, str) for x in a)
                                              for a in answers)):
        raise A.Refused("%s: \"answers\" must be a list of [regex, text]" % p)
    hosts = e.get("hosts") or []
    if not (isinstance(hosts, list) and all(isinstance(h, str) for h in hosts)):
        raise A.Refused("%s: \"hosts\" must be a list of host names" % p)
    try:
        sx = e.get("success", d["success"])
        success = re.compile(sx) if sx else None
        answers = [(re.compile(a), t) for a, t in answers]
    except re.error as ex:
        raise A.Refused("%s: a regex in the %s entry does not compile (%s)" % (p, server, ex))
    return {"name": str(e.get("name") or server), "cli": cli, "hook": argv("hook", True),
            "login": argv("login") or [x.replace("{server}", server) for x in d["login"]],
            "verify": argv("verify"), "success": success, "answers": answers,
            "hosts": [h.strip().lower() for h in hosts if h.strip()]}


def find_url(text):
    """The authorize URL in the CLI's output: the first non-localhost URL with client_id= or response_type=."""
    for m in _ANYURL.finditer(text.replace("\r", "").replace("\n", " ")):
        u = m.group(0).rstrip(".,;)")
        try:
            s = urllib.parse.urlsplit(u)
        except ValueError:
            continue
        if (s.hostname or "").lower() in ("localhost", "127.0.0.1", "::1"):
            continue
        if re.search(r"(^|&)(client_id|response_type)=", s.query or ""):
            return u
    return ""


def url_ok(url, hosts):
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if hosts:
        return host in hosts and (u.scheme == "https" or host in ("127.0.0.1", "localhost"))
    return u.scheme == "https"


def _log(server, **kw):
    with A._Locked():
        row = {"id": A._next_id(A.read_log()), "at": A.now_iso(), "event": "mcp-login", "by": A.me(), "for": A.me(),
               "what": "mcp login: %s" % server, "server": server}
        for k, v in kw.items():
            if v not in (None, ""):
                try:
                    row[k] = A._clean(k, v) if isinstance(v, str) else v
                except A.Refused:
                    row[k] = "[withheld: looked like a secret]"
        A._append(row)
    return row


def _shim(sdir):
    """A PATH dir whose open/xdg-open do nothing, so a CLI that ignores BROWSER still opens no browser."""
    b = os.path.join(sdir, "bin")
    os.mkdir(b, 0o700)
    for n in ("open", "xdg-open"):
        p = os.path.join(b, n)
        with open(p, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(p, 0o700)
    return b


def _write600(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _scrub(text, url):
    t = str(text or "")
    return t.replace(url, "[the authorize URL]") if url else t


def _answer(cli, e, answered):
    """Type each configured answer once, the first time its prompt shows up in the CLI's output."""
    flat = cli.buf.replace("\r", "\n")
    for i, (rx, text) in enumerate(e["answers"]):
        if i not in answered and rx.search(flat):
            answered.add(i)
            try:
                cli.send(text)
            except OSError:
                pass


def _wait(cli, e, secs, answered):
    """Read the CLI until it exits or secs pass, answering its prompts. Returns its exit code, or None on timeout."""
    end = time.time() + secs
    while time.time() < end:
        if cli.done():
            break
        cli.read(0.5)
        _answer(cli, e, answered)
    if not cli.done():
        return None
    cli.read(0.2)
    st = getattr(cli, "status", 0)
    return os.waitstatus_to_exitcode(st) if hasattr(os, "waitstatus_to_exitcode") else st >> 8


def login(server, ask_id="", cli_name=""):
    """Returns (rc, summary dict). Every exit path wipes the URL file, removes the step dir and ends the CLI."""
    A._guard_signin("run an MCP login")
    if not _NAME.fullmatch(server or ""):
        raise A.Refused("MCP server name must be letters, digits, '.', '_' or '-'")
    e = entry(server)
    if cli_name:
        if cli_name not in CLIS:
            raise A.Refused("--cli must be one of %s" % ", ".join(sorted(CLIS)))
        if cli_name != e["cli"]:
            d = CLIS[cli_name]
            e.update(cli=cli_name, login=[x.replace("{server}", server) for x in d["login"]],
                     success=re.compile(d["success"]) if d["success"] else None,
                     answers=[(re.compile(a), t) for a, t in d["answers"]])
    row, _, _ = A.begin("mcp login: %s" % server, ask_id=ask_id, flow="session")
    sdir = tempfile.mkdtemp(prefix="fleet-mcp-login.")
    os.chmod(sdir, 0o700)
    url_file = os.path.join(sdir, "url")
    redirect_file = os.path.join(sdir, "redirect")
    cli = None
    consented = False
    url = ""
    note, rc, step = "", 1, "login"
    try:
        shim = _shim(sdir)
        cli = C._Login(e["login"], {"PATH": shim + os.pathsep + os.environ.get("PATH", "")})
        end = time.time() + url_secs()
        answered = set()
        while time.time() < end and not url:
            url = find_url(cli.buf)
            if url:
                break
            alive = cli.read(min(0.5, max(0.0, end - time.time())))
            _answer(cli, e, answered)  # a prompt before the URL (opencode's "Re-authenticate?")
            if not alive:
                url = find_url(cli.buf)
                break
        if not url:
            step, note = "url", "%s printed no authorize URL within %ds" % (" ".join(e["login"][:3]), url_secs())
            return 1, {"result": "failed", "reason": note}
        if not url_ok(url, e["hosts"]):
            step = "url"
            note = "the authorize URL's host %s is not %s" % (
                urllib.parse.urlsplit(url).hostname or "?",
                "on the entry's hosts list" if e["hosts"] else "https")
            return 1, {"result": "failed", "reason": note}
        _write600(url_file, url)
        env = {"FLEET_AUTH_MCP_SERVER": server, "FLEET_AUTH_MCP_URL_FILE": url_file,
               "FLEET_AUTH_MCP_REDIRECT_FILE": redirect_file, "FLEET_AUTH_STEP_DIR": sdir}
        consented = True
        step = "consent"
        r = C._step(e["hook"], "consent", env)
        if any(url in ln for ln in getattr(C._step, "lines", [])):
            r = {"ok": False, "reason": "consent output held the authorize URL; discarded unread"}
        if not r.get("ok"):
            if r.get("mismatch"):
                note = "browser is signed in as another account; nothing consented: %s" % _scrub(r.get("reason"), url)
                rc = 3
                return 3, {"result": "mismatch", "reason": note}
            note = "consent: %s" % (_scrub(r.get("reason"), url) or "failed")
            return 1, {"result": "failed", "reason": note}
        step = "cli"
        try:
            with open(redirect_file) as f:
                redirect = f.read().strip()
        except FileNotFoundError:
            redirect = ""
        C._wipe(redirect_file)
        if redirect:
            if "\n" in redirect or len(redirect) > 8192:
                note = "the hook's redirect file holds no single usable line"
                return 1, {"result": "failed", "reason": note}
            cli.send(redirect + "\r")
            redirect = None
        ex = _wait(cli, e, login_secs(), answered)
        if ex is None:
            note = "%s did not finish within %ds after consent" % (" ".join(e["login"][:3]), login_secs())
            return 1, {"result": "failed", "reason": note}
        if ex != 0:
            note = "%s exited %d" % (" ".join(e["login"][:3]), ex)
            return 1, {"result": "failed", "reason": note}
        if e["success"] is not None and not e["success"].search(cli.buf):
            note = "%s exited 0 without its success text (%s)" % (" ".join(e["login"][:3]), e["success"].pattern)
            return 1, {"result": "failed", "reason": note}
        if e["verify"]:
            step = "verify"
            try:
                v = subprocess.run(e["verify"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=VERIFY_SECS)
                vrc = v.returncode
            except subprocess.TimeoutExpired:
                vrc = "timeout"
            except OSError as ex2:
                vrc = ex2.strerror or type(ex2).__name__
            if vrc != 0:
                note = "authenticated, but verify failed (%s); the grant may still be bad" % vrc
                rc = 4
                return 4, {"result": "verify-failed", "reason": note}
        rc, note = 0, "renewed%s" % (" and verified" if e["verify"] else "")
        return 0, {"result": "ok", "server": server, "verified": bool(e["verify"])}
    finally:
        if consented:
            try:
                C._step(e["hook"], "close", {"FLEET_AUTH_STEP_DIR": sdir, "FLEET_AUTH_MCP_SERVER": server})
            except Exception:  # best effort: the login result stands either way
                pass
        if cli is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):  # the whole group: a script(1) wrapper outlives a TERM
                try:
                    os.killpg(cli.pid, sig)
                except OSError:
                    pass
                if sig == signal.SIGTERM:
                    time.sleep(0.3)
            cli.kill()
        C._wipe(url_file)
        C._wipe(redirect_file)
        shutil.rmtree(sdir, ignore_errors=True)
        _log(server, step=step, result={0: "ok", 3: "mismatch", 4: "verify-failed"}.get(rc, "failed"),
             note=_scrub(note, url), sign_in=row["id"])
        # the account is checked in the browser before consent (exit 3), not the grant after it: logged unverified,
        # never a second read through identities.json that could strand the slot from this finally (#714)
        try:
            A.end(row["id"], "ok" if rc == 0 else "failed", note=_scrub(note, url),
                  verified={"identityMatch": "unverified", "site": server,
                            "reason": "mcp-login checks the browser account before consent, not the grant after it"}
                  if rc == 0 else None)
        except A.Refused as ex:  # ended by someone else, or a note refused: the result above still stands
            print("WARN sign-in %s was not ended here: %s" % (row["id"], ex), file=sys.stderr)
        if rc == 3:  # 4 is a failed verify, not a wrong account
            A.tell_desk_wrong_account(row["id"], server, row["for"], row.get("ask"))
