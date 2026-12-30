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
import signal
import stat
import subprocess
import sys
import time
import uuid

sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# A keys file may also export these. No session runs without them, and the kit sets some itself.
NEVER = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "SHLVL", "TERM", "LANG", "TMPDIR", "ZDOTDIR", "BASH_ENV",
         "ENV", "IFS", "EDITOR", "VISUAL", "PAGER", "MANPATH", "FPATH", "INFOPATH", "SSH_AUTH_SOCK", "CODEX_HOME", "KIRO_HOME",
         "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "BROWSER", "GH_BROWSER",
         "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"}
_EXPORT = re.compile(r"^\s*(export|declare|typeset)\s+((?:-\S+\s+)*)(.*)$")
_FIRST = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)")
_ASSIGN = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=")
_FISH = re.compile(r"^\s*set\s+(?:-\S+\s+)*-\S*x\S*\s+(?:-\S+\s+)*([A-Za-z_][A-Za-z0-9_]*)\b")
_ALLEXPORT = re.compile(r"^\s*(?:set\s+-a\b|set\s+-o\s+allexport\b|setopt\s+all_?export\b)", re.I | re.M)
TIMEOUT = 15.0


class SecretEnvError(Exception):
    pass


def usable(name):
    return bool(NAME.match(name)) and name not in NEVER and not name.startswith(("FLEET_", "TMUX", "LC_"))


_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([^\s'\";|&<>()]+)\1")


_CASE = re.compile(r"(case[ \t]+\S+[ \t]+in\b)|esac\b")


def _skip_docs(text, i, docs):
    """The index after the here-documents DOCS, whose text starts at I."""
    while docs:
        m = re.compile(r"^\t*%s\r?$" % re.escape(docs.pop(0)), re.M).search(text, i)
        i = m.end() if m else i
    return i


def _skip_quoted(text, i, unclosed):
    """The index after the '...', $'...' or "..." that starts at I."""
    quote = '"' if text[i] == '"' else "'"
    escapes, j = text[i] != "'", i + (2 if text[i] == "$" else 1)
    while j < len(text):
        if text[j] == quote:
            return j + 1
        if quote == '"' and (text[j] == "`" or text.startswith("$(", j)):
            j = _skip_sub(text, j, unclosed)
        else:
            j += 2 if escapes and text[j] == "\\" else 1
    unclosed.append(True)
    return j


def _skip_sub(text, i, unclosed):
    """The index after the $(...) or `...` that starts at I."""
    if text[i] == "`":
        j = i + 1
        while j < len(text) and text[j] != "`":
            j += 2 if text[j] == "\\" else 1
        if j >= len(text):
            unclosed.append(True)
        return j + 1
    depth, j, docs, cases = 0, i + 1, [], []
    while j < len(text):
        c = text[j]
        if c in "'\"" or text.startswith("$'", j):
            j = _skip_quoted(text, j, unclosed)
            continue
        if c == "`":
            j = _skip_sub(text, j, unclosed)
            continue
        if c == "#" and text[j - 1] in " \t\n;&|(":
            j = text.find("\n", j)
            if j < 0:
                break
            continue
        if text.startswith("<<<", j):
            j += 3
            continue
        m = _CASE.match(text, j)
        if m and text[j - 1] in " \t\n;&|(":
            if m.group(1):
                cases.append(depth)
            elif cases:
                cases.pop()
            j = m.end()
            continue
        m = _HEREDOC.match(text, j)
        if m:
            docs.append(m.group(2))
            j = m.end()
            continue
        if c == "\\":
            j += 1
        elif c == "\n":
            j = _skip_docs(text, j + 1, docs)
            continue
        elif c == "(":
            depth += 1
        elif c == ")" and cases[-1:] != [depth]:  # that one ends a pattern of a case
            depth -= 1
            if not depth:
                return j + 1
        j += 1
    unclosed.append(True)
    return len(text)


def commands(text, unclosed=None):
    """The simple commands of a shell file, each a list of words: quotes taken off, a $ or a substitution left in place.
    Good enough to find names; what it can't follow is cut wrong, never an error. UNCLOSED gets a True for a quote that never ends."""
    unclosed = [] if unclosed is None else unclosed
    text = text.replace("\\\r\n", "").replace("\\\n", "")
    out, words, word, docs, i = [], [], None, [], 0

    def end_word():
        nonlocal word
        if word is not None:
            words.append(word)
            word = None

    while i < len(text):
        c = text[i]
        if c == "\\":
            word, i = (word or "") + text[i + 1:i + 2], i + 2
        elif text.startswith("$'", i):  # here a \' does not end the quote
            word, i = word or "", i + 2
            while i < len(text) and text[i] != "'":
                n = 2 if text[i] == "\\" else 1
                word, i = word + text[i:i + n], i + n
            if i >= len(text):
                unclosed.append(True)
            i += 1
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                unclosed.append(True)
                j = len(text)
            word, i = (word or "") + text[i + 1:j], j + 1
        elif c == '"':
            word, i = word or "", i + 1
            while i < len(text) and text[i] != '"':
                if text[i] == "\\":
                    word, i = word + text[i + 1:i + 2], i + 2
                elif text[i] == "`" or text.startswith("$(", i):
                    j = _skip_sub(text, i, unclosed)
                    word, i = word + text[i:j], j
                else:
                    word, i = word + text[i], i + 1
            if i >= len(text):
                unclosed.append(True)
            i += 1
        elif c == "`" or text.startswith("$(", i):
            j = _skip_sub(text, i, unclosed)
            word, i = (word or "") + text[i:j], j
        elif c == "#" and word is None:
            j = text.find("\n", i)
            i = len(text) if j < 0 else j
        elif text.startswith("<<", i) and not text.startswith("<<<", i):
            m = _HEREDOC.match(text, i)
            if m:
                docs.append(m.group(2))
            end_word()
            i = m.end() if m else i + 2
        elif c in " \t\r":
            end_word()
            i += 1
        elif c in ";&|()\n":
            end_word()
            if words:
                out.append(words)
                words = []
            i += 1
            if c == "\n":  # a here-document's text is no command
                i = _skip_docs(text, i, docs)
        else:
            word, i = (word or "") + c, i + 1
    end_word()
    return out + ([words] if words else [])


_LEAD = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "time", "builtin", "command", "noglob"}
_ASSIGNED = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=")


def read_shell(text, every=False, unclosed=None):
    """(names TEXT exports, files it loads, whether it exports what only a run could tell)."""
    every = every or bool(_ALLEXPORT.search(text))
    names, loads, unknown = [], [], False
    for words in commands(text, unclosed):
        assigned = []
        if words[0] == "function":
            words = words[2:]
        while words and (words[0] in _LEAD or _ASSIGNED.match(words[0])):
            m = _ASSIGNED.match(words[0])
            if m and words[0][m.end():].strip("="):  # NAME= sets nothing worth hiding, and a base64 key can end like that
                assigned.append(m.group(1))
            words = words[1:]
        if not words:
            if every:
                names += assigned
            continue
        if words[0] in ("export", "declare", "typeset"):
            opts = []
            args = words[1:]
            while args and re.match(r"^[-+]\w", args[0]):
                opts.append(args.pop(0))
            flags = "".join(o[1:] for o in opts if o[0] == "-")
            if (words[0] == "export" and "n" in flags) or (words[0] != "export" and "x" not in flags and not every):
                continue
            for w in args:
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=|$)", w)
                if m:
                    names.append(m.group(1))
                elif "$" in w or "`" in w:
                    unknown = True
        elif words[0] in (".", "source") and words[1:]:
            loads.append(words[1])
        elif words[0] == "set" and any(re.match(r"-\w*x|--export$", w) for w in words[1:]):  # fish
            names += [w for w in words[1:] if not w.startswith("-")][:1]
        elif words[0] == "eval":
            unknown = True
    return list(dict.fromkeys(names)), loads, unknown


def exported_names(text, every=False, dotenv=False):
    """The variable names TEXT (a shell file) exports. EVERY: plain NAME=... lines count too. A .env file, where a lone ' is
    plain text, is read by line; a file with a quote that never ends both ways. Not every file: a line inside a quoted value
    can look like a name, and no part of a value may be kept."""
    unclosed = []
    names = [] if dotenv else read_shell(text, every, unclosed)[0]
    return [n for n in dict.fromkeys(names + (_names_by_line(text, every, dotenv) if dotenv or unclosed else [])) if NAME.match(n)]


def _names_by_line(text, every=False, dotenv=False):
    every = every or bool(_ALLEXPORT.search(text))
    out, end, lines = [], -1, text.splitlines()

    def closes(quote, part):
        return quote in (re.sub(r"\\.", "", part) if quote == '"' else part)
    for i, line in enumerate(lines):
        if i <= end:  # inside a quoted value that began on a line above
            continue
        q = re.match(r"^[^=]*=(['\"])(.*)$", line)
        if q and not closes(q[1], q[2]):  # one that never ends hides nothing
            end = next((j for j in range(i + 1, len(lines)) if closes(q[1], lines[j])), -1)
        if re.match(r"^\s*[\w+/]*=+\s*$", line):  # the end of a key in base64, or nothing worth holding back
            continue
        if dotenv:  # it may be a shell file too: export A=1 B=2, or A=1; B=2. The first name is found below, whatever follows
            # After a plain NAME= a second name must be exported or look like a key: A={"dsn": "host=x"} and A=my word=x are one value
            sure = read_shell(line)[0] if _ASSIGN.match(line) else None
            out += [n for n in read_shell(line, every)[0] if NAME.match(n) and re.search(r"\s['\"]?%s=" % n, line)
                    and (sure is None or n in sure or n.isupper() and re.search(r"\s%s=" % n, line))]
        m = _EXPORT.match(line)
        if m:
            word, opts, rest = m.groups()
            if word != "export" and "x" not in opts:
                continue
            first = _FIRST.match(rest)
            if first:
                out.append(first.group(1))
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


def _loaded_file(word, base):
    """The path a `source WORD` line means, or None when only a run could tell. A bare or ./ path: next to the file, else
    in the home folder, where the login shell starts."""
    word = re.sub(r"^\$(HOME\b|\{HOME\})", "~", word)
    if "$" in word or "`" in word or re.search(r"[*?\[]", word):
        return None
    word = os.path.expanduser(word)
    for d in ("",) if os.path.isabs(word) else (os.path.dirname(base), os.path.expanduser("~")):
        p = os.path.realpath(os.path.join(d, word))
        if os.path.isfile(p):
            return p
    return None


def _read(path):
    """The text of PATH. An error when it is locked, not text, or no plain file (a pipe would block the launch)."""
    with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("it is not a plain file")
        raw = f.read()
    if b"\0" in raw[:64]:
        raise ValueError("it is locked, or not text")
    return raw.decode("utf-8", "replace")


def _dotenv(path):
    base = os.path.basename(path)
    return base.endswith(".env") or base.startswith(".env")


def _names_and_loaded(text, real, every, seen, unread, locked):
    """The names TEXT exports, with those of the files it loads. UNREAD gets each file that also loads what can't be read
    ahead, LOCKED each loaded file that is there and can't be read now."""
    _, loads, unknown = read_shell(text, every)
    names = exported_names(text, every, _dotenv(real))
    inside = every or bool(_ALLEXPORT.search(text))
    for w in loads:
        p = _loaded_file(w, real)
        if p in seen:
            continue
        got = None
        if p and len(seen) < 20:
            seen.add(p)
            try:
                got = _read(p)
            except (OSError, ValueError):
                locked.append(p)
                continue
        if got is None:
            unknown = True
        else:
            names += _names_and_loaded(got, p, inside or _dotenv(p), seen, unread, locked)
    if unknown:
        unread.append(real)
    return list(dict.fromkeys(names))


def names_in(path, warn, remember=True):
    """The names the file PATH exports, and the files it loads. When it can't be read, those of the last good read."""
    real = os.path.expanduser(path)
    try:
        text = _read(real)
    except (OSError, ValueError) as e:
        why = getattr(e, "strerror", None) or str(e)
        got = _cache().get(real)
        if not isinstance(got, list):
            warn("[secret_env] can't read %s (%s): its keys are not held back" % (path, why))
            return []
        warn("[secret_env] can't read %s (%s): holding back the names it had last time (%d)" % (path, why, len(got)))
        return [n for n in got if isinstance(n, str) and usable(n)]
    unread, locked, old = [], [], None
    got = _names_and_loaded(text, os.path.realpath(real), _dotenv(real), {os.path.realpath(real)}, unread, locked)
    if locked:
        old = _cache().get(real)
        got = list(dict.fromkeys(got + [n for n in (old if isinstance(old, list) else []) if isinstance(n, str)]))
        warn("[secret_env] %s loads %s, which can't be read now: %s" % (
            path, ", ".join(map(os.path.basename, locked)), "holding back the names known from last time"
            if isinstance(old, list) else "the keys in there are not held back"))
    if unread:  # one line, also when a file it loads is the one that can't be read ahead
        warn("[secret_env] %s also loads something the kit can't read ahead (eval, or a file it can't find): put any key "
             "that comes from there in names" % path)
    if not got:
        warn("[secret_env] %s exports no variable" % path)
    if remember and not (locked and not isinstance(old, list)):  # never a list that is known to miss some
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


def every_secret(strict=False):
    """All secret names, for the kit's own background processes, which need none; [] when the setting can't be read. STRICT:
    an error then, and when a keys file can't be read, for a caller that would show a value."""
    def said(w):
        if strict and "not held back" in w:
            raise SecretEnvError(w)
        if strict:
            sys.stderr.write("warn: %s\n" % w)
    try:
        st = setting()
        if st is None:
            return []
        names = st["names"] + [n for p in st["files"] for n in names_in(p, said, remember=False)]
    except Exception:  # noqa: BLE001  a watcher starts whatever the setting says
        if strict:
            raise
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
    zd = os.environ.get("FLEET_USER_ZDOTDIR") or os.environ.get("ZDOTDIR") or ""
    if zd and not zd.rstrip("/").endswith("/lib/pr-shim/zdotdir"):  # where their zsh files are, when that is set outside them
        env["ZDOTDIR"] = zd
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


def _shell_answers(names, one, read):
    """READ's {name: ...} of what the shell prints for the format ONE per name, between two markers; None: no shell answered.
    A name the first shell does not set is asked of the next one: $SHELL and the account's shell can differ."""
    from fleet_login_node import shells_to_ask
    me = pwd.getpwuid(os.getuid())
    mark = "fleet-secret-env-" + uuid.uuid4().hex
    try:
        limit = float(os.environ.get("FLEET_SECRET_ENV_TIMEOUT") or TIMEOUT)
    except ValueError:
        limit = TIMEOUT
    until = time.monotonic() + limit
    out = None
    shells = shells_to_ask(os.environ.get("SHELL"), os.environ.get("FLEET_ACCOUNT_SHELL") or me.pw_shell)
    for i, shell in enumerate(shells):
        left = [n for n in names if n not in (out or {})]
        if not left:
            break
        script = "; ".join(["printf '%%s\\n' %s" % mark] + [one % {"n": n} for n in left] + ["printf '%%s\\n' %s-end" % mark])
        # a first shell that hangs leaves the next one a share of the time
        raw = _ask(shell, me, script, until - (limit / 3 if i + 1 < len(shells) else 0))
        if raw is None:
            continue
        _, found, body = raw.partition((mark + "\n").encode())
        end = body.rfind((mark + "-end").encode())
        if found and end >= 0:
            out = {**(out or {}), **read(body[:end])}
    return out


def missing(names):
    """The NAMES the person's shell does not set, or None when no shell answered. No value leaves the shell."""
    have = _shell_answers(names, "if [ -n \"${%(n)s:-}\" ]; then printf '%%s\\n' %(n)s; fi",
                          lambda b: dict.fromkeys(b.decode("utf-8", "replace").split(), True))
    return None if have is None else [n for n in names if n not in have]


def fetch(names):
    """{name: value (bytes)} from the person's shell; None when no shell answered."""
    def read(raw):
        out = {}
        for row in raw.split(b"\0"):
            k, eq, v = row.partition(b"=")
            if eq and k.decode("ascii", "replace") in names:
                out[k.decode()] = v
        return out
    return _shell_answers(names, "if [ -n \"${%(n)s:-}\" ]; then printf '%%s=%%s\\0' %(n)s \"$%(n)s\"; fi", read)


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
