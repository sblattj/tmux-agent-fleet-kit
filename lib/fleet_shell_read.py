"""The simple commands in a shell command's text, in order, with their arguments as the program would get them.

lib/fleet_role_guard.py's word_lists splits too much on purpose: its deny rules look for a pattern and may see one too
many. A check that reads arguments needs the real ones, so this drops redirections and comments, joins continued lines,
strips `if`, `then`, `do`, `!` and `{`, takes a heredoc body as text (as commands for a shell), and fills in a variable
that the same text sets once or the environment holds. Text nobody can know ahead keeps a `$` in its word.

A command is a Command. When it is all of a `$(...)` that asks git for the current branch or the top directory (or runs
`pwd`), `token` is the text that stands for its output in later words; the caller, which knows the directory, fills it in.
"""
import collections
import os
import re

OPEN, CLOSE = "(", ")"  # a subshell's start and end: a `cd` inside it ends with it
# raw: every word. ws: from the program on, without its wrappers. repo: the GH_REPO it runs with, or None
Command = collections.namedtuple("Command", "raw ws token repo")
KEYWORDS = ("if", "then", "elif", "else", "while", "until", "do", "!", "{", "}")
ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
CHANGING = ("PWD", "OLDPWD", "RANDOM", "SECONDS", "LINENO")
ASKS = ("git branch --show-current", "git rev-parse --abbrev-ref HEAD", "git symbolic-ref --short HEAD",
        "git rev-parse --show-toplevel", "pwd")
TOKEN = re.compile("\\$\0\\d+\0")
EXPORTED = "export GH_REPO"
REDIRECT = re.compile(r"&>>?|<<<|<>|[<>]&|>>|>\||[<>]")
SEPARATOR = re.compile(r"&&|\|\||;;|\|&|[;|&\n]")
DEPTH = 4


def program(words):
    """WORDS from the program on. The guard's program_words takes the duration off `timeout`, not off `gtimeout`."""
    import fleet_role_guard as G
    return G.program_words(["timeout" if os.path.basename(w) == "gtimeout" else w for w in words])


class Unclosed(Exception):
    pass


class Reader:
    def __init__(self, text, out, known, depth):
        self.s, self.i, self.out, self.known, self.depth = text, 0, out, known, depth
        self.printed = None  # what the last `cat <<EOF` prints

    def value(self, m):
        name = m.group(1) or m.group(2)
        if name == "PWD" and name not in self.known:
            token = "$\0%d\0" % len(self.out)
            self.out.append(Command(["pwd"], ["pwd"], token, None))
            return token
        got = self.known[name] if name in self.known else None if name in CHANGING else os.environ.get(name)
        return "$" + name if got is None else got

    def assign(self, name, value):
        # set twice, which one counts depends on the run
        self.known[name] = None if name in self.known or "$" in TOKEN.sub("", value) else value

    def until(self, end):
        k = self.i
        while k < len(self.s) and self.s[k] != end:
            k += 2 if self.s[k] == "\\" else 1
        if k >= len(self.s):
            raise Unclosed()
        body, self.i = self.s[self.i:k], k + 1
        return body

    def dollar(self):
        """The text of the $... or `...` at i. Its commands go to out, in a scope of their own."""
        s = self.s
        if s[self.i] == "`" or s.startswith("$(", self.i):
            at = len(self.out)
            self.out.append(OPEN)
            if s[self.i] == "`":
                self.i += 1
                body = re.sub(r"\\([`\\$])", r"\1", self.until("`"))
                Reader(body, self.out, self.known, self.depth).run()
            else:
                self.i += 2
                self.printed = None
                self.run(")")
            self.out.append(CLOSE)
            ran = [" ".join(c.ws) for c in self.out[at + 1:-1] if c not in (OPEN, CLOSE)]
            if ran[:1] and ran[0] in ASKS and ran[1:] in ([], ["pwd"]):  # `... || pwd` only matters outside a repo
                token = "$\0%d\0" % at
                self.out[at + 1] = self.out[at + 1]._replace(token=token)
                return token
            if ran == ["cat"] and self.printed is not None:
                return self.printed.rstrip("\n")
            return "$"
        m = VARIABLE.match(s, self.i)
        if m:
            self.i = m.end()
            return self.value(m)
        if s.startswith("${", self.i):
            self.until("}")
            return "$"
        self.i += 1
        return "$"

    def double(self, end='"'):
        """Text up to the closing quote, or to the end of a heredoc body."""
        s, out = self.s, []
        while self.i < len(s):
            c = s[self.i]
            if c == end:
                self.i += 1
                return "".join(out)
            if c == "\\" and self.i + 1 < len(s):
                n = s[self.i + 1]
                out.append("" if n == "\n" else n if n in '$`"\\' else c + n)
                self.i += 2
            elif c in "$`":
                out.append(self.dollar())
            else:
                out.append(c)
                self.i += 1
        if end is None:
            return "".join(out)
        raise Unclosed()

    def word(self):
        """(the word at i without its quotes, whether it had any), or (None, False) when none starts here."""
        s, out, quoted, start = self.s, [], False, self.i
        while self.i < len(s):
            c = s[self.i]
            if c == "\\":
                if s[self.i + 1:self.i + 2] != "\n":
                    out.append(s[self.i + 1:self.i + 2])
                    quoted = True
                self.i += 2
            elif c == "'":
                self.i = s.find("'", self.i + 1) + 1
                if not self.i:
                    raise Unclosed()
                out.append(s[s.rfind("'", 0, self.i - 1) + 1:self.i - 1])
                quoted = True
            elif s.startswith("$'", self.i):
                self.i += 2
                out.append(re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), self.until("'")))
                quoted = True
            elif c == '"' or s.startswith('$"', self.i):
                self.i += 1 if c == '"' else 2
                out.append(self.double())
                quoted = True
            elif s[self.i:self.i + 2] in ("<(", ">("):  # process substitution
                self.i += 2
                self.out.append(OPEN)
                self.run(")")
                self.out.append(CLOSE)
                out.append("$")
            elif c in "$`":
                out.append(self.dollar())
            elif c in " \t\n;|&()<>":
                break
            else:
                out.append(c)
                self.i += 1
        text = "".join(out)
        return (text, quoted) if text or quoted else (None, self.i > start)

    def spaces(self):
        while self.i < len(self.s) and (self.s[self.i] in " \t" or self.s.startswith("\\\n", self.i)):
            self.i += 2 if self.s[self.i] == "\\" else 1

    def run(self, end=None):
        """Read commands up to END, or to the end of the text."""
        s, words, bodies = self.s, [], []
        while True:
            self.spaces()
            if self.i >= len(s):
                if end:
                    raise Unclosed()
                self.emit(words)
                return
            c = s[self.i]
            if c == "#":
                k = s.find("\n", self.i)
                self.i = len(s) if k < 0 else k
            elif c == ")":
                self.i += 1
                self.emit(words)
                words = []
                if end:
                    return
            elif c == "(":  # a subshell, or the () of a function
                self.i += 1
                self.emit(words)
                words = []
                self.out.append(OPEN)
                self.run(")")
                self.out.append(CLOSE)
            elif re.match(r"<<-?(?!<)", s[self.i:self.i + 3]) and not s.startswith("<<<", self.i):
                tabs = s.startswith("<<-", self.i)
                self.i += 3 if tabs else 2
                self.spaces()
                mark, quoted = self.word()
                bodies.append((mark or "", tabs, quoted, words))
            elif REDIRECT.match(s, self.i) and s[self.i:self.i + 2] not in ("<(", ">("):
                self.i = REDIRECT.match(s, self.i).end()
                self.spaces()
                self.word()
            elif SEPARATOR.match(s, self.i):
                self.i = SEPARATOR.match(s, self.i).end()
                self.emit(words)
                if c == "\n":
                    for body in bodies:
                        self.heredoc(*body)
                    bodies = []
                words = []
            else:
                start = self.i
                text, _ = self.word()
                fd = s[start:self.i].isdigit() and s[self.i:self.i + 1] in ("<", ">")
                if text is not None and not fd:
                    words.append(text)

    def heredoc(self, mark, tabs, quoted, words):
        lines = []
        while self.i < len(self.s):
            k = self.s.find("\n", self.i)
            k = len(self.s) if k < 0 else k
            line, self.i = self.s[self.i:k], k + 1
            if (line.lstrip("\t") if tabs else line) == mark:
                break
            lines.append(line)
        self.i = min(self.i, len(self.s))
        import fleet_role_guard as G
        ws, body = program(words), "\n".join(lines)
        if ws and ws[0] in G.SHELLS and shell_script(ws) == (False, []):
            self.nested(body)
        else:
            text = body if quoted else Reader(body, self.out, self.known, self.depth).double(None)
            self.printed = text if ws == ["cat"] else None

    def nested(self, text):
        if self.depth < DEPTH:
            self.out.append(OPEN)
            Reader(text, self.out, self.known, self.depth + 1).run()
            self.out.append(CLOSE)

    def emit(self, words):
        import fleet_role_guard as G
        while words and words[0] in KEYWORDS:
            words = words[1:]
        sets = words[1:] if words[:1] in (["export"], ["local"], ["declare"], ["readonly"], ["typeset"]) else words
        if sets and all(ASSIGN.fullmatch(w) for w in sets):
            for w in sets:
                name, value = ASSIGN.fullmatch(w).groups()
                self.assign(name, value)
                if name == "GH_REPO" and words[0] == "export":
                    self.known[EXPORTED] = value
            return
        if words[:1] in (["for"], ["read"], ["select"]):
            self.known.update((w, None) for w in words[1:] if w.isidentifier())
        ws = program(words)
        if not ws:
            return
        if any(os.path.basename(w) == "xargs" for w in words[:len(words) - len(ws)]):
            words, ws = words + ["$"], ws + ["$"]  # arguments that only the run knows
        was = self.known.get(EXPORTED)
        repo = next((w[len("GH_REPO="):] for w in reversed(words) if w.startswith("GH_REPO=")), was)
        self.out.append(Command(words, ws, None, repo))
        if ws[0] == "eval" and self.depth < DEPTH:
            Reader(" ".join(ws[1:]), self.out, self.known, self.depth + 1).run()
        elif ws[0] in G.SHELLS:
            is_text, rest = shell_script(ws)
            if is_text and rest:
                self.known[EXPORTED] = repo
                self.nested(rest[0])
                self.known[EXPORTED] = was


def shell_script(ws):
    """(whether `bash ... WORDS` runs WORDS[0] as text, WORDS after the options). -o in a cluster takes a word too."""
    i, is_text = 1, False
    while i < len(ws) and ws[i][:1] in ("-", "+") and len(ws[i]) > 1:
        if ws[i][:2] == "--":
            i += 1
            continue
        is_text = is_text or "c" in ws[i]
        i += 2 if ws[i][-1] in "oO" else 1
    return is_text, ws[i:] if ws[i:] != ["-"] else []


def commands(text):
    """OPEN, CLOSE and Commands in order. Text whose quotes don't close is split the
    guard's way, which sees too much rather than too little."""
    out = []
    try:
        Reader(text, out, {}, 0).run()
        return out
    except Unclosed:
        import fleet_role_guard as G
        return [Command(raw, ws, None, None) for raw, ws in G.word_lists(text)]
