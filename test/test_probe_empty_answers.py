"""Issue #1131: a probe's read tools never let "nothing was searched" look like "searched, and not there".

One small repo under /tmp, read through the same MCP call the probe's CLI makes. Every new line has a control: the same
call with a path that is there. Run: python3 -m unittest test/test_probe_empty_answers.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_probe as P  # noqa: E402

GONE = "matches no file"


class EmptyAnswers(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tafk-empty-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for k in [k for k in os.environ if k.startswith(("FLEET_", "GIT_", "TMUX"))] + ["GH_TOKEN", "GITHUB_TOKEN"]:
            os.environ.pop(k, None)
        state, home = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "home")
        print("HOME", home, "FLEET_STATE", state, file=sys.stderr)
        for p in (state, home):
            self.assertTrue(p.startswith("/tmp/") or p.startswith("/private/tmp/"), p)
            os.makedirs(p)
        remote = os.path.join(self.tmp, "remote", "acme", "widget")
        self.make(remote, home)
        os.environ.update(FLEET_STATE=state, HOME=home, FLEET_ROLE="decide", FLEET_NAME="DECIDE",
                          FLEET_PROBE_GIT_BASE=os.path.join(self.tmp, "remote"), FLEET_CLAUDE_HOME=home)
        self.pid = P.start("acme/widget")[0]
        os.environ.update(FLEET_ROLE="probe", FLEET_NAME=self.pid)

    def make(self, d, home):
        env = dict(os.environ, HOME=home, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Ann Example", GIT_AUTHOR_EMAIL="ann@example.com", GIT_COMMITTER_NAME="Ann Example",
                   GIT_COMMITTER_EMAIL="ann@example.com")

        def commit(files, msg):
            for name, data in files.items():
                os.makedirs(os.path.dirname(os.path.join(d, name)), exist_ok=True)
                with open(os.path.join(d, name), "wb") as f:
                    f.write(data)
            for a in (["add", "."], ["commit", "-q", "-m", msg]):
                subprocess.run(["git", "-C", d] + a, check=True, env=env)
        os.makedirs(d)
        subprocess.run(["git", "init", "-q", "-b", "main", d], check=True, env=env)
        commit({"README.md": b"# widget\n", "src/http.ts": b"export const retries = 2;\n"}, "first")
        os.symlink("/etc/hosts", os.path.join(d, "outside"))
        os.symlink("/etc/no-such-file-here", os.path.join(d, "outside-gone"))
        commit({"test/http.test.ts": b"test('429 answers are not cached')\n", "test/blank.txt": b"",
                "img/logo.png": b"\x89PNG\0\0\0"}, "second")

    def call(self, tool, **args):
        r = P.mcp_call("probe_" + tool, args)
        self.assertEqual(len(r["content"]), 1)
        return r["content"][0]["text"], r["isError"]

    def ok(self, tool, **args):
        text, err = self.call(tool, **args)
        self.assertFalse(err, text)
        self.assertTrue(text.strip(), "an empty answer from %s %s" % (tool, args))
        return text

    # ---- search
    def test_a_wildcard_path_says_it_matches_no_file(self):
        text = self.ok("git_grep", pattern="cached", path="test/*.ts")
        self.assertIn("the path test/*.ts matches no file at HEAD, so nothing was searched", text)
        self.assertIn("word for word", text)
        self.assertNotIn("no matches", text)
        for path in ("test", "test/http.test.ts"):  # control: the same search with a real path finds the line
            self.assertIn("test/http.test.ts:1:", self.ok("git_grep", pattern="cached", path=path))

    def test_a_missing_folder_and_a_typo_say_it_too(self):
        for path in ("nosuch", "nosuch/deeper", "src/htpp.ts", "tset"):
            for ref in ({}, {"ref": "HEAD"}, {"ref": "origin/main"}):
                text = self.ok("git_grep", pattern="cached", path=path, **ref)
                self.assertIn("the path %s matches no file at %s" % (path, ref.get("ref", "HEAD")), text)
                self.assertNotIn("no matches", text)

    def test_the_path_is_checked_at_the_ref_that_was_searched(self):
        self.assertIn(GONE + " at HEAD~1", self.ok("git_grep", pattern="cached", path="test", ref="HEAD~1"))
        self.assertIn("cached", self.ok("git_grep", pattern="cached", path="test", ref="HEAD"))  # control

    def test_a_real_empty_result_still_says_no_matches(self):
        for args in ({}, {"path": "src"}, {"path": "src/http.ts"}, {"path": "src", "ref": "HEAD~1"}, {"path": "."}):
            self.assertEqual(self.ok("git_grep", pattern="zebra-9", **args), "(no matches)")

    def test_files_the_search_skips_are_not_called_searched(self):
        for path in ("img", "img/logo.png", "test/blank.txt"):
            text = self.ok("git_grep", pattern="PNG", path=path)
            self.assertIn("nothing was searched: the path %s at HEAD holds no text" % path, text)
        self.assertEqual(self.ok("git_grep", pattern="PNG", path="test"), "(no matches)")  # control: a text file beside

    def test_one_good_and_one_bad_path_together(self):
        for path in ("src nosuch", "src,nosuch", "src\nnosuch"):
            self.assertIn(GONE, self.ok("git_grep", pattern="retries", path=path))
        text, err = self.call("git_grep", pattern="retries", path=["src", "nosuch"])  # a list was never taken
        self.assertTrue(err)
        self.assertIn("path must be relative to the checkout", text)
        self.assertIn("src/http.ts:1:", self.ok("git_grep", pattern="retries", path="src"))  # control

    # ---- a blocked path keeps its refusal, the same whether the file is there or not
    def test_a_blocked_path_keeps_its_refusal_and_tells_nothing(self):
        pairs = [("path is inside .git: ", ".git/config", ".git/nosuch"),
                 ("path is inside .git: ", ".GIT/config", ".GIT/nosuch"),
                 ("path escapes the checkout: ", "../../probes.jsonl", "../../nosuch"),
                 ("path escapes the checkout: ", "outside", "outside-gone"),
                 ("path must be relative to the checkout: ", "/etc/hosts", "/etc/nosuch")]
        for tool, more in (("git_grep", {"pattern": "x"}), ("read", {}), ("git_log", {}), ("git_diff", {}),
                           ("git_show", {}), ("git_blame", {})):
            for want, there, gone in pairs:
                for path in (there, gone):
                    self.assertEqual(self.call(tool, path=path, **more), ("error: " + want + repr(path), True), tool)

    # ---- the other tools that take a path
    def test_log(self):
        self.assertIn("matches no file at HEAD", self.ok("git_log", path="nosuch"))
        self.assertIn("matches no file at HEAD~1 or HEAD", self.ok("git_log", path="nosuch", ref="HEAD~1..HEAD"))
        self.assertEqual(self.ok("git_log", path="src", ref="HEAD~1..HEAD"), "(no commits)")
        self.assertEqual(self.ok("git_log", ref="HEAD..HEAD"), "(no commits)")
        self.assertIn("second", self.ok("git_log", path="test"))  # control
        self.assertIn("second", self.ok("git_log", path="test/*.ts"))  # a wildcard has always worked here

    def test_diff(self):
        self.assertIn("matches no file at HEAD~1 or HEAD, so nothing was compared", self.ok("git_diff", path="nosuch"))
        self.assertEqual(self.ok("git_diff", path="src"), "(no differences)")
        self.assertEqual(self.ok("git_diff", base="HEAD", head="HEAD"), "(no differences)")
        self.assertIn("not cached", self.ok("git_diff", path="test"))  # control
        self.assertIn("not cached", self.ok("git_diff", base="HEAD", head="HEAD~1", path="test"))  # gone at one end

    def test_read_show_and_blame(self):
        for path in ("nosuch", "test/*.ts"):
            text, err = self.call("read", path=path)
            self.assertTrue(err)
            self.assertIn("the path %s matches no file at HEAD, so nothing was read" % path, text)
            self.assertNotIn(self.tmp, text)
            for tool in ("git_show", "git_blame"):
                text, err = self.call(tool, path=path)
                self.assertTrue(err, tool)
                self.assertIn(path, text)
        for tool in ("read", "git_show", "git_blame"):
            self.assertEqual(self.ok(tool, path="test/blank.txt"), "(empty file)")
            self.assertIn("retries", self.ok(tool, path="src/http.ts"))  # control
        self.assertIn("http.test.ts", self.ok("read", path="test"))

    def test_the_tool_text_says_which_paths_take_wildcards(self):
        text = {t[0]: t[1] for t in P.MCP_TOOLS}
        for tool in ("git_grep", "git_show", "git_blame", "read"):
            self.assertIn("no wildcards", text["probe_" + tool])
        for tool in ("git_log", "git_diff"):
            self.assertIn("path may hold wildcards", text["probe_" + tool])
            self.assertIn("not cached" if tool == "git_diff" else "second", self.ok(tool, path="test/*.ts"))  # true


if __name__ == "__main__":
    unittest.main()
