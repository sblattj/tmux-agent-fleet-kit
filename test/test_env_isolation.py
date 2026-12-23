#!/usr/bin/env python3
"""Issue #613: a test never writes the real per-user config.

The kit's installers resolve their targets from CODEX_HOME, XDG_CONFIG_HOME, KIRO_HOME and the rest before HOME
(install/rules.sh: CODEX_MD=${CODEX_HOME:-$HOME/.codex}/AGENTS.md). run_all.py passed those through, so a test that set
only a scratch HOME and ran a rules refresh inside a fleet lane (lanes export CODEX_HOME) wrote the real ~/.codex.

- Runner: run a real `install/rules.sh refresh --cli codex` in the environment run_all.py gives a file, with a scratch
  HOME and a decoy for every per-user config variable in the parent. The decoys must come out byte for byte and mtime
  for mtime unchanged, and the scratch HOME's copy must be the one refreshed (a refresh that wrote nothing would pass
  the first check too).
- Helper: test/scrub_secret_env.sh drops the same names for a file run directly.
- Lint: every test file that runs an installer, a rules refresh or `fleet update` sets its own HOME (itself or through
  a helper it sources or imports), since with the overrides gone HOME alone decides where that run writes.
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import run_all  # noqa: E402

BEGIN, END = "<!-- fleet-rules:begin -->", "<!-- fleet-rules:end -->"
STALE = "rules text from an older kit, test_env_isolation sentinel 613"
# the guard's own copy, so it can run against a runner without the fix (red); test_runner_list_agrees pins the two
VARS = ("CODEX_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "CLAUDE_CONFIG_DIR",
        "KIRO_HOME", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR")


def tree(root):
    """{relative path: (size, mtime_ns, sha256)} of every file and dir under root (dirs: mtime only)."""
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            h = ""
            if n in files and os.path.isfile(p):
                with open(p, "rb") as f:
                    h = hashlib.sha256(f.read()).hexdigest()
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns, h)
    return out


class Runner(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="envisol.")
        self.addCleanup(shutil.rmtree, self.t, True)

    def codex_home(self, d):
        """A codex home that looks installed: a rules block a refresh rewrites, and one role profile."""
        os.makedirs(d)
        with open(os.path.join(d, "AGENTS.md"), "w") as f:
            f.write("# my own codex notes\n\n%s\n%s\n%s\n" % (BEGIN, STALE, END))
        with open(os.path.join(d, "fleet-worker.config.toml"), "w") as f:
            f.write('model_reasoning_effort = "medium"\n')

    def test_refresh_under_the_runner_leaves_the_decoys_alone(self):
        home, decoy = os.path.join(self.t, "home"), os.path.join(self.t, "decoy")
        self.codex_home(os.path.join(home, ".codex"))
        parent = {k: v for k, v in os.environ.items() if k not in VARS}
        parent["HOME"] = home
        for k in VARS:
            parent[k] = os.path.join(decoy, k.lower())
            os.makedirs(parent[k])
        shutil.rmtree(parent["CODEX_HOME"])
        self.codex_home(parent["CODEX_HOME"])  # real-looking, as the ~/.codex a lane's CODEX_HOME names
        parent.pop(run_all.KEEP_VAR, None)
        with mock.patch.dict(os.environ, parent, clear=True):
            env = run_all.clean_env()
        env["TMPDIR"] = os.path.join(self.t, "tmp") + "/"
        os.makedirs(env["TMPDIR"])
        before = tree(decoy)
        self.assertIn(os.path.join("codex_home", "AGENTS.md"), before)
        p = subprocess.run(["bash", os.path.join(ROOT, "install", "rules.sh"), "refresh", "--cli", "codex"], cwd=self.t,
                           env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=120)
        out = p.stdout.decode("utf-8", "replace")
        self.assertEqual(p.returncode, 0, out)
        after = tree(decoy)
        changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        self.assertEqual(changed, [], "the refresh wrote outside its scratch HOME (decoy paths changed):\n" + out)
        with open(os.path.join(home, ".codex", "AGENTS.md")) as f:
            mine = f.read()
        self.assertNotIn(STALE, mine, "control: the scratch HOME's codex rules block was not refreshed:\n" + out)
        self.assertIn("# my own codex notes", mine)
        self.assertTrue(os.path.isdir(os.path.join(home, ".config", "fleet")), "control: no rules layer in the scratch HOME")

    def test_runner_list_agrees(self):
        self.assertEqual(tuple(getattr(run_all, "USER_CONFIG_VARS", ())), VARS)

    def test_kept_names_still_pass(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/x", "XDG_DATA_HOME": "/y", run_all.KEEP_VAR: "XDG_DATA_HOME"}):
            env = run_all.clean_env()
        self.assertNotIn("CODEX_HOME", env)
        self.assertEqual(env.get("XDG_DATA_HOME"), "/y")


class Helper(unittest.TestCase):
    def test_scrub_secret_env_drops_the_same_names(self):
        env = {"PATH": os.environ["PATH"], "HOME": "/nohome", "KEEPME": "1"}
        env.update({k: "/decoy/" + k for k in VARS})
        script = '. "$1"; for v in %s KEEPME; do printf "%%s=%%s\\n" "$v" "${!v-UNSET}"; done' % " ".join(VARS)
        p = subprocess.run(["bash", "-c", script, "_", os.path.join(HERE, "scrub_secret_env.sh")], env=env,
                           stdout=subprocess.PIPE, timeout=30)
        got = dict(l.split("=", 1) for l in p.stdout.decode().splitlines())
        self.assertEqual(got, dict({k: "UNSET" for k in VARS}, KEEPME="1"))


# A line that runs an installer, a rules refresh or `fleet update` / `fleet install`. A fixture's `"by": "fleet update"` is a
# recorded name (who retired a desk), not a run.
INSTALLS = re.compile(r"install/(rules|codex|kiro|opencode|claude|agy|kiro-lane-home)\.sh"
                      r"|(?<!\"by\": \")\b(bin/fleet|fleet|FLEET|KIT|kit|F)\b[\"'}]*[ ,(]+[\"']?(update|install)\b(?![-_])"
                      r"|\brules[\"']?[ ,]+[\"']?refresh\b|bootstrap\.sh")
# A line that sets HOME for what the test runs (a shell assignment or export, an env dict key, a keyword argument,
# `env HOME=...`, also as an argument list's own item: ["env", "-i", "HOME=" + home]), or calls a helper that does
# (no_host_tick).
SETS_HOME = re.compile(r"(^|[\s;({\[])(export\s+|local\s+)?HOME=|[\"']HOME[\"']\s*[:\]]|[(,]\s*HOME\s*=|[\[,]\s*[\"']HOME=[\"']\s*\+"
                       r"|\bno_host_tick\b")
SOURCES = re.compile(r"^\s*(?:\.|source)\s+\"?\$(?:\{?HERE\}?|\(dirname \"\$0\"\)|\{?ROOT\}?/test|\{?TESTDIR\}?)/([\w.]+\.sh)")
IMPORTS = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))")
# Matches that are not an install: the reason is checked by reading the line, and the list stays short.
NOT_AN_INSTALL = {
    "test_pr_loop.py": "`fleet pr-loop update`, a pr-loop status write",
    "test_pr_loop_checks.py": "`fleet pr-loop update`",
    "test_pr_loop_tasks.py": "`fleet pr-loop update`",
    "test_watch_babysits.py": "`fleet pr-loop update`",
}


def code_lines(path):
    """Lines that can run something: no comment lines, no trailing ` # comment`, no echo or printf of a message."""
    with open(path, errors="replace") as f:
        lines = [l.split(" # ")[0] if path.endswith(".sh") else l for l in f if not l.lstrip().startswith("#")]
    return [l for l in lines if not re.match(r"\s*(echo|printf)\b", l)]


def helpers(path):
    """Test-dir files this one sources (shell) or imports (python)."""
    out = []
    for l in code_lines(path):
        m = SOURCES.match(l) if path.endswith(".sh") else IMPORTS.match(l)
        if not m:
            continue
        name = m.group(1) if path.endswith(".sh") else (m.group(1) or m.group(2)).split(".")[0]
        f = os.path.join(HERE, name if path.endswith(".sh") else name + ".py")
        if not os.path.isfile(f) and not path.endswith(".sh") and os.path.isdir(os.path.join(HERE, name)):
            f = os.path.join(HERE, name)
        if os.path.exists(f):
            out.append(f)
    return out


def sets_home(path, seen=None):
    seen = set() if seen is None else seen
    if path in seen:
        return False
    seen.add(path)
    files = [os.path.join(path, n) for n in sorted(os.listdir(path)) if n.endswith(".py")] if os.path.isdir(path) else [path]
    for f in files:
        if any(SETS_HOME.search(l) for l in code_lines(f)) or any(sets_home(h, seen) for h in helpers(f)):
            return True
    return False


class Lint(unittest.TestCase):
    def test_every_install_test_sets_its_own_home(self):
        bad, hits = [], 0
        for n in sorted(os.listdir(HERE)):
            p = os.path.join(HERE, n)
            if not (n.endswith(".sh") or n.endswith(".py")) or n == os.path.basename(__file__) or not os.path.isfile(p):
                continue
            lines = [l.strip() for l in code_lines(p) if INSTALLS.search(l)]
            if not lines or n in NOT_AN_INSTALL:
                continue
            hits += 1
            if not sets_home(p):
                bad.append("%s: %s" % (n, lines[0][:120]))
        self.assertGreater(hits, 20, "the INSTALLS pattern matches almost nothing; it is broken")
        self.assertEqual(bad, [], "these test files run an installer, a rules refresh or fleet update without setting "
                                  "their own HOME (#613):\n" + "\n".join(bad))

    def test_not_an_install_entries_still_match_and_are_pr_loop(self):
        for n, why in NOT_AN_INSTALL.items():
            with self.subTest(n=n):
                lines = [l for l in code_lines(os.path.join(HERE, n)) if INSTALLS.search(l)]
                self.assertTrue(lines, "%s no longer matches; drop it from NOT_AN_INSTALL" % n)
                self.assertTrue(all("update" in l for l in lines), lines)
                with open(os.path.join(HERE, n)) as f:
                    self.assertIn("pr-loop", f.read(), why)

    def test_lint_catches_a_bad_file(self):
        d = tempfile.mkdtemp(prefix="envisol-lint.")
        self.addCleanup(shutil.rmtree, d, True)
        bad, good = os.path.join(d, "bad.sh"), os.path.join(d, "good.sh")
        with open(bad, "w") as f:
            f.write('T=$(mktemp -d)\nbash "$ROOT/install/rules.sh" refresh --cli codex\n')
        with open(good, "w") as f:
            f.write('T=$(mktemp -d)\nexport HOME=$T/home\nbash "$ROOT/install/rules.sh" refresh --cli codex\n')
        for p in (bad, good):
            self.assertTrue(any(INSTALLS.search(l) for l in code_lines(p)))
        self.assertFalse(sets_home(bad))
        self.assertTrue(sets_home(good))

    def test_a_home_in_an_argument_list_counts_and_a_look_at_it_does_not(self):
        for l in ('cmd = ["env", "-i", "HOME=" + home, "PATH=" + path]', "run(['env', 'HOME=' + self.t])"):
            self.assertIsNotNone(SETS_HOME.search(l), l)
        for l in ('print("HOME=" + home)', 'if "HOME=" in line:', 'x = "$HOME/kit/install/claude.sh"'):
            self.assertIsNone(SETS_HOME.search(l), l)

    def test_a_recorded_by_is_data_and_a_call_is_a_run(self):
        self.assertIsNone(INSTALLS.search('json.dump({n: {"by": "fleet update", "why": None, "retired": True}}, f)'))
        for l in ('subprocess.run([FLEET, "update"])', 'bash -c "fleet update"', 'run("fleet update")', '"$ROOT/bin/fleet" update',
                  'x = {"by": "fleet update"}; run("fleet update")'):
            self.assertIsNotNone(INSTALLS.search(l), l)


if __name__ == "__main__":
    unittest.main()
