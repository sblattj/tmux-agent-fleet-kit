"""Issue #974: a test run under `git bisect run` or a git hook never reinitializes the calling repo.

`git bisect run` exports GIT_DIR (the worktree's gitdir) to its command. A fixture `git init` with only cwd= set then
reinitializes that repo, and from a linked worktree it writes core.bare = true into the shared config, which breaks
every worktree and the main checkout. Each case builds its own throwaway repo with a linked worktree.
Run: python3 -m unittest test.test_git_env_leak
"""
import os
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

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
       "-c", "core.hooksPath=/dev/null"]


def scrubbed():
    return {k: v for k, v in os.environ.items() if k not in run_all.GIT_REPO_VARS}


class GitEnvLeak(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="git-env-leak.")
        self.addCleanup(shutil.rmtree, self.t, True)
        self.repo = os.path.join(self.t, "repo")
        env = scrubbed()
        for c in (["init", "-q", "-b", "main", self.repo], ["-C", self.repo, "commit", "-q", "--allow-empty", "-m", "a"],
                  ["-C", self.repo, "worktree", "add", "-q", "--detach", os.path.join(self.t, "w"), "HEAD"]):
            subprocess.run(GIT + c, check=True, capture_output=True, env=env)
        # what `git bisect run` exports to its command from inside the worktree
        self.bisect_env = dict(scrubbed(), GIT_DIR=os.path.join(self.repo, ".git", "worktrees", "w"),
                               GIT_PREFIX="")
        self.scratch = os.path.join(self.t, "scratch")
        os.makedirs(self.scratch)

    def bare(self):
        p = subprocess.run(["git", "-C", self.repo, "config", "--get", "core.bare"], capture_output=True, text=True,
                           env=scrubbed())
        return p.stdout.strip()

    def test_control_a_plain_fixture_init_under_bisect_env_makes_the_repo_bare(self):
        # proves the setup can see the damage: the pre-#974 fixture call, cwd= only, under the bisect env
        self.assertEqual(self.bare(), "false")
        subprocess.run(GIT + ["init", "-q"], cwd=self.scratch, env=self.bisect_env, capture_output=True)
        self.assertEqual(self.bare(), "true", "control: an inherited GIT_DIR reinitializes the calling repo")

    def test_clean_env_drops_every_repo_local_git_variable(self):
        listed = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True,
                                check=True).stdout.split()
        self.assertEqual(sorted(run_all.GIT_REPO_VARS), sorted(listed), "the list matches this git's own")
        with mock.patch.dict(os.environ, {k: "x" for k in listed}):
            env = run_all.clean_env()
        self.assertEqual([k for k in listed if k in env], [])

    def test_the_test_package_drops_them_for_python_m_unittest(self):
        code = "import os, test; print(','.join(k for k in %r if k in os.environ))" % (run_all.GIT_REPO_VARS,)
        p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self.bisect_env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, ""), p.stderr)

    def test_ci_parts_runs_under_bisect_env_leave_the_calling_repo_alone(self):
        p = subprocess.run([sys.executable, "-m", "unittest", "test.test_ci_parts.Runs"], cwd=ROOT,
                           env=self.bisect_env, capture_output=True, text=True, timeout=300)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        self.assertEqual(self.bare(), "false", "core.bare of the calling repo after test_ci_parts.Runs")


if __name__ == "__main__":
    unittest.main()
