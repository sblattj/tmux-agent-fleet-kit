#!/usr/bin/env python3
"""Secret-shaped env vars never reach a test's children or a world-readable file (issue #321).

A test file inherits the caller's environment, and the stub CLIs (test/stubs/claude, codex, opencode, kiro, agy) dump
their whole environment to $FLEET_STATE/stub-<cli>.env. Before #321 run_all.py dropped only FLEET_* and TMUX*, so a
lane's live tokens reached every stub dump, and the dumps took the caller's umask (usually 0644).

- canary: copies run_all.py into a fresh mktemp -d tree next to one inner test file that runs every real stub with
  FLEET_STATE in a kept dir (outside the private TMPDIR run_all deletes), then runs that runner with a made-up canary
  in secret-shaped variables plus a plain control variable. The canary value must appear in no file the run writes
  (stub dumps, logs, results.tsv, the timings cache), the control must appear in the dumps (so "absent" can fail), an
  allowlisted canary (TAFK_TEST_KEEP_ENV) must get through, and every dump plus the inner file's umask must be 600 /
  077. The runner's env is built from scratch (PATH, a mktemp HOME, the canaries), never from os.environ, so a red run
  can never copy a real token anywhere.
- stubs: each stub run directly under umask 022 (no run_all) still writes its env dump mode 600.
- matcher: run_all.secret_env_name and test/scrub_secret_env.sh agree on one list of names; PATH-like names survive.
- preamble: sourcing test/scrub_secret_env.sh drops the canary, keeps the allowlisted one, and sets umask 077.

Failure messages name files only, never their contents.

RUN_ALL_UNDER_TEST=path/to/run_all.py and STUBS_UNDER_TEST=path/to/stubs run the cases against other copies (to show
the old ones red).

Run: python3 -m unittest test/test_run_all_env_secrets.py
"""
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_ALL = os.environ.get("RUN_ALL_UNDER_TEST") or os.path.join(HERE, "run_all.py")
STUBS = os.environ.get("STUBS_UNDER_TEST") or os.path.join(HERE, "stubs")
SCRUB = os.path.join(HERE, "scrub_secret_env.sh")
CANARY = "canary-not-a-real-secret-7f3a91"  # made up; must never be a real secret
KEPT = "kept-canary-not-a-real-secret-2b8c44"
CONTROL = "plain-control-value-5d1e07"
STUB_NAMES = ("claude", "codex", "opencode", "kiro", "agy")
SECRET_VARS = ("TAFK_CANARY_TOKEN", "tafk_canary_api_key", "TAFK_CANARY_SECRET", "TAFK_CANARY_PASSWORD",
               "TAFK_CANARY_PAT", "TAFK_CANARY_AUTH", "TAFKCANARYTOKEN")


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def read(path):
    with open(path) as f:
        return f.read()


def files_under(*roots):
    for root in roots:
        for d, _, names in os.walk(root):
            for n in names:
                yield os.path.join(d, n)


def holding(value, *roots):
    """Paths under these roots whose bytes contain value (names only, never the contents)."""
    hits = []
    for p in files_under(*roots):
        try:
            with open(p, "rb") as f:
                if value.encode() in f.read():
                    hits.append(p)
        except OSError:
            pass
    return hits


INNER = r'''#!/usr/bin/env bash
# inner test file: run every stub with FLEET_STATE in the kept dir, wait for its env dump, stop it
set -u
K=__KEEP__
umask > "$K/umask"
env | sort > "$K/inner.env"
mkdir -p "$K/state" "$K/kiro-home" "$K/agy-home"
echo "__NAMES__" > "$K/state/stub-env-names"  # a stub writes only the names it is asked for (#1209)
for s in __STUBS__; do
  FLEET_STATE=$K/state KIRO_HOME=$K/kiro-home FLEET_AGY_HOME=$K/agy-home "__STUBDIR__/$s" </dev/null >/dev/null 2>&1 &
  pid=$!
  for _ in $(seq 1 100); do [ -s "$K/state/stub-$s.env" ] && break; sleep 0.05; done
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
done
exit 0
'''


class Canary(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="tafk-envsec.")
        self.addCleanup(shutil.rmtree, self.t, True)
        os.makedirs(os.path.join(self.t, "tree", "test"))
        self.keep = os.path.join(self.t, "keep")
        self.logs = os.path.join(self.t, "logs")
        self.cache = os.path.join(self.t, "cache")
        self.home = os.path.join(self.t, "home")
        for d in (self.keep, self.logs, self.cache, self.home):
            os.makedirs(d)
        shutil.copy(RUN_ALL, os.path.join(self.t, "tree", "test", "run_all.py"))
        inner = os.path.join(self.t, "tree", "test", "test_envprobe.sh")
        with open(inner, "w") as f:
            f.write(INNER.replace("__KEEP__", self.keep).replace("__STUBS__", " ".join(STUB_NAMES))
                    .replace("__STUBDIR__", STUBS).replace("__NAMES__", " ".join(["TAFK_CANARY_PLAIN", "TAFK_KEPT_TOKEN", *SECRET_VARS])))

    def run_runner(self):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home, "XDG_CACHE_HOME": self.cache,
               "LANG": "C", "TAFK_CANARY_PLAIN": CONTROL, "TAFK_KEPT_TOKEN": KEPT,
               "TAFK_TEST_KEEP_ENV": "TAFK_KEPT_TOKEN"}
        env.update({k: CANARY for k in SECRET_VARS})
        r = subprocess.run([sys.executable, os.path.join(self.t, "tree", "test", "run_all.py"), "-j", "1", "-t", "60",
                            "-o", self.logs, "test_envprobe"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, "inner run failed: " + r.stdout[-400:].replace(CANARY, "<canary>"))
        return r

    def test_canary_never_reaches_a_file_and_dumps_are_600(self):
        r = self.run_runner()
        self.assertNotIn(CANARY, r.stdout + r.stderr, "canary in the runner's output")
        dumps = [os.path.join(self.keep, "state", f"stub-{s}.env") for s in STUB_NAMES] + \
            [os.path.join(self.keep, "inner.env")]
        for d in dumps:
            self.assertTrue(os.path.isfile(d), f"no env dump {os.path.basename(d)}")
        leaked = holding(CANARY, self.keep, self.logs, self.cache, self.home)
        self.assertEqual(leaked, [], "canary value found in these files")
        for d in dumps:  # control: a plain variable gets through, so the absence above can fail
            self.assertIn(CONTROL, read(d), f"control var missing from {os.path.basename(d)}")
            self.assertIn(KEPT, read(d), f"allowlisted var missing from {os.path.basename(d)}")
        for name in SECRET_VARS:
            for d in dumps:
                self.assertNotIn(name + "=", read(d), f"{name} in {os.path.basename(d)}")
        with open(os.path.join(self.keep, "umask")) as f:
            self.assertEqual(f.read().strip(), "0077", "inner test file umask")
        for d in dumps:
            self.assertEqual(oct(mode(d)), oct(0o600), f"mode of {os.path.basename(d)}")


class StubsUnderLooseUmask(unittest.TestCase):
    """A test file run directly (no run_all) still gets mode-600 stub dumps."""

    def test_each_stub_dump_is_600_under_umask_022(self):
        t = tempfile.mkdtemp(prefix="tafk-stubmode.")
        self.addCleanup(shutil.rmtree, t, True)
        for s in STUB_NAMES:
            st = os.path.join(t, s)
            os.makedirs(os.path.join(st, "home"))
            dump = os.path.join(st, f"stub-{s}.env")
            with open(dump, "w"):  # a stale dump from an earlier run keeps its old mode unless the stub fixes it
                pass
            os.chmod(dump, 0o644)
            os.utime(dump, (0, 0))
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(st, "home"),
                   "FLEET_STATE": st, "FLEET_NAME": "STUBDUMP", "KIRO_HOME": os.path.join(st, "home"), "FLEET_AGY_HOME": os.path.join(st, "home")}
            p = subprocess.Popen(["/bin/sh", "-c", 'umask 022; exec "$0"', os.path.join(STUBS, s)], env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            try:
                end = time.monotonic() + 10
                while time.monotonic() < end and not (os.path.getsize(dump) and os.stat(dump).st_mtime > 1):
                    time.sleep(0.05)
            finally:
                try:
                    os.killpg(p.pid, 15)
                except (ProcessLookupError, PermissionError):  # macOS: EPERM once the leader has exited
                    pass
                p.wait(10)
            self.assertGreater(os.path.getsize(dump), 0, f"stub {s} wrote no env dump")
            self.assertEqual(oct(mode(dump)), oct(0o600), f"mode of stub-{s}.env")


NAMES = {  # name -> dropped?
    "GH_TOKEN": True, "GITHUB_TOKEN": True, "OPENAI_API_KEY": True, "anthropic_api_key": True, "ADO_PAT": True,
    "gh_pat": True, "NPM_AUTH": True, "DB_PASSWORD": True, "MYSQL_PASSWD": True, "AWS_SECRET_ACCESS_KEY": True,
    "CLIENT_SECRET": True, "NPM_CONFIG_AUTHTOKEN": True, "HOMEBREW_GITHUB_API_TOKEN": True, "SSH_AUTH_SOCK": True,
    "TEST_KEYS": True, "GOOGLE_APPLICATION_CREDENTIALS": True, "API_KEY": True, "TOKEN": True,
    "PATH": False, "PWD": False, "OLDPWD": False, "PYTHONPATH": False, "CODEX_PATH": False, "MANPATH": False,
    "HOME": False, "USER": False, "LANG": False, "TMPDIR": False, "KEYCHAIN_PROFILE": False, "AUTHOR_NAME": False,
    "PATCH_LEVEL": False, "MONKEY": False, "XAUTHORITY": False, "TERM": False, "SHELL": False,
}


def load_run_all():
    spec = importlib.util.spec_from_file_location("run_all_under_test", RUN_ALL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Matcher(unittest.TestCase):
    def test_python_matcher(self):
        m = load_run_all()
        self.assertTrue(hasattr(m, "secret_env_name"), "run_all.secret_env_name missing")
        got = {n: bool(m.secret_env_name(n)) for n in NAMES}
        self.assertEqual({n: d for n, d in got.items() if d != NAMES[n]}, {}, "names the matcher gets wrong")

    def test_clean_env_drops_and_keeps(self):
        m = load_run_all()
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ.clear()
        os.environ.update({"PATH": "/usr/bin:/bin", "TAFK_CANARY_TOKEN": CANARY, "TAFK_KEPT_TOKEN": KEPT,
                           "TAFK_TEST_KEEP_ENV": "TAFK_KEPT_TOKEN", "TAFK_CANARY_PLAIN": CONTROL})
        env = m.clean_env()
        self.assertNotIn("TAFK_CANARY_TOKEN", env)
        self.assertEqual(env.get("TAFK_KEPT_TOKEN"), KEPT)
        self.assertEqual(env.get("TAFK_CANARY_PLAIN"), CONTROL)
        self.assertEqual(env.get("PATH"), "/usr/bin:/bin")

    def test_bash_preamble_agrees_with_python(self):
        self.assertTrue(os.path.isfile(SCRUB), "test/scrub_secret_env.sh missing")
        m = load_run_all()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent-home",
               "TAFK_TEST_KEEP_ENV": "TAFK_KEPT_TOKEN", "TAFK_KEPT_TOKEN": KEPT}
        names = [n for n in NAMES if n not in ("PATH", "HOME", "PWD", "OLDPWD", "SHELL")]
        env.update({n: "x" for n in names})
        r = subprocess.run(["bash", "-c", '. "$1"; umask; env', "_", SCRUB], env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0], "0077", "preamble umask")
        left = {ln.split("=", 1)[0] for ln in lines[1:] if "=" in ln}
        bash_drops = {n for n in names if n not in left}
        py_drops = {n for n in names if m.secret_env_name(n)}
        self.assertEqual(bash_drops, py_drops, "bash and python matchers disagree")
        self.assertIn("TAFK_KEPT_TOKEN", left, "allowlisted name dropped by the preamble")


if __name__ == "__main__":
    unittest.main()
