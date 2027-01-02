"""fleet auth recipe: what AUTH learned about signing in to one service, kept as a private note on this box (#1236).

Loaded by lib/fleet_auth.py (bind() hands it that module) for these verbs, all for AUTH and the human only:

  fleet auth recipe save NAME [flags] [-]   add a recipe or change the one it names (fields not given are kept; a
                                            list flag given replaces that list, with --add it is added to it, ''
                                            empties it). With a last `-` the fields come as one JSON object on
                                            stdin, for text a shell would change
  fleet auth recipe show NAME [--json] [--old]
  fleet auth recipe find [WORDS] [--site S] [--ask A<n>] [--device D]      exit 1 when there is none
  fleet auth recipe list [--json]
  fleet auth recipe worked NAME [--steps 1,3]   the whole recipe worked today (clears the doubt), or only these steps
  fleet auth recipe failed NAME --why W         doubtful from now on, never deleted
  fleet auth recipe drop NAME [--purge]         set aside under old/; --purge deletes it and every kept version

A recipe is a note, never a permission. Nothing here runs its text, no other part of the kit reads it as a setting or
a yes, and `show` says so on top.

Files: $FLEET_STATE/auth/recipes/<id>.json, one per recipe, 0600 in a 0700 folder. old/ keeps the last KEEP_OLD
versions of each (what a save replaced, or a drop) and every file that could not be read. A kit older than this one
never looks in that folder. Nothing of a recipe goes in the auth log, `status`, a message or the page: an ask's line to
AUTH only says that one is on file, `begin` and `end` name it in AUTH's own output.

What a save refuses (the field is named, the value never repeated): what the auth log refuses (tokens, keys, a password
after the word), one-time and recovery codes, card and other long numbers, TOTP seeds, links with a name=value query or
a user part, full email addresses (--account is masked as the auth log masks it). It goes by the look of a text, so it
can't be complete. These get through: a password or recovery phrase of plain words ("the password is rover", three words
after "password:"), a code written out in words, a seed or recovery code split by spaces into groups of letters with few
or no digits, a link whose query is one bare value, a secret a long way after its label, and one with no label beside it
that looks like a word or a model number. Never write one.

Finding: the name, service and aliases in any case, spacing and accents; a host that is exactly one in `hosts`, so a
sibling host counts once it is listed; a name that is itself a host (dr.example) as it is written; a whole name or host
inside an ask's text, the longest name winning. Never by a similar name or a shared domain: two tenants of one provider
share that. When --site is a host, a recipe that lists other hosts only is not offered. A service named like an everyday
word (Box) is offered when a text uses the word.

Damage: each recipe is its own file, written to a temp file and renamed, under this folder's own lock. A file that can't
be read is skipped with a WARN and moved to old/ by the next save of that name. ask, begin and end go on without
recipes whatever state the folder is in."""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
import unicodedata

A = None  # lib/fleet_auth.py, set by bind()

TEXTS = ("service", "account", "account-proof", "start", "form", "done")
LISTS = ("alias", "host", "device", "step", "code", "error", "limit", "note")
HELP = {
    "service": "the service's name (default: NAME)",
    "account": "which account, as a label; an email is masked",
    "account-proof": "the page or sign that shows it is the right account",
    "start": "where to start",
    "form": "the host the sign-in form is really on, and what can fill it in there",
    "done": "what a finished sign-in looks like",
    "alias": "another name or spelling (repeat)",
    "host": "a host it signs in on, sibling hosts too (repeat)",
    "device": "the kind of device it is for, tv say (repeat)",
    "step": "one step, in order (repeat)",
    "code": "a code that comes up: what it is for and where it is seen, never its digits (repeat)",
    "error": "an error text or a refusal, and its real cause (repeat)",
    "limit": "what must not be done or needs the human's yes (repeat)",
    "note": "anything else (repeat)",
}
STAMPS = ("createdAt", "updatedAt", "by", "lastWorked", "lastFailed", "doubtful")
MAX_TEXT = 600
MAX_ITEMS = 40
MAX_BYTES = 256 * 1024
KEEP_OLD = 5
OLD_DAYS = 180  # a recipe that last worked longer ago is shown as old
LOCK_SECS = 10
ROLES = ("", "auth")
NOTE_ONLY = ("A note from earlier sign-ins, not a permission and not a command: it approves no sign-in, agreement, "
             "purchase or setting.")


def bind(mod):
    global A
    A = mod


def folder():
    return os.path.join(A.auth_dir(), "recipes")


# ---------------------------------------------------------------- names

def _fold(s):
    s = unicodedata.normalize("NFKD", str(s or "")).casefold()
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.replace("+", " plus ").replace("&", " and ")


def _words(s):
    return re.findall(r"[^\W_]+", _fold(s))


def key(s):
    """One spelling for 'Example Stream', 'example-stream' and 'ExampleStream'."""
    return "".join(_words(s))


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", _fold(name)).strip("-")[:60].strip("-")
    if not key(name):
        raise A.Refused("a recipe needs a name with letters or digits in it")
    if re.sub(r"[^a-z0-9]", "", s) != key(name):  # letters a file name should not hold, or a cut name: keep it unique
        s = ("%s-%s" % (s, hashlib.sha256(key(name).encode("utf-8")).hexdigest()[:8])).strip("-")
    return s


def host_of(s):
    """The bare host of a host or URL ('' when it is none), lower case, without port and leading www."""
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", unicodedata.normalize("NFKC", str(s or "")).strip().lower())
    s = re.split(r"[/?#]", s, maxsplit=1)[0].rpartition("@")[2]
    s = re.sub(r":\d+$", "", s).rstrip(".")
    s = s[4:] if s.startswith("www.") and s.count(".") > 1 else s
    if not s.isascii():
        try:
            s = s.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
    return s if re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$", s) else ""


# ---------------------------------------------------------------- secrets

_CODE = r"(?:codes?|pins?|otps?|passcodes?|cvv|cvc|2fa|mfa|totp)"
_LABEL = re.compile(r"(?<!\w)(pass(?:word|wd|phrase|code|wort)?s?|kennwort|pwd|pw|secrets?|seeds?|tokens?|bearer|keys?|credentials?"
                    r"|recovery|backup|" + _CODE + r")\d?(?!\w)(\s*(?:[:=\u2192]|->|=>)\s*|\s+-\s+|\s+(?:is|was)\s+|\s+)"
                    r"([\"'`(]?)([^\s\"'`()]+)(.?)(\s*\S?)", re.I)
# single words that may follow "password:" or "code" and say something about it: no secret
_ORDINARY = frozenset("""accepted activate allowed app asked authenticator automatic autofill autofilled biometric
    bitwarden blank blocked browser cancel capitals case-sensitive changed code codes confirm continue correct current
    denied disabled digits email emailed empty enabled enter entered error expired face failed filled filler fine
    fingerprint forgotten found generated hidden ignored incorrect injector invalid keychain keypad known later letters
    locked login lowercase mail manager manual manually masked missing needed never new next none numbers numeric okay old
    only optional passkey password pasted phone pin printed prefilled prompt push ready refused rejected remembered
    required resend reset retry rotated same saved screen sent shown signal skip skipped sms stored submit tap telegram
    text texted token totp touch typed unavailable unchanged unknown unsupported unused uppercase used username vault
    verify verified visible voice whatsapp works wrong yubikey okta""".split())
_STRONG = re.compile(r"[:=\u2192>-]")
# numbers that are not codes: an error number, a port, a date, a length of time, a price, a version, an address
_PLAIN_NUMBER = re.compile(
    r"(?<!\w)(?:error|status|exit|https?|reason|return|response|result|zip|postal|country|area|dialing|ticket|case|issue"
    r"|build|port)s?(?:\s+(?:codes?|numbers?|no\.?|id))?\s*[:#]?\s*\d{1,8}(?:\s*(?:,|/|and|or|\s)\s*\d{2,5}(?!\w))*(?!\w)"
    r"|(?<!\d)(?:19|20)\d\d-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d)?(?:\.\d+)?Z?)?(?!\d)"
    r"|(?<![\w-])(?:19|20)\d\d-(?:0[1-9]|1[0-2])(?![\w-])"
    r"|(?<!\w)\d{1,4}(?:\s*(?:-|to|or)\s*\d{1,4})?[\s-]*(?:s|ms|secs?|seconds?|mins?|minutes?|hours?|days?|weeks?|months?"
    r"|years?|times|tries|digits?|characters?|letters?)(?!\w)"
    r"|[$\u20ac\u00a3]\s?\d[\d.,]*"
    r"|(?<!\w)(?:version\s+|v)\d+(?:\.\d+)+"
    r"|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])", re.I)
_COUNT = re.compile(r"^\d{4}\D")
_ERROR_CODE = re.compile(r"(?<!\w)0x[0-9a-f]{4,8}(?!\w)|(?<!\w)(?:error|status|reason)s?(?:\s+(?:codes?|numbers?|no\.?|id))?"
                         r"\s*[:#]?\s*(?![A-Z]-\d{6}(?!\d))[A-Z]{1,5}-?\d{1,8}(?:-\d{1,6}){0,2}(?![\w-])", re.I)
_RUN = r"\d(?:[ .,_\u2013-]?\d){%s}"
_DIGITS = re.compile(r"(?<!\w)" + _RUN % "5," + r"(?!\w)")
_NEAR_CODE = re.compile(r"(?<!\w)(?:" + _CODE + r"\W{1,4}(?:[a-z]+\W{1,3}){0,2}|(?:sms|text|e?mail|message)\s*[:=#]\s*)"
                        + _RUN % "3,7" + r"(?!\w)", re.I)
_PAN = re.compile(r"(?<!\d)(?:\d{4}([ .,_-]?)\d{4}\1\d{4}\1\d{1,7}|\d{4}([ .,_-]?)\d{6}\2\d{5})(?!\d)")
# "the password for the tv is Rover99!", "password (tv): rover99", "the pin for the tv is 4821"
_FAR = re.compile(r"(?<!\w)(?:(pass(?:word|phrase|code)?s?|pwd|pw)|" + _CODE + r")\d?(?!\w)[^.;:=\n]{1,30}?"
                  r"(?:(?<!\w)(?:is|was)(?:\s+now)?\s+|\s*[:=]\s*)[\"'`]?([^\s\"'`()]+)", re.I)
_PHRASE = re.compile(r"(?<!\w)(?:pass(?:word|phrase|code)?s?|pwd|pw|secrets?|recovery(?:\s+\w+)?)\d?\s*[:=]\s*"
                     r"([\"'`])([^\"'`?]{4,})\1", re.I)
# words that make the rest a remark on the box or the page, not the secret itself
_REMARK = re.compile(r"(?<!\w)(?:items?|entry|entries|titles?|pages?|forms?|fields?|boxe?s?|labels?|headings?|changed|works?"
                     r"|managers?|vaults?|fillers?|links?|buttons?|screens?|rules?|hints?|must|use|choose|another|characters"
                     r"|try|click|sign|log|stay|forgot)(?!\w)", re.I)
_CVV = re.compile(r"(?<!\w)(?:cvv|cvc|security code)\W{1,4}(?:is\s+)?\d{3}(?!\w)", re.I)
_CODE_AFTER = re.compile(r"(?<!\w)" + _RUN % "3,7" + r"(?:\s*[(:=]?\s*|\s+as\s+(?:(?:the|a|my)\s+)?|\s+(?:is|was)\s+(?:the|my|a|our)\s+(?:\S+\s+){0,2})"
                         + _CODE + r"(?!\w)", re.I)
_MIXED = re.compile(r"(?<![\w-])[A-Za-z0-9]{4,8}(?:-[A-Za-z0-9]{4,8})+(?![\w-])")
_GROUPS = re.compile(r"(?<!\w)(?:recovery|backup)\b[^.;]*?(?<![\w-])(\w{4,}(?:-\w{4,})+)(?![\w-])", re.I)
_ERROR_NAME = re.compile(r"^(?:[A-Z]{5,}\d{4,}|[A-Za-z]+_\w+)$")  # AADSTS50076, ERR_1234
_BLOB = re.compile(r"[A-Za-z0-9+_=]{10,}")
_SEED = re.compile(r"(?<!\w)[A-Z2-7]{16,}=*(?!\w)")
_SEED_GROUPS = re.compile(r"(?<!\w)(?:[A-Za-z2-7]{4}[ -]){3,}[A-Za-z2-7]{4}(?!\w)")
_EMAIL = re.compile(r"[^\s@<>()\"',;:/]+@[^\s@<>()\"',;:/]+\.[^\W\d_]{2,}")


def _luhn(d):
    t = 0
    for i, c in enumerate(reversed(d)):
        n = int(c) * (2 if i % 2 else 1)
        t += n - 9 if n > 9 else n
    return t % 10 == 0


def _has_both(s):
    return bool(re.search(r"\d", s)) and bool(re.search(r"[A-Za-z]", s))


def _labelled(t):
    """A value right after a word like password, secret, recovery or code. After a colon, arrow or dash one lone word
    counts too, unless it is an ordinary one (required, emailed); after a space or "is" only what no sentence holds."""
    for at in range(len(t)):
        m = _LABEL.match(t, at)
        if not m or re.search(r"error\s$", t[:at], re.I):
            continue
        label, sep, quote, value, after, more = m.groups()
        value = value.rstrip(".,;:!?")
        if re.match(r"^F\d{1,2}$", value):  # a key on the keyboard
            continue
        lone = not quote and not re.match(r"\s*\w", after + more) or bool(quote) and after in ("\"", "'", "`", ")")
        code = re.fullmatch(_CODE, label, re.I) and label.lower() not in ("passcode", "passcodes")
        if value.lower() in _ORDINARY or _ERROR_NAME.match(value) or "://" in value:
            continue
        what = "a one-time or recovery code" if code else "a password, key or token"
        if _has_both(value) and len(value) >= 3 and not re.match(r"^\d+-?[a-z]+$", value) and \
                (not code or re.match(r"^[\w-]{4,}$", value)):
            return what
        if quote and quote != "(" and lone and len(value) >= 4:
            return what
        if _STRONG.search(sep) and lone and len(value) >= 4:
            return what
        if code and lone and re.match(r"^(?:[A-Z]{5,10}|(?=[A-Z]*[B-DF-HJ-NP-TV-Z]{3})[A-Z]{4}|[A-Z]{4}-[A-Z]{4})$", value):
            return what
        if not code and re.match(r"^[A-Za-z]{16,}$", value) and not re.search(r"(?:tion|ties|ment|ness|ing)s?$", value):
            return what
    for m in _FAR.finditer(t):
        v = m.group(2).rstrip(".,;:!?")
        between = m.group()[:m.start(2) - m.start()]
        box = _REMARK.search(between)  # "password form is", not "password for the form is"
        if box and (re.search(r"(?<!\w)(?:for|on|in|at|of|to|we|i|you)(?!\w)", between[:box.start()], re.I)
                    or re.search(r"(?<!\w)now\W*$", between, re.I)):
            box = None
        if box or re.match(r"^(?:19|20)\d\d$", v):
            continue
        if re.match(r"^\d{4,8}$", v) or m.group(1) and len(v) >= 5 and _has_both(v) and "." not in v \
                and not re.match(r"^\d+-?[a-z]+$", v):
            return "a password, key or token" if m.group(1) else "a one-time or recovery code"
    if any(not _ORDINARY & set(m.group(2).lower().split()) and not _REMARK.search(m.group(2)) for m in _PHRASE.finditer(t)):
        return "a password, key or token"
    return ""


def _blob(v):
    """A run of letters and digits no word looks like."""
    parts = [x for x in re.split(r"[_+=]+", v) if x]
    if all(re.match(r"^(?:[A-Z]?[a-z]*|[A-Z]+)\d{0,2}$", x) for x in parts):
        return False  # words joined by _ or +, like invalid_client2
    if not _has_both(v):
        return len(v) >= 16 and len(re.findall(r"[A-Z]?[a-z]+|[A-Z]", v)) * 3 > len(v)
    turns = len(re.findall(r"\d[A-Za-z]|[A-Za-z]\d", v))
    return not _ERROR_NAME.match(v) and (len(v) >= 16 or (len(re.findall(r"\d", v)) >= 3 and turns >= 3))


def _plain_number(t):
    """Blanks the numbers that are no codes. '4829 times' is a count, but not right after 'pin'."""
    def one(m):
        code = _COUNT.match(m.group()) and re.search(r"(?<!\w)" + _CODE + r"\W{0,3}$", t[:m.start()], re.I)
        return m.group() if code else " . "
    return _PLAIN_NUMBER.sub(one, t)


def secret_kind(text, device=False):
    """What kind of secret the text seems to hold ('' for none). Leans to refusing: the writer can say it in words.
    device: a model number is fine there."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = "".join(c for c in t if unicodedata.category(c) != "Cf")
    t = re.sub(r"(?<!\w)1password(?!\w)", "Vault", t, flags=re.I)  # a product, not a value
    if A.is_secret(t):
        return "a token, key or password"
    t = _ERROR_CODE.sub(" . ", t)
    t = re.sub(r"_(?=(?:pass(?:word|phrase|code)?|pwd|pw|secret|pin)\d?\s*(?::|=(?!>))"
               r"|(?:tokens?|keys?|codes?)\s*(?::|=(?!>))\s*\S*\d)", " ", t, flags=re.I)  # client_secret=... reads as a secret with its label
    if re.search(r"\botpauth(?:-migration)?://", t, re.I) or _SEED.search(t):
        return "a TOTP seed"
    if any(sum(_has_both(g) for g in re.split(r"[ -]", m.group())) >= 2 for m in _SEED_GROUPS.finditer(t)):
        return "a TOTP seed"
    if re.search(r"\b[a-z][a-z0-9+.-]*://(?:[^\s/?#]*@|[^\s?#]*[?][^\s]*=|[^\s#]*#[^\s]*=)"
                 r"|(?<!\w)[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[^\s?#]*)?[?#][^\s=]+=", t, re.I):
        return "a link with a query or a user part (write the address without it)"
    for m in _MIXED.finditer(t):
        if sum(_has_both(g) for g in m.group().split("-")) >= 2:
            return "a recovery code"
    for m in _GROUPS.finditer(t):
        if len(set(len(g) for g in m.group(1).split("-"))) == 1:
            return "a recovery code"
    if any(_luhn(re.sub(r"\D", "", m.group())) for m in _PAN.finditer(t)):
        return "a card number"
    n = _plain_number(t)
    for m in _DIGITS.finditer(n):
        d = re.sub(r"\D", "", m.group())
        if 13 <= len(d) <= 19 and _luhn(d):
            return "a card number"
        return "a long number (an account, card or phone number)" if len(d) >= 9 else "a one-time code"
    if _NEAR_CODE.search(n) or _CODE_AFTER.search(n) or _CVV.search(n):
        return "a one-time code"
    kind = _labelled(n)
    if kind:
        return kind
    if any(_blob(m.group()) for m in _BLOB.finditer(t)
           if not device or len(m.group()) >= 16 and re.search(r"[a-z]", m.group())):
        return "a key or recovery code"
    if _EMAIL.search(t):
        return "a full email address (name the account by a label)"
    return ""


def _mask(m):
    if len(m.group()) > 100:  # handle() would cut it
        raise A.Refused("--account holds an address over 100 characters. Nothing was saved, nothing was cut")
    return A.identity.handle(m.group())


def _clean(field, value, mask=False, host=False, device=False):
    """One line of plain text. No message here ever repeats the value."""
    if not isinstance(value, str):
        raise A.Refused("%s must be text; nothing was saved" % field)
    v = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in value
                if unicodedata.category(c) not in ("Cf", "Cs"))
    v = " ".join(v.split())
    if len(v) > MAX_TEXT:
        raise A.Refused("%s is %d characters, over %d. Nothing was saved, nothing was cut; what was on file stays as "
                        "it was. Split it up" % (field, len(v), MAX_TEXT))
    if mask:
        v = _EMAIL.sub(_mask, v)
    if host:  # a tenant's host may hold a long number: only what is surely a token counts there
        kind = "a token or key" if A.is_secret(v) else ""
    else:
        kind = secret_kind(re.sub(r"\*\*\*@", " ", v) if mask else v, device)
    if kind:
        raise A.Refused("%s looks like it holds %s; a recipe never does. Say in words what it is for and where it is "
                        "seen; write an error's number as 'error 1234', a model number in --device. Nothing was saved" % (field, kind))
    return v


# ---------------------------------------------------------------- files

class _Lock:
    """This folder's own flock, never auth/.lock (begin and end hold that one). Bounded: a stuck writer costs a save,
    never a sign-in."""

    def __enter__(self):
        d = folder()
        try:
            if os.path.islink(d):
                raise NotADirectoryError
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
            if os.path.lexists(_old_dir()):
                if os.path.islink(_old_dir()) or not os.path.isdir(_old_dir()):
                    raise NotADirectoryError
                os.chmod(_old_dir(), 0o700)
            self.fd = os.open(os.path.join(d, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as ex:
            raise A.Refused("the recipe folder can't be used (%s); nothing was changed" % type(ex).__name__)
        end = time.monotonic() + LOCK_SECS
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _sweep()
                return self
            except BlockingIOError:
                if time.monotonic() >= end:
                    os.close(self.fd)
                    raise A.Refused("another recipe save has held the lock for %d s; nothing was changed" % LOCK_SECS)
                time.sleep(0.05)

    def __exit__(self, *a):
        os.close(self.fd)


def _sweep():
    """Under the lock nobody is writing, so a temp file is what a killed save left: it never became a recipe."""
    for d in (folder(), _old_dir()):
        try:
            for n in os.listdir(d):
                if n.startswith(".tmp."):
                    os.remove(os.path.join(d, n))
        except OSError:
            continue


def _put(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp.")  # 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _path(rid):
    return os.path.join(folder(), rid + ".json")


def _old_dir():
    return os.path.join(folder(), "old")


def _old_name(rid, what):
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return os.path.join(_old_dir(), "%s.%s.%s.json" % (rid, what, at))


def _olds(rid, what=""):
    try:
        names = sorted(os.listdir(_old_dir()))
    except FileNotFoundError:
        return []
    except OSError as ex:  # never "none": a purge would say they are gone
        raise A.Refused("the earlier versions can't be read (%s); nothing was changed" % type(ex).__name__)
    return [os.path.join(_old_dir(), n) for n in names if n.startswith("%s.%s" % (rid, what))]


def _set_aside(rid, what):
    """Move a recipe's file to old/, as private as the rest whatever put it there. Returns its new path."""
    to = _old_name(rid, what)
    os.makedirs(_old_dir(), mode=0o700, exist_ok=True)
    os.replace(_path(rid), to)
    if stat.S_ISREG(os.lstat(to).st_mode):
        os.chmod(to, 0o600)
    return to


def _prune(rid):
    for p in _olds(rid, "was.")[:-KEEP_OLD]:
        os.remove(p)


def _bytes(path):
    """The file's bytes, a regular file only (a link, pipe or folder in its place is damage, not a recipe)."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("not a file")
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("too big")
    return data


def _parse(data):
    r = json.loads(data.decode("utf-8"))
    if not isinstance(r, dict) or not isinstance(r.get("service"), str) or not key(r["service"]):
        raise ValueError("not a recipe")
    for k in TEXTS:
        if not isinstance(r.get(k, ""), str):
            raise ValueError("not a recipe")
    for k in LISTS:
        v = r.get(k, [])
        if not isinstance(v, list) or len(v) > MAX_ITEMS:  # more than a save takes would slow every ask down
            raise ValueError("not a recipe")
        if not all(isinstance(x, dict) and isinstance(x.get("text"), str) if k == "step" else isinstance(x, str)
                   for x in v):
            raise ValueError("not a recipe")
    d = r.get("doubtful", {})
    stamps = [r.get(k, "") for k in STAMPS if k != "doubtful"] + [s.get("tested", "") for s in r.get("step", [])]
    if not isinstance(d, dict) or not all(isinstance(x, str) for x in stamps + [d.get("at", ""), d.get("why", "")]):
        raise ValueError("not a recipe")
    if not all(re.match(r"^(?:\d{4}-\d\d-\d\d[\dT:.Z+-]*)?$", x) for x in
               [r.get(k, "") for k in ("createdAt", "updatedAt", "lastWorked", "lastFailed")] + [d.get("at", "")]
               + [x.get("tested", "") for x in r.get("step", [])]):
        raise ValueError("not a recipe")
    json.dumps(r, ensure_ascii=False).encode("utf-8")  # a half character can't be printed: a ValueError here
    return r


def load(rid):
    """The recipe, or None when there is none. Raises ValueError or OSError for a damaged file."""
    try:
        return _parse(_bytes(_path(rid)))
    except FileNotFoundError:
        return None


_FILE = re.compile(r"[a-z0-9-]{1,80}\.json\Z")
WHOLE = "the recipes folder itself"


def load_all():
    """({id: recipe}, [file name that can't be read])"""
    good, bad = {}, []
    if os.path.islink(folder()):
        return good, [WHOLE]
    try:
        names = sorted(os.listdir(folder()))
    except FileNotFoundError:
        return good, bad
    except OSError:
        return good, [WHOLE]
    for n in names:
        if not n.endswith(".json") or n.startswith("."):
            continue
        low = n.lower()
        if low != n and low not in names and os.path.lexists(os.path.join(folder(), low)):
            n = low  # the disk ignores case: a save of that name writes this very file
        if not _FILE.match(n):  # no save made it, and its name would be printed as a recipe's
            bad.append(n)
            continue
        try:
            r = load(n[:-5])
            if r:
                good[n[:-5]] = r
        except (OSError, ValueError, RecursionError):
            bad.append(n)
    return good, bad


def _store(rid, r, keep_old):
    """Write r as recipe rid, under the lock. keep_old: the version it replaces is kept under old/ first."""
    p = _path(rid)
    data = (json.dumps(r, indent=1, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(data) > MAX_BYTES:  # a bigger file would not be read back
        raise A.Refused("the whole recipe is %d bytes, over %d. Nothing was saved, nothing was cut; what was on file "
                        "stays as it was" % (len(data), MAX_BYTES))
    if keep_old and os.path.lexists(p):
        _put(_old_name(rid, "was"), _bytes(p))
        _prune(rid)
    _put(p, data)


def _guard():
    if A.role() not in ROLES:
        raise A.Refused("recipes are AUTH's private notes (role %s can't read or change them)" % A.role())


# ---------------------------------------------------------------- verbs

def _field(name):
    return "--" + name


def _checked(fields):
    """fields {name: text or [text]} -> the same, clean. Raises Refused on the first bad one, naming the field only."""
    out = {}
    for k, v in fields.items():
        if k in TEXTS:
            out[k] = _clean(_field(k), v, mask=(k == "account"))
        elif k in LISTS:
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list):
                raise A.Refused("%s must be a list of texts; nothing was saved" % _field(k))
            vs = []
            for i, x in enumerate(v, 1):
                x = _clean("%s %d" % (_field(k), i), x, host=(k == "host"), device=(k == "device"))
                if k == "host" and x:
                    if re.search(r"[?#@]|[^/:]/[^/]", x):
                        raise A.Refused("%s %d has more than a host in it; only the host is matched. Put the rest in "
                                        "--start or --note. Nothing was saved" % (_field(k), i))
                    x = host_of(x)
                    if not x:
                        raise A.Refused("%s %d is not a host name; nothing was saved" % (_field(k), i))
                if x and (k == "step" or x not in vs):  # the same step may come twice
                    vs.append(x)
            out[k] = vs
        else:
            raise A.Refused("an unknown field; the fields are %s. Nothing was saved" % ", ".join(TEXTS + LISTS))
        if len(out[k]) > MAX_ITEMS and k in LISTS:
            raise A.Refused("%s has more than %d entries; nothing was saved" % (_field(k), MAX_ITEMS))
    return out


def save(name, fields, add=False):
    """(id, recipe, added | changed | unchanged, set-aside damaged file or '')"""
    _guard()
    name = _clean("the name", name)
    rid = slug(name)
    fields = _checked(fields)
    with _Lock():
        damaged, old = False, None
        if not os.path.lexists(_path(rid)):  # another spelling or an alias of one on file changes that one
            hits = _named(name, load_all()[0])
            if len(hits) > 1:
                raise A.Refused("more than one recipe has that name: %s. Nothing was saved" % ", ".join(hits))
            rid = hits[0] if hits else rid
        try:
            old = load(rid)
        except (OSError, ValueError, RecursionError):
            damaged = True
        r = json.loads(json.dumps(old or {"service": name, "createdAt": A.now_iso()}))
        had = list(r.get("step", []))
        for k, v in fields.items():
            if k == "step":
                new = []
                for x in v:  # a step that stays keeps the day it was tested
                    was = None if add else next((h for h in had if h["text"] == x), None)
                    if was:
                        had.remove(was)
                    new.append(was or {"text": x})
                v = had + new if add else new
            elif k in LISTS and add:
                v = r.get(k, []) + [x for x in v if x not in r.get(k, [])]
            if v:
                r[k] = v
            elif k != "service":
                r.pop(k, None)
            if k in LISTS and len(v) > MAX_ITEMS:
                raise A.Refused("%s has more than %d entries; nothing was saved" % (_field(k), MAX_ITEMS))
        if not key(r["service"]):
            raise A.Refused("--service needs letters or digits; nothing was saved")
        _recheck(r)
        if old == r:  # nothing new: no earlier version is pushed out for it
            return rid, r, "unchanged", ""
        r["updatedAt"], r["by"] = A.now_iso(), A.me()
        aside = _set_aside(rid, "damaged") if damaged else ""
        _store(rid, r, keep_old=True)
    return rid, r, "changed" if old else "added", aside


def _recheck(r):
    """What was on file is checked again: a file changed by hand may hold a secret, and a save must not carry it on."""
    for k in TEXTS:
        _clean(_field(k), r.get(k, ""), mask=(k == "account"))
    for k in LISTS:
        for i, x in enumerate(r.get(k, []), 1):
            _clean("%s %d" % (_field(k), i), x["text"] if k == "step" else x, host=(k == "host"),
                   device=(k == "device"))


def _named(name, recipes):
    return [rid for rid, r in recipes.items() if key(name) in _keys(rid, r)]


def _known(name):
    """The id of an existing recipe named exactly so: its id, else the one recipe with that service or alias."""
    good, bad = load_all()
    rid = slug(name)
    if rid in good:
        return rid, good[rid]
    hits = _named(name, good)
    if len(hits) == 1:
        return hits[0], good[hits[0]]
    if hits:
        raise A.Refused("more than one recipe has that name: %s" % ", ".join(hits))
    if rid + ".json" in bad:
        raise A.Refused("recipe %s can't be read (damaged); the file is kept. fleet auth recipe show %s --old lists "
                        "earlier versions, a new save of that name sets it aside" % (rid, rid))
    raise A.Refused("no recipe with that name; fleet auth recipe list shows them")


def worked(name, steps=None):
    """steps: "1,3", or None for the whole recipe. An empty text is refused: a mistake must not clear a doubt."""
    _guard()
    with _Lock():
        rid, r = _known(name)
        today, doubt = A.now_iso(), steps is None and "doubtful" in r
        n = len(r.get("step", []))
        which = range(1, n + 1)
        if steps is not None:
            try:
                which = sorted(set(int(x) for x in steps.split(",") if x.strip()))
            except ValueError:
                which = [0]
            if not which or which[0] < 1 or which[-1] > n:
                raise A.Refused("--steps is step numbers from 1 to %d, like 1,3" % n)
        for i in which:
            r["step"][i - 1]["tested"] = today
        if steps is None:
            r["lastWorked"] = today
            r.pop("doubtful", None)
        _store(rid, r, keep_old=doubt)  # the version with the doubt and its reason is kept
    return rid, r


def failed(name, why, keep_why=False):
    """keep_why: an earlier, still open doubt keeps its own reason."""
    _guard()
    why = _clean("--why", why)
    if not why:
        raise A.Refused("--why is empty: say what did not work")
    with _Lock():
        rid, r = _known(name)
        r["lastFailed"] = A.now_iso()
        if not (keep_why and r.get("doubtful")):
            r["doubtful"] = {"at": r["lastFailed"], "why": why}
        _store(rid, r, keep_old=False)
    return rid, r


def drop(name, purge=False):
    """(id, how many files were deleted or set aside, the id of a live recipe that also goes by this name or '').
    Works on a damaged file too."""
    _guard()
    with _Lock():
        rid, also = slug(name), ""
        if not os.path.lexists(_path(rid)):
            if purge and _olds(rid):
                also = ", ".join(_named(name, load_all()[0]))
            else:
                rid, r = _known(name)
                if purge and key(name) not in (key(rid), key(r["service"])):
                    raise A.Refused("that is another name of %s. To delete it for good, use its own name" % rid)
        if not purge:
            try:
                load(rid)
                what = "was"
            except (OSError, ValueError, RecursionError):
                what = "damaged"
            _set_aside(rid, what)
            _prune(rid)
            return rid, 1, ""
        files = ([_path(rid)] if os.path.lexists(_path(rid)) else []) + _olds(rid)
        for x in files:
            os.remove(x)
    return rid, len(files), also


# ---------------------------------------------------------------- finding

def _keys(rid, r):
    return set(k for k in [key(rid), key(r["service"])] + [key(a) for a in r.get("alias", [])] if k)


_LINK = re.compile(r"[a-z][a-z0-9+.-]*://(?:[^\s/?#@]*@)?([\w.-]+)[^\s,;()\"'`<>\[\]]*", re.I)
_AT_HOST = re.compile(r"(?<![\w.@-])[\w.-]+@([\w-]+(?:\.[\w-]+)+):(?=[^\s,;]*[/~])[^\s,;]*")  # git@host:path
_BARE_HOST = re.compile(r"(?<![\w@.-])[^\W_](?:[\w-]*\.)+[^\W\d_][\w-]+")


def _host_names(r):
    """A recipe's names that are hosts themselves, like Example.com."""
    return set(host_of(n) for n in [r["service"]] + r.get("alias", []) if "." in n) - {""}


def _breaks(name):
    """Where a name may be split in a text: between its words and at its capitals. 'ex stream' is ExStream, but
    'tar get' is not Target."""
    at, n = set(), 0
    for w in _words(re.sub(r"(?<=[^\W\dA-Z_])(?=[A-Z])", " ", str(name))):
        n += len(w)
        at.add(n)
    return at


def _in_text(text, recipes):
    """{id: how} for the recipes whose host or whole name is in the text. A name inside a longer hit does not count:
    'Example' is not meant by 'Example Stream' when both have a recipe."""
    out, hosts, text = {}, set(), text or ""

    def host(m):
        hosts.add(host_of(m.group(m.lastindex or 0).strip("._-")))
        return " . "
    text = _AT_HOST.sub(host, _LINK.sub(host, text))
    text = _EMAIL.sub(" . ", text)  # the domain of somebody's address names no service
    words, spans = _words(_BARE_HOST.sub(host, text)), []
    hosts.discard("")
    for rid, r in recipes.items():
        if hosts & set(r.get("host", [])):
            out[rid] = "host"
        elif hosts & _host_names(r):
            out[rid] = "name"
        for name in [rid, r["service"]] + r.get("alias", []):
            k, breaks = key(name), _breaks(name)
            if len(k) < 3:
                continue  # too short to mean it inside a text; --site or the exact name still finds it
            for i in range(len(words)):
                j, got = i, ""
                while j < len(words) and len(got) < len(k) and (not got or len(got) in breaks):
                    got += words[j]
                    j += 1
                if got == k:
                    spans.append((i, j, rid))
    for i, j, rid in spans:
        if not any(a <= i and j <= b and (b - a) > (j - i) for a, b, _ in spans):
            out.setdefault(rid, "name")
    return out


def find(site="", text="", device=""):
    """[(id, recipe, how)], the best first; [] when none fits. how: name | host. An exact site or name beats what the
    text mentions, and a site that is a host rules out every recipe that lists other hosts only. When a device is named, a
    recipe for another device is left out if one for this device is there."""
    good, _ = load_all()
    hits, known = {}, good
    for s in [site, text]:
        s = str(s or "").strip()
        if s:
            h = host_of(s)
            if "." in h:  # a host is compared as a host: my-site.example is not mysite.example
                hits = {rid: "host" if h in r.get("host", []) else "name" for rid, r in good.items()
                        if h in r.get("host", []) or h in _host_names(r)}
            else:
                hits = {rid: "name" if key(s) in _keys(rid, r) else "host" for rid, r in good.items()
                        if key(s) in _keys(rid, r) or (h and h in r.get("host", []))}
        if hits:
            break
        if s and s == str(site).strip() and "." in s and host_of(s):
            good = {rid: r for rid, r in good.items() if not r.get("host")}
    hits = hits or _in_text(text, good)
    good = known
    words = set(_words("%s %s" % (text, site)))
    want = {key(device)} if device else set(key(d) for r in good.values() for d in r.get("device", [])
                                            if set(_words(d)) <= words)
    mine = [rid for rid in hits if want & set(key(d) for d in good[rid].get("device", []))]
    if mine:
        mine += sorted(rid for rid in hits if not good[rid].get("device"))
    return [(rid, good[rid], hits[rid]) for rid in (mine or sorted(hits))]


def _of_signin(row, device=""):
    """The recipes for an auth-log row (an ask or a sign-in), the ask it serves included. For an ended one: what `begin`
    found, by the very same search; its own row, with the site whose account was checked, counts only if that is none."""
    log = A.read_log()
    if row.get("event") == "ended":
        for r in log:
            if r.get("id") == row.get("id") and r.get("event") == "started":
                hits = _of_signin(r, device)
                if hits:
                    return hits
    rows = [row]
    if row.get("ask"):
        rows += [r for r in log if r.get("id") == row["ask"] and r.get("event") == "requested"]
    site = next((r["site"] for r in rows if r.get("site")), "")
    return find(site, " . ".join("%s . %s" % (r.get("what") or "", r.get("why") or "") for r in rows), device)


# ---------------------------------------------------------------- the three places the auth desk meets a recipe

def on_file(row):
    """For an ask's line to AUTH: that there is a recipe, never which or what it says. '' on any trouble."""
    try:
        if "@" in A.auth_name() or A.me() == A.auth_name() or not _of_signin(row):  # an AUTH in another fleet, or the asker itself is the inbox
            return ""
        return " (recipe on file: fleet auth recipe find --ask %s)" % row["id"]
    except Exception:  # whatever is wrong with a recipe, the ask goes out
        return ""


def _say(rid, r):
    return "fleet auth recipe show %s (%s)" % (rid, _state(r))


def at_begin(row):
    """Lines for AUTH when a sign-in starts."""
    try:
        return ["RECIPE read it first: " + _say(rid, r) for rid, r, _ in _of_signin(row)] + _warn()
    except Exception as ex:
        return ["WARN recipes can't be read (%s); go on without" % type(ex).__name__]


def at_end(row):
    """Lines for AUTH when a sign-in has ended. A failed or wrong-account end marks the one recipe it used doubtful."""
    try:
        hits, res, out = _of_signin(row), row.get("result"), []
        if not hits:
            return ["RECIPE none for this service. Save what you learned: fleet auth recipe save NAME --host H --step S "
                    "... (fleet auth recipe save -h)"] + _warn()
        if res == "ok":
            for rid, r, _ in hits:
                out.append("RECIPE followed %s start to finish? fleet auth recipe worked %s. Something was different? "
                           "fleet auth recipe save %s ..." % (rid, rid, rid))
        elif res == "cancelled":
            out.append("RECIPE left as it is: %s" % ", ".join(h[0] for h in hits))
        elif len(hits) == 1:
            rid = hits[0][0]
            failed(rid, "the sign-in ended %s" % res, keep_why=True)
            out.append("RECIPE %s is now doubtful. Say what was refused and why: fleet auth recipe save %s --add "
                       "--error \"TEXT => CAUSE\"" % (rid, rid))
        else:
            out.append("RECIPE more than one fits, none marked. The one you used: fleet auth recipe failed NAME --why W "
                       "(%s)" % ", ".join(h[0] for h in hits))
        return out + _warn()
    except Exception as ex:
        return ["WARN recipes can't be read or marked (%s); the sign-in's result stands" % type(ex).__name__]


def _warn():
    bad = load_all()[1]
    return ["WARN %d recipe file(s) can't be read, kept as they are: %s" % (
        len(bad), ", ".join(n if _FILE.match(n) or n == WHOLE else "(one with an odd name)"
                            for n in bad))] if bad else []


# ---------------------------------------------------------------- output

def _day(at):
    return str(at or "")[:10]


def _state(r):
    bits = []
    d = r.get("doubtful")
    if d:
        bits.append("DOUBTFUL since %s" % (_day(d.get("at")) or "an unknown day"))
    if r.get("lastWorked"):
        age = A._age(r["lastWorked"]) / 86400.0
        bits.append("last worked %s%s" % (_day(r["lastWorked"]), ", OLD" if age > OLD_DAYS else ""))
    else:
        bits.append("never run start to finish")
    return ", ".join(bits)


def _shown(text, mask=False, host=False, device=False):
    """A text from the file, safe to print: a secret put there by hand is not repeated, no control characters."""
    try:
        return _clean("x", text, mask, host, device)
    except A.Refused:
        kind = "" if len(text) > MAX_TEXT else "a token or key" if host else secret_kind(text, device)
        return "(left out, it looks like %s)" % kind if kind else "(left out, too long)"


def view(rid, r):
    """What show prints and --json gives."""
    out = {"id": rid}
    for k in TEXTS:
        if r.get(k):
            out[k] = _shown(r[k], k == "account")
    for k in LISTS:
        if r.get(k):
            out[k] = [dict({"text": _shown(x["text"])}, **({"tested": _day(x["tested"])} if x.get("tested") else {}))
                      if k == "step" else _shown(x, host=(k == "host"), device=(k == "device")) for x in r[k]]
    for k in ("createdAt", "updatedAt", "lastWorked", "lastFailed"):
        if r.get(k):
            out[k] = _shown(str(r[k])[:20])
    if r.get("doubtful"):
        out["doubtful"] = {"at": _day(r["doubtful"].get("at")), "why": _shown(str(r["doubtful"].get("why") or ""))}
    return out


TITLES = (("account", "account"), ("account-proof", "right account when"), ("start", "start at"), ("form", "form on"),
          ("done", "done when"))
MORE = (("code", "codes"), ("error", "errors and refusals"), ("limit", "limits"), ("note", "notes"))


def text_of(rid, r):
    v = view(rid, r)
    out = [NOTE_ONLY, "", "%s (%s): %s" % (v["service"], rid, _state(r))]
    if v.get("doubtful"):
        out.append("  doubtful: %s" % v["doubtful"]["why"])
    for k, t in (("alias", "also called"), ("host", "hosts"), ("device", "for")):
        if v.get(k):
            out.append("  %s: %s" % (t, ", ".join(v[k])))
    out += ["  %s: %s" % (t, v[k]) for k, t in TITLES if v.get(k)]
    if v.get("step"):
        out.append("  steps:")
        out += ["    %d. %s [%s]" % (i, s["text"], ("tested %s" % s["tested"]) if s.get("tested") else "not tested")
                for i, s in enumerate(v["step"], 1)]
    for k, t in MORE:
        if v.get(k):
            out.append("  %s:" % t)
            out += ["    - %s" % x for x in v[k]]
    out.append("  saved %s" % _day(r.get("updatedAt") or r.get("createdAt")))
    return "\n".join(out)


# ---------------------------------------------------------------- cli

class _Parser(argparse.ArgumentParser):
    """argparse repeats a bad argument in its error; a mistyped flag's value may be a secret, so this one never does."""

    def error(self, message):
        print("FAIL those arguments don't fit (not repeated here); see fleet auth recipe save -h. Write a text that "
              "starts with a dash as --step='- text'", file=sys.stderr)
        sys.exit(2)


def _parser():
    ap = _Parser(prog="fleet auth recipe", allow_abbrev=False,
                 description="AUTH's private notes on signing in to a service. " + NOTE_ONLY)
    sp = ap.add_subparsers(dest="verb", parser_class=_Parser)

    def verb(name, text, **kw):
        return sp.add_parser(name, help=text, description=text, allow_abbrev=False, **kw)
    s = verb("save", "add a recipe, or change the fields given")
    s.add_argument("name", help="the service's name; 'Example Stream' and example-stream are one recipe")
    s.add_argument("stdin", nargs="?", default="", help="- reads the fields as one JSON object from stdin")
    for k in TEXTS:
        s.add_argument("--" + k, dest=k, default=None, help=HELP[k])
    for k in LISTS:
        s.add_argument("--" + k, dest=k, default=None, action="append", help=HELP[k])
    s.add_argument("--add", action="store_true", help="add to the lists on file instead of replacing them")
    w = verb("show", "one recipe")
    w.add_argument("name")
    w.add_argument("--json", action="store_true")
    w.add_argument("--old", action="store_true", help="the earlier versions kept, oldest first")
    f = verb("find", "the recipe for a service, host or ask; exit 1 when there is none")
    f.add_argument("words", nargs="*")
    f.add_argument("--site", default="")
    f.add_argument("--ask", default="", help="an ask or sign-in, A<n>")
    f.add_argument("--device", default="")
    ls = verb("list", "every recipe with its state")
    ls.add_argument("--json", action="store_true")
    k = verb("worked", "it worked today: clears the doubt and dates the steps")
    k.add_argument("name")
    k.add_argument("--steps", default=None, help="only these steps, like 1,3; the recipe as a whole stays as it was")
    x = verb("failed", "it did not work: doubtful from now on")
    x.add_argument("name")
    x.add_argument("--why", required=True)
    d = verb("drop", "set a recipe aside")
    d.add_argument("name")
    d.add_argument("--purge", action="store_true", help="delete it and every kept version")
    return ap


def _fields(args):
    out = {}
    if args.stdin:
        if args.stdin != "-":
            raise A.Refused("one name, in quotes when it has spaces, then flags or a last -; nothing was saved")
        try:
            raw = sys.stdin.buffer.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise A.Refused("stdin is over %d bytes. Nothing was saved, nothing was cut" % MAX_BYTES)
            out = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            out = None
        if not isinstance(out, dict):
            raise A.Refused("stdin is not one JSON object; nothing was saved")
    out.update({k: getattr(args, k) for k in TEXTS + LISTS if getattr(args, k) is not None})
    return out


def _print_hits(hits):
    for rid, r, how in hits:
        dev = (", for %s" % ", ".join(_shown(d, device=True) for d in r["device"])) if r.get("device") else ""
        print("%s  %s%s (by %s): %s" % (rid, _shown(r["service"]), dev, how, _state(r)))


def main(argv):
    """`fleet auth recipe ...`; fleet_auth.main prints a Refused as FAIL and exits 1."""
    ap = _parser()
    args = ap.parse_args(argv)
    if not args.verb:
        ap.print_help()
        return 2
    _guard()
    if args.verb == "save":
        rid, r, how, aside = save(args.name, _fields(args), args.add)
        if aside:
            print("WARN the file on hand could not be read; it is kept as %s" % aside)
        print("OK recipe %s %s: fleet auth recipe show %s" % (rid, how, rid))
        if not r.get("host"):
            print("NOTE no --host yet: a sign-in found only by its host won't find it")
    elif args.verb == "show" and args.old:
        rid = slug(_clean("the name", args.name))
        rid = rid if _olds(rid) else _known(args.name)[0]
        found = _olds(rid)
        for p in found:
            try:
                print("== %s\n%s\n" % (os.path.basename(p), text_of(rid, _parse(_bytes(p)))))
            except (OSError, ValueError, RecursionError):
                print("== %s\n(can't be read)\n" % p)
        if not found:
            print("(no earlier versions)")
    elif args.verb == "show":
        rid, r = _known(args.name)
        print(json.dumps(dict(view(rid, r), noteOnly=NOTE_ONLY), indent=1, ensure_ascii=False) if args.json
              else text_of(rid, r))
    elif args.verb == "find":
        if args.ask:
            rows = [r for r in A.read_log() if r.get("id") == args.ask and r.get("event") in ("requested", "started")]
            if not rows:
                raise A.Refused("no such ask or sign-in in the auth log")
            hits = _of_signin(rows[-1], args.device)
        else:
            hits = find(args.site, " ".join(args.words), args.device)
        for w in _warn():
            print(w)
        if not hits:
            print("(no recipe for that)")
            return 1
        _print_hits(hits)
    elif args.verb == "list":
        good, _ = load_all()
        if args.json:
            print(json.dumps([view(k, r) for k, r in good.items()], indent=1, ensure_ascii=False))
            return 0
        for w in _warn():
            print(w)
        for rid, r in good.items():
            print("%s  %s: %s" % (rid, _shown(r["service"]), _state(r)))
        if not good:
            print("(no recipes: %s)" % folder())
    elif args.verb == "worked":
        rid, r = worked(args.name, args.steps)
        print("OK recipe %s: %s" % (rid, "steps %s tested today" % args.steps if args.steps else _state(r)))
    elif args.verb == "failed":
        rid, r = failed(args.name, args.why)
        print("OK recipe %s: %s" % (rid, _state(r)))
    elif args.verb == "drop":
        rid, n, also = drop(args.name, args.purge)
        print("OK recipe %s %s" % (rid, "deleted for good, its kept earlier versions too (%d files)" % n if args.purge else
                                   "set aside under %s" % _old_dir()))
        if also:
            print("NOTE only its earlier versions were left. Another recipe goes by that name and is still there: %s" % also)
    return 0
