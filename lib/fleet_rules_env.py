#!/usr/bin/env python3
"""rules.env as data: the names the fleet rules are rendered with. The file is parsed, never run.

  fleet_rules_env.py names RULES_ENV   print human, decide, route, each ended by a NUL
  fleet_rules_env.py write RULES_ENV OUT HUMAN DECIDE ROUTE SCOPE   render the new rules.env into OUT

Each name on its own: a non-empty FLEET_* variable, then the saved one, then the default.
Every line of rules.env that is not one of our four keys keeps its place and its bytes.
"""
import os
import re
import shlex
import sys

NAMES = (("FLEET_HUMAN", "the human"), ("FLEET_DECIDE", "DECIDE"), ("FLEET_ROUTE", "ROUTE"))
SCOPE = "FLEET_RULES_SCOPE"
KEYS = tuple(k for k, _ in NAMES) + (SCOPE,)
ASSIGN = re.compile(r"[ \t]*(?:export[ \t]+)?(%s)=(.*)" % "|".join(KEYS), re.S)
ANSI = {"a": 7, "b": 8, "e": 27, "E": 27, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, "'": 39, '"': 34, "?": 63}


class Bad(Exception):
    pass


def enc(s):
    return s.encode("utf-8", "surrogateescape")


def dec(b):
    return b.decode("utf-8", "surrogateescape")


def ansi_c(s, i):
    """The body of $'...' (what bash's printf %q writes for non-ASCII), from just after the quote: (bytes, next)."""
    out = bytearray()
    while i < len(s):
        c = s[i]
        if c == "'":
            return bytes(out), i + 1
        if c != "\\":
            out += enc(c)
            i += 1
            continue
        m = re.compile(r"\\(?:([0-7]{1,3})|x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|(.))").match(s, i)
        if not m:
            break
        octal, hexa, u4, u8, ch = m.groups()
        if octal:
            out.append(int(octal, 8) & 255)
        elif hexa:
            out.append(int(hexa, 16))
        elif u4 or u8:
            try:
                out += chr(int(u4 or u8, 16)).encode("utf-8")
            except (ValueError, OverflowError):
                raise Bad("an invalid character code")
        elif ch in ANSI:
            out.append(ANSI[ch])
        else:
            raise Bad("an unknown escape \\%s" % ch)
        i = m.end()
    raise Bad("a quote that is not closed")


def decode(raw):
    """One shell value as plain text. Anything the shell would have expanded is refused, never guessed."""
    s, out, i, gap = raw.strip(" \t\r\n"), bytearray(), 0, False
    while i < len(s):
        c = s[i]
        if c in " \t":
            gap = True
            i += 1
            continue
        if gap:
            if c == "#":
                break
            out += b" "  # an unquoted `Ann Lee`, read the way fleet doctor reads it
            gap = False
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise Bad("a quote that is not closed")
            out += enc(s[i + 1:j])
            i = j + 1
        elif s.startswith("$'", i):
            part, i = ansi_c(s, i + 2)
            out += part
        elif c == '"':
            i += 1
            while i < len(s) and s[i] != '"':
                if s[i] == "\\" and i + 1 < len(s) and s[i + 1] in '"\\$`':
                    i += 1
                elif s[i] in "$`":
                    raise Bad("an unescaped %s" % s[i])
                out += enc(s[i])
                i += 1
            if i >= len(s):
                raise Bad("a quote that is not closed")
            i += 1
        elif c == "\\":
            if i + 1 >= len(s):
                raise Bad("a backslash at the end")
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
        return None


def saved(path):
    vals = {}
    for n, line in enumerate((read_text(path) or "").split("\n"), 1):
        m = ASSIGN.match(line)
        if m:
            try:
                vals[m.group(1)] = decode(m.group(2))
            except Bad as e:
                raise Bad("%s line %d (%s) has %s, so the saved name can't be read. Put the value in single quotes "
                          "and rerun; nothing was changed" % (path, n, m.group(1), e))
    return vals


def check_name(key, val, where):
    if re.search(r"[\x00\n\r]", val):
        raise Bad("%s from %s has a line break; a name is one line. Nothing was changed" % (key, where))
    return val


def names(path):
    have, out = saved(path), []
    for key, default in NAMES:
        val, where = os.environ.get(key), "the environment"
        if not val:
            val, where = have.get(key), path
        out.append(check_name(key, val, where) if val else default)
    return out


def render(path, values):
    """The new text of rules.env: our four keys set to values, in place, everything else as it was."""
    text = read_text(path) or ""
    lines, seen = text.split("\n"), set()
    if lines[-1] == "":
        lines.pop()
    for i, line in enumerate(lines):
        m = ASSIGN.match(line)
        if not m:
            continue
        key = m.group(1)
        seen.add(key)
        if not same(key, m.group(2), values[key]) or line != line.lstrip() or line.startswith("export"):
            lines[i] = "%s=%s" % (key, shlex.quote(values[key]))
    lines += ["%s=%s" % (k, shlex.quote(values[k])) for k in KEYS if k not in seen]
    return "\n".join(lines) + "\n"


def same(key, raw, want):
    """True when the line already says want to every reader: ours, doctor's shlex, and bin/fleet's sed for the scope."""
    if key == SCOPE:
        return raw == want
    try:
        return decode(raw) == want and " ".join(shlex.split(raw)) == want
    except (Bad, ValueError):
        return False


def main(argv):
    try:
        if len(argv) == 2 and argv[0] == "names":
            sys.stdout.buffer.write(b"".join(os.fsencode(v) + b"\0" for v in names(argv[1])))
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
