"""test_stop_help.py: `fleet help stopping` and the same table in the README (#1074).

The page compares every way to stop or quiet the fleet, so it must not fall behind the code:
  - a command the page lists that the kit no longer has fails;
  - a new `fleet` command, or a new stop-like verb in bin/ or lib/, fails until it gets a row on the page or a line in
    lib/fleet_stop_help.py's NOT_STOPPING or NOT_LISTED_VERBS, with the reason. Stop-like is the STOPPING_WORD list
    below: a verb outside it, a flag (`--stop`) or a second use of a listed verb in the same file and function is not
    seen;
  - the README table is exactly what the kit prints.
Run: python3 -m unittest test/test_stop_help.py
"""
import glob
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_stop_help as page  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")

# A verb that stops, quiets or takes something away. A new one is a question for the page.
STOPPING_WORD = re.compile(r"^(stop|off|pause|park|quiet|sleep|down|disable|kill|halt|restart|shutdown|retire|forget|"
                           r"cancel|drop|cleanup|night|unload|leave|suspend|freeze|snooze|"
                           r"end|nuke|mute|close|quit|revoke|detach|hold|remove|clear|uninstall|move)(-[a-z0-9-]+)?$")
VERB_PATTERNS = (
    re.compile(r"""add_parser\(\s*["']([a-z][a-z0-9-]*)["']"""),
    re.compile(r"""["']([a-z][a-z0-9-]*)["']:\s*(?:cmd_\w|_lazy\()"""),
    re.compile(r"""\b(?:cmd|verb|what|argv\[[01]\]|args\[0\]|a\.cmd|o\.cmd|args\.cmd)\s*==\s*["']([a-z][a-z0-9-]*)["']"""),
)
VERB_LISTS = (
    re.compile(r"""for \w+ in (\([^()]*\)):\s*\n\s*(?:\w+\.)*(?:\w+ = )?\w+\.add_parser\("""),
    re.compile(r"""\b(?:cmd|verb|what|a\.cmd|o\.cmd|args\.cmd)\s+in\s+(\([^()]*\))"""),
    re.compile(r"""choices=(\([^()]*\))"""),
)


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def dispatcher_words(text):
    """Every word `fleet WORD` answers to: the arms of bin/fleet's last `case $sub in`."""
    body = text[text.rindex("\ncase $sub in\n"):]
    body = body[:body.index("\nesac")]
    words = set()
    for m in re.finditer(r"^  ([-a-z][a-z0-9|_-]*)\)", body, re.M):
        words.update(w for w in m.group(1).split("|") if w and not w.startswith("-"))
    return words


def functions(text):
    """For a shell file: (offset, name of the function the text from there on belongs to, or "")."""
    spans, at = [(0, "")], 0
    for line in text.splitlines(True):
        head = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\(\) *\{", line)
        if head:
            spans.append((at, head.group(1)))
        at += len(line)
        if line.rstrip() == "}" or (head and re.search(r"\}\s*(#.*)?$", line.rstrip())):
            spans.append((at, ""))
    return spans


def stop_verbs():
    """{(where, verb)} for every stop-like verb bin/ and lib/ take. WHERE is the file, and in a shell file also the
    function (bin/fleet:cmd_night), so a second `stop` elsewhere in a big script is a new one."""
    found = set()
    paths = [p for pattern in ("bin/fleet*", "lib/fleet_*.py", "lib/*.sh")
             for p in glob.glob(os.path.join(ROOT, *pattern.split("/")))]
    for path in paths:
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        if rel == "lib/fleet_stop_help.py":
            continue
        text = read(rel)
        with open(path, "rb") as f:
            python = rel.endswith(".py") or b"python" in f.readline()
        hits = []  # (offset, word)
        for rx in VERB_PATTERNS:
            hits += [(m.start(), m.group(1)) for m in rx.finditer(text)]
        for rx in VERB_LISTS:
            for m in rx.finditer(text):
                hits += [(m.start(), w) for w in re.findall(r"""["']([a-z][a-z0-9-]*)["']""", m.group(1))]
        if not python:  # case arms and `[ "${1:-}" = word ]`
            for m in re.finditer(r"(?:^|\bin |;;)\s*([a-z][a-z0-9-]*(?:\|[a-z0-9-]+)*)\)", text, re.M):
                hits += [(m.start(1), w) for w in m.group(1).split("|")]
            hits += [(m.start(), m.group(1)) for m in re.finditer(r'''"\$\{1:-\}" = "?([a-z][a-z0-9-]*)''', text)]
        spans = [(0, "")] if python else functions(text)
        for at, word in hits:
            if STOPPING_WORD.match(word):
                name = [n for start, n in spans if start <= at][-1]
                found.add((rel + (":" + name if name else ""), word))
    return found


def fleet_help(*args):
    with tempfile.TemporaryDirectory() as tmp:
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "FLEET_STATE": os.path.join(tmp, "state"),
               "FLEET_TMUX_SOCKET": "stop-help-%d" % os.getpid(), "TMUX_TMPDIR": tmp}
        out = subprocess.run([FLEET, "help"] + list(args), capture_output=True, text=True, env=env, timeout=30)
        made = os.path.exists(env["FLEET_STATE"])
    return out, made


class Page(unittest.TestCase):
    def test_help_stopping_prints_the_page_and_touches_nothing(self):
        out, made = fleet_help("stopping")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, page.render_text())
        self.assertFalse(made, "help made a state folder")

    def test_readme_holds_the_same_table(self):
        readme = read("README.md")
        self.assertIn(page.README_START, readme)
        held = readme[readme.index(page.README_START):readme.index(page.README_END) + len(page.README_END)]
        self.assertEqual(held + "\n", page.render_markdown(),
                         "README is behind: python3 lib/fleet_stop_help.py --readme writes it")

    def test_every_cell_is_filled(self):
        for row in page.ROWS:
            for key, label in page.COLUMNS:
                self.assertTrue(row[key].strip(), "%s has no %r cell" % (row["command"], label))

    def test_every_want_points_at_a_listed_command(self):
        listed = {name for row in page.ROWS for name in [row["command"]]}
        for want, commands, _ in page.WANTS:
            for command in commands:
                self.assertIn(command, listed, "%r points at %s, which has no row" % (want, command))

    def test_every_command_the_page_mentions_exists(self):
        words = dispatcher_words(read("bin", "fleet"))
        text = [how for _, _, how in page.WANTS] + [row[key] for row in page.ROWS for key, _ in page.COLUMNS]
        for word in re.findall(r"`fleet ([a-z][a-z-]*)", " ".join(text + page.NOTES)):
            self.assertIn(word, words, "the page tells the reader to run `fleet %s`, which fleet lacks" % word)

    def test_the_wants_the_page_must_answer(self):
        wants = " ".join(w for w, _, _ in page.WANTS).lower()
        for need in ("close the laptop", "restart the computer", "overnight", "one lane"):
            self.assertIn(need, wants)


class AgainstTheCode(unittest.TestCase):
    def test_listed_commands_still_exist(self):
        words = dispatcher_words(read("bin", "fleet"))
        verbs = stop_verbs()
        for row in page.ROWS:
            word, verb, source = row["code"]
            self.assertIn(word, words, "%s: fleet has no %r command" % (row["command"], word))
            if verb:
                self.assertIn((source, verb), verbs, "%s: %s no longer takes %r" % (row["command"], source, verb))

    def test_every_command_has_a_row_or_a_reason(self):
        words = dispatcher_words(read("bin", "fleet"))
        rows = {row["code"][0] for row in page.ROWS}
        missing = sorted(words - rows - set(page.NOT_STOPPING))
        self.assertEqual(missing, [], "new command(s): give each a row in lib/fleet_stop_help.py ROWS, or add it to "
                                      "NOT_STOPPING if it stops and quiets nothing")
        self.assertEqual(sorted(set(page.NOT_STOPPING) - words), [], "NOT_STOPPING names commands that are gone")

    def test_every_stop_verb_has_a_row_or_a_reason(self):
        listed = {(row["code"][2], row["code"][1]) for row in page.ROWS if row["code"][1]}
        verbs = stop_verbs()
        missing = sorted(verbs - listed - set(page.NOT_LISTED_VERBS))
        self.assertEqual(missing, [], "new stop-like verb(s): give each a row in lib/fleet_stop_help.py ROWS, or a "
                                      "line with the reason in NOT_LISTED_VERBS")
        self.assertEqual(sorted(set(page.NOT_LISTED_VERBS) - verbs), [], "NOT_LISTED_VERBS names verbs that are gone")

    def test_a_second_stop_in_another_function_is_its_own(self):
        text = 'cmd_a() {\n  case $1 in\n    stop) : ;;\n  esac\n}\nx\n'
        self.assertEqual([name for _, name in functions(text)], ["", "cmd_a", ""])

    def test_a_new_command_is_noticed(self):
        text = read("bin", "fleet").replace("\n  stop) cmd_stop", "\n  hibernate) : ;;\n  stop) cmd_stop")
        self.assertIn("hibernate", dispatcher_words(text) - set(page.NOT_STOPPING) - {r["code"][0] for r in page.ROWS})


if __name__ == "__main__":
    unittest.main()
