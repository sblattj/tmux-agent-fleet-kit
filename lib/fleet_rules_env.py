#!/usr/bin/env python3
"""rules.env as data: the names and the scope of the fleet rules. The file is parsed, never run.

  fleet_rules_env.py read RULES_ENV [--set KEY=VALUE]...   print human, decide, route, scope, each ended by a NUL
  fleet_rules_env.py write RULES_ENV OUT HUMAN DECIDE ROUTE SCOPE   render the new rules.env into OUT

Each value on its own. The three names (FLEET_HUMAN, FLEET_DECIDE, FLEET_ROUTE): a --set value (the installers'
--human, --decide and --route), then the saved one, then a non-empty FLEET_* variable, then the default (issue #540).
A tmux server keeps its global environment, so a name set there once reaches every pane started later, and an install,
refresh or update typed in one must not write that stale name over the saved one: the environment fills only a name
the file does not have, and read prints a line naming each key whose environment value it did not use. The scope:
FLEET_RULES_SCOPE (the installers pass --rules-scope there), then the saved one, then global; with
FLEET_RULES_KEEP_SAVED=1 (what fleet update sets) the saved scope comes first.
A value is what a shell would get from the file, or the file is refused with the line: never a guess. So the
file holds NAME=value lines and comments. One exception: a bare ~ is a ~, because bash 3.2's printf %q, which older kits
saved the names with, does not escape it. Every line that does not set one of our four keys keeps its bytes.
"""
import os
import re
import shlex
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

DEFAULTS = {"FLEET_HUMAN": "the human", "FLEET_DECIDE": "DECIDE", "FLEET_ROUTE": "ROUTE", "FLEET_RULES_SCOPE": "global"}
KEYS = tuple(DEFAULTS)
SCOPE = "FLEET_RULES_SCOPE"
NAME_KEYS = ("FLEET_HUMAN", "FLEET_DECIDE", "FLEET_ROUTE")
FLAGS = {"FLEET_HUMAN": "--human", "FLEET_DECIDE": "--decide", "FLEET_ROUTE": "--route"}
OURS = re.compile(r"(%s)=(.*)" % "|".join(KEYS), re.S)
ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
ANSI = {"a": 7, "b": 8, "e": 27, "E": 27, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, "'": 39}
ESCAPE = re.compile(r"\\(?:([0-7]{1,3})|x([0-9a-fA-F]{1,2})|(.))", re.S)


class Bad(Exception):
    pass


def enc(s):
    return s.encode("utf-8", "surrogateescape")


def dec(b):
    return b.decode("utf-8", "surrogateescape")


def quoted_end(s, i):
    """The index after the quoted part that starts at i: '...', "..." or $'...'."""
    close, escapes = (s[i], s[i] == '"') if s[i] != "$" else ("'", True)
    i += 1 if s[i] != "$" else 2
    while i < len(s):
        if s[i] == close:
            return i + 1
        i += 2 if escapes and s[i] == "\\" else 1
    raise Bad("a quote that is not closed")


class Statement:
    """One shell line, with the lines a quote or a backslash joins to it: text[start:end], without its line break."""

    def __init__(self, text, start):
        self.start, self.words, self.special = start, [], set()  # special: what a shell acts on outside quotes
        i, word = start, None
        # a last backslash would join the lines we add to it
        last = len(text) - (2 if text.endswith("\\\n") else 1)
        while i < len(text) and text[i] != "\n" and not text.startswith("\r\n", i):
            c = text[i]
            if word is None and c == "#":
                while i < len(text) and text[i] != "\n":
                    i += 1
                break
            if c == "\\" and i >= last:
                raise Bad("a backslash at the end of the file")
            if c in " \t" or (word is None and text.startswith("\\\n", i)):
                if word is not None:
                    self.words.append(text[word:i])
                    word = None
                i += 1 if c != "\\" else 2
                continue
            word = i if word is None else word
            if c in "'\"" or text.startswith("$'", i):
                j = quoted_end(text, i)
                if c == '"' and re.search(r"\$[({]|`", text[i:j]):
                    self.special.add("$(")
                i = j
            elif c == "\\":
                i += 2
            else:
                if c in ";&|<>()":
                    self.special.add(c)
                elif c == "`" or re.compile(r"\$[({]").match(text, i):
                    self.special.add("$(")
                i += 1
        if word is not None:
            self.words.append(text[word:i])
        self.end, self.raw = i, text[start:i]
        self.exported = self.words[:1] == ["export"]
        self.values = self.words[1:] if self.exported else self.words
        self.ours = [m.groups() for m in map(OURS.match, self.values) if m]

    def check(self):
        """Refuse what could set one of our keys in a way that only a shell can tell."""
        if not self.words or self.words in (["set", "-a"], ["set", "+a"]):
            return
        plain = self.values and all(ASSIGN.match(w) or (self.exported and NAME.match(w)) for w in self.values)
        if plain and not self.special:
            if not self.ours and re.search(r"\n%s=" % SCOPE, self.raw):
                raise Bad("a value with a line that starts with %s=" % SCOPE)  # bin/fleet reads the scope by line
            return
        for _, raw in self.ours:
            decode(raw)  # its own reason, when it has one
        if self.ours:
            raise Bad("more than NAME=value")
        # the user's own X=$(command): its words are not ours to read, as long as it ends on its line and stays off our keys
        if (self.values and ASSIGN.match(self.values[0]) and self.special & {"$(", "("} and not self.special & set(";&<>")
                and "\n" not in self.raw and not any(k in self.raw for k in KEYS)):
            return
        raise Bad("a command or a value that only a shell can read")


def ansi_c(s, i):
    """The body of $'...' (what bash's printf %q writes for non-ASCII), from just after the quote: (bytes, next)."""
    out = bytearray()
    while s[i] != "'":
        if s[i] != "\\":
            out += enc(s[i])
            i += 1
            continue
        m = ESCAPE.match(s, i)
        octal, hexa, ch = m.groups()
        if octal or hexa:
            out.append(int(octal, 8) & 255 if octal else int(hexa, 16))
        elif ch in ANSI:
            out.append(ANSI[ch])
        else:
            raise Bad("an escape \\%s that not every shell reads the same way" % ch)
        i = m.end()
    return bytes(out), i + 1


def decode(s):
    """One shell word as plain text. Anything the shell would have expanded is refused, never guessed."""
    out, i = bytearray(), 0
    while i < len(s):
        c = s[i]
        if s.startswith("\\\n", i):
            i += 2
        elif c == "'":
            j = quoted_end(s, i)
            out += enc(s[i + 1:j - 1])
            i = j
        elif s.startswith("$'", i):
            quoted_end(s, i)
            part, i = ansi_c(s, i + 2)
            out += part
        elif c == '"':
            end = quoted_end(s, i) - 1
            i += 1
            while i < end:
                if s.startswith("\\\n", i):
                    i += 2
                    continue
                if s[i] == "\\" and s[i + 1] in '"\\$`':
                    i += 1
                elif s[i] in "$`":
                    raise Bad("an unescaped %s" % s[i])
                out += enc(s[i])
                i += 1
            i = end + 1
        elif c == "\\":
            out += enc(s[i + 1])
            i += 2
        elif c in "$`;&|<>()":
            raise Bad("an unescaped %s" % c)
        else:
            out += enc(c)
            i += 1
    return dec(bytes(out))


def read_text(path):
    try:
        with open(path, "rb") as f:
            return dec(f.read())
    except FileNotFoundError:
        return ""


def refusal(path, line, why, key="FLEET_HUMAN"):
    example = "%s=global or %s=lanes" % (SCOPE, SCOPE) if key == SCOPE else "%s='Ann Lee'" % key
    return Bad("%s line %d has %s. The kit reads this file without running it. Write the value itself on a line of its "
               "own, for example %s, and run the command again. The file was not changed" % (path, line, why, example))


def parse(path):
    """(text, statements, values, refusals by key). Raises Bad when no key can be trusted."""
    text, pos, found, vals, bad = read_text(path), 0, [], {}, {}
    while pos < len(text):
        line, st = text.count("\n", 0, pos) + 1, None
        try:
            st = Statement(text, pos)
            st.check()
        except Bad as e:
            raise refusal(path, line, e, st.ours[0][0] if st and st.ours else "FLEET_HUMAN")
        for key, raw in st.ours:  # the last one wins, as in a shell
            vals.pop(key, None)
            bad.pop(key, None)
            try:
                vals[key] = decode(raw)
                if re.search(r"[\x00\n\r]", vals[key]):
                    raise Bad("a line break in %s" % key)
                if key == SCOPE and vals[key] not in ("", "global", "lanes"):
                    raise Bad("a rules scope that is not global or lanes")
            except Bad as e:
                bad[key] = refusal(path, line, e, key)
        found.append(st)
        pos = text.find("\n", st.end) + 1 or len(text)
    return text, found, vals, bad


def one_line(key, value, where):
    if re.search(r"[\n\r]", value):
        raise Bad("%s from %s has a line break; a name is one line. Nothing was changed" % (key, where))
    return value


def read(path, keep_saved=None, overrides=None):
    """All four values by key. A name: overrides, then the saved value, then the environment (issue #540). The scope:
    the environment first, unless FLEET_RULES_KEEP_SAVED=1 (fleet update). keep_saved=True puts every saved value
    first; keep_saved=False puts the environment first for all four (what fleet doctor compares against)."""
    _, _, vals, bad = parse(path)
    overrides = overrides or {}
    out = {}
    for key, default in DEFAULTS.items():
        if keep_saved is None:
            keep = key in NAME_KEYS or os.environ.get("FLEET_RULES_KEEP_SAVED") == "1"
        else:
            keep = keep_saved
        if overrides.get(key):
            out[key] = one_line(key, overrides[key], FLAGS.get(key, key))
            continue
        out[key] = (keep and key not in bad and vals.get(key)) or os.environ.get(key)
        if not out[key]:
            if key in bad:
                raise bad[key]
            out[key] = vals.get(key) or default
        elif out[key] == os.environ.get(key):
            one_line(key, out[key], "the environment")
    return out


def env_unused(values, overrides=None):
    """The names whose non-empty environment value read() did not use (a saved name kept over it)."""
    overrides = overrides or {}
    return [k for k in NAME_KEYS if os.environ.get(k) and not overrides.get(k) and os.environ[k] != values[k]]


def unused_note(keys):
    return ("note: kept the %s saved in rules.env; %s in the environment %s not used. To rename, run the installer or "
            "fleet rules refresh with %s" % (
                "name" if len(keys) == 1 else "names", " and ".join(keys), "was" if len(keys) == 1 else "were",
                " ".join("%s NAME" % FLAGS[k] for k in keys)))


def render(path, values):
    """The new text of rules.env: our four keys set to values, in place, everything else as it was."""
    text, found, _, _ = parse(path)
    out, pos, seen = [], 0, set()
    for st in found:
        if not st.ours:
            continue
        seen.update(key for key, _ in st.ours)
        if len(st.words) == 1 and says(text, st, values[st.ours[0][0]]):
            continue
        own = [w for w in st.values if not OURS.match(w)]
        new = [("export " if st.exported else "") + " ".join(own)] if own else []
        new += [line(key, values[key]) for key in dict(st.ours)]
        out += [text[pos:st.start], "\n".join(new)]
        pos = st.end + text.startswith("\r\n", st.end)
    out.append(text[pos:])
    body = "".join(out)
    if body and not body.endswith("\n"):
        body += "\n"
    return body + "".join(line(k, values[k]) + "\n" for k in KEYS if k not in seen)


def line(key, value):
    return "%s=%s" % (key, shlex.quote(value))


def says(text, st, want):
    """True when the line can stay: it starts with the key, holds want, and bin/fleet's sed reads the scope off it."""
    key, raw = st.ours[0]
    if not st.raw.startswith(key) or text.startswith("\r\n", st.end):
        return False
    try:
        return st.raw == line(key, want) if key == SCOPE or "~" in raw else decode(raw) == want
    except Bad:
        return False


def main(argv):
    try:
        if len(argv) >= 2 and argv[0] == "read":
            sets, rest = {}, argv[2:]
            while rest:
                if len(rest) < 2 or rest[0] != "--set" or "=" not in rest[1] or rest[1].split("=", 1)[0] not in NAME_KEYS:
                    sys.stderr.write(__doc__)
                    return 2
                key, value = rest[1].split("=", 1)
                if not value:
                    raise Bad("%s needs a name; nothing was changed" % FLAGS[key])
                sets[key] = value
                rest = rest[2:]
            values = read(argv[1], overrides=sets)
            unused = env_unused(values, sets)
            if unused:
                sys.stderr.buffer.write(enc(unused_note(unused)) + b"\n")
            sys.stdout.buffer.write(b"".join(os.fsencode(v) + b"\0" for v in values.values()))
            return 0
        if len(argv) == 7 and argv[0] == "write":
            text = render(argv[1], dict(zip(KEYS, argv[3:7])))
            with open(argv[2], "wb") as f:
                f.write(enc(text))
            return 0
    except (Bad, OSError) as e:
        sys.stderr.buffer.write(b"FAIL " + enc(str(e)) + b"\n")
        return 1
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
