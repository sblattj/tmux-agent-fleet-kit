#!/usr/bin/env python3
"""Issue #872: install/tools.sh, the tools half of the new-person bootstrap. It installs the public tools the kit calls
(agentic-password-injector, macsub, ach from npm; whosaid from PyPI) only after checking each pinned version's
provenance, verifies cdp-toolkit, sets up the CDP browser launch helper with a browser choice, and registers two MCP
servers. Everything runs against fake registries (file:// URLs), stub npm/uv/claude/bun and a throwaway HOME: no
network, no real ~/.local/bin, no real Claude config. Each refusal (no attestation, wrong repo owner, not a trusted
publisher, integrity mismatch, attestation from another repo, a too-young third-party dependency, a PyPI file without
provenance or with a wrong hash) is its own case, and the other tools still install."""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "install", "tools.sh")
OWNER = "sblattj"
NOW = "2026-12-20T00:00:00Z"
OLD = "2026-11-01T00:00:00.000Z"
YOUNG = "2026-12-19T00:00:00.000Z"

NPM_TOOLS = {
    # tool name: (package, version, bins, wrappers, deps)
    "macsub": ("multi-auto-claude-sub", "0.8.0", ["macsub"], {}, {}),
    "ach": ("agentic-coding-harness", "0.49.1", ["ach"], {}, {"bun-pty": "0.4.10"}),
    "agentic-password-injector": ("agentic-password-injector", "0.18.3", ["apinj-accounts"],
                                  {"agentic-password-injector-mcp": "src/mcp.ts"}, {"tldts": "7.6.1"}),
}
WHOSAID_FILES = ["whosaid-1.75.3-py3-none-any.whl", "whosaid-1.75.3.tar.gz"]


def integrity_of(name, ver):
    raw = hashlib.sha512(("%s@%s" % (name, ver)).encode()).digest()
    return "sha512-" + base64.b64encode(raw).decode(), raw.hex()


STUB_NPM = r'''#!/usr/bin/env python3
# stub npm: `npm install --prefix DIR ... pkg@ver` lays out node_modules from the fake packument and writes a lock
import json, os, sys
log = os.environ["STUBLOG"]
open(log, "a").write("npm " + " ".join(sys.argv[1:]) + "\n")
a = sys.argv[1:]
if not a or a[0] != "install":
    sys.exit(0)
prefix = a[a.index("--prefix") + 1]
spec = a[-1]
assert "--before" in a and spec.endswith(".tgz"), a
name, base = spec.split("/-/")[0].rsplit("/", 1)[-1], spec.rsplit("/", 1)[-1][:-4]
ver = base[len(name) + 1:]
reg = os.environ["STUB_NPM_DIR"]
doc = json.load(open(os.path.join(reg, name)))
m = doc["versions"][ver]
nm = os.path.join(prefix, "node_modules")
pdir = os.path.join(nm, name)
os.makedirs(os.path.join(pdir, "src"), exist_ok=True)
os.makedirs(os.path.join(nm, ".bin"), exist_ok=True)
json.dump({"name": name, "version": ver, "bin": m.get("bin", {})}, open(os.path.join(pdir, "package.json"), "w"))
open(os.path.join(pdir, "src", "mcp.ts"), "w").write("// stub\n")
for b in m.get("bin", {}):
    p = os.path.join(pdir, b)
    open(p, "w").write("#!/bin/sh\necho %s\n" % ver)
    os.chmod(p, 0o755)
    os.symlink(os.path.join("..", name, b), os.path.join(nm, ".bin", b))
pk = {"": {"name": "root"}, "node_modules/" + name: {"version": ver, "integrity": m["dist"]["integrity"]}}
for d, dv in (m.get("dependencies") or {}).items():
    pk["node_modules/" + d] = {"version": dv}
json.dump({"lockfileVersion": 3, "packages": pk}, open(os.path.join(prefix, "package-lock.json"), "w"))
'''

STUB_UV = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["STUBLOG"], "a").write("uv " + " ".join(sys.argv[1:]) + "\n")
a = sys.argv[1:]
tools = os.environ["STUB_UV_TOOLS"]
if a[:2] == ["tool", "dir"]:
    print(tools); sys.exit(0)
if a[:2] == ["tool", "install"]:
    open(os.environ["STUBLOG"] + ".uvenv", "a").write("UV_CONCURRENT_INSTALLS=%s\n" % os.environ.get("UV_CONCURRENT_INSTALLS", ""))
    # STUB_UV_FAIL names a file of failure lines (a literal backslash-n is a newline): each install pops one and fails with it (WSL 1 ENOMEM, #872)
    ff = os.environ.get("STUB_UV_FAIL")
    if ff and os.path.exists(ff):
        lines = open(ff).read().splitlines()
        if lines:
            open(ff, "w").write("".join(l + "\n" for l in lines[1:]))
            sys.stderr.write(lines[0].replace("\\n", "\n") + "\n"); sys.exit(2)
    spec = [x for x in a[2:] if "==" in x][0]
    name, ver = spec.split("==")
    bindir = os.path.join(tools, name, "bin")
    os.makedirs(bindir, exist_ok=True)
    for b in ("whosaid", "whosaid-mcp"):
        p = os.path.join(bindir, b)
        open(p, "w").write("#!/bin/sh\necho whosaid %s\n" % ver)
        os.chmod(p, 0o755)
        dst = os.path.join(os.environ["FLEET_TOOLS_BIN"], b)
        if os.path.lexists(dst): os.unlink(dst)
        os.symlink(p, dst)
'''

STUB_CLAUDE = r'''#!/bin/sh
echo "claude $*" >> "$STUBLOG"
if [ "$1 $2" = "mcp get" ]; then grep -qx "$3" "$STUBLOG.mcp" 2>/dev/null && exit 0; exit 1; fi
if [ "$1 $2" = "mcp add" ]; then echo "$5" >> "$STUBLOG.mcp"; fi
exit 0
'''

STUB_BUN = r'''#!/usr/bin/env python3
# stub bun: answers one MCP initialize on stdin when asked to run an mcp.ts
import json, os, sys
open(os.environ["STUBLOG"], "a").write("bun " + " ".join(sys.argv[1:]) + "\n")
if sys.argv[-1].endswith("mcp.ts") and not os.environ.get("STUB_BUN_DEAD"):
    line = sys.stdin.readline()
    req = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"serverInfo": {"name": "agentic-password-injector", "version": "0.18.3"}}}), flush=True)
'''

STUB_NODE = r'''#!/bin/sh
# stub node: runs only the pinned chandlery CLI from its checkout
echo "node $* cwd=$(pwd)" >> "$STUBLOG"
[ "$1" = bin/chandlery.mjs ] && [ -f bin/chandlery.mjs ] || { echo "stub node: no bin/chandlery.mjs here" >&2; exit 9; }
case $2 in
  --version) echo 0.1.0 ;;
  install) [ -n "$STUB_CHANDLERY_FAIL" ] && { echo "chandlery: boom" >&2; exit 1; }; echo "installed    claude skill-a" ;;
esac
'''


class Box:
    """One throwaway world: fake registries, pins, stubs, HOME."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fleettools.")
        t = self.t = os.path.realpath(self.tmp.name)
        self.home = os.path.join(t, "home")
        self.npm = os.path.join(t, "npmreg")
        self.pypi = os.path.join(t, "pypi")
        self.deps = os.path.join(t, "deps")
        self.stubs = os.path.join(t, "stubs")
        self.bin = os.path.join(self.home, ".local", "bin")
        self.tools = os.path.join(self.home, ".local", "lib", "fleet-tools")
        self.uvtools = os.path.join(t, "uvtools")
        self.apps = os.path.join(t, "Applications")
        self.log = os.path.join(t, "calls.log")
        self.rc = os.path.join(self.home, ".zshrc")
        for d in (self.home, self.npm, self.pypi, self.deps, self.stubs, self.bin, self.uvtools, self.apps,
                  os.path.join(self.npm, "-", "npm", "v1", "attestations")):
            os.makedirs(d, exist_ok=True)
        open(self.log, "w").close()
        os.makedirs(os.path.join(self.apps, "Vivaldi.app"))
        os.makedirs(os.path.join(self.apps, "Helium.app"))
        for n, body in (("npm", STUB_NPM), ("uv", STUB_UV), ("claude", STUB_CLAUDE), ("bun", STUB_BUN), ("node", STUB_NODE)):
            p = os.path.join(self.stubs, n)
            open(p, "w").write(body.replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
            os.chmod(p, 0o755)
        for tool, (pkg, ver, bins, wrappers, deps) in NPM_TOOLS.items():
            self.npm_package(tool, pkg, ver, bins, wrappers, deps)
        for dep, dv in (("bun-pty", "0.4.10"), ("tldts", "7.6.1")):
            self.write_json(os.path.join(self.npm, dep), {"name": dep, "time": {dv: OLD}, "versions": {dv: {
                "name": dep, "version": dv, "repository": {"url": "git+https://github.com/someone/%s.git" % dep}}}})
        self.pypi_package()
        self.whosaid_remote()

    def git(self, *a, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c",
                               "init.defaultBranch=main"] + list(a), cwd=cwd, capture_output=True, text=True,
                              check=True).stdout.strip()

    def whosaid_remote(self):
        """sblattj/whosaid as a bare repo under FLEET_GIT_BASE: annotated tag v1.75.3 on a commit whose bootstrap.sh
        logs its args and the age gate it got, then links $WHOSAID_INSTALL_DIR/whosaid to the checkout (like
        `whosaid install`)."""
        work = os.path.join(self.t, "whosaid-work")
        os.makedirs(work)
        open(os.path.join(work, "bootstrap.sh"), "w").write(
            '#!/bin/sh\nd=$(cd "$(dirname "$0")" && pwd)\n'
            'echo "whosaid-bootstrap $* UV_EXCLUDE_NEWER=$UV_EXCLUDE_NEWER" >> "$STUBLOG"\n'
            '[ -n "$STUB_BOOTSTRAP_FAIL" ] && exit 3\n'
            'ln -sfn "$d/whosaid" "$WHOSAID_INSTALL_DIR/whosaid"\n')
        open(os.path.join(work, "whosaid"), "w").write("#!/bin/sh\necho whosaid 1.75.3 full\n")
        for f in ("bootstrap.sh", "whosaid"):
            os.chmod(os.path.join(work, f), 0o755)
        self.git("init", "-q", work)
        self.git("add", "bootstrap.sh", "whosaid", cwd=work)
        self.git("commit", "-q", "-m", "release", cwd=work)
        self.git("tag", "-a", "v1.75.3", "-m", "v1.75.3", cwd=work)
        self.commit = self.git("rev-parse", "HEAD", cwd=work)
        self.gitbase = os.path.join(self.t, "git")
        bare = os.path.join(self.gitbase, OWNER, "whosaid.git")
        os.makedirs(os.path.dirname(bare))
        self.git("clone", "-q", "--bare", work, bare)
        self.edit(os.path.join(self.deps, "whosaid.json"), lambda d: d.__setitem__("full", {
            "repository": "%s/whosaid" % OWNER, "tag": "v1.75.3", "commit": self.commit}))

    def chandlery_remote(self):
        """sblattj/agent-chandlery as a bare repo with an annotated tag v0.1.0, and its git pin in deps (opt-in)."""
        work = os.path.join(self.t, "chandlery-work")
        os.makedirs(os.path.join(work, "bin"))
        open(os.path.join(work, "bin", "chandlery.mjs"), "w").write("// stub\n")
        self.git("init", "-q", work)
        self.git("add", "bin/chandlery.mjs", cwd=work)
        self.git("commit", "-q", "-m", "release", cwd=work)
        self.git("tag", "-a", "v0.1.0", "-m", "v0.1.0", cwd=work)
        self.ch_commit = self.git("rev-parse", "HEAD", cwd=work)
        bare = os.path.join(self.gitbase, OWNER, "agent-chandlery.git")
        self.git("clone", "-q", "--bare", work, bare)
        self.write_json(os.path.join(self.deps, "agent-chandlery.json"), {
            "tool": "agent-chandlery", "channel": "git", "repository": "%s/agent-chandlery" % OWNER,
            "version": "0.1.0", "tag": "v0.1.0", "commit": self.ch_commit, "needs": ["node"],
            "install": ["node", "bin/chandlery.mjs", "install", "--client", "claude", "--scope", "user"],
            "health": {"version": ["node", "bin/chandlery.mjs", "--version"]}})

    def write_json(self, path, obj):
        with open(path, "w") as f:
            json.dump(obj, f)

    def npm_package(self, tool, pkg, ver, bins, wrappers, deps):
        integ, hexd = integrity_of(pkg, ver)
        m = {"name": pkg, "version": ver, "repository": {"url": "git+https://github.com/%s/%s.git" % (OWNER, pkg)},
             "_npmUser": {"name": "GitHub Actions", "trustedPublisher": {"id": "github"}},
             "bin": {b: b for b in bins}, "dependencies": deps,
             "dist": {"integrity": integ, "tarball": "file://%s/%s/-/%s-%s.tgz" % (self.npm, pkg, pkg, ver), "attestations": {"provenance": {"predicateType": "https://slsa.dev/provenance/v1"}}}}
        self.write_json(os.path.join(self.npm, pkg), {"name": pkg, "time": {ver: OLD}, "versions": {ver: m}})
        stmt = {"subject": [{"name": "pkg:npm/%s@%s" % (pkg, ver), "digest": {"sha512": hexd}}],
                "predicate": {"buildDefinition": {"externalParameters": {"workflow": {
                    "repository": "https://github.com/%s/%s" % (OWNER, pkg), "path": ".github/workflows/publish.yml"}}},
                    "runDetails": {"builder": {"id": "https://github.com/actions/runner/github-hosted"}}}}
        att = {"attestations": [{"predicateType": "https://slsa.dev/provenance/v1", "bundle": {"dsseEnvelope": {
            "payload": base64.b64encode(json.dumps(stmt).encode()).decode()}}}]}
        self.write_json(os.path.join(self.npm, "-", "npm", "v1", "attestations", "%s@%s" % (pkg, ver)), att)
        pin = {"tool": tool, "channel": "npm", "package": pkg, "version": ver, "integrity": integ,
               "repository": "%s/%s" % (OWNER, pkg), "bins": bins, "wrappers": wrappers, "min_age_days": 7}
        if tool == "agentic-password-injector":
            pin["health"] = {"mcp": "agentic-password-injector-mcp"}
            pin["mcp"] = {"name": "agentic-password-injector", "command": "agentic-password-injector-mcp"}
        else:
            pin["health"] = {"version": [bins[0], "--version"]}
        self.write_json(os.path.join(self.deps, tool + ".json"), pin)

    def pypi_package(self, ver="1.75.3", name="whosaid", platforms=None):
        urls, files = [], {}
        for fn in ["whosaid-%s-py3-none-any.whl" % ver, "whosaid-%s.tar.gz" % ver]:
            sha = hashlib.sha256(fn.encode()).hexdigest()
            files[fn] = sha
            urls.append({"filename": fn, "digests": {"sha256": sha}, "upload_time_iso_8601": "2026-12-17T02:48:30Z"})
            d = os.path.join(self.pypi, "integrity", "whosaid", ver, fn)
            os.makedirs(d, exist_ok=True)
            self.write_json(os.path.join(d, "provenance"), {"attestation_bundles": [{"publisher": {
                "kind": "GitHub", "repository": "%s/whosaid" % OWNER, "workflow": "publish.yml"}}]})
        d = os.path.join(self.pypi, "pypi", "whosaid", ver)
        os.makedirs(d, exist_ok=True)
        self.write_json(os.path.join(d, "json"), {"info": {"version": ver, "project_urls": {
            "Repository": "https://github.com/%s/whosaid" % OWNER}}, "urls": urls})
        pin = {"tool": "whosaid", "channel": "pypi", "package": "whosaid", "version": ver,
               "repository": "%s/whosaid" % OWNER, "files": files, "bins": ["whosaid", "whosaid-mcp"],
               "min_age_days": 7, "health": {"version": ["whosaid", "--version"]},
               "mcp": {"name": "whosaid", "command": "whosaid-mcp"}}
        if platforms:
            pin["platforms"] = platforms
        self.write_json(os.path.join(self.deps, name + ".json"), pin)

    def edit(self, path, fn):
        with open(path) as f:
            d = json.load(f)
        fn(d)
        self.write_json(path, d)

    def run(self, *args, env=None):
        e = {"HOME": self.home, "PATH": os.pathsep.join([self.stubs, os.path.dirname(sys.executable), "/usr/bin", "/bin"]),
             "SHELL": "/bin/zsh", "STUBLOG": self.log, "STUB_NPM_DIR": self.npm, "STUB_UV_TOOLS": self.uvtools,
             "FLEET_NPM_REGISTRY": "file://" + self.npm, "FLEET_PYPI_URL": "file://" + self.pypi,
             "FLEET_TOOLS_DEPS": self.deps, "FLEET_TOOLS_HOME": self.tools, "FLEET_TOOLS_BIN": self.bin,
             "FLEET_BROWSER_APP_DIRS": self.apps, "FLEET_NOW": NOW, "FLEET_TOOLS_TTY": os.path.join(self.t, "no-tty"),
             "FLEET_CDP_HOME": os.path.join(self.t, "cdphome"), "TMPDIR": self.t,
             "FLEET_GIT_BASE": "file://" + self.gitbase, "FLEET_BOOTSTRAP_OS": "Darwin"}
        e.update(env or {})
        p = subprocess.run(["bash", SCRIPT] + list(args), env=e, capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout, p.stderr

    def calls(self):
        return open(self.log).read()

    def close(self):
        self.tmp.cleanup()


class Tools(unittest.TestCase):
    def setUp(self):
        self.b = Box()

    def tearDown(self):
        self.b.close()

    def test_dry_run_writes_nothing(self):
        b = self.b
        rc, out, err = b.run("--dry-run", "--browser", "vivaldi")
        self.assertEqual(rc, 0, out + err)
        for tool in ("macsub", "ach", "agentic-password-injector", "whosaid"):
            self.assertIn("[dry-run] would install %s" % tool, out)
        self.assertIn("[dry-run] would register mcp agentic-password-injector", out)
        self.assertIn("[dry-run] would set CDP_BROWSER_APP=Vivaldi", out)
        self.assertFalse(os.path.exists(b.tools))
        self.assertFalse(os.path.exists(b.rc))
        self.assertEqual(os.listdir(b.bin), [])
        c = b.calls()
        self.assertNotIn("npm install", c)
        self.assertNotIn("uv tool install", c)
        self.assertNotIn("mcp add", c)

    def test_install_then_rerun_is_idempotent(self):
        b = self.b
        rc, out, err = b.run("--yes", "--browser", "vivaldi")
        self.assertEqual(rc, 0, out + err)
        for line in ("ok: macsub 0.8.0", "ok: ach 0.49.1", "ok: agentic-password-injector 0.18.3", "ok: whosaid 1.75.3",
                     "ok: mcp agentic-password-injector registered", "ok: mcp whosaid registered",
                     "ok: CDP_BROWSER_APP=Vivaldi"):
            self.assertIn(line, out)
        for name in ("macsub", "ach", "apinj-accounts", "agentic-password-injector-mcp", "whosaid", "whosaid-mcp",
                     "fleet-cdp-browser"):
            self.assertTrue(os.path.exists(os.path.join(b.bin, name)), name)
        self.assertEqual(subprocess.run([os.path.join(b.bin, "macsub")], capture_output=True, text=True).stdout.strip(),
                         "0.8.0")
        rcf = open(b.rc).read()
        self.assertIn('export CDP_BROWSER_APP="Vivaldi"', rcf)
        c = b.calls()
        self.assertIn("--ignore-scripts", c)
        self.assertIn("--before 2026-12-13T00:00:00Z", c)  # FLEET_NOW minus 7 days, for dependencies only
        self.assertIn("claude mcp add --scope user agentic-password-injector -- %s" %
                      os.path.join(b.bin, "agentic-password-injector-mcp"), c)
        self.assertIn("--exclude-newer-package whosaid=", c)
        # rerun: nothing installed or registered again, the rc block is unchanged, still exit 0
        open(b.log, "w").close()
        rc, out2, err2 = b.run("--yes")
        self.assertEqual(rc, 0, out2 + err2)
        c = b.calls()
        self.assertNotIn("npm install", c)
        self.assertNotIn("uv tool install", c)
        self.assertNotIn("mcp add", c)
        self.assertIn("ok: macsub 0.8.0", out2)
        self.assertIn("ok: CDP_BROWSER_APP=Vivaldi", out2)
        self.assertEqual(open(b.rc).read(), rcf)
        self.assertEqual(rcf.count("CDP_BROWSER_APP"), 1)

    def refused(self, tool, reason, mutate, env=None):
        b = self.b
        mutate()
        rc, out, err = b.run("--yes", "--no-mcp", env=env)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("FAIL", err)
        self.assertIn(tool, err)
        self.assertIn(reason, err)
        self.assertNotIn("ok: %s " % tool, out)
        others = [t for t in ("macsub", "ach", "agentic-password-injector", "whosaid") if t != tool]
        for o in others:
            self.assertIn("ok: %s " % o, out)
        if tool != "whosaid":
            self.assertFalse(os.path.exists(os.path.join(b.tools, tool)), "refused tool left an install dir")
            self.assertFalse(os.path.lexists(os.path.join(b.bin, NPM_TOOLS[tool][2][0])))
        else:
            self.assertNotIn("uv tool install", b.calls())

    def test_refuses_no_attestation(self):
        p = os.path.join(self.b.npm, "-", "npm", "v1", "attestations", "multi-auto-claude-sub@0.8.0")
        self.refused("macsub", "no provenance attestation", lambda: os.unlink(p))

    def test_refuses_wrong_repo_owner(self):
        p = os.path.join(self.b.npm, "agentic-coding-harness")
        self.refused("ach", "repository", lambda: self.b.edit(p, lambda d: d["versions"]["0.49.1"].__setitem__(
            "repository", {"url": "git+https://github.com/someone-else/agentic-coding-harness.git"})))

    def test_refuses_not_trusted_publisher(self):
        p = os.path.join(self.b.npm, "multi-auto-claude-sub")
        self.refused("macsub", "trusted publisher", lambda: self.b.edit(p, lambda d: d["versions"]["0.8.0"].__setitem__(
            "_npmUser", {"name": "someone"})))

    def test_refuses_integrity_mismatch(self):
        p = os.path.join(self.b.deps, "macsub.json")
        self.refused("macsub", "integrity", lambda: self.b.edit(p, lambda d: d.__setitem__(
            "integrity", integrity_of("other", "1.0.0")[0])))

    def test_refuses_attestation_from_another_repo(self):
        p = os.path.join(self.b.npm, "-", "npm", "v1", "attestations", "agentic-coding-harness@0.49.1")

        def mut():
            def f(d):
                env = d["attestations"][0]["bundle"]["dsseEnvelope"]
                s = json.loads(base64.b64decode(env["payload"]))
                s["predicate"]["buildDefinition"]["externalParameters"]["workflow"]["repository"] = \
                    "https://github.com/someone-else/agentic-coding-harness"
                env["payload"] = base64.b64encode(json.dumps(s).encode()).decode()
            self.b.edit(p, f)
        self.refused("ach", "built from", mut)

    def test_refuses_young_third_party_dependency(self):
        p = os.path.join(self.b.npm, "tldts")
        self.refused("agentic-password-injector", "younger than 7 days",
                     lambda: self.b.edit(p, lambda d: d["time"].__setitem__("7.6.1", YOUNG)))

    def test_refuses_pypi_file_without_provenance(self):
        p = os.path.join(self.b.pypi, "integrity", "whosaid", "1.75.3", WHOSAID_FILES[1], "provenance")
        self.refused("whosaid", "no provenance", lambda: os.unlink(p))

    def test_refuses_pypi_publisher_from_another_repo(self):
        p = os.path.join(self.b.pypi, "integrity", "whosaid", "1.75.3", WHOSAID_FILES[0], "provenance")
        self.refused("whosaid", "published from", lambda: self.b.edit(p, lambda d: d["attestation_bundles"][0][
            "publisher"].__setitem__("repository", "someone-else/whosaid")))

    def test_refuses_pypi_hash_mismatch(self):
        p = os.path.join(self.b.deps, "whosaid.json")
        self.refused("whosaid", "sha256", lambda: self.b.edit(p, lambda d: d["files"].__setitem__(
            WHOSAID_FILES[0], "0" * 64)))

    def test_refuses_pin_owner_outside_allowlist(self):
        p = os.path.join(self.b.deps, "macsub.json")
        self.refused("macsub", "not an allowed owner", lambda: self.b.edit(p, lambda d: d.__setitem__(
            "repository", "someone-else/multi-auto-claude-sub")))

    def test_unhealthy_mcp_server_fails(self):
        rc, out, err = self.b.run("--yes", "--no-mcp", env={"STUB_BUN_DEAD": "1"})
        self.assertEqual(rc, 1, out + err)
        self.assertIn("agentic-password-injector", err)
        self.assertIn("health", err)

    def test_browser_prompt_from_tty_lists_only_installed(self):
        b = self.b
        tty = os.path.join(b.t, "tty")
        open(tty, "w").write("1\n")
        rc, out, err = b.run("--no-mcp", env={"FLEET_TOOLS_TTY": tty})
        self.assertEqual(rc, 0, out + err)
        self.assertIn("installed browsers: helium, vivaldi\n", out)
        prompt = open(tty).read()
        self.assertIn("1) helium (Helium)", prompt)
        self.assertNotIn("chrome", prompt)
        self.assertIn('export CDP_BROWSER_APP="Helium"', open(b.rc).read())

    def test_no_tty_and_no_browser_skips_with_warn(self):
        b = self.b
        rc, out, err = b.run("--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("warn: CDP browser", out)
        self.assertFalse(os.path.exists(b.rc))

    def test_env_browser_choice(self):
        rc, out, err = self.b.run("--yes", "--no-mcp", env={"FLEET_BOOTSTRAP_BROWSER": "helium"})
        self.assertEqual(rc, 0, out + err)
        self.assertIn('export CDP_BROWSER_APP="Helium"', open(self.b.rc).read())

    def test_symlinked_rc_is_printed_not_written(self):
        b = self.b
        real = os.path.join(b.t, "dotfiles-zshrc")
        open(real, "w").write("# managed\n")
        os.symlink(real, b.rc)
        rc, out, err = b.run("--yes", "--no-mcp", "--browser", "vivaldi")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(open(real).read(), "# managed\n")
        self.assertIn('export CDP_BROWSER_APP="Vivaldi"', out)
        self.assertIn("warn:", out)

    def test_foreign_bin_is_left_alone(self):
        b = self.b
        mine = os.path.join(b.bin, "macsub")
        open(mine, "w").write("#!/bin/sh\necho 0.1.0\n")
        os.chmod(mine, 0o755)
        rc, out, err = b.run("--yes", "--no-mcp")
        self.assertEqual(open(mine).read(), "#!/bin/sh\necho 0.1.0\n")
        self.assertIn("warn: macsub", out)

    def test_usage_errors_exit_2(self):
        for args in (["--bogus"], ["--browser", "netscape"], ["--browser"], ["--only", "nosuchtool"],
                     ["--whosaid-full", "--skip", "whosaid"]):
            rc, out, err = self.b.run(*args)
            self.assertEqual(rc, 2, (args, out, err))

    def test_only_and_skip(self):
        rc, out, err = self.b.run("--yes", "--no-mcp", "--only", "macsub,whosaid")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: macsub", out)
        self.assertIn("ok: whosaid", out)
        self.assertNotIn("ach", out.replace("each", ""))
        rc, out, err = self.b.run("--yes", "--no-mcp", "--skip", "whosaid")
        self.assertNotIn("ok: whosaid", out)

    def test_missing_runtime_fails_only_that_tool(self):
        os.unlink(os.path.join(self.b.stubs, "uv"))
        rc, out, err = self.b.run("--yes", "--no-mcp")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("whosaid", err)
        self.assertIn("uv", err)
        self.assertIn("ok: macsub", out)

    def test_whosaid_full_not_run_without_the_flag(self):
        rc, out, err = self.b.run("--yes", "--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("whosaid-full", out + err)
        self.assertNotIn("whosaid-bootstrap", self.b.calls())

    def test_whosaid_full_installs_the_pinned_commit_then_keeps_it(self):
        b = self.b
        rc, out, err = b.run("--yes", "--no-mcp", "--whosaid-full")
        self.assertEqual(rc, 0, out + err)
        dest = os.path.join(b.tools, "whosaid-full", "v1.75.3")
        self.assertIn("ok: whosaid-full v1.75.3 (commit %s)" % b.commit[:12], out)
        self.assertEqual(os.path.realpath(os.path.join(b.bin, "whosaid")), os.path.realpath(os.path.join(dest, "whosaid")))
        self.assertTrue(os.path.lexists(os.path.join(b.bin, "whosaid-mcp")))  # the PyPI MCP server stays
        self.assertEqual(b.git("rev-parse", "HEAD", cwd=dest), b.commit)
        c = b.calls()
        self.assertIn("whosaid-bootstrap --yes UV_EXCLUDE_NEWER=2026-12-13T00:00:00Z", c)
        # rerun: the verified checkout is kept, bootstrap.sh does not run again, the link still points at it
        open(b.log, "w").close()
        rc, out, err = b.run("--yes", "--no-mcp", "--whosaid-full")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("whosaid-bootstrap", b.calls())
        self.assertNotIn("uv tool install", b.calls())
        self.assertIn("ok: whosaid-full v1.75.3", out)
        self.assertEqual(os.path.realpath(os.path.join(b.bin, "whosaid")), os.path.realpath(os.path.join(dest, "whosaid")))

    def test_whosaid_full_from_env(self):
        rc, out, err = self.b.run("--yes", "--no-mcp", env={"FLEET_WHOSAID_FULL": "1"})
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: whosaid-full v1.75.3", out)

    def full_refused(self, reason, mutate, args=("--yes", "--no-mcp", "--whosaid-full")):
        b = self.b
        mutate()
        rc, out, err = b.run(*args)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("FAIL tools: whosaid-full: ", err)
        self.assertIn(reason, err)
        self.assertNotIn("whosaid-bootstrap", b.calls())
        self.assertFalse(os.path.exists(os.path.join(b.tools, "whosaid-full", "v1.75.3")))
        self.assertIn("ok: whosaid 1.75.3", out)  # the PyPI install still stands
        return out, err

    def test_whosaid_full_refuses_a_tag_on_another_commit(self):
        p = os.path.join(self.b.deps, "whosaid.json")
        self.full_refused("resolves to", lambda: self.b.edit(p, lambda d: d["full"].__setitem__("commit", "0" * 40)))

    def test_whosaid_full_refuses_a_missing_tag(self):
        p = os.path.join(self.b.deps, "whosaid.json")
        self.full_refused("no tag", lambda: self.b.edit(p, lambda d: d["full"].__setitem__("tag", "v9.9.9")))

    def test_whosaid_full_refuses_an_owner_outside_the_allowlist(self):
        p = os.path.join(self.b.deps, "whosaid.json")
        self.full_refused("not an allowed owner", lambda: self.b.edit(p, lambda d: d["full"].__setitem__(
            "repository", "someone-else/whosaid")))

    def test_whosaid_full_refuses_a_pin_with_no_full_block(self):
        p = os.path.join(self.b.deps, "whosaid.json")
        self.full_refused("no full pin", lambda: self.b.edit(p, lambda d: d.pop("full")))

    def test_whosaid_full_bootstrap_failure_fails_and_reruns(self):
        b = self.b
        rc, out, err = b.run("--yes", "--no-mcp", "--whosaid-full", env={"STUB_BOOTSTRAP_FAIL": "1"})
        self.assertEqual(rc, 1, out + err)
        self.assertIn("FAIL tools: whosaid-full: ", err)
        self.assertIn("bootstrap.sh", err)
        open(b.log, "w").close()
        rc, out, err = b.run("--yes", "--no-mcp", "--whosaid-full")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("whosaid-bootstrap --yes", b.calls())  # no .verified marker, so it runs again

    def test_whosaid_full_dry_run_checks_and_writes_nothing(self):
        b = self.b
        rc, out, err = b.run("--dry-run", "--whosaid-full")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("[dry-run] would clone %s/whosaid v1.75.3 (commit %s, checked)" % (OWNER, b.commit[:12]), out)
        self.assertFalse(os.path.exists(b.tools))
        self.assertNotIn("whosaid-bootstrap", b.calls())

    def test_password_injector_logins_note_follows_the_browser(self):
        b = self.b
        rc, out, err = b.run("--yes", "--no-mcp", "--browser", "vivaldi")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("agentic-password-injector reads the logins saved in Vivaldi and the macOS Keychain", out)
        self.assertIn("nothing is preloaded", out)
        os.makedirs(os.path.join(b.apps, "Brave Browser.app"))
        rc, out, err = b.run("--yes", "--no-mcp", "--browser", "brave")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("warn: agentic-password-injector cannot read Brave Browser's saved passwords", out)

    def test_shipped_pins_are_well_formed(self):
        d = os.path.join(ROOT, "deps", "tools")
        names = sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json"))
        self.assertEqual(names, ["ach", "agent-chandlery", "agentic-password-injector", "macsub", "whosaid", "whosaid-linux"])
        for n in names:
            pin = json.load(open(os.path.join(d, n + ".json")))
            # a per-platform pin is <tool>-<platform>.json and names only that platform
            self.assertIn(n, (pin["tool"],) + tuple("%s-%s" % (pin["tool"], p) for p in pin.get("platforms", [])))
            if n != pin["tool"]:
                self.assertEqual(pin["platforms"], [n[len(pin["tool"]) + 1:]])
            self.assertTrue(pin["repository"].startswith(OWNER + "/"))
            self.assertIn(pin["channel"], ("npm", "pypi", "git"))
            if pin["channel"] == "npm":
                self.assertTrue(pin["integrity"].startswith("sha512-"))
            elif pin["channel"] == "pypi":
                self.assertTrue(pin["files"])
            else:
                self.assertEqual(pin["tag"], "v" + pin["version"])
                self.assertRegex(pin["commit"], r"^[0-9a-f]{40}$")
            for plat in pin.get("platforms", []):
                self.assertIn(plat, ("darwin", "linux"))
        # whosaid 1.75.3 needs MLX, which has no Linux wheels (Q1267): the Mac keeps it; Linux has its own pin
        # (1.75.7 marks MLX darwin-only) and no full pin (whosaid's own bootstrap.sh is macOS only)
        self.assertEqual(json.load(open(os.path.join(d, "whosaid.json"))).get("platforms"), ["darwin"])
        lin = json.load(open(os.path.join(d, "whosaid-linux.json")))
        self.assertEqual((lin["tool"], lin["package"], lin["platforms"]), ("whosaid", "whosaid", ["linux"]))
        self.assertNotIn("full", lin)
        full = json.load(open(os.path.join(d, "whosaid.json")))["full"]
        self.assertEqual(full["repository"], OWNER + "/whosaid")
        self.assertEqual(full["tag"], "v" + json.load(open(os.path.join(d, "whosaid.json")))["version"])
        self.assertRegex(full["commit"], r"^[0-9a-f]{40}$")



class Chandlery(unittest.TestCase):
    """The agent-chandlery skills step: a public tag that must name the pinned commit, then its own install CLI."""

    def setUp(self):
        self.b = Box()
        self.b.chandlery_remote()
        self.dest = os.path.join(self.b.tools, "agent-chandlery", "v0.1.0")

    def tearDown(self):
        self.b.close()

    def test_installs_the_pinned_commit_then_keeps_it(self):
        b = self.b
        rc, out, err = b.run("--yes", "--no-mcp", "--only", "agent-chandlery")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: agent-chandlery 0.1.0 (commit %s)" % b.ch_commit[:12], out)
        self.assertEqual(b.git("rev-parse", "HEAD", cwd=self.dest), b.ch_commit)
        self.assertTrue(os.path.exists(os.path.join(self.dest, ".verified")))
        self.assertIn("node bin/chandlery.mjs install --client claude --scope user cwd=%s" % self.dest, b.calls())
        open(b.log, "w").close()
        rc, out, err = b.run("--yes", "--no-mcp", "--only", "agent-chandlery")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn(" install ", b.calls())
        self.assertIn("ok: agent-chandlery 0.1.0", out)

    def refused(self, reason, mutate):
        b = self.b
        b.edit(os.path.join(b.deps, "agent-chandlery.json"), mutate)
        rc, out, err = b.run("--yes", "--no-mcp")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("FAIL tools: agent-chandlery: ", err)
        self.assertIn(reason, err)
        self.assertNotIn("chandlery.mjs install", b.calls())
        self.assertFalse(os.path.exists(self.dest))
        self.assertIn("ok: macsub 0.8.0", out)  # the other tools still install

    def test_refuses_a_tag_on_another_commit(self):
        self.refused("resolves to", lambda d: d.__setitem__("commit", "0" * 40))

    def test_refuses_a_missing_tag(self):
        self.refused("no tag", lambda d: d.update(tag="v9.9.9", version="9.9.9"))

    def test_refuses_an_owner_outside_the_allowlist(self):
        self.refused("not an allowed owner", lambda d: d.__setitem__("repository", "someone-else/agent-chandlery"))

    def test_install_failure_fails_and_reruns(self):
        b = self.b
        rc, out, err = b.run("--yes", "--no-mcp", "--only", "agent-chandlery", env={"STUB_CHANDLERY_FAIL": "1"})
        self.assertEqual(rc, 1, out + err)
        self.assertIn("FAIL tools: agent-chandlery: ", err)
        self.assertFalse(os.path.exists(os.path.join(self.dest, ".verified")))
        open(b.log, "w").close()
        rc, out, err = b.run("--yes", "--no-mcp", "--only", "agent-chandlery")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("chandlery.mjs install", b.calls())

    def test_dry_run_checks_and_writes_nothing(self):
        b = self.b
        rc, out, err = b.run("--dry-run", "--only", "agent-chandlery")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("[dry-run] would clone %s/agent-chandlery v0.1.0 (commit %s, checked)" % (OWNER, b.ch_commit[:12]), out)
        self.assertFalse(os.path.exists(b.tools))
        self.assertNotIn("node ", b.calls())


class Linux(unittest.TestCase):
    """The Ubuntu (WSL 2) path (Q1265): same entry point, platform from FLEET_BOOTSTRAP_OS."""

    def setUp(self):
        self.b = Box()
        self.b.edit(os.path.join(self.b.deps, "whosaid.json"), lambda d: d.__setitem__("platforms", ["darwin"]))

    def tearDown(self):
        self.b.close()

    def run_linux(self, *args, env=None):
        e = {"FLEET_BOOTSTRAP_OS": "Linux"}
        e.update(env or {})
        return self.b.run(*args, env=e)

    def test_a_linux_pin_installs_whosaid_there_and_not_on_the_mac(self):
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        rc, out, err = self.run_linux("--yes", "--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: whosaid 1.75.7", out)
        self.assertNotIn("skip: whosaid", out)
        self.assertIn("whosaid==1.75.7", self.b.calls())
        self.assertNotIn("whosaid==1.75.3", self.b.calls())
        rc, out, err = self.run_linux("--yes", "--no-mcp")
        self.assertIn("ok: whosaid 1.75.7", out)
        self.assertEqual(self.b.calls().count("uv tool install"), 1)

    def uv_fail(self, *lines):
        f = os.path.join(self.b.t, "uvfail")
        open(f, "w").write("".join(l + "\n" for l in lines))
        return f

    ENOMEM = "error: Failed to install: mcp-2.3.0-py3-none-any.whl (mcp==2.3.0)\n  Caused by: Cannot allocate memory (os error 12)"

    def test_uv_installs_one_package_at_a_time(self):
        # WSL 1 runs out of memory when uv links several wheels at once (5 of 8 runs; 0 of 8 at one at a time)
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--only", "whosaid")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(open(self.b.log + ".uvenv").read(), "UV_CONCURRENT_INSTALLS=1\n")

    def test_an_out_of_memory_uv_install_is_retried_once(self):
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        f = self.uv_fail(self.ENOMEM.replace("\n", "\\n"))
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--only", "whosaid", env={"STUB_UV_FAIL": f})
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: whosaid 1.75.7", out)
        self.assertIn("retrying once", out + err)
        self.assertEqual(self.b.calls().count("uv tool install"), 2)

    def test_a_second_out_of_memory_fails_without_a_third_try(self):
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        f = self.uv_fail("Cannot allocate memory (os error 12)", "Cannot allocate memory (os error 12)", "unused")
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--only", "whosaid", env={"STUB_UV_FAIL": f})
        self.assertEqual(rc, 1, out + err)
        self.assertIn("FAIL tools: whosaid: uv tool install failed: Cannot allocate memory (os error 12)", out + err)
        self.assertEqual(self.b.calls().count("uv tool install"), 2)

    def test_another_uv_failure_is_not_retried(self):
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        f = self.uv_fail("error: no solution found", "unused")
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--only", "whosaid", env={"STUB_UV_FAIL": f})
        self.assertEqual(rc, 1, out + err)
        self.assertIn("uv tool install failed: error: no solution found", out + err)
        self.assertEqual(self.b.calls().count("uv tool install"), 1)

    def test_the_mac_keeps_its_own_whosaid_pin(self):
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        rc, out, err = self.b.run("--yes", "--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: whosaid 1.75.3", out)
        self.assertNotIn("skip:", out)
        self.assertNotIn("whosaid==1.75.7", self.b.calls())

    def test_only_whosaid_on_linux_takes_the_linux_pin(self):
        self.b.pypi_package("1.75.7", "whosaid-linux", ["linux"])
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--only", "whosaid")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: whosaid 1.75.7", out)
        self.assertNotIn("macsub", out)

    def test_whosaid_is_skipped_and_the_rest_install(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("skip: whosaid is not available on Linux yet", out)
        self.assertNotIn("uv tool install", self.b.calls())
        for t, v in (("macsub", "0.8.0"), ("ach", "0.49.1"), ("agentic-password-injector", "0.18.3")):
            self.assertIn("ok: %s %s" % (t, v), out)

    def test_mac_still_installs_whosaid(self):
        rc, out, err = self.b.run("--yes", "--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: whosaid 1.75.3", out)

    def test_whosaid_full_is_refused_up_front(self):
        rc, out, err = self.run_linux("--yes", "--whosaid-full")
        self.assertEqual(rc, 2, out + err)
        self.assertIn("--whosaid-full is macOS only", err)
        self.assertEqual(self.b.calls(), "")
        self.assertFalse(os.path.exists(self.b.tools))

    def test_browser_is_windows_side_via_cdp_base(self):
        b = self.b
        rc, out, err = self.run_linux("--yes", "--no-mcp", env={"CDP_BASE": "http://127.0.0.1:9399"})
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: CDP browser at CDP_BASE=http://127.0.0.1:9399", out)
        self.assertFalse(os.path.exists(b.rc))
        self.assertFalse(os.path.lexists(os.path.join(b.bin, "fleet-cdp-browser")))
        self.assertNotIn("installed browsers", out)

    def test_browser_choice_is_the_windows_browser_name(self):
        b = self.b
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--browser", "Edge")
        self.assertEqual(rc, 0, out + err)
        self.assertIn('export CDP_BROWSER_APP="edge"', open(b.rc).read())
        self.assertFalse(os.path.lexists(os.path.join(b.bin, "fleet-cdp-browser")))
        rc, out, err = self.run_linux("--yes", "--no-mcp")
        self.assertIn("ok: CDP_BROWSER_APP=edge", out)

    def test_no_browser_warns_and_a_mac_only_choice_is_usage(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("warn: CDP browser not chosen; rerun with --browser <edge|", out)
        self.assertFalse(os.path.exists(self.b.rc))
        rc, out, err = self.run_linux("--yes", "--browser", "safari")
        self.assertEqual(rc, 2, out + err)
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--browser", "brave")
        self.assertEqual(rc, 0, out + err)
        self.assertIn('export CDP_BROWSER_APP="brave"', open(self.b.rc).read())

    def browser_list(self, found, wsl=True):
        """A stub for `cdp browser-list --json` (cdp-toolkit 3.17.0): FLEET_CDP_BROWSER_LIST names it."""
        path = os.path.join(self.b.t, "browser-list")
        doc = {"wsl": wsl, "networking": "mirrored" if wsl else None,
               "browsers": [{"choice": c, "found": c in found, "binary": "/mnt/c/x/%s.exe" % c if c in found else None}
                            for c in ("arc", "brave", "chrome", "edge", "firefox", "vivaldi", "helium")]}
        with open(path, "w") as f:
            f.write("#!/bin/sh\necho \"browser-list $*\" >> %s/browser-list.log\ncat <<'J'\n%s\nJ\n"
                    % (self.b.t, json.dumps(doc)))
        os.chmod(path, 0o755)
        return {"FLEET_CDP_BROWSER_LIST": path}

    def test_yes_picks_edge_when_cdp_finds_it(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp", env=self.browser_list(["chrome", "edge"]))
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Windows browsers found: edge, chrome", out)
        self.assertIn('export CDP_BROWSER_APP="edge"', open(self.b.rc).read())
        self.assertIn("browser-list --json", open(os.path.join(self.b.t, "browser-list.log")).read())

    def test_yes_without_edge_picks_nothing_and_lists_what_it_found(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp", env=self.browser_list(["vivaldi"]))
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Windows browsers found: vivaldi", out)
        self.assertIn("warn: CDP browser not chosen; rerun with --browser <vivaldi>", out)
        self.assertFalse(os.path.exists(self.b.rc))

    def test_list_outside_wsl_or_firefox_only_is_ignored(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp", env=self.browser_list(["edge"], wsl=False))
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Windows browsers found", out)
        self.assertFalse(os.path.exists(self.b.rc))
        rc, out, err = self.run_linux("--yes", "--no-mcp", env=self.browser_list(["firefox"]))
        self.assertNotIn("firefox", out.split("Windows browsers found:")[-1].splitlines()[0] if "found:" in out else "")
        self.assertFalse(os.path.exists(self.b.rc))

    def test_an_explicit_choice_skips_the_list_and_dry_run_writes_nothing(self):
        env = self.browser_list(["edge"])
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--browser", "chrome", env=env)
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(os.path.exists(os.path.join(self.b.t, "browser-list.log")))
        os.remove(self.b.rc)
        rc, out, err = self.run_linux("--yes", "--no-mcp", "--dry-run", env=env)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("[dry-run] would set CDP_BROWSER_APP=edge", out)
        self.assertFalse(os.path.exists(self.b.rc))

    def test_injector_note_names_no_keychain(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp", env={"CDP_BASE": "http://127.0.0.1:9399"})
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Keychain", out)
        self.assertIn("warn: agentic-password-injector: no secret store here yet", out)
        self.assertIn("apinj-secret-store init", out)
        self.assertIn("nothing is preloaded", out)

    def test_injector_note_sees_an_existing_store(self):
        store = os.path.join(self.b.home, ".local", "share", "agentic-password-injector")
        os.makedirs(store)
        open(os.path.join(store, "secrets.json"), "w").close()
        rc, out, err = self.run_linux("--yes", "--no-mcp", env={"CDP_BASE": "http://127.0.0.1:9399"})
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: agentic-password-injector reads its encrypted store at ~/.local/share/agentic-password-injector/secrets.json", out)
        self.assertNotIn("apinj-secret-store init", out)

    def test_injector_note_honors_a_forced_libsecret_store(self):
        rc, out, err = self.run_linux("--yes", "--no-mcp", env={"CDP_BASE": "http://127.0.0.1:9399", "APINJ_SECRET_STORE": "libsecret"})
        self.assertEqual(rc, 0, out + err)
        self.assertIn("ok: agentic-password-injector uses libsecret (APINJ_SECRET_STORE)", out)

    def test_dry_run_writes_nothing(self):
        rc, out, err = self.run_linux("--dry-run")
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(os.path.exists(self.b.tools))
        self.assertFalse(os.path.exists(self.b.rc))


class Helper(unittest.TestCase):
    """bin/fleet-cdp-browser --check resolves the app the human chose, never a browser hard-coded in the kit."""

    def test_check_resolves_choice(self):
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, "Vivaldi.app"))
            env = {"PATH": "/usr/bin:/bin", "HOME": t, "CDP_BROWSER_APP": "Vivaldi", "FLEET_BROWSER_APP_DIRS": t}
            p = subprocess.run([os.path.join(ROOT, "bin", "fleet-cdp-browser"), "--check"], env=env,
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("Vivaldi.app", p.stdout)
            self.assertIn("9222", p.stdout)

    def test_check_without_choice_fails(self):
        with tempfile.TemporaryDirectory() as t:
            p = subprocess.run([os.path.join(ROOT, "bin", "fleet-cdp-browser"), "--check"],
                               env={"PATH": "/usr/bin:/bin", "HOME": t, "FLEET_BROWSER_APP_DIRS": t},
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 1)
            self.assertIn("CDP_BROWSER_APP", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
