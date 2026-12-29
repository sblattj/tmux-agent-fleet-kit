"""fleet_secret_env.py: sessions start without the person's secret keys, and a job gets the ones it names (issue #1209).

Settings, in roles.toml (no [secret_env] table: nothing is held back, as before):

  [secret_env]
  files = ["~/.config/acme/keys.sh"]     # every variable these files export is secret; read at each launch, names only
  names = ["ACME_API_KEY"]               # more names
  keep = ["ACME_WORD_LIST"]              # exported there but not secret: every session keeps it
  mode = "off"                           # on (the default once the table is there) | off: as if the table were not there

  [secret_env_give]                      # names a role, or every session started in or under a folder, gets
  auth = ["ACME_LOGIN_SEED"]
  "~/work/shop" = ["ACME_API_KEY"]

Usage:
  fleet keys                             in a lane: the keys it has and the ones held back; elsewhere: the setting. Names only
  fleet keys need NAME...                exit 0 when each is set, else one plain line per missing one and exit 1 (for scripts)
  fleet keys ask NAME... --why TEXT      a lane asks ROUTE for a key
  fleet_secret_env.py plan ...           what the launcher holds back and gives (JSON, names only)
  fleet_secret_env.py unset NAME...      which of these the person's own shell does not set, one per line
  fleet_secret_env.py fetch NAME...      `export NAME=value` lines for the lane script's eval, from the person's shell
  fleet_secret_env.py hook               Claude's hook after a Bash command: says how to ask when its output names a held-back key

A value is only ever read by `fetch`, over a pipe, when the lane starts: it is in no file, command line or log of the kit.
It is asked of the person's own login shell in a clean environment, so it works from a launcher and a tmux server that
hold no key. This makes a leak less likely. It is not a wall: a session runs as the same user, and can still read the
file the keys come from.
"""
import argparse
import difflib
import json
import os
import pwd
import re
import select
import shlex
import signal
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# A keys file may also export these. No session runs without them, and the kit sets some itself.
NEVER = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "SHLVL", "TERM", "LANG", "TMPDIR", "ZDOTDIR", "BASH_ENV",
         "ENV", "IFS", "EDITOR", "VISUAL", "PAGER", "MANPATH", "FPATH", "INFOPATH", "SSH_AUTH_SOCK", "CODEX_HOME", "KIRO_HOME",
         "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "BROWSER", "GH_BROWSER",
         "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"}
_EXPORT = re.compile(r"^\s*(export|declare|typeset)\s+((?:-\S+\s+)*)(.*)$")
_FIRST = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)")
_WORD = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:=|$)")
_ASSIGN = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=")
_FISH = re.compile(r"^\s*set\s+(?:-\S+\s+)*-\S*x\S*\s+(?:-\S+\s+)*([A-Za-z_][A-Za-z0-9_]*)\b")
_ALLEXPORT = re.compile(r"^\s*(?:set\s+-a\b|set\s+-o\s+allexport\b|setopt\s+all_?export\b)", re.I | re.M)
TIMEOUT = 15.0


class SecretEnvError(Exception):
    pass


def usable(name):
    return bool(NAME.match(name)) and name not in NEVER and not name.startswith(("FLEET_", "TMUX", "LC_"))


def exported_names(text, every=False):
    """The variable names TEXT (a shell file) exports, in order. EVERY: plain NAME=... lines count too (a .env file)."""
    every = every or bool(_ALLEXPORT.search(text))
    out = []
    for line in text.splitlines():
        m = _EXPORT.match(line)
        if m:
            word, opts, rest = m.groups()
            if word != "export" and "x" not in opts:
                continue
            first = _FIRST.match(rest)
            if first:
                out.append(first.group(1))
            try:
                words = shlex.split(rest, comments=True)
            except ValueError:  # a quote that ends on a later line
                continue
            for w in words:
                one = _WORD.match(w)
                if not one:
                    break  # past the names: `export A=1; other command`
                out.append(one.group(1))
                if w.endswith(";"):
                    break
            continue
        m = _FISH.match(line) or (every and _ASSIGN.match(line))
        if m:
            out.append(m.group(1))
    return list(dict.fromkeys(out))


# ---- the setting --------------------------------------------------------------------------------------------------

def _cache_path():
    state = os.environ.get("FLEET_STATE") or os.path.expanduser("~/.local/state/fleet")
    return os.path.join(state, "secret-env-names.json")


def _cache():
    try:
        with open(_cache_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember(path, names):
    """Keep the names (never a value) of the last good read, for the day the file can't be read."""
    d = _cache()
    if d.get(path) == names:
        return
    d[path] = names
    p = _cache_path()
    tmp = "%s.%d" % (p, os.getpid())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, p)
    except OSError:
        pass


def names_in(path, warn, remember=True):
    """The names the file PATH exports. When it can't be read, those of the last good read."""
    real = os.path.expanduser(path)
    base = os.path.basename(real)
    try:
        with open(real, "rb") as f:
            raw = f.read()
        if b"\0" in raw[:64]:
            raise ValueError("it is locked, or not text")
    except (OSError, ValueError) as e:
        why = getattr(e, "strerror", None) or str(e)
        got = _cache().get(real)
        if not isinstance(got, list):
            warn("[secret_env] can't read %s (%s): its keys are not held back" % (path, why))
            return []
        warn("[secret_env] can't read %s (%s): holding back the names it had last time (%d)" % (path, why, len(got)))
        return [n for n in got if isinstance(n, str) and usable(n)]
    got = exported_names(raw.decode("utf-8", "replace"), every=base.endswith(".env") or base.startswith(".env"))
    if not got:
        warn("[secret_env] %s exports no variable" % path)
    if remember:
        _remember(real, got)
    return [n for n in got if usable(n)]


def setting():
    """The settings of roles.toml, or None when there is no [secret_env] table or it is off. A mistake in either table is
    an error, never a silent "nothing is secret"."""
    import fleet_roles
    file = fleet_roles.path()
    try:
        with open(file, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        if _cache():
            raise SecretEnvError("can't read %s, which says what to hold back: %s" % (file, e))
        return None  # nothing was ever held back here; the launcher warns about the file itself
    s, findings, _ = fleet_roles.read(text)
    bad = [e for e in findings if re.search(r"secret", e.key, re.I)]
    if bad:
        raise SecretEnvError("; ".join("%s:%s" % (os.path.basename(file), e) for e in bad))
    t = s.get("secret_env")
    if t is None or t.get("mode") == "off":
        return None
    return {"files": t.get("files", []), "names": t.get("names", []), "keep": t.get("keep", []),
            "give": s.get("secret_env_give", {})}


def every_secret():
    """All secret names, for the kit's own background processes, which need none; [] when the setting can't be read."""
    try:
        st = setting()
        if st is None:
            return []
        names = st["names"] + [n for p in st["files"] for n in names_in(p, lambda _w: None, remember=False)]
    except Exception:  # noqa: BLE001  a watcher starts whatever the setting says
        return []
    return [n for n in dict.fromkeys(names) if n not in st["keep"] and usable(n)]


def under(folder, d):
    a, b = os.path.realpath(os.path.expanduser(folder)), os.path.realpath(d)
    return b == a or b.startswith(a.rstrip("/") + "/")


def plan(role, folder, asked, remember=True):
    """{"on", "drop", "given", "warn"}, names only. ASKED: the names this launch gives (--key)."""
    warn = []
    st = setting()
    if st is None:
        if asked:
            warn.append("--key %s changes nothing: no [secret_env] in roles.toml, or it is off, so no key is held back"
                        % ",".join(asked))
        return {"on": False, "drop": [], "given": [], "warn": warn}
    secret = list(st["names"])
    for p in st["files"]:
        secret += names_in(p, warn.append, remember)
    keep = set(st["keep"])
    secret = [n for n in dict.fromkeys(secret) if n not in keep and usable(n)]
    give = list(asked)
    for k, v in st["give"].items():
        if k in (role, "default") or (k[:1] in ("~", "/") and under(k, folder)):
            give += v
    give = list(dict.fromkeys(give))
    for n in give:
        if n in keep:
            warn.append("key %s is on the keep list: every session has it" % n)
        elif n not in secret:
            near = difflib.get_close_matches(n, secret, 1)
            warn.append("key %s is not one of your secret names%s" % (
                n, ": did you mean %s?" % near[0] if near else ", so nothing holds it back or adds it"))
    given = [n for n in give if n in secret]
    return {"on": True, "drop": [n for n in secret if n not in given], "given": given, "warn": warn}


# ---- the person's own shell ---------------------------------------------------------------------------------------

def _ask(shell, me, script, until):
    """What SHELL prints for SCRIPT as a login, interactive shell in a clean environment, over a pipe; None: no answer."""
    env = {"HOME": os.environ.get("HOME") or me.pw_dir, "USER": me.pw_name, "LOGNAME": me.pw_name, "SHELL": shell,
           "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "dumb"}
    try:
        p = subprocess.Popen([shell, "-l", "-i", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env, cwd=env["HOME"], start_new_session=True)
    except OSError:
        return None
    out, ended, fd = b"", False, p.stdout.fileno()
    try:
        while time.monotonic() < until:
            if not select.select([fd], [], [], 0.1)[0]:
                if p.poll() is not None:  # the shell is done; a child it left behind holds the pipe
                    ended = True
                    break
                continue
            piece = os.read(fd, 65536)
            if not piece:
                ended = True
                break
            out += piece
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.stdout.close()
        p.wait()
    return out if ended else None


def _shell_answers(names, one):
    """What the shell prints for the format ONE per name, between two markers, or None when no shell answered."""
    from fleet_login_node import shells_to_ask
    me = pwd.getpwuid(os.getuid())
    mark = "fleet-secret-env-" + uuid.uuid4().hex
    script = "; ".join(["printf '%%s\\n' %s" % mark] + [one % {"n": n} for n in names] + ["printf '%%s\\n' %s-end" % mark])
    try:
        limit = float(os.environ.get("FLEET_SECRET_ENV_TIMEOUT") or TIMEOUT)
    except ValueError:
        limit = TIMEOUT
    until = time.monotonic() + limit
    for shell in shells_to_ask(os.environ.get("SHELL"), os.environ.get("FLEET_ACCOUNT_SHELL") or me.pw_shell):
        raw = _ask(shell, me, script, until)
        if raw is None:
            continue
        _, found, body = raw.partition((mark + "\n").encode())
        end = body.rfind((mark + "-end").encode())
        if found and end >= 0:
            return body[:end]
    return None


def missing(names):
    """The NAMES the person's shell does not set, or None when no shell answered. No value leaves the shell."""
    raw = _shell_answers(names, "if [ -n \"${%(n)s:-}\" ]; then printf '%%s\\n' %(n)s; fi")
    if raw is None:
        return None
    have = set(raw.decode("utf-8", "replace").split())
    return [n for n in names if n not in have]


def fetch(names):
    """{name: value (bytes)} from the person's shell; None when no shell answered."""
    raw = _shell_answers(names, "if [ -n \"${%(n)s:-}\" ]; then printf '%%s=%%s\\0' %(n)s \"$%(n)s\"; fi")
    if raw is None:
        return None
    out = {}
    for row in raw.split(b"\0"):
        k, eq, v = row.partition(b"=")
        if eq and k.decode("ascii", "replace") in names:
            out[k.decode()] = v
    return out


# ---- in a lane ----------------------------------------------------------------------------------------------------

def how_to_ask(name):
    return "key %s is held back from this session; ask for it: fleet keys ask %s --why \"what needs it\"" % (name, name)


def cmd_need(names, held):
    rc = 0
    for n in names:
        if not NAME.match(n):
            sys.stderr.write("fleet keys: not a variable name: %s\n" % n)
            return 2
        if not os.environ.get(n):
            rc = 1
            sys.stderr.write((how_to_ask(n) if n in held else "key %s is not set, and the kit does not hold it back" % n) + "\n")
    return rc


def cmd_hook():
    """Claude's PostToolUse and PostToolUseFailure hook: a command's output that names a held-back key gets one line on how
    to ask. Always exits 0; reads the names in the output, no value."""
    held = (os.environ.get("FLEET_SECRET_DROP") or "").split()
    try:
        d = json.load(sys.stdin)
        text = json.dumps([d.get("tool_response"), d.get("error")])
        if "fleet keys" in json.dumps(d.get("tool_input")):
            return 0
    except (ValueError, AttributeError, RecursionError):
        return 0
    words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text.replace("\\n", " ").replace("\\t", " ")))
    hit = [n for n in held if n in words][:3]
    if hit:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": d.get("hook_event_name") or "PostToolUse",
                                                 "additionalContext": "\n".join(how_to_ask(n) for n in hit)}}))
    return 0


def cmd_ask(argv, lane, held, given):
    ap = argparse.ArgumentParser(prog="fleet keys ask")
    ap.add_argument("names", nargs="+")
    ap.add_argument("--why", required=True)
    o = ap.parse_args(argv)
    if not lane:
        sys.stderr.write("fleet keys ask: only a lane asks; a launch takes --key NAME\n")
        return 2
    want = [n for n in o.names if n not in given]
    for n in want:
        if n not in held:
            sys.stderr.write("fleet keys ask: %s is not held back from this session (fleet keys lists the names)\n" % n)
            return 2
    if not want:
        print("this session already has %s" % " ".join(o.names))
        return 0
    flags = " ".join("--key " + n for n in want)
    text = "%s asks for key %s: %s. To give it: park the lane, then fleet reopen %s %s" % (
        lane, ", ".join(want), " ".join(o.why.split()).rstrip("."), lane, flags)
    fleet = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "fleet")
    rc = subprocess.run([fleet, "send", "ROUTE", text], stdin=subprocess.DEVNULL).returncode
    if rc == 0:
        print("asked ROUTE for %s; go on with what does not need it" % ", ".join(want))
    return rc


def cmd_keys(argv):
    held = (os.environ.get("FLEET_SECRET_DROP") or "").split()
    given = (os.environ.get("FLEET_SECRET_GIVEN") or "").split()
    lane = os.environ.get("FLEET_NAME")
    if argv[:1] == ["need"] and argv[1:]:
        return cmd_need(argv[1:], held)
    if argv[:1] == ["ask"]:
        return cmd_ask(argv[1:], lane, held, given)
    if argv:
        sys.stderr.write("usage: fleet keys | fleet keys need NAME... | fleet keys ask NAME... --why TEXT\n")
        return 2
    if held or given:
        print("this session has: %s" % (" ".join(given) or "none"))
        print("held back: %s" % (" ".join(held) or "none"))
        print("ask for one: fleet keys ask NAME --why \"what needs it\"")
        return 0
    if lane:
        print("no key is held back from this session")
        return 0
    p = plan("worker", os.getcwd(), [], remember=False)
    for w in p["warn"]:
        sys.stderr.write("WARN %s\n" % w)
    if not p["on"]:
        print("no key is held back: no [secret_env] in roles.toml, or it is off")
        return 0
    print("a worker started in this folder gets: %s" % (" ".join(p["given"]) or "none"))
    print("held back: %s" % (" ".join(p["drop"]) or "none"))
    return 0


def main(argv):
    verb, rest = argv[0] if argv else "", argv[1:]
    if verb in ("-h", "--help", "help") or (verb == "keys" and rest[:1] in (["-h"], ["--help"], ["help"])):
        sys.stdout.write(__doc__)
        return 0
    try:
        if verb == "keys":
            return cmd_keys(rest)
        if verb == "hook":
            return cmd_hook()
        if verb == "plan":
            ap = argparse.ArgumentParser()
            ap.add_argument("--role", required=True)
            ap.add_argument("--dir", required=True)
            ap.add_argument("--dry", action="store_true")
            ap.add_argument("--key", action="append", default=[])
            o = ap.parse_args(rest)
            print(json.dumps(plan(o.role, o.dir, o.key, remember=not o.dry)))
            return 0
    except SecretEnvError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    if verb not in ("unset", "fetch") or not rest or not all(usable(n) for n in rest):
        sys.stderr.write("usage: fleet_secret_env.py keys|plan|unset|fetch\n")
        return 2
    if verb == "unset":
        got = missing(rest)
        if got is None:
            return 1
        print("\n".join(got))
        return 0
    got = fetch(rest)
    for n in rest:
        if got and n in got:
            sys.stdout.flush()
            sys.stdout.buffer.write(b"export " + n.encode() + b"='" + got[n].replace(b"'", b"'\\''") + b"'\n")
        elif not os.environ.get(n):
            sys.stderr.write("fleet: key %s: your shell %s, so this session starts without it\n" % (
                n, "gave no answer" if got is None else "does not set it"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
