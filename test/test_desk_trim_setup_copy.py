"""Issue #920: test/desk_trim_setup_copy.py copies only the listed parts of a setup, and its check can fail.

Everything runs on an invented home in a temp dir, with a stub scrub command and a stub gitleaks written here. Both
stubs print the value they find, and every run asserts that no such value reaches stdout or stderr. Fake tokens, mail
addresses, phone numbers and home paths are built from pieces at run time, so the repo's own scans stay clean.
Run: python3 test/test_desk_trim_setup_copy.py
"""
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "desk_trim_setup_copy.py")
VM = "/home/tafk"

MAC_HOME = "/" + "Users" + "/"
MAIL = "pat.sample" + "@" + "mail.invalid"
PHONE = "+1 555" + " 010 " + "4477"
TOKEN = "ghp" + "_" + "aB3dE5fG7hJ9" + "kL2mN4pQ6rS8" + "tU1vW3xY5zA7"
TERM = "zebra" + "corp"
SWAPPED = "old" + "nickname"
UUID = "3f2b8c1e" + "-5a6d-4e7f-" + "8a9b-0c1d2e3f4a5b"
HEX = hashlib.sha256(b"fixture").hexdigest()
KEY_HEADER = "-----BEGIN " + "OPENSSH PRIVATE" + " KEY-----"
LETTERS = "kQzXwRtYpLmNbVcH" + "gFdSaJuEoIqWzXcV"
URL_PASSWORD = "postgres://app:" + "Fixture9word" + "@dbhost"
COLON_HEX = ":".join(HEX[i:i + 2] for i in range(0, 32, 2))
# the token prefix and the mail host also cover the values that plant makes up itself
PRIVATE = [MAIL, PHONE, TOKEN, TERM, SWAPPED, UUID, HEX, KEY_HEADER, MAC_HOME + "pat", LETTERS, URL_PASSWORD, COLON_HEX,
           "ghp" + "_", "mail" + ".invalid"]

SCRUB = """import sys
hits = 0
for path in sys.argv[1:]:
    for n, line in enumerate(open(path, encoding="utf-8", errors="replace"), 1):
        if "zebra" + "corp" in line:
            hits = 1
            print("%s:%d: %s" % (path, n, line))
sys.exit(hits)
"""
GITLEAKS = """#!{python}
import json, os, sys
found = []
for d, _, names in os.walk(sys.argv[-1]):
    for name in names:
        path = os.path.join(d, name)
        for n, line in enumerate(open(path, encoding="utf-8", errors="replace"), 1):
            if "ghp" + "_" in line:
                print(line)
                found.append({{"File": path, "StartLine": n, "RuleID": "github-pat", "Match": line}})
if "--report-path" in sys.argv:
    json.dump(found, open(sys.argv[sys.argv.index("--report-path") + 1], "w"))
sys.exit(1 if found else 0)
"""


def load():
    """The script as a module, for the detector tables; bytecode off, so the checkout stays clean."""
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location("desk_trim_setup_copy", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.dont_write_bytecode = old


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="dtsc-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.home = os.path.join(self.td, "home", "sam")
        self.stage = os.path.join(self.td, "stage")
        self.out = os.path.join(self.stage, "out")
        os.makedirs(self.home)
        os.makedirs(self.stage)
        self.list = os.path.join(self.td, "list.json")
        self.scrub = "'%s' '%s'" % (sys.executable, self.put("scrub.py", SCRUB, self.td))
        self.gitleaks = self.put("gitleaks", GITLEAKS.format(python=sys.executable), self.td)
        os.chmod(self.gitleaks, 0o755)
        self.term_file = self.put("term.txt", TERM + "\n", self.td)

    def put(self, rel, data, base=None):
        path = os.path.join(base or self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def link(self, target, rel):
        path = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)

    def items(self, *items, **top):
        self.put("list.json", json.dumps(dict(top, items=list(items))), self.td)

    def text(self, src, dest=None, **kw):
        return dict({"src": src, "dest": dest or src, "kind": "text"}, **kw)

    def run_it(self, *args):
        r = subprocess.run([sys.executable, "-B", SCRIPT] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=120)
        for value in PRIVATE:
            self.assertFalse(value in r.stdout + r.stderr, "a private value was printed by " + args[0])
        self.assertNotIn("Traceback", r.stderr)
        return r

    def copy(self, *extra):
        return self.run_it("copy", "--list", self.list, "--home", self.home, "--vm-home", VM, "--out", self.out, *extra)

    def copied(self, *extra):
        r = self.copy(*extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def refused(self, words, *extra):
        """The copy fails, says why, and leaves neither the folder nor a temp sibling."""
        r = self.copy(*extra)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(words, r.stderr)
        self.assertEqual(os.listdir(self.stage), [])
        return r

    def check(self, scrub=None, gitleaks=None):
        return self.run_it("check", "--out", self.out, "--list", self.list, "--scrub", scrub or self.scrub,
                           "--gitleaks", gitleaks or self.gitleaks)

    def plant(self, scrub=None, gitleaks=None):
        return self.run_it("plant", "--out", self.out, "--list", self.list, "--scrub", scrub or self.scrub,
                           "--term-file", self.term_file, "--gitleaks", gitleaks or self.gitleaks)

    def manifest(self, scrub=None, gitleaks=None):
        return self.run_it("manifest", "--out", self.out, "--list", self.list, "--scrub", scrub or self.scrub,
                           "--gitleaks", gitleaks or self.gitleaks)

    def failed(self, r):
        """The names of the assertions with a FAIL line."""
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        return [ln.split()[1].rstrip(":") for ln in r.stdout.splitlines() if ln.startswith("FAIL ")]

    def read(self, rel):
        with open(os.path.join(self.out, rel), encoding="utf-8") as f:
            return f.read()

    def one_file(self, body="plain words\n", **top):
        self.put("notes.md", body)
        self.items(self.text("notes.md"), **top)
        self.copied()


class CopyKinds(Base):
    def test_text_rewrites_home_and_leaves_other_text(self):
        real = os.path.realpath(self.home)
        self.put("a.md", "see %s/x and %s/y, not %s2/z\n" % (self.home, real, real))
        self.put("b.md", "keep %s/x\n" % self.home)
        self.items(self.text("a.md", "sub/a.md", rewriteHome=True), self.text("b.md"))
        self.copied()
        self.assertEqual(self.read("sub/a.md"), "see %s/x and %s/y, not %s2/z\n" % (VM, VM, real))
        self.assertEqual(self.read("b.md"), "keep %s/x\n" % self.home)

    def test_modes_and_regular_files(self):
        self.put("real/a.md", "x\n")
        self.link("real/a.md", "a.md")
        self.items(self.text("a.md", "d/e/a.md"))
        old = os.umask(0)
        try:
            self.copied()
        finally:
            os.umask(old)
        info = os.lstat(os.path.join(self.out, "d/e/a.md"))
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        for d in ("", "d", "d/e"):
            self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(self.out, d)).st_mode), 0o700)

    def test_an_unlisted_file_of_only_imports_is_passed_through(self):
        self.put("a.md", "top\n@~/hop.md\n@~/loop.md\n@~/mixed.md\nend\n")
        self.put("b.md", "b\n")
        self.put("hop.md", "\n@~/b.md\n@~/AGENTS.work.md\n@~/other.md\n")
        self.put("loop.md", "@~/loop.md\n")
        self.put("mixed.md", "@~/b.md\nprivate words\n")
        self.put("other.md", "private words\n")
        self.put("AGENTS.work.md", "@~/b.md\n")
        self.items(self.text("a.md"), self.text("b.md"))
        r = self.copied()
        self.assertEqual([ln for ln in self.read("a.md").split("\n") if ln], ["top", "@~/b.md", "end"])
        self.assertIn("passed through item 1 line 2: hop.md", r.stdout)
        self.assertEqual(sorted(os.listdir(self.out)), ["a.md", "b.md"])

    def test_import_lines(self):
        for name in ("keep.md", "real/linked.md", "other.md", "AGENTS.work.md"):
            self.put(name, "x\n")
        self.link("real/linked.md", "linked.md")
        self.put("main.md", "\n".join([
            "@~/keep.md", "@%s/keep.md" % self.home, "- @real/linked.md", "@~/other.md", "@AGENTS.work.md",
            "mid @x line", "```", "@decorator", "```", "end", ""]))
        self.items(self.text("main.md", rewriteHome=True), self.text("keep.md"), self.text("linked.md"))
        r = self.copied()
        self.assertEqual(self.read("main.md").split("\n"), [
            "@~/keep.md", "@%s/keep.md" % VM, "- @real/linked.md", "mid @x line", "```", "@decorator", "```",
            "end", ""])
        self.assertIn("WARN item 1 line 3: import of linked.md", r.stdout)
        self.assertEqual(r.stdout.count("WARN"), 1)
        self.assertIn("line 4: import of other.md", r.stdout)
        self.assertIn("line 5: import of AGENTS.work.md", r.stdout)
        self.assertNotIn(self.home, r.stdout)

    def test_skills(self):
        long = "Use when: a \"quoted\" thing\nhappens"
        forms = {
            "folded": ("description: >-\n  first line\n  second line\n\n  next part\nother: 1\n",
                       "first line second line\nnext part"),
            "literal": ("description: |\n  first\n    deeper\n  last\n", "first\n  deeper\nlast\n"),
            "single": ("description: 'it''s\n  folded' # note\n", "it's folded"),
            "double": ("description: \"a \\\"b\\\" \\u00e9\\n\n  c\"\n", "a \"b\" \u00e9\n c"),
            "plain": ("description: Use when: this\n  goes on # note\nhooks:\n  name: nested\n",
                      "Use when: this goes on"),
            "escaped": ("description: " + json.dumps(long) + "\n", long),
        }
        for name, (yaml, _) in forms.items():
            self.put("skills/%s/SKILL.md" % name, "---\nname: %s\n%s---\nsecret body\n" % (name, yaml))
        self.put("skills/folded/extra.md", "never copied\n")
        self.put("skills/loose.md", "never copied\n")
        self.put("skills/empty/readme.md", "never copied\n")
        self.put("elsewhere/linked/SKILL.md", "---\nname: linked\ndescription: d\n---\n")
        self.put("elsewhere/linked/more.md", "never copied\n")
        self.link("../elsewhere/linked", "skills/linked")
        self.items({"src": "skills", "dest": "s", "kind": "skills"})
        self.copied()
        got = sorted(os.path.relpath(os.path.join(d, f), self.out) for d, _, fs in os.walk(self.out) for f in fs)
        self.assertEqual(got, sorted("s/%s/SKILL.md" % n for n in list(forms) + ["linked"]))
        for name, (_, want) in forms.items():
            lines = self.read("s/%s/SKILL.md" % name).split("\n")
            self.assertEqual([lines[0], lines[1], lines[3:]], ["---", 'name: "%s"' % name, ["---", "test stub", ""]])
            self.assertEqual(json.loads(lines[2][len("description: "):]), want, name)
        self.assertEqual(self.check().returncode, 0)

    def test_skill_that_cannot_be_read_is_refused(self):
        for bad in ("---\nname: x\n", "---\ndescription: \"open\n---\n", "---\ndescription: &a b\n---\n"):
            with self.subTest(bad):
                self.put("skills/x/SKILL.md", bad)
                self.items({"src": "skills", "dest": "s", "kind": "skills"})
                self.refused("frontmatter")

    def test_json_keys(self):
        self.put("s.json", json.dumps({"model": "m", "permissions": {"defaultMode": "plan", "allow": [TERM]},
                                       "env": {"K": TOKEN}, "hooks": {}}))
        self.items({"src": "s.json", "dest": "s.json", "kind": "json-keys",
                    "keys": ["permissions.defaultMode", "model", "absent", "model.deeper"]})
        self.copied()
        self.assertEqual(json.loads(self.read("s.json")), {"model": "m", "permissions": {"defaultMode": "plan"}})

    def test_toml_tables(self):
        self.put("r.toml", "\n".join([
            "# private comment", 'desks = [ # why', '  "one", # first', '  "t#wo",', "]", 'owner = "someone"',
            "[model]", 'route = "big" # note',
            "[cli.extra]", "a.b = 1", "[private]", 'text = """', "[model]", 'leak = "x"', '"""',
            "list = [", '  "[cli]",', "]", "[[cli.more]]", "on = true", "at = 2026-01-02 03:04:05Z",
            "in = { x = 'y' }", ""]))
        self.items({"src": "r.toml", "dest": "r.toml", "kind": "toml-tables", "keep": ["model", "cli", "desks"]})
        self.copied()
        self.assertEqual(self.read("r.toml").split("\n"), [
            'desks = ["one", "t#wo"]', "", "[model]", 'route = "big"', "", "[cli.extra]", "a.b = 1", "", "[[cli.more]]",
            "on = true", "at = 2026-01-02 03:04:05Z", "in = {x = 'y'}", ""])
        self.assertEqual(self.check().returncode, 0)

    def test_toml_line_that_cannot_be_placed(self):
        for bad in ("just words", "a = ", 'a = "x" y', "[open", "a = [1, 2", "a = maybe", 'a = """x'):
            with self.subTest(bad):
                self.put("r.toml", "ok = 1\n" + bad + "\n")
                self.items({"src": "r.toml", "dest": "r.toml", "kind": "toml-tables", "keep": ["ok"]})
                self.refused("line 2")

    def test_mcp(self):
        tool = {"name": "t", "description": "d", "inputSchema": {"properties": {"url": {"type": "string"}}}}
        doc = {"servers": [{"name": "one", "instructions": "i", "tools": [tool]}]}
        self.put("m.json", json.dumps(doc))
        self.items({"src": "m.json", "dest": "m.json", "kind": "mcp"})
        self.copied()
        self.assertEqual(json.loads(self.read("m.json")), doc)
        shutil.rmtree(self.out)
        for key in ("url", "headers", "env", "command", "args", "surprise"):
            for where in (doc, doc["servers"][0], tool):
                with self.subTest(key):
                    where[key] = TOKEN
                    self.put("m.json", json.dumps(doc))
                    del where[key]
                    self.refused("other key")


class CopyRefusals(Base):
    NAMES = ["AGENTS.work.md", "agents.WORK.md", "my-Credentials.txt", ".claude.json", "history.txt", "log.jsonl",
             "secrets.zsh", ".env", ".env.local", "a.pem", "a.key", "id_ed25519", ".ssh/config", "gh/hosts.yml",
             ".gnupg/x", ".aws/config", "helpers.json",
             "outbox.json", "inbox.toml", "relay.key", "relay_token", ".local/state/fleet/notes.md",
             ".netrc", "_netrc", ".npmrc", ".yarnrc.yml", ".pypirc", ".pgpass", ".my.cnf", ".git-credentials",
             ".kube/config", ".docker/config.json", ".config/gcloud/x.json", ".aws/credentials", ".vault-token",
             "a.p12", "a.PFX", "a.p8", "a.ppk", "a.jks", "a.keystore", "a.kdbx",
             ".zsh_history", ".bash_history", ".python_history", ".psql_history", "fish_history", ".lesshst",
             ".viminfo"]
    # close to a refused name, and fine
    PLAIN = ["npmrc.md", "docker/notes.md", "kube.md", "history-notes/SKILL.md", "docs/p12.md", "keyboard.toml"]

    def test_each_name_has_a_rule(self):
        mod = load()
        self.assertEqual([n for n in self.NAMES if not mod.refused_name(n)], [])

    def test_refused_names(self):
        for n, name in enumerate(self.NAMES):
            self.put(name, "x\n")
            self.put("plain.md", "x\n")
            self.link(os.path.join(self.home, name), "link%d.md" % n)
            for where, item in (("src", self.text(name, "ok.md")), ("dest", self.text("plain.md", name)),
                                ("link target", self.text("link%d.md" % n, "ok.md"))):
                with self.subTest(name=name, where=where):
                    self.items(item)
                    self.refused("refused name in " + where)

    def test_names_that_are_only_close(self):
        mod = load()
        self.assertEqual([n for n in self.PLAIN if mod.refused_name(n)], [])

    def test_check_refuses_the_names_too(self):
        self.one_file()
        for name in (".netrc", ".npmrc", ".pgpass", ".kube/config", "a.p12", ".zsh_history"):
            path = self.put(name, "x\n", self.out)
            with self.subTest(name):
                self.assertIn("%s: refused name" % name, self.check().stdout)
            os.unlink(path)

    def test_refused_name_in_the_middle_of_a_link_chain(self):
        self.put("real.md", "x\n")
        self.link("real.md", "AGENTS.work.md")
        self.link("AGENTS.work.md", "a.md")
        self.items(self.text("a.md"))
        self.refused("refused name in link target")

    def test_skill_links_follow_the_same_rules(self):
        self.put("gh/tool/SKILL.md", "---\nname: x\n---\n")
        self.link("../gh/tool", "skills/tool")
        self.items({"src": "skills", "dest": "s", "kind": "skills"})
        self.refused("refused name in link target")

    def test_skill_folder_name_is_held_to_the_folder_rules_only(self):
        self.put("skills/history-notes/SKILL.md", "---\nname: x\n---\n")
        self.items({"src": "skills", "dest": "s", "kind": "skills"})
        self.copied()
        self.assertEqual(self.check().returncode, 0)
        shutil.rmtree(self.out)
        self.put("skills/gh/SKILL.md", "---\nname: x\n---\n")
        self.refused("refused name in src")

    def test_link_out_of_the_home(self):
        self.put("outside.md", "x\n", self.td)
        self.link(os.path.join(self.td, "outside.md"), "a.md")
        self.items(self.text("a.md"))
        self.refused("outside the home")

    def test_bad_paths_and_lists(self):
        self.put("a.md", "x\n")
        for src, dest in (("../a.md", "a.md"), ("/etc/hosts", "a.md"), ("a.md", "../a.md"), ("a.md", "/a.md"),
                          ("x/../a.md", "a.md"), ("", "a.md"), ("a.md", "a\nb.md")):
            with self.subTest(src=src, dest=dest):
                self.items({"src": src, "dest": dest, "kind": "text"})
                self.refused("must be a relative path")
        self.items(self.text("a.md"), self.text("a.md", "A.md"))
        self.refused("same dest")
        self.items(self.text("a.md", "x"), self.text("a.md", "x/a.md"))
        self.refused("same dest")
        self.items(self.text("a.md", kind="folder"))
        self.refused("unknown kind")
        self.items(self.text("a.md", allowRefused=True))
        self.refused("unknown key")

    def test_unreadable_content(self):
        for data in (b"\xff\xfe\x00", b"a\x00b", b"\x00GIT" + b"CRYPT\x00abc"):
            with self.subTest(data):
                self.put("a.md", data)
                self.items(self.text("a.md"))
                self.refused("not plain UTF-8 text")

    def test_no_half_copy_after_an_error(self):
        self.put("a.md", "x\n")
        self.items(self.text("a.md"), self.text("missing.md"))
        self.refused("item 2")
        os.mkdir(self.out)
        r = self.copy()
        self.assertEqual((r.returncode, os.listdir(self.stage), os.listdir(self.out)), (1, ["out"], []))

    def test_out_must_be_empty(self):
        os.mkdir(self.out)
        self.one_file()
        r = self.copy()
        self.assertEqual(r.returncode, 1)
        self.assertIn("not empty", r.stderr)
        self.assertEqual(os.listdir(self.stage), ["out"])


class Swaps(Base):
    def swaps(self, **kw):
        swap = dict({"dest": "a.md", "find": SWAPPED, "replace": "x" * len(SWAPPED)}, **kw)
        return ["--swaps", self.put("swaps.json", json.dumps([swap]), self.td)]

    def setUp(self):
        super().setUp()
        self.put("a.md", "%s and %s\n" % (SWAPPED, SWAPPED))
        self.items(self.text("a.md"))

    def test_swap(self):
        r = self.copied(*self.swaps())
        self.assertEqual(self.read("a.md"), "%s and %s\n" % ("x" * len(SWAPPED), "x" * len(SWAPPED)))
        self.assertIn("swapped a.md: 2", r.stdout)

    def test_bad_swaps(self):
        self.refused("same length", *self.swaps(replace="short"))
        self.refused("matches nothing", *self.swaps(find="y" * 5, replace="z" * 5))
        self.refused("not a copied file", *self.swaps(dest="b.md"))
        self.refused("same length", *self.swaps(find="", replace=""))


class Check(Base):
    def test_clean_copy_passes(self):
        self.one_file("see %s/notes and %s\n" % (VM, "a-long-kebab-case-name-for-a-test-file-2026-01-02"))
        r = self.check()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FAIL", r.stdout)

    def test_files_on_disk(self):
        self.one_file()
        self.put("extra.md", "x\n", self.out)
        self.assertEqual(self.failed(self.check()), ["list"])
        os.rename(os.path.join(self.out, "extra.md"), os.path.join(self.out, "AGENTS.work.md"))
        self.assertIn("refused name", self.check().stdout)
        os.unlink(os.path.join(self.out, "AGENTS.work.md"))
        os.mkdir(os.path.join(self.out, "empty"))
        self.assertEqual(self.failed(self.check()), ["list"])
        os.rmdir(os.path.join(self.out, "empty"))
        self.assertEqual(self.check().returncode, 0)
        os.unlink(os.path.join(self.out, "notes.md"))
        self.assertEqual(self.failed(self.check()), ["list", "scrub", "gitleaks"])  # an empty folder passes no scan
        os.symlink(os.path.join(self.home, "notes.md"), os.path.join(self.out, "notes.md"))
        r = self.check()
        self.assertIn("list", self.failed(r))
        self.assertIn("notes.md: a link", r.stdout)

    def test_missing_folder_fails(self):
        self.items(self.text("notes.md"))
        self.assertIn("list", self.failed(self.check()))

    def test_content_the_list_does_not_allow(self):
        self.put("s.json", '{"model": "m"}')
        self.put("skills/x/SKILL.md", "---\nname: x\n---\n")
        self.items({"src": "s.json", "dest": "s.json", "kind": "json-keys", "keys": ["model"]},
                   {"src": "skills", "dest": "s", "kind": "skills"})
        self.copied()
        self.assertEqual(self.check().returncode, 0)
        self.put("s.json", '{"model": "m", "env": {}}', self.out)
        self.assertEqual(self.failed(self.check()), ["shape"])
        self.copied_again()
        self.put("s/x/SKILL.md", "---\nname: \"x\"\n---\nreal body\n", self.out)
        self.assertEqual(self.failed(self.check()), ["shape"])

    def copied_again(self):
        shutil.rmtree(self.out)
        self.copied()

    def test_scrub(self):
        self.one_file("ok\nabout %s\n" % TERM)
        r = self.check()
        self.assertEqual(self.failed(r), ["scrub"])
        self.assertIn("notes.md:2", r.stdout)

    def test_broken_scrub_command_cannot_pass(self):
        self.one_file()
        for code in (2, 3, 127):
            stub = self.put("broken.py", "import sys; sys.exit(%d)" % code, self.td)
            self.assertEqual(self.failed(self.check(scrub="'%s' '%s'" % (sys.executable, stub))), ["scrub"])
        self.assertEqual(self.failed(self.check(scrub=os.path.join(self.td, "absent"))), ["scrub"])
        self.assertEqual(self.failed(self.check(scrub=" ")), ["scrub"])

    def test_gitleaks(self):
        self.one_file()
        self.assertEqual(self.failed(self.check(gitleaks=os.path.join(self.td, "absent"))), ["gitleaks"])
        r = self.check(gitleaks="none")
        self.assertEqual(r.returncode, 0)
        self.assertIn("SKIP gitleaks", r.stdout)
        self.assertIn("1 skipped", r.stdout)
        self.put("notes.md", "\n" + TOKEN + "\n", self.out)
        r = self.check()
        self.assertEqual(self.failed(r), ["gitleaks", "random"])
        self.assertIn("notes.md:2 github-pat", r.stdout)

    def test_second_pass(self):
        cases = [("mail", "to %s now" % MAIL), ("phone", "call " + PHONE), ("phone", "call (555) 010-4477"),
                 ("home-path", "in %spat/code" % MAC_HOME), ("home-path", "in /home/pat/x"),
                 ("home-path", "in " + VM + "2/x"), ("random", HEX[:24]),
                 ("home-path", "in -Users-pat-code"), ("uuid", "id " + UUID), ("random", HEX), ("random", TOKEN),
                 ("random", "https://host.invalid/a/long/path/of/words/" + TOKEN[4:]), ("private-key", KEY_HEADER)]
        self.one_file()
        for rule, line in cases:
            with self.subTest(rule=rule):
                self.put("notes.md", "first\n" + line + "\n", self.out)
                r = self.check(gitleaks="none")
                self.assertEqual(self.failed(r), [rule])
                self.assertIn("notes.md:2 " + rule, r.stdout)
        for data in (b"\x00GIT" + b"CRYPT\x00x", b"caf\xe9\n", "wide".encode("utf-16-le")):
            self.put("notes.md", data, self.out)
            self.assertEqual(self.failed(self.check()), ["encoding"])

    def test_private_value_in_a_file_name(self):
        self.put("skills/%s/SKILL.md" % MAIL, "---\nname: x\n---\n")
        self.items({"src": "skills", "dest": "s", "kind": "skills"})
        r = self.run_it("copy", "--list", self.list, "--home", self.home, "--vm-home", VM, "--out", self.out)
        self.assertEqual(r.returncode, 1)
        self.assertIn("private value in a file name", r.stderr)

    def test_allowed_values(self):
        def allow(value, dest="notes.md", **kw):
            digest = hashlib.sha256(value.encode()).hexdigest()
            return dict({"dest": dest, "sha256": digest, "reason": "a sample"}, **kw)
        self.one_file(MAIL + "\n", allowed=[allow(MAIL), allow(UUID)])
        r = self.check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("allowed values used: 1 of 2", r.stdout)
        self.items(self.text("notes.md"), allowed=[allow(MAIL, "other.md")])
        self.assertEqual(self.failed(self.check()), ["mail"])
        self.items(self.text("notes.md"), allowed=[allow(MAIL, reason="")])
        self.assertIn("reason", self.check().stderr)
        self.items(self.text("notes.md"), allowed=[allow(KEY_HEADER)])
        self.put("notes.md", KEY_HEADER + "\n", self.out)
        self.assertEqual(self.failed(self.check()), ["private-key"])

    def test_random_rule_leaves_normal_text(self):
        mod = load()
        for text in ("precomputeCompactionEnabled and autoCompactWindow", "claude-opus-4-6-20260101-preview-build",
                     VM + "/.config/some-tool/generated/adapter-for-tests/notes.md",
                     "mcp__some_server__list_all_the_things",
                     "commit 5dd7cf37 at 1800000000 took 12345 ms", "=" * 60, "a" * 60):
            self.assertEqual([f[0] for f in mod.find_values(text, VM)], [], text)


    def caught(self, rule, body, name="notes.md"):
        """The full check fails on this rule and no other; the one item is a text file."""
        self.put(name, body, self.out)
        r = self.check(gitleaks="none")
        self.assertEqual(self.failed(r), [rule], body.replace("\n", " "))
        return r

    def test_escaped_mail_in_toml_and_json(self):
        escaped = MAIL.replace("@", "\\u0040")
        self.put("r.toml", '[m]\nto = "%s"\n' % escaped)
        self.put("s.json", "{}")
        self.items({"src": "r.toml", "dest": "r.toml", "kind": "toml-tables", "keep": ["m"]}, self.text("s.json"))
        self.copied()
        self.assertIn(escaped, self.read("r.toml"))
        r = self.check(gitleaks="none")
        self.assertEqual(self.failed(r), ["mail"])
        self.assertIn("r.toml:2 mail", r.stdout)
        self.put("r.toml", "", self.out)
        r = self.caught("mail", '{\n"to": "%s"}\n' % escaped, "s.json")
        self.assertIn("s.json:2 mail", r.stdout)

    def test_token_split_by_backslash_line_ends_in_toml(self):
        self.put("r.toml", '[m]\nk = """%s\\\n   %s\\\n\n  %s"""\n' % (TOKEN[:14], TOKEN[14:28], TOKEN[28:]))
        self.items({"src": "r.toml", "dest": "r.toml", "kind": "toml-tables", "keep": ["m"]})
        self.copied()
        r = self.check(gitleaks="none")
        self.assertEqual(self.failed(r), ["random"])
        self.assertIn("r.toml:2 random", r.stdout)

    def test_phone_with_odd_spaces(self):
        self.one_file()
        for space in "\u00a0\u202f\u2009\u3000":
            self.caught("phone", "call %s\n" % PHONE.replace(" ", space))
        self.caught("phone", "call %s\n" % PHONE.replace(" ", "\u2011"))

    def test_percent_encoded_home_path(self):
        self.one_file()
        path = "open file%3A" + (MAC_HOME + "pat/x").replace("/", "%2F")
        self.caught("home-path", path + "\n")
        self.caught("home-path", path.replace("%", "%25") + "\n")
        self.put("notes.md", "see " + (VM + "/x").replace("/", "%2F") + "\n", self.out)
        self.assertEqual(self.check().returncode, 0)  # the home in the VM is fine in this form too

    def test_random_letters_with_no_digit(self):
        self.one_file()
        for value in (LETTERS, LETTERS.lower(), LETTERS.upper()):
            self.caught("random", "token %s\n" % value)

    def test_split_hex_key(self):
        self.one_file()
        pairs = COLON_HEX.split(":")
        for value in (COLON_HEX, COLON_HEX.upper(), "-".join(pairs), " ".join(pairs), "0x" + ", 0x".join(pairs),
                      "".join("\\x" + p for p in pairs), "0x" + HEX):
            self.caught("random", "key %s\n" % value)

    def test_password_in_a_url(self):
        self.one_file()
        for value in (URL_PASSWORD, URL_PASSWORD.replace("app:", ":"), URL_PASSWORD.replace("9", "%40"),
                      URL_PASSWORD.replace("/", "\\/"), "postgres://app:" + "PASS" + "@dbhost"):
            self.caught("password", "db %s/main\n" % value)

    def test_layers_of_encoding(self):
        mod = load()
        at = {"twice": "\\\\u0040", "percent in escape": "\\u002540", "html": "&#64;", "html in percent": "%26%2364%3B",
              "hex": "\\x40", "braces": "\\u{40}", "long": "\\U00000040", "octal": "\\100", "shell": "\\@",
              "wide": "\uff20", "invisible": "\u200b@\u200b"}
        for name, form in at.items():
            with self.subTest(name):
                self.assertEqual([f[0] for f in mod.find_values("to " + MAIL.replace("@", form), VM)], ["mail"])
        inner = json.dumps({"k": 'v = """%s\\\n  %s"""' % (TOKEN[:20], TOKEN[20:])})
        self.assertIn("random", [f[1] for f in mod.find_in_file(inner, VM)])

    def test_too_many_layers_is_a_refusal(self):
        mod = load()
        mod.VIEW_LIMIT = 3
        with self.assertRaises(mod.Refuse):
            mod.find_values("a\\u0025%25&amp;\u00a0b", VM)

    def test_views_alone_do_it_without_tomllib(self):
        mod = load()
        mod.tomllib = None
        escaped = MAIL.replace("@", "\\u0040")
        self.assertEqual(mod.find_in_file('to = "%s"\n' % escaped, VM), [(1, "mail", MAIL)])
        split = 'a = 1\nk = """%s\\\n  %s"""\n' % (TOKEN[:20], TOKEN[20:])
        self.assertIn((2, "random", TOKEN), mod.find_in_file(split, VM))

    def test_parsed_strings(self):
        mod = load()
        self.assertEqual(sorted(mod.parsed_strings('{"a": ["b", {"c": "\\u0064"}], "a": 1, "a": "e"}')), list("abcde"))
        if mod.tomllib:
            self.assertEqual(sorted(mod.parsed_strings('[a]\nb = ["""c\\\n  d""", {e = 1}]\n')), ["a", "b", "cd", "e"])
        self.assertEqual(mod.parsed_strings("plain words"), [])
        self.assertEqual(mod.parsed_strings("[" * 100000), [])
        mod.views = lambda text: [text]  # so only the parser can see it
        self.assertEqual(mod.find_in_file('{"%s": 1}' % MAIL.replace("@", "\\u0040"), VM), [("value", "mail", MAIL)])

    def test_an_allowed_value_covers_its_decoded_form(self):
        for value in (MAIL.replace("@", "%40"), URL_PASSWORD.replace("9", "%40")):
            self.one_file("x %s\n" % value, allowed=[{"dest": "notes.md", "reason": "a sample",
                                                      "sha256": hashlib.sha256(value.encode()).hexdigest()}])
            r = self.check()
            self.assertEqual(r.returncode, 0, r.stdout)
            self.put("notes.md", "x %s and %s\n" % (value, LETTERS), self.out)
            self.assertEqual(self.failed(self.check()), ["random"])
            shutil.rmtree(self.out)

    def test_new_rules_leave_normal_text(self):
        mod = load()
        for text in ("PYTHONDONTWRITEBYTECODE BaseHTTPRequestHandler RawDescriptionHelpFormatter",
                     "ParkHoldbackAfterAFreshWake webSocketDebuggerUrl joinedWordsWithShortForms",
                     "abcdefghijklmnopqrstuvwxyz ABCDEFGHIJKLMNOPQRSTUVWXYZ", "X" * 40, "internationalization" * 2,
                     "at 10:20:30:40:50 on 2026-01-02, mac 0a:1b:2c:3d:4e:5f",
                     "01 02 03 04 05 06 07 08 09 10 11 12 13 14",
                     "http://host.invalid:8080/@scope/pkg and http://localhost:8080?to=a@b", "ssh://git@localhost/x",
                     "postgres://app:$DB_PASS@h postgres://app:${pass}@h postgres://app:<password>@h https://u:***@h",
                     "100%25 of 5%20apples \\d{3}-\\d{4} C:\\temp\\new &lt;b&gt; caf\u00e9 \u2026 \u201cquoted\u201d"):
            self.assertEqual(mod.find_values(text, VM), [], text)


class Plant(Base):
    def test_each_plant_is_caught(self):
        self.one_file()
        r = self.plant()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        got = [ln.split(":")[0] for ln in r.stdout.splitlines() if ln.startswith("PASS plant")]
        self.assertEqual(got, ["PASS plant clean copy", "PASS plant token", "PASS plant term", "PASS plant mail",
                               "PASS plant name"])
        self.assertEqual(os.listdir(self.stage), ["out"])
        self.assertEqual(self.read("notes.md"), "plain words\n")

    def test_token_is_caught_without_gitleaks(self):
        self.one_file()
        self.assertEqual(self.plant(gitleaks="none").returncode, 0)

    def test_blind_or_crashing_scrub_fails_the_plant(self):
        self.one_file()
        blind = self.put("blind.py", "", self.td)
        crash = self.put("crash.py", SCRUB.replace("hits = 1", "sys.exit(2)"), self.td)
        for stub in (blind, crash):
            r = self.plant(scrub="'%s' '%s'" % (sys.executable, stub))
            self.assertEqual(self.failed(r), ["plant"])
            self.assertIn("FAIL plant term", r.stdout)
            self.assertEqual(os.listdir(self.stage), ["out"])

    def test_unclean_copy_stops_the_plant(self):
        self.one_file(MAIL + "\n")
        r = self.plant()
        self.assertEqual(self.failed(r), ["plant"])
        self.assertIn("FAIL plant clean copy", r.stdout)
        self.assertEqual(os.listdir(self.stage), ["out"])

    def test_empty_term_file(self):
        self.one_file()
        self.put("term.txt", "\n", self.td)
        r = self.plant()
        self.assertEqual(r.returncode, 1)
        self.assertIn("term file", r.stderr)
        self.assertEqual(os.listdir(self.stage), ["out"])


class Manifest(Base):
    def test_manifest_and_verify(self):
        self.put("b.md", "two\n")
        self.put("a b.md", "one\n")
        self.items(self.text("b.md"), self.text("a b.md", "d/a b.md"))
        self.copied()
        r = self.manifest()
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        rows = [ln.split("  ", 2) for ln in r.stdout.splitlines()]
        self.assertEqual(rows, [[hashlib.sha256(b"two\n").hexdigest(), "4", "b.md"],
                                [hashlib.sha256(b"one\n").hexdigest(), "4", "d/a b.md"]])
        mf = self.put("manifest.txt", r.stdout, self.td)

        def verify():
            return self.run_it("verify", "--out", self.out, "--manifest", mf).returncode
        self.assertEqual(verify(), 0)
        self.put("b.md", "TWO\n", self.out)
        self.assertEqual(verify(), 1)
        self.put("b.md", "two\n", self.out)
        self.put("extra", "x", self.out)
        self.assertEqual(verify(), 1)
        os.unlink(os.path.join(self.out, "extra"))
        os.symlink("b.md", os.path.join(self.out, "extra"))
        self.assertEqual(verify(), 1)
        os.unlink(os.path.join(self.out, "extra"))
        self.assertEqual(verify(), 0)
        os.unlink(os.path.join(self.out, "b.md"))
        self.assertEqual(verify(), 1)
        self.put("manifest.txt", "", self.td)
        self.assertEqual(verify(), 1)

    def test_no_manifest_for_a_file_that_changed_after_the_check(self):
        self.one_file()
        self.assertEqual(self.check().returncode, 0)
        for body, rule in ((MAIL, "mail"), (TERM, "scrub"), (TOKEN, "gitleaks")):
            self.put("notes.md", "plain words\n%s\n" % body, self.out)
            r = self.manifest()
            self.assertEqual((r.returncode, r.stdout), (1, ""))
            self.assertIn("FAIL %s: " % rule, r.stderr)
            self.assertIn("notes.md:2", r.stderr)
        self.put("notes.md", "plain words\n", self.out)
        self.assertEqual(self.manifest().returncode, 0)

    def test_no_manifest_for_a_folder_the_list_does_not_allow(self):
        self.one_file()
        self.put("extra.md", "x\n", self.out)
        r = self.manifest()
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        os.unlink(os.path.join(self.out, "extra.md"))
        os.mkdir(os.path.join(self.out, "empty"))
        r = self.manifest()
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        os.rmdir(os.path.join(self.out, "empty"))
        os.symlink("notes.md", os.path.join(self.out, "extra.md"))
        r = self.manifest()
        self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_the_rows_are_of_the_bytes_that_were_checked(self):
        """The scrub command changes the live file while the check runs."""
        self.one_file()
        live = os.path.join(self.out, "notes.md")
        stub = self.put("late.py", "open(%r, 'w').write(%r)\n" % (live, "not checked\n"), self.td)
        r = self.manifest(scrub="'%s' '%s'" % (sys.executable, stub))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read("notes.md"), "not checked\n")
        self.assertEqual(r.stdout, "%s  12  notes.md\n" % hashlib.sha256(b"plain words\n").hexdigest())
        mf = self.put("manifest.txt", r.stdout, self.td)
        self.assertEqual(self.run_it("verify", "--out", self.out, "--manifest", mf).returncode, 1)

    def test_no_manifest_if_the_checked_copy_is_changed(self):
        self.one_file()
        stub = self.put("edit.py", "import sys\nopen(sys.argv[1], 'a').write('more')\n", self.td)
        r = self.manifest(scrub="'%s' '%s'" % (sys.executable, stub))
        self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_a_skipped_scan_is_said_on_stderr(self):
        self.one_file()
        r = self.manifest(gitleaks="none")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not checked: gitleaks", r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
