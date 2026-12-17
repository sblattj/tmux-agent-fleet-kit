#!/usr/bin/env python3
"""Issue #860: a process whose argv is not UTF-8 (test_outbox_living_faults.py runs `fleet outbox add ... caf\\xe9`,
and macOS ps prints those bytes raw) must not crash the readers that list every process. Before the fix
`fleet-lifecycle cleanup` died in its scan with UnicodeDecodeError, so --apply stopped before it archived the roster
or forgot the stale row (the cleanup (7) flake). A ps stub on PATH adds one such row to every argv/command/comm
listing, so the check fails the same way on every OS. No tmux server: FLEET_TMUX_SOCKET names a socket nobody
serves. Own mktemp dir and FLEET_STATE; lane name stale860 is used by no other test."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(KIT, "lib"))

BAD = b"99999     1 caf\xe9 --chat \xff\xfe"


class NonUtf8Argv(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="ps860.")
        self.addCleanup(shutil.rmtree, self.t, True)
        real_ps = shutil.which("ps")
        self.assertTrue(real_ps, "no ps on PATH")
        bindir = os.path.join(self.t, "bin")
        os.makedirs(bindir)
        stub = os.path.join(bindir, "ps")
        with open(stub, "wb") as f:  # the real table, then one row whose argv bytes are not UTF-8
            f.write(b'#!/bin/sh\n"%s" "$@"; rc=$?\ncase "$*" in *args=*|*command=*|*comm=*) printf \'%s\\n\' ;; esac\n'
                    b"exit $rc\n" % (real_ps.encode(), BAD.replace(b"\\", b"\\\\")
                                     .replace(b"\xe9", b"\\351").replace(b"\xff", b"\\377").replace(b"\xfe", b"\\376")))
        os.chmod(stub, 0o755)
        self.env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""),
                        FLEET_STATE=os.path.join(self.t, "state"), FLEET_TMUX_SOCKET="ps860-nosrv-%d" % os.getpid(),
                        FLEET_TMUX_SESSION="ps860", FLEET_CLAUDE_HOME=os.path.join(self.t, "claude"),
                        FLEET_CLAUDE_PROJECTS=os.path.join(self.t, "claude", "projects"),
                        CODEX_HOME=os.path.join(self.t, "codex"), KIRO_HOME=os.path.join(self.t, "kiro"),
                        FLEET_AGY_HOME=os.path.join(self.t, "agy"), FLEET_CDP_URL="http://127.0.0.1:1",
                        FLEET_SIDE_WATCH_SPAWN="0")
        for k in ("FLEET_ROLE", "FLEET_NAME", "TMUX", "FLEET_BIN", "FLEET_STALE_SECS"):
            self.env.pop(k, None)
        os.makedirs(self.env["FLEET_CLAUDE_PROJECTS"])
        os.makedirs(self.env["FLEET_STATE"])

    def test_stub_really_prints_non_utf8(self):  # control: the stub must hand the readers bytes strict UTF-8 rejects
        out = subprocess.run(["ps", "-axo", "pid=,args="], stdout=subprocess.PIPE, env=self.env).stdout
        self.assertIn(b"caf\xe9", out)
        with self.assertRaises(UnicodeDecodeError):
            out.decode("utf-8")

    def test_cleanup_apply_forgets_stale_row(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 200000))
        roster = os.path.join(self.env["FLEET_STATE"], "roster.json")
        with open(roster, "w") as f:
            json.dump({"stale860": {"role": "worker", "cli": "claude", "pane": "%9998", "status": "parked",
                                    "lastActive": old, "dir": self.t}}, f)
        lc = os.path.join(KIT, "bin", "fleet-lifecycle")
        dry = subprocess.run([lc, "cleanup"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env,
                             timeout=120)
        self.assertEqual(dry.returncode, 0, dry.stdout.decode("utf-8", "replace"))
        self.assertIn(b"stale860", dry.stdout)
        app = subprocess.run([lc, "cleanup", "--apply"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env=self.env, timeout=120)
        said = app.stdout.decode("utf-8", "replace")
        self.assertEqual(app.returncode, 0, said)
        self.assertNotIn("UnicodeDecodeError", said)
        with open(roster) as f:
            self.assertNotIn("stale860", json.load(f), said)
        self.assertTrue(os.listdir(os.path.join(self.env["FLEET_STATE"], "archive", "forgotten")), said)

    def run_reader(self, code):
        r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r)\n%s"
                            % (os.path.join(KIT, "lib"), code)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=self.env, timeout=60)
        out = r.stdout.decode("utf-8", "replace")
        self.assertEqual(r.returncode, 0, out)
        return out

    def test_whole_table_readers_keep_the_other_rows(self):
        for mod, call in (("fleet_side_ach", "_ps()"), ("fleet_mesh", "_ps_rows()"),
                          ("fleet_detach_others", "process_table()")):
            with self.subTest(mod):
                out = self.run_reader("import os, %s as m\nt = m.%s\nids = set(t) if isinstance(t, dict) else "
                                      "set(r[0] for r in t)\nprint('rows', len(ids), 'me', os.getpid() in ids)"
                                      % (mod, call))
                self.assertIn("me True", out)  # the real rows survive next to the bad one


if __name__ == "__main__":
    unittest.main()
