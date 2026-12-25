#!/usr/bin/env python3
"""Copy a few named parts of a home folder for a throwaway test VM, and prove nothing private is in the copy (#920).

    desk_trim_setup_copy.py copy  --list LIST.json --home SRC --vm-home /home/tafk --out DIR [--swaps SWAPS.json]
    desk_trim_setup_copy.py check --out DIR --list LIST.json --scrub CMD [--gitleaks PATH|none] [--vm-home P]
    desk_trim_setup_copy.py plant --out DIR --list LIST.json --scrub CMD --term-file F [--gitleaks PATH|none]
    desk_trim_setup_copy.py manifest --out DIR --list LIST.json --scrub CMD [--gitleaks PATH|none] [--vm-home P]
    desk_trim_setup_copy.py verify --out DIR --manifest F   every file matches and nothing else is there

LIST.json is {"items": [{"src", "dest", "kind", ...}], "allowed": [{"dest", "sha256", "reason"}]}; src and dest are
relative to the home. Kinds: text ("rewriteHome": true), skills, json-keys ("keys"), toml-tables ("keep"), mcp.
SWAPS.json is [{"dest", "find", "replace"}], same length, done last. Only listed items are written, links are resolved
and written as regular files, and the REFUSED names below cannot be turned off. A matched value is never printed.

manifest prints "sha256  size  path" per file, sorted. It first takes its own copy of the bytes in --out, runs the whole
check on that copy, and prints the rows of that same copy. If the check fails it prints no row, puts the report on
stderr and exits 1, so a file that changed after an earlier check gets no manifest.

The second pass of check looks for mail addresses, phone numbers, home paths, UUIDs, private key headers, passwords in
a URL, and random strings. Random means one of these:
  - 24 or more hex characters at 3.0 bits per character or more, in one piece or as pairs or fours with a separator
  - in a run of base64 characters (both alphabets), any 20 letters and digits in a row at 3.5 bits or more that keep
    changing between lower case, upper case and digit: 7 or more of the 19 steps with 1 digit or more, or 5 or more
    steps with 3 digits or more if the letters are all one case
  - in such a run, any 20 letters and digits in a row at 3.5 bits or more (3.0 if all one case) where 13 or fewer of
    the 19 steps (10 or fewer if upper and lower case change places 1 to 5 times) are letter pairs that are common in
    English words (PAIRS); this is the rule for strings with no digit
Each line is read as it is and also decoded: backslash escapes, percent codes and HTML codes resolved, odd spaces,
dashes and letter forms made plain, a line that ends in a backslash joined to the next, and all of these together until
nothing changes. The keys and strings of a file that parses as JSON or TOML (TOML needs Python 3.11) are read too, and
such a hit has "value" where the line number would be. "allowed" names the sha256 of one value in one file, in the form
the file has it; it does not work for a key header or for a file that is not plain UTF-8.

Exit 0 is good, 1 is a refusal or a failed check, 2 is wrong usage. Python 3.9, stdlib only.
"""
import argparse
import fnmatch
import hashlib
import html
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
import tempfile
import unicodedata
import urllib.parse

try:
    import tomllib
except ImportError:  # before Python 3.11: views() alone resolves the escapes and joins the lines
    tomllib = None

STUB = "test stub"
REFUSED = ["agents.work.md", "*credential*", ".claude.json*", "history*", "*.jsonl", "secrets.*", ".env*", "*.pem",
           "*.key", "id_*", "helpers.json", "outbox.json", "inbox.toml", "relay.json", "*relay*key*", "*relay*token*",
           "*relay*secret*", ".gitleaks.toml", ".gitleaksignore",
           ".netrc*", "_netrc", ".npmrc*", ".yarnrc*", ".pypirc*", ".pgpass*", "pgpass.conf", ".my.cnf", ".mylogin.cnf",
           ".dockercfg", ".s3cfg", ".boto", ".htpasswd", ".vault-token", ".terraformrc", ".curlrc", ".wgetrc",
           "kubeconfig", "*.kubeconfig", "*.p12", "*.pfx", "*.p8", "*.ppk", "*.jks", "*.keystore", "*.keytab", "*.kdbx",
           "*.ovpn", ".*history", "*_history", ".histfile", ".lesshst", ".viminfo"]
REFUSED_PARTS = [".ssh", "gh", ".gnupg", ".aws", ".kube", ".docker", ".azure", ".password-store", ".zsh_sessions"]
REFUSED_RUNS = [[".local", "state", "fleet"], [".config", "gcloud"]]
KIND_KEYS = {"text": {"rewriteHome"}, "skills": set(), "json-keys": {"keys"}, "toml-tables": {"keep"}, "mcp": set()}
VALUE_RULES = ["mail", "phone", "home-path", "uuid", "random", "password", "private-key"]
TOOL_TIMEOUT = 600


class Refuse(Exception):
    """A stop with a message that is safe to print."""


# names and paths

def refused_name(rel):
    """The pattern that refuses this path, or None. A skill's own folder name is only held to REFUSED_PARTS."""
    parts = [p.casefold() for p in rel.split("/") if p]
    for run in REFUSED_RUNS:
        if any(parts[i:i + len(run)] == run for i in range(len(parts))):
            return "/".join(run)
    for i, part in enumerate(parts):
        if part in REFUSED_PARTS:
            return part
        if i == len(parts) - 2 and parts[-1] == "skill.md":
            continue
        for pattern in REFUSED:
            if fnmatch.fnmatchcase(part, pattern):
                return pattern
    return None


def stop_if_refused(rel, what):
    hit = refused_name(rel)
    if hit:
        raise Refuse("%s (rule %s)" % (what, hit))


def good_rel(rel):
    if not isinstance(rel, str) or not rel or any(ord(c) < 32 or ord(c) == 127 for c in rel):
        return False
    try:
        rel.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not any(p in ("", ".", "..", "~") for p in rel.split("/"))


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def resolve(home, rel, who):
    """The real file or folder behind home/rel. Every link on the way is held to the refused names."""
    real_home = os.path.realpath(home)
    parts = rel.split("/")
    for i in range(1, len(parts) + 1):
        path, hops = os.path.join(home, *parts[:i]), 0
        while os.path.islink(path) and hops < 40:
            path = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(path)))
            hops += 1
            base = next((h for h in (home, real_home) if inside(path, h)), os.path.dirname(path))
            stop_if_refused(os.path.relpath(path, base), who + ": refused name in link target")
    real = os.path.realpath(os.path.join(home, rel))
    if not inside(real, real_home):
        raise Refuse(who + ": the link points outside the home")
    stop_if_refused(os.path.relpath(real, real_home), who + ": refused name in link target")
    if not os.path.exists(real):
        raise Refuse(who + ": src is not there")
    return real


def decode(data):
    """Plain UTF-8 text, or None."""
    if b"\0" in data:  # also every git-crypt header, and UTF-16
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refuse("not a regular file")
        return f.read()


def read_text(path, who):
    text = decode(read_bytes(path))
    if text is None:
        raise Refuse(who + ": not plain UTF-8 text")
    return text


def load_json(path, who):
    try:
        return json.loads(read_text(os.path.realpath(path), who))
    except ValueError:
        raise Refuse(who + ": not valid JSON")


def strings(obj, keys):
    return isinstance(obj, dict) and set(obj) == keys and all(isinstance(v, str) for v in obj.values())


def load_list(path):
    doc = load_json(path, "list")
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list) or not doc["items"]:
        raise Refuse('list: needs "items"')
    if set(doc) - {"items", "allowed"}:
        raise Refuse("list: unknown key")
    seen = []
    for n, item in enumerate(doc["items"], 1):
        who = "item %d" % n
        if not isinstance(item, dict) or item.get("kind") not in KIND_KEYS:
            raise Refuse(who + ": unknown kind")
        if set(item) - {"src", "dest", "kind"} - KIND_KEYS[item["kind"]]:
            raise Refuse(who + ": unknown key")
        for field in ("src", "dest"):
            if not good_rel(item.get(field)):
                raise Refuse('%s: %s must be a relative path with no ".."' % (who, field))
            stop_if_refused(item[field], "%s: refused name in %s" % (who, field))
        if not isinstance(item.get("rewriteHome", False), bool):
            raise Refuse(who + ": rewriteHome must be true or false")
        for field in KIND_KEYS[item["kind"]] & {"keys", "keep"}:
            names = item.get(field)
            if not isinstance(names, list) or not names or not all(isinstance(k, str) and k for k in names):
                raise Refuse("%s: %s must be a list of names" % (who, field))
        low = item["dest"].casefold()
        if any(inside(low, s) or inside(s, low) for s in seen):
            raise Refuse(who + ": same dest as another item, or inside it")
        seen.append(low)
    allowed = doc.get("allowed", [])
    for n, a in enumerate(allowed if isinstance(allowed, list) else [None], 1):
        ok = strings(a, {"dest", "sha256", "reason"})
        if not ok or not re.fullmatch("[0-9a-f]{64}", a["sha256"]) or not a["reason"].strip():
            raise Refuse("allowed %d: needs dest, sha256 (64 lower case hex) and a reason" % n)
    return doc["items"], [(a["dest"], a["sha256"]) for a in allowed]


# kinds: each turns the source text into what may be kept, and leaves its own output unchanged

ESCAPES = {"0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r",
           "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0",
           "L": "\u2028", "P": "\u2029"}


def yaml_quoted(text, bad):
    quote, out, i = text[0], [], 1
    while i < len(text):
        c = text[i]
        if c == quote:
            if quote == "'" and text[i + 1:i + 2] == "'":
                out.append("'")
                i += 2
                continue
            if not re.match(r"\s*(?:\n|$)|\s+#", text[i + 1:]):
                raise bad
            return "".join(out)
        if c in " \t\n":
            gap = re.match(r"[ \t\n]+", text[i:]).group()
            breaks = gap.count("\n")
            out.append(gap if not breaks else " " if breaks == 1 else "\n" * (breaks - 1))
            i += len(gap)
        elif c == "\\" and quote == '"':
            nxt = text[i + 1:i + 2]
            width = {"x": 2, "u": 4, "U": 8}.get(nxt)
            if nxt == "\n":
                i += 2 + len(re.match(r"[ \t]*", text[i + 2:]).group())
            elif width:
                digits = text[i + 2:i + 2 + width]
                if not re.fullmatch("[0-9a-fA-F]{%d}" % width, digits) or int(digits, 16) > 0x10ffff:
                    raise bad
                out.append(chr(int(digits, 16)))
                i += 2 + width
            elif nxt in ESCAPES and nxt:
                out.append(ESCAPES[nxt])
                i += 2
            else:
                raise bad
        else:
            out.append(c)
            i += 1
    raise bad


def yaml_block(head, lines, bad):
    mode = re.fullmatch(r"([>|])(?:([+-])?([1-9])?|([1-9])([+-]))\s*(?:\s#.*)?", head)
    if not mode:
        raise bad
    chomp, indent = mode.group(2) or mode.group(5), mode.group(3) or mode.group(4)
    full = [ln for ln in lines if ln.strip()]
    width = int(indent) if indent else len(full[0]) - len(full[0].lstrip(" ")) if full else 0
    if full and (not width or any(ln[:width].strip(" ") for ln in full)):
        raise bad
    body = [ln[width:] for ln in lines]
    tail = 0
    while body and not body[-1].strip():
        body.pop()
        tail += 1
    if mode.group(1) == "|":
        text = "\n".join(body)
    else:
        text, blanks, last = "", 0, None
        for ln in body:
            if not ln:
                blanks += 1
                continue
            if last is None:
                text += "\n" * blanks
            elif ln[0] in " \t" or last[0] in " \t":
                text += "\n" * (blanks + 1)
            else:
                text += "\n" * blanks or " "
            text, blanks, last = text + ln, 0, ln
    if not body:
        return "\n" * tail if chomp == "+" else ""
    return text + ("" if chomp == "-" else "\n" * (tail + 1) if chomp == "+" else "\n")


def yaml_value(head, lines, bad):
    if head[:1] in (">", "|"):
        return yaml_block(head, lines, bad)
    text = "\n".join([head] + lines).strip()
    if text[:1] in ("'", '"'):
        return yaml_quoted(text, bad)
    if text[:1] and text[0] in "&*!{[%@`":
        raise bad
    parts = [re.sub(r"(?:^|\s)#.*", "", ln).strip() for ln in text.split("\n")]
    return re.sub(r"\n+", lambda m: " " if len(m.group()) == 1 else m.group()[1:], "\n".join(parts).strip())


def keep_skill(item, text, who):
    """Only name and description of the frontmatter, as JSON strings (which are YAML too), and a one-line body."""
    bad = Refuse(who + ": frontmatter that cannot be read")
    lines = [ln.rstrip("\r") for ln in text.lstrip("\ufeff").split("\n")]
    found = {}
    if lines[0].rstrip() == "---":
        end = next((i for i, ln in enumerate(lines[1:], 1) if ln.rstrip() == "---"), None)
        if end is None:
            raise bad
        i = 1
        while i < end:
            stop = i + 1
            while stop < end and (not lines[stop].strip() or lines[stop][0] in " \t"):
                stop += 1
            m = re.match(r"""(["']?)(name|description)\1\s*:(?:\s+(.*)|$)""", lines[i])
            if m:
                if m.group(2) in found:
                    raise bad
                found[m.group(2)] = yaml_value((m.group(3) or "").strip(), lines[i + 1:stop], bad)
            i = stop
    head = ["%s: %s\n" % (k, json.dumps(found[k], ensure_ascii=False)) for k in ("name", "description") if k in found]
    return "---\n%s---\n%s\n" % ("".join(head), STUB)


def parse_json(text, who):
    try:
        return json.loads(text)
    except ValueError:
        raise Refuse(who + ": not valid JSON")


def dump_json(doc):
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def keep_json(item, text, who):
    doc, out = parse_json(text, who), {}
    if not isinstance(doc, dict):
        raise Refuse(who + ": not a JSON object")
    for dotted in item["keys"]:
        path, node = dotted.split("."), doc
        for part in path:
            node = node.get(part, KeyError) if isinstance(node, dict) else KeyError
        if node is KeyError:
            continue
        into = out
        for part in path[:-1]:
            into = into.setdefault(part, {})
        into[path[-1]] = node
    return dump_json(out)


def keep_mcp(item, text, who):
    known = ("url", "headers", "env", "command", "args")

    def take(obj, fields, where):
        if not isinstance(obj, dict):
            raise Refuse("%s: %s is not an object" % (who, where))
        for key in obj:
            if key not in fields:
                raise Refuse("%s: other key in %s%s" % (who, where, " (%s)" % key if key in known else ""))
        for key, kind in fields.items():
            if (key in obj or key in ("name", "servers")) and not isinstance(obj.get(key), kind):
                raise Refuse("%s: %s of %s is missing or of the wrong type" % (who, key, where))
        return {key: obj[key] for key in fields if key in obj}
    doc = take(parse_json(text, who), {"servers": list}, "the file")
    servers = []
    for n, server in enumerate(doc["servers"], 1):
        server = take(server, {"name": str, "instructions": str, "tools": list}, "server %d" % n)
        if "tools" in server:
            fields = {"name": str, "description": str, "inputSchema": dict}
            server["tools"] = [take(t, fields, "server %d tool %d" % (n, m))
                               for m, t in enumerate(server["tools"], 1)]
        servers.append(server)
    return dump_json({"servers": servers})


TOML_PART = r"""(?:[A-Za-z0-9_-]+|"(?:[^"\\\n]|\\.)*"|'[^'\n]*')"""
TOML_KEY = TOML_PART + r"(?:[ \t]*\.[ \t]*" + TOML_PART + ")*"
TOML_HEAD = re.compile(r"\[[ \t]*(%s)[ \t]*\]|\[\[[ \t]*(%s)[ \t]*\]\]" % (TOML_KEY, TOML_KEY))
TOML_PAIR = re.compile("(" + TOML_KEY + r")[ \t]*=[ \t]*")
TOML_REST = re.compile(r"[ \t]*(?:#[^\n]*)?(?:\n|\Z)")
TOML_GAP = re.compile(r"(?:[ \t\n]|#[^\n]*)*")
TOML_LONG = re.compile(r'"""(?:[^\\]|\\[\s\S])*?"""(?:"{1,2}(?!"))?|' + r"'''[\s\S]*?'''(?:'{1,2}(?!'))?")
TOML_BARE = re.compile(r""""(?:[^"\\\n]|\\.)*"|'[^'\n]*'|(?:true|false|[+-]?(?:inf|nan))(?![\w.+-])"""
                       r"""|[+-]?\d[\w.:+-]*(?: \d\d:[\w.:+-]*)?""")


def toml_value(text, i):
    """(end, value without comments) at i, or None if this is not a value."""
    if text[i:i + 3] in ('"""', "'''"):
        m = TOML_LONG.match(text, i)
        return (m.end(), m.group()) if m else None
    if text[i:i + 1] not in ("[", "{"):
        m = TOML_BARE.match(text, i)
        return (m.end(), m.group()) if m else None
    table, parts = text[i] == "{", []
    close = "}" if table else "]"
    i = TOML_GAP.match(text, i + 1).end()
    while text[i:i + 1] != close:
        key = ""
        if table:
            m = TOML_PAIR.match(text, i)
            if not m:
                return None
            key, i = m.group(1) + " = ", m.end()
        got = toml_value(text, i)
        if not got:
            return None
        parts.append(key + got[1])
        i = TOML_GAP.match(text, got[0]).end()
        if text[i:i + 1] == ",":
            i = TOML_GAP.match(text, i + 1).end()
        elif text[i:i + 1] != close:
            return None
    return i + 1, ("{%s}" if table else "[%s]") % ", ".join(parts)


def keep_toml(item, text, who):
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    names = [tuple(k.split(".")) for k in item["keep"]]

    def kept(key):
        parts = tuple(p.strip("\"'") for p in re.findall(TOML_PART, key))
        return any(parts[:len(n)] == n for n in names)
    out, i, table = [], 0, None
    while i < len(text):
        rest = TOML_REST.match(text, i)
        if rest and rest.end() > i:
            i = rest.end()
            continue
        i = re.compile(r"[ \t]*").match(text, i).end()
        bad = Refuse("%s: line %d is not TOML this script can place" % (who, text.count("\n", 0, i) + 1))
        head, pair = TOML_HEAD.match(text, i), TOML_PAIR.match(text, i)
        if head:
            key, end = head.group(1) or head.group(2), head.end()
            table = kept(key)
            if table:
                out.append(("\n" if out else "") + ("[%s]" if head.group(1) else "[[%s]]") % key)
        elif pair:
            got = toml_value(text, pair.end())
            if not got:
                raise bad
            end = got[0]
            if kept(pair.group(1)) if table is None else table:
                out.append("%s = %s" % (pair.group(1), got[1]))
        else:
            raise bad
        rest = TOML_REST.match(text, end)
        if not rest:
            raise bad
        i = rest.end()
    return "".join(ln + "\n" for ln in out)


KEEP = {"skills": keep_skill, "json-keys": keep_json, "toml-tables": keep_toml, "mcp": keep_mcp}


# copy

def rewrite_home(text, homes, vm):
    names = "|".join(re.escape(h) for h in sorted(homes, key=len, reverse=True))
    return re.sub("(?:%s)(?![A-Za-z0-9_-]|\\.[A-Za-z0-9])" % names, lambda m: vm, text)


def only_imports(real, real_home):
    """The text of an unlisted file inside the home that has import lines (@~/ or @/) and nothing else, or None."""
    if not inside(real, real_home) or not os.path.isfile(real):
        return None
    text = decode(read_bytes(real))
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    return "\n".join(lines) if lines and all(re.fullmatch(r"@~?/\S+", ln) for ln in lines) else None


def filter_imports(item, text, who, home, items, vm, depth=0):
    """Drop each line that starts with an @path to a refused name or to a file not in the list; returns text, notes."""
    real_home = os.path.realpath(home)
    listed = {os.path.realpath(os.path.join(home, i["src"])) for i in items if i["kind"] != "skills"}
    dests = {i["dest"] for i in items}
    here = os.path.dirname(os.path.join(home, item["src"]))
    out, notes, fence = [], [], False
    for n, line in enumerate(text.split("\n"), 1):
        if re.match(r"\s*(```|~~~)", line):
            fence = not fence
        m = None if fence else re.match(r"\s*(?:[-*+]\s+)?@((?:\\ |\S)+)", line)
        if not m:
            out.append(line)
            continue
        path = m.group(1).replace("\\ ", " ")
        full = os.path.join(home, path[2:]) if path.startswith("~/") else os.path.join(here, path)
        full = os.path.normpath(full)
        real = os.path.realpath(full)
        names = [os.path.relpath(p, h) for p, h in ((full, home), (full, real_home), (real, real_home)) if inside(p, h)]
        bad = any(refused_name(p) for p in names + [os.path.basename(full)])
        hop = None if bad or real in listed else only_imports(real, real_home)
        if hop and depth < 5:  # its imports take its place: the file itself is not copied
            notes.append("passed through %s line %d: %s holds only imports" % (who, n, os.path.basename(full)))
            text, more = filter_imports(item, hop, who, home, items, vm, depth + 1)
            out.append(text)
            notes += more
            continue
        if bad or real not in listed:
            notes.append("dropped %s line %d: import of %s" % (who, n, os.path.basename(full)))
            continue
        out.append(line)
        new = rewrite_home(path, {home, real_home}, vm) if item.get("rewriteHome") else path
        new = new[2:] if new.startswith("~/") else os.path.join(vm, os.path.dirname(item["dest"]), new)
        if os.path.relpath(os.path.join(vm, new), vm) not in dests:
            notes.append("WARN %s line %d: import of %s is kept but is at another path in the VM"
                         % (who, n, os.path.basename(full)))
    return "\n".join(out), notes


def collect(items, home, vm):
    """{dest: text} for the whole list, and the notes to print. Nothing is written here."""
    files, notes = {}, []
    for n, item in enumerate(items, 1):
        who, real = "item %d" % n, resolve(home, item["src"], "item %d" % n)
        if item["kind"] == "skills":
            if not os.path.isdir(real):
                raise Refuse(who + ": src is not a folder")
            names, skipped = sorted(os.listdir(real)), 0
            for m, name in enumerate(names, 1):
                rel = "%s/%s/SKILL.md" % (item["src"], name)
                if not os.path.isfile(os.path.join(home, rel)):
                    skipped += 1
                    continue
                if not good_rel(name):
                    raise Refuse("%s entry %d: a folder name with control characters" % (who, m))
                one = "%s entry %d" % (who, m)
                stop_if_refused(rel, one + ": refused name in src")
                text = read_text(resolve(home, rel, one), one)
                files["%s/%s/SKILL.md" % (item["dest"], name)] = keep_skill(item, text, one)
            notes.append("%s: %d skills, %d entries with no SKILL.md" % (who, len(names) - skipped, skipped))
            continue
        if not os.path.isfile(real):
            raise Refuse(who + ": src is not a regular file")
        text = read_text(real, who)
        if item["kind"] == "text":
            text, more = filter_imports(item, text, who, home, items, vm)
            notes += more
            if item.get("rewriteHome"):
                text = rewrite_home(text, {home, os.path.realpath(home)}, vm)
        else:
            text = KEEP[item["kind"]](item, text, who)
        files[item["dest"]] = text
    return files, notes


def swap(files, path):
    doc, notes = load_json(path, "swaps"), []
    if not isinstance(doc, list):
        raise Refuse("swaps: not a list")
    for n, s in enumerate(doc, 1):
        who = "swap %d" % n
        if not strings(s, {"dest", "find", "replace"}):
            raise Refuse(who + ": needs dest, find and replace")
        if not s["find"] or len(s["find"]) != len(s["replace"]):
            raise Refuse(who + ": find and replace must have the same length, and not be empty")
        if s["dest"] not in files:
            raise Refuse(who + ": dest is not a copied file")
        count = files[s["dest"]].count(s["find"])
        if not count:
            raise Refuse(who + ": find matches nothing")
        files[s["dest"]] = files[s["dest"]].replace(s["find"], s["replace"])
        notes.append("swapped %s: %d" % (s["dest"], count))
    return notes


def write_tree(root, files):
    for rel, text in files.items():
        folder = root
        for part in rel.split("/")[:-1]:
            folder = os.path.join(folder, part)
            if not os.path.isdir(folder):
                os.mkdir(folder)
                os.chmod(folder, 0o700)
        fd = os.open(os.path.join(root, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            os.fchmod(fd, 0o600)
            f.write(text.encode("utf-8"))


def cmd_copy(a):
    items, allowed = load_list(a.list)
    home, out = os.path.abspath(a.home), os.path.abspath(a.out)
    if not os.path.isdir(home) or home == "/":
        raise Refuse("--home is not a home folder")
    if os.path.lexists(out) and (os.path.islink(out) or not os.path.isdir(out) or os.listdir(out)):
        raise Refuse("--out is there and is not empty")
    if not os.path.isdir(os.path.dirname(out)):
        raise Refuse("the folder above --out is not there")
    files, notes = collect(items, home, a.vm_home)
    if a.swaps:
        notes += swap(files, a.swaps)
    for n, rel in enumerate(files, 1):
        if any(f for f in find_values(rel, a.vm_home) if (rel, sha(f[1])) not in allowed):
            raise Refuse("file %d of the copy: private value in a file name" % n)
    tmp = tempfile.mkdtemp(prefix=".desk-trim-copy-", dir=os.path.dirname(out))
    try:
        write_tree(tmp, files)
        rows = manifest(tmp)
        os.rename(tmp, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n".join(notes + rows))
    return 0


# the folder on disk

def sha(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode("utf-8", "surrogatepass")).hexdigest()


def walk(root):
    """(regular files, folders, links and other things), as sorted relative paths. Follows no link."""
    files, folders, odd = [], [], []
    todo = [""]
    while todo:
        rel = todo.pop()
        with os.scandir(os.path.join(root, rel)) as entries:
            for e in entries:
                path = rel + "/" + e.name if rel else e.name
                if e.is_dir(follow_symlinks=False):
                    folders.append(path)
                    todo.append(path)
                else:
                    (files if e.is_file(follow_symlinks=False) else odd).append(path)
    return sorted(files), sorted(folders), sorted(odd)


def spare_folders(files, folders):
    return [d for d in folders if not any(f.startswith(d + "/") for f in files)]


def real_folder(out):
    if os.path.islink(out) or not os.path.isdir(out):
        raise Refuse("--out is not a folder")
    return os.path.abspath(out)


def manifest(root):
    files, _, odd = walk(root)
    if odd or not files or not all(good_rel(f) for f in files):
        raise Refuse("the folder is empty, or has a link, a special file or a name with control characters")
    rows = []
    for rel in files:
        data = read_bytes(os.path.join(root, rel))
        rows.append("%s  %d  %s" % (sha(data), len(data), rel))
    return rows


def cmd_verify(a):
    root, want, problems = real_folder(a.out), {}, []
    for n, line in enumerate(read_text(os.path.realpath(a.manifest), "manifest").split("\n"), 1):
        m = re.fullmatch(r"([0-9a-f]{64})  (\d+)  (.+)", line)
        if line and (not m or not good_rel(m.group(3)) or m.group(3) in want):
            raise Refuse("manifest line %d cannot be read" % n)
        if line:
            want[m.group(3)] = (m.group(1), int(m.group(2)))
    if not want:
        raise Refuse("the manifest is empty")
    files, folders, odd = walk(root)
    problems += ["missing: " + f for f in sorted(set(want) - set(files))]
    problems += ["not in the manifest: %s" % ascii(f) for f in sorted(set(files) - set(want)) + odd]
    problems += ["folder not in the manifest: %s" % ascii(d) for d in spare_folders(list(want), folders)]
    for rel in files:
        if rel in want:
            data = read_bytes(os.path.join(root, rel))
            if (sha(data), len(data)) != want[rel]:
                problems.append("changed: " + rel)
    print("\n".join("FAIL verify: " + p for p in problems) or "PASS verify: %d files match, nothing else" % len(want))
    return 1 if problems else 0


# check

MAIL = re.compile(r"(?<![\w.%+-])[\w.%+-]+(?:@|%40)(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_]{2,}")
PHONE = re.compile(r"(?<![\w+])\+\d(?:[ ().-]{0,2}\d){7,14}(?!\d)"
                   r"|(?<![\w.-])(?:1[-. ])?(?:\(\d{3}\) ?|\d{3}[-. ])\d{3}[-. ]\d{4}(?![\w-])"
                   r"|(?<![\w.-])1?[2-9]\d\d[2-9]\d{6}(?![\w-])")
HOME = re.compile(r"[\\/]+(?:Users|home)[\\/]+(?:\w[\w.-]*)|(?<![\w-])-(?:Users|home)-\w+", re.I)
UUID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-f])", re.I)
HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{24,}(?![0-9A-Za-z])")
RUN = re.compile(r"[A-Za-z0-9+/_-]{20,}")
KEY = re.compile("-----BEGIN [A-Z0-9 ]*" + "PRIVATE KEY|PuTTY-User-Key-File-|AGE-SECRET-" + "KEY-1")
HEX_0X = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{24,}(?![0-9A-Za-z])")
HEX_SPLIT = re.compile(r"(?<![0-9a-z])(?:0x|\\x)?(?:[0-9a-f]{2}(?:(?:[:_. -]|,? ?0x|\\x)[0-9a-f]{2}){11,}"
                       r"|[0-9a-f]{4}(?:[:_. -][0-9a-f]{4}){5,})(?![0-9a-z])", re.I)
URL_PASSWORD = re.compile(r"""(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,30}://[^\s/:@"'`<>]*:([^\s/"'`]+)@[\w.-]*""", re.I)
# not a password: a variable, a mask, a <name> or [name], or a port with a query after it
NO_PASSWORD = re.compile(r"\$?\{+\w*\}+|\$[A-Z_][A-Z0-9_]*|%s|<[^<>]*>|\[\w*\]|\*+|x+|\.{3}|\d{1,5}[?#].*")
PIECE = re.compile(r"[A-Za-z0-9]{20,}")
# the 280 most common letter pairs of an English word list, by first letter: 97 of 100 pairs in words, 41 in random text
PAIRS = {row[0] + c for row in (
    "a:bcdefgiklmnprstuvwy b:abeiloru c:acehiklortuy d:adeilnoruy e:abcdefghilmnoprstuvwx "
    "f:aefiloru g:aeghilnoruy h:aeilortuy i:abcdefgklmnoprstuvz j: k:aei l:adeilmoptuy "
    "m:abeimopuy n:abcdefgiklmnoprstuvy o:abcdefgiklmnoprstuvwx p:aehiloprstuy q:u "
    "r:abcdefghiklmnoprstuvy s:acehiklmnopstuy t:acehilortuy u:abcdegilmnprst v:aeio w:aehio x:i "
    "y:acdelmnoprst z:aeo").split() for c in row[2:]}
VIEW_LIMIT = 400


def entropy(text):
    return -sum(text.count(c) / len(text) * math.log2(text.count(c) / len(text)) for c in set(text))


def looks_random(run):
    def case(c):
        return "digit" if c.isdigit() else "upper" if c.isupper() else "lower"
    at = [i for i, c in enumerate(run) if c.isalnum()]
    for k in range(len(at) - 19):
        window = at[k:k + 20]
        chars = [run[i] for i in window]
        cases = [case(c) for c in chars]
        digits, steps = (1, 7) if {"upper", "lower"} <= set(cases) else (3, 5)
        changes = sum(1 for j in range(19) if window[j] + 1 == window[j + 1] and cases[j] != cases[j + 1])
        if cases.count("digit") >= digits and changes >= steps and entropy("".join(chars)) >= 3.5:
            return True
    return False


def unlike_words(run):
    """A long piece whose letter pairs are not those of words. Pairs with a digit, and a b c order, count as common."""
    for m in PIECE.finditer(run):
        piece = m.group()
        low = piece.lower()
        plain = [a.isdigit() or b.isdigit() or ord(b) - ord(a) == 1 or a + b in PAIRS for a, b in zip(low, low[1:])]
        for k in range(len(piece) - 19):
            window, common = piece[k:k + 20], sum(plain[k:k + 19])
            if common > 13:
                continue
            steps = sum(1 for a, b in zip(window, window[1:]) if a.isupper() != b.isupper())
            limit = 10 if 0 < steps < 6 else 13  # a few steps is what camel case names have
            if common <= limit and entropy(window) >= (3.5 if steps else 3.0):
                return True
    return False


# decoded views

ESCAPE = re.compile(r"\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{2})"
                    r"|([0-3][0-7]{2})|([0abtnvfre])|([^\w\s]))")


def unescape(text):
    def one(m):
        code = m.group(1) or m.group(2) or m.group(3) or m.group(4)
        if code or m.group(5):
            n = int(code, 16) if code else int(m.group(5), 8)
            return chr(n) if n <= 0x10ffff else m.group()
        return ESCAPES[m.group(6)] if m.group(6) else m.group(7)
    return ESCAPE.sub(one, text)


def unpercent(text):
    return re.sub("(?:%[0-9a-fA-F]{2})+", lambda m: urllib.parse.unquote(m.group()), text)


def fold(text):
    """One plain form for each letter and digit, any space as a space, any dash as "-", nothing for invisible ones."""
    if text.isascii():
        return text
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    out = []
    for c in unicodedata.normalize("NFKC", text):
        kind = unicodedata.category(c)
        out.append(" " if kind == "Zs" else "-" if kind == "Pd" or c == "\u2212" else "" if kind == "Cf" else c)
    return "".join(out)


def join_lines(text):
    return re.sub(r"\\[ \t\r]*\n\s*", "", text)


def views(text):
    """The text, and every other text the decoders make of it in any order."""
    seen = [text]
    if text.isascii() and not re.search(r"[\\%&]", text):
        return seen
    for one in seen:  # grows while it runs
        for step in (unescape, unpercent, html.unescape, fold, join_lines):
            new = step(one)
            if new not in seen:
                if len(seen) == VIEW_LIMIT:
                    raise Refuse("a line with too many layers of encoding to check")
                seen.append(new)
    return seen


def find_values(text, vm):
    """[(rule, value)] in the text and in its decoded views. A decoded form of a value found before is not a new one."""
    found, known = [], set()
    for view in views(text):
        hits = match_values(view, vm)
        found += [h for h in hits if h not in known]
        known.update((rule, v) for rule, value in hits for v in views(value))
    return found


def parsed_strings(text):
    """Each key and string of a JSON or TOML text, once."""
    todo = []
    for parse in (lambda t: json.loads(t, object_pairs_hook=lambda pairs: [list(p) for p in pairs]),
                  tomllib.loads if tomllib else None):
        try:
            todo += [parse(text)] if parse else []
        except (ValueError, RecursionError):
            pass
    seen = {}
    while todo:
        one = todo.pop()
        if isinstance(one, str):
            seen[one] = None
        elif isinstance(one, dict):
            todo += list(one) + list(one.values())
        elif isinstance(one, list):
            todo += one
    return list(seen)


def find_in_file(text, vm):
    """[(line number or "value", rule, value)] in the text of one file."""
    found, known, lines, i = [], set(), text.split("\n"), 0

    def scan(where, part, new_only):
        hits = find_values(part, vm)
        found.extend((where,) + h for h in hits if not new_only or h not in known)
        known.update((rule, v) for rule, value in hits for v in views(value))
    while i < len(lines):
        end = i
        while lines[end].rstrip().endswith("\\") and end + 1 < len(lines):
            end += 1
            while not lines[end].strip() and end + 1 < len(lines):
                end += 1
        for n in range(i, end + 1):
            scan(n + 1, lines[n], False)
        if end > i:
            scan(i + 1, "\n".join(lines[i:end + 1]), True)
        i = end + 1
    for one in parsed_strings(text):
        scan("value", one, True)
    return found


def match_values(line, vm):
    """[(rule, value)] in the text as it is."""
    found = [("private-key", m.group()) for m in KEY.finditer(line)]
    for m in HOME.finditer(line):
        own = r"%s(?![\w-]|\.\w)|%s(?!\w)" % (re.escape(vm), re.escape(vm.replace("/", "-")))
        if not re.match(own, line[m.start():]):
            found.append(("home-path", m.group()))
    found += [("password", m.group()) for m in URL_PASSWORD.finditer(line) if not NO_PASSWORD.fullmatch(m.group(1))]
    for m in HEX_SPLIT.finditer(line):
        digits = re.sub(r"0x|[^0-9a-f]", "", m.group().lower())
        if re.search("[a-f]", digits) and entropy(digits) >= 3.0:
            found.append(("random", m.group()))
    line = re.sub(r'\\[nrt"]', "  ", line)  # a JSON escape is not part of the word after it
    for rule, rx in (("mail", MAIL), ("phone", PHONE), ("uuid", UUID)):
        found += [(rule, m.group()) for m in rx.finditer(line)]
        line = rx.sub(" ", line)
    found += [("random", m.group()) for m in HEX.finditer(line) if entropy(m.group().lower()) >= 3.0]
    line = HEX.sub(" ", line)
    for m in RUN.finditer(line):
        if looks_random(m.group()) or unlike_words(m.group()) or HEX_0X.search(m.group()) and entropy(m.group()) >= 3.0:
            found.append(("random", m.group()))
    return found


def run_tool(argv, **kw):
    """(exit code or None, output, why it did not run)."""
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=TOOL_TIMEOUT, **kw)
        return r.returncode, r.stdout.decode("utf-8", "replace"), ""
    except subprocess.TimeoutExpired:
        return None, "", "timed out"
    except (OSError, ValueError):
        return None, "", "could not be run"


class Checker:
    def __init__(self, out, items, allowed, a):
        self.out, self.items, self.allowed = os.path.abspath(out), items, allowed
        self.scrub_cmd, self.gitleaks_cmd, self.vm = a.scrub, a.gitleaks, a.vm_home
        self.results, self.codes, self.used = {}, {}, set()
        self.files, self.folders, self.odd = [], [], []
        self.there = os.path.isdir(self.out) and not os.path.islink(self.out)
        if self.there:
            self.files, self.folders, self.odd = walk(self.out)

    def show(self, rel):
        """A path that is safe to print: a name that holds a private value is shown as its number."""
        everything = self.files + self.folders + self.odd
        return "<name %d>" % (everything.index(rel) + 1) if find_values(rel, self.vm) else ascii(rel)[1:-1]

    def add(self, label, problems, good, skip=False):
        self.results[label] = ("SKIP" if skip else "FAIL" if problems else "PASS", good, problems)

    def item_of(self, rel):
        for item in self.items:
            if item["kind"] == "skills":
                parts = rel[len(item["dest"]) + 1:].split("/")
                if rel.startswith(item["dest"] + "/") and len(parts) == 2 and parts[1] == "SKILL.md":
                    return item
            elif rel == item["dest"]:
                return item
        return None

    def run(self):
        texts = {rel: decode(read_bytes(os.path.join(self.out, rel))) for rel in self.files}
        self.check_list()
        self.check_shape(texts)
        with tempfile.TemporaryDirectory(prefix="desk-trim-check-") as tmp:
            self.check_scrub(tmp)
            self.check_gitleaks(tmp)
        self.check_values(texts)
        return self

    def check_list(self):
        bad = [] if self.there else ["the folder is not there"]
        for rel in self.files:
            hit = refused_name(rel)
            if hit:
                bad.append("%s: refused name (rule %s)" % (self.show(rel), hit))
            elif not self.item_of(rel):
                bad.append(self.show(rel) + ": not in the list")
        bad += [self.show(rel) + ": a link or a special file" for rel in self.odd]
        bad += [self.show(rel) + ": a folder with no file" for rel in spare_folders(self.files, self.folders)]
        for n, item in enumerate(self.items, 1):
            if not any(self.item_of(rel) is item for rel in self.files):
                bad.append("item %d of the list is missing" % n)
        self.add("list", bad, "%d files, exactly what the list allows" % len(self.files))

    def check_shape(self, texts):
        bad = []
        for rel, text in texts.items():
            item = self.item_of(rel)
            if not item or item["kind"] == "text" or text is None:
                continue
            try:
                same = KEEP[item["kind"]](item, text, "file") == text
            except Refuse:
                same = False
            if not same:
                bad.append("%s: more than its kind (%s) may hold" % (self.show(rel), item["kind"]))
        self.add("shape", bad, "each file holds only what its kind keeps")

    def places(self, pairs):
        """'path:line' for known files only, so nothing a tool prints can get through."""
        known = {"names": "a file name"}
        for rel in self.files:
            for root in (self.out, os.path.realpath(self.out)):
                known[os.path.join(root, rel)] = self.show(rel)
        return sorted({"%s:%d%s" % (known[p], int(n), rule) for p, n, rule in pairs if p in known})

    def check_scrub(self, tmp):
        names = os.path.join(tmp, "names")
        with open(names, "w", encoding="utf-8", errors="backslashreplace") as f:
            f.write("".join(p + "\n" for p in self.files + self.folders + self.odd))
        try:
            argv = shlex.split(self.scrub_cmd)
        except ValueError:
            argv = []
        code, text, why = None, "", "is empty or cannot be split"
        if argv:
            code, text, why = run_tool(argv + [os.path.join(self.out, rel) for rel in self.files] + [names])
        self.codes["scrub"] = code
        bad = [] if code == 0 else ["the scrub command " + (why or "ended with exit %d" % code)]
        if not self.files:
            bad.append("no file to scan")
        if bad:
            hits = [re.match(r"(.+?):(\d{1,9})(?!\d)", ln) for ln in text.splitlines()]
            bad += self.places((m.group(1).replace(names, "names"), m.group(2), " scrub") for m in hits if m)
        self.add("scrub", bad, "the scrub command found nothing")

    def check_gitleaks(self, tmp):
        if self.gitleaks_cmd == "none":
            self.add("gitleaks", [], "turned off with --gitleaks none", skip=True)
            return
        report, cwd = os.path.join(tmp, "report.json"), os.path.join(tmp, "cwd")
        os.mkdir(cwd)
        tool = os.path.abspath(self.gitleaks_cmd) if "/" in self.gitleaks_cmd else self.gitleaks_cmd
        env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}
        code, _, why = run_tool([tool, "dir", "--no-banner", "--redact", "--ignore-gitleaks-allow", "--exit-code", "1",
                                 "--report-format", "json", "--report-path", report, self.out], cwd=cwd, env=env)
        self.codes["gitleaks"] = code
        bad = [] if code == 0 else ["gitleaks " + (why or "ended with exit %d" % code)]
        if not self.files:
            bad.append("no file to scan")
        try:
            with open(report, encoding="utf-8") as f:
                rows = [(r["File"], r["StartLine"], r["RuleID"]) for r in json.load(f) or []]
            bad += self.places((p, n, " " + (r if re.fullmatch("[a-z0-9-]{1,60}", r) else "other")) for p, n, r in rows)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.add("gitleaks", bad, "gitleaks found nothing")

    def check_values(self, texts):
        binary = [self.show(rel) + ": not plain UTF-8, or git-crypt" for rel, t in texts.items() if t is None]
        self.add("encoding", binary, "every file is plain UTF-8, none is git-crypt")
        bad = {rule: [] for rule in VALUE_RULES}
        for rel in self.files + self.folders + self.odd:
            hits = [("name",) + h for h in find_values(rel, self.vm)] + find_in_file(texts.get(rel) or "", self.vm)
            for where, rule, value in hits:
                pair = (rel, sha(value))
                if rule != "private-key" and pair in self.allowed:
                    self.used.add(pair)
                else:
                    bad[rule].append("%s:%s %s" % (self.show(rel), where, rule))
        for rule in VALUE_RULES:
            self.add(rule, bad[rule], "no %s value" % rule)

    def failed(self):
        return [label for label, r in self.results.items() if r[0] == "FAIL"]


def report(c, stream):
    """Print the result of a check; returns the exit code."""
    lines = []
    for label, (state, good, problems) in c.results.items():
        lines.append("%s %s: %s" % (state, label, "%d problem(s)" % len(problems) if state == "FAIL" else good))
        lines += ["    " + p for p in problems]
    states = [r[0] for r in c.results.values()]
    lines.append("allowed values used: %d of %d" % (len(c.used), len(set(c.allowed))))
    lines.append("check: %d passed, %d failed, %d skipped" % tuple(states.count(s) for s in ("PASS", "FAIL", "SKIP")))
    print("\n".join(lines), file=stream)
    return 1 if c.failed() else 0


def cmd_check(a):
    items, allowed = load_list(a.list)
    return report(Checker(a.out, items, allowed, a).run(), sys.stdout)


def cmd_manifest(a):
    """The rows of the bytes that were checked: both come from one private copy of the folder."""
    items, allowed = load_list(a.list)
    out = real_folder(a.out)
    files, folders, odd = walk(out)
    if odd or not files or not all(good_rel(p) for p in files + folders):
        raise Refuse("the folder is empty, or has a link, a special file or a name with control characters")
    with tempfile.TemporaryDirectory(prefix="desk-trim-manifest-") as tmp:
        root, rows = os.path.join(tmp, "copy"), []
        os.mkdir(root)
        for rel in folders:  # sorted, so a folder comes before what is in it
            os.mkdir(os.path.join(root, rel))
        for rel in files:
            data = read_bytes(os.path.join(out, rel))
            rows.append("%s  %d  %s" % (sha(data), len(data), rel))
            with open(os.path.join(root, rel), "xb") as f:
                f.write(data)
        c = Checker(root, items, allowed, a).run()
        if c.failed() or manifest(root) != rows:
            report(c, sys.stderr)
            raise Refuse("the check failed, so there is no manifest")
    skipped = [label for label, r in c.results.items() if r[0] == "SKIP"]
    if skipped:
        print("not checked: " + ", ".join(skipped), file=sys.stderr)
    print("\n".join(rows))
    return 0


def cmd_plant(a):
    items, allowed = load_list(a.list)
    lines = read_text(os.path.realpath(a.term_file), "term file").split("\n")
    term = next((ln.strip() for ln in lines if ln.strip()), "")
    if not term:
        raise Refuse("the term file is empty")
    out = real_folder(a.out)
    pool = "".join(sha("plant %d" % n) for n in range(3))
    letters = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ0123456789"
    token = "gh" + "p_" + "".join(letters[int(pool[i:i + 4], 16) % len(letters)] for i in range(0, 144, 4))
    mail = "planted.sample" + "@" + "mail.invalid"
    texts = [i["dest"] for i in items if i["kind"] == "text"]
    ok = True

    def say(good, what, words):
        print("%s plant %s: %s" % ("PASS" if good else "FAIL", what, words))
        return good
    tmp = tempfile.mkdtemp(prefix=".desk-trim-plant-", dir=os.path.dirname(out))
    try:
        def planted(name, value):
            """A fresh copy with one thing planted in it, checked."""
            root = os.path.join(tmp, name)
            shutil.copytree(out, root, symlinks=True)
            if name == "name":
                write_tree(root, {"AGENTS.work.md": "planted\n"})
            elif value:
                with open(os.path.join(root, (texts + walk(root)[0])[0]), "a", encoding="utf-8") as f:
                    f.write("\n" + value + "\n")
            return Checker(root, items, allowed, a).run()
        failed = planted("clean", "").failed()
        words = "failed before any plant: " + ", ".join(failed) if failed else "passes the check"
        if not say(not failed, "clean copy", words):
            return 1
        c = planted("token", token)
        by = ["gitleaks"] if c.codes.get("gitleaks") == 1 else []
        by += ["second pass"] if "random" in c.failed() else []
        ok &= say(bool(by), "token", "caught by " + " and ".join(by) if by else "not caught")
        hit = planted("term", term).codes["scrub"] == 1
        ok &= say(hit, "term", "caught by the scrub command" if hit else "not caught by the scrub command")
        hit = "mail" in planted("mail", mail).failed()
        ok &= say(hit, "mail", "caught by the second pass" if hit else "not caught by the second pass")
        hit = any("refused name" in p for p in planted("name", "").results["list"][2])
        ok &= say(hit, "name", "caught by the list check" if hit else "not caught by the list check")
    finally:
        shutil.rmtree(tmp)
    return 0 if ok else 1


def vm_path(value):
    if not re.fullmatch(r"(?:/\w[\w.-]*)+", value):
        raise argparse.ArgumentTypeError("must be an absolute path")
    return value


def main(argv):
    p = argparse.ArgumentParser(description="Copy listed parts of a setup and check that the copy is clean.")
    sub = p.add_subparsers(dest="cmd", required=True)
    shared = {"--out": {}, "--list": {}, "--home": {}, "--vm-home": {"type": vm_path}, "--scrub": {}, "--term-file": {},
              "--manifest": {}}
    needs = {"copy": ["--list", "--home", "--vm-home", "--out"], "check": ["--out", "--list", "--scrub"],
             "plant": ["--out", "--list", "--scrub", "--term-file"], "manifest": ["--out", "--list", "--scrub"],
             "verify": ["--out", "--manifest"]}
    for name, flags in needs.items():
        one = sub.add_parser(name, allow_abbrev=False)
        for flag in flags:
            one.add_argument(flag, required=True, **shared[flag])
        if name == "copy":
            one.add_argument("--swaps")
        if name in ("check", "plant", "manifest"):
            one.add_argument("--gitleaks", default="gitleaks")
            one.add_argument("--vm-home", type=vm_path, default="/home/tafk")
    a = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(1))  # so the temp folder is removed
    try:
        return {"copy": cmd_copy, "check": cmd_check, "plant": cmd_plant, "manifest": cmd_manifest,
                "verify": cmd_verify}[a.cmd](a)
    except Refuse as e:
        print("REFUSED: %s" % e, file=sys.stderr)
    except Exception as e:  # a traceback or an error text could quote a private value
        print("ERROR: %s" % type(e).__name__, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
