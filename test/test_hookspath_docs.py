"""test_hookspath_docs.py: no file in the kit tells anyone to set core.hooksPath to anything but the relative
`githooks` (#263).

An absolute core.hooksPath set from a worktree lands in the clone's shared .git/config and names that worktree's
githooks/. Once the worktree is removed, git runs no hooks at all and prints no warning, so the trailer gates and the
clone's own .git/hooks are off for every checkout. The relative form resolves against each working tree's root and
cannot dangle.

The lint reads every text file in the tree (like test_privacy.sh) and finds each command that sets the key:
`git [-C dir] config [--local|...] core.hooksPath VALUE` and `-c core.hooksPath=VALUE`, across line breaks and
case-insensitively, since git keys are. VALUE must be exactly `githooks`. Reads (`--get`, `--show-origin`,
`--unset`) and prose like "(core.hooksPath on)" are not settings. Code that sets the key on purpose for its own
scratch repo is exempt by exact path only, so a new doc, skill or role file is covered by default.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXEMPT = {
    "test/test_trailer_hooks.sh",   # points a scratch repo at this checkout's githooks/
    "test/test_hookspath_docs.py",  # this file: its fixtures hold the bad forms on purpose
    "bin/fleet-update",              # disables hooks only in its disposable preview repository
    "test/test_release_gate_linux_leg.sh",  # -c core.hooksPath=/dev/null: one commit in its own scratch repo
    "lib/fleet_probe.py",           # -c core.hooksPath=<devnull>: turns hooks off for a read-only probe
}
SKIP_DIRS = {".git", "node_modules", "dist", "target", "__pycache__"}

SET_CONFIG = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?(?:-c\s+\S+\s+)*config\s+(?:--(?:global|local|system|worktree|file\s+\S+)\s+)*"
    r"core\.hooksPath\s+(?!-)(\S+)", re.I)
SET_DASH_C = re.compile(r"-c\s+[\"']?core\.hooksPath=([^\s\"'`]*)", re.I)


def _clean(value):
    return value.strip("\"'`").rstrip(".,;:)").strip("\"'`")


def offenders(text):
    """Values set for core.hooksPath in text that are not the relative `githooks`."""
    flat = re.sub(r"\\\n", " ", text)          # shell line continuations
    flat = re.sub(r"\s+", " ", flat)           # commands wrapped across lines in prose
    bad = []
    for rx in (SET_CONFIG, SET_DASH_C):
        for m in rx.finditer(flat):
            v = _clean(m.group(1))
            if v != "githooks":
                bad.append(v or "<empty>")
    return bad


def scan(root):
    hits = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, root)
            if rel in EXEMPT:
                continue
            try:
                with open(p, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if b"\0" in raw[:8192] or b"hookspath" not in raw.lower():
                continue
            for v in offenders(raw.decode("utf-8", "replace")):
                hits.append("%s: core.hooksPath %s" % (rel, v))
    return hits


class LintFixtures(unittest.TestCase):
    def test_absolute_forms_fail(self):
        for s in [
            'git config core.hooksPath "$(git rev-parse --show-toplevel)/githooks"',
            "git config core.hooksPath $PWD/githooks",
            "git config core.hooksPath ~/dev/kit/githooks",
            "git config core.hooksPath /opt/kit/githooks",
            "git config --local core.hooksPath \"$HOME/kit/githooks\"",
            "git -C ../main config core.hooksPath ${ROOT}/githooks",
            "GIT CONFIG CORE.HOOKSPATH /abs/githooks",
            "git -c core.hooksPath=/abs/githooks commit",
            "Turn them on with `git config core.hooksPath\n\"$(git rev-parse --show-toplevel)/githooks\"`: it refuses",
            "git config core.hooksPath \\\n  /abs/githooks",
            "git config core.hooksPath .githooks",
        ]:
            with self.subTest(s=s):
                self.assertTrue(offenders(s), s)

    def test_relative_and_reads_pass(self):
        for s in [
            "git config core.hooksPath githooks",
            "`git config core.hooksPath githooks`.",
            "git config core.hooksPath 'githooks'",
            "git -c core.hooksPath=githooks commit",
            "No AI trailers (core.hooksPath on). Push your branch.",
            "git config --get core.hooksPath",
            "git config --show-origin --get core.hooksPath",
            "git config --unset core.hooksPath",
            "core.hooksPath githooks replaces .git/hooks",
        ]:
            with self.subTest(s=s):
                self.assertEqual(offenders(s), [], s)


class KitDocs(unittest.TestCase):
    def test_no_file_recommends_an_absolute_hooks_path(self):
        hits = scan(ROOT)
        self.assertEqual(hits, [], "set core.hooksPath to the relative `githooks` (#263):\n  " + "\n  ".join(hits))

    def test_exempt_paths_exist(self):
        for rel in EXEMPT:
            with self.subTest(rel=rel):
                self.assertTrue(os.path.isfile(os.path.join(ROOT, rel)), rel + " is exempt but missing")


if __name__ == "__main__":
    unittest.main()
