"""test_readme_windows.py: the kit gives one answer about Windows (refs #917).

The README's starter step ("## New computer"), its "## Limits" list and the site page (docs/index.html) each carry the
same three sentences, from "Windows: WSL 2 is the way in" to "the fleet needs tmux.". Changing one place alone fails
here. When the answer changes, change all of them together, docs/ui/windows.md's status line, and this file.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANSWER = re.compile(r"Windows: WSL 2 is the way in\b.*?the fleet needs tmux\.")
UNPROVEN = "not yet proven on a real Windows 11 PC"
# Sentences that would contradict the answer from beside it.
CONTRADICTION = re.compile(r"\bno Windows(?: support\b|[.;,])|\bWindows (?:is|works) (?:now )?(?:fully )?supported\b")


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def plain(text):
    """Markdown or HTML as running text: no code marks, no <code> tags, single spaces."""
    return re.sub(r"\s+", " ", re.sub(r"</?code>|`", "", text))


def section(md, title):
    m = re.search(r"^## %s\n(.*?)(?=^## |\Z)" % re.escape(title), md, re.M | re.S)
    return m.group(1) if m else ""


def places(readme, index):
    """The answer as each place gives it: a list per place, so a missing or doubled one shows."""
    texts = {
        "README.md ## New computer": section(readme, "New computer"),
        "README.md ## Limits": section(readme, "Limits"),
        "docs/index.html": index,
    }
    return {name: ANSWER.findall(plain(text)) for name, text in texts.items()}


def problems(readme, index):
    found = places(readme, index)
    bad = ["%s: %d Windows answers, want 1" % (n, len(a)) for n, a in found.items() if len(a) != 1]
    if not bad and len({a[0] for a in found.values()}) != 1:
        bad.append("the places differ: %r" % found)
    limits = [plain(b).strip() for b in re.findall(r"^- .*Windows.*$", section(readme, "Limits"), re.M)]
    if not bad and limits != ["- " + found["README.md ## Limits"][0]]:
        bad.append("the Limits list says more about Windows than the answer: %r" % limits)
    for name, text in (("README.md", readme), ("docs/index.html", index)):
        bad += ["%s also says %r" % (name, m) for m in CONTRADICTION.findall(plain(text))]
    return bad


class WindowsAnswer(unittest.TestCase):
    def test_every_place_gives_the_same_answer(self):
        self.assertEqual(problems(read("README.md"), read("docs/index.html")), [])

    def test_the_answer_names_the_starter_and_what_is_not_proven(self):
        answers = places(read("README.md"), read("docs/index.html"))["README.md ## New computer"]
        self.assertEqual(len(answers), 1)
        self.assertIn("irm https://sblattj.github.io/win | iex", answers[0])
        self.assertIn(UNPROVEN, answers[0])
        self.assertIn("**Status: unproven.**", read("docs/ui/windows.md"))

    def test_nothing_still_says_there_is_no_windows(self):
        for rel in ("README.md", "INTERFACES.md", "docs/index.html"):
            self.assertEqual(CONTRADICTION.findall(plain(read(rel))), [], rel)

    def test_a_change_to_one_place_alone_is_caught(self):
        readme, index = read("README.md"), read("docs/index.html")
        self.assertEqual(problems(readme, index), [])
        head, mark, limits = readme.partition("\n## Limits\n")
        for name, pair in {
            "starter step": (head.replace("is the way in", "is the way in today") + mark + limits, index),
            "Limits": (head + mark + limits.replace(UNPROVEN, "proven on a real Windows 11 PC"), index),
            "site page": (readme, index.replace(UNPROVEN, "proven")),
            "sentence added after the step": (head.replace("needs tmux.", "needs tmux. Windows is now supported.")
                                              + mark + limits, index),
            "sentence added to the Limits bullet": (head + mark + limits.replace("needs tmux.", "needs tmux. It works."), index),
        }.items():
            self.assertNotEqual(problems(*pair), [], name)


if __name__ == "__main__":
    unittest.main()
