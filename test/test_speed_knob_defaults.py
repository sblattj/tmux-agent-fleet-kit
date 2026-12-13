#!/usr/bin/env python3
"""Test-only speed knobs (issue #611): with the env unset every default is the value the code had before the knob,
and each knob is read in exactly one place in bin/ and lib/."""
import json
import os
import pathlib
import re
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

# module, constant, env name, default before the knob
PY = [
    ("fleet_account_dialog", "ANSWER_WINDOW", "FLEET_ACCOUNT_DIALOG_WINDOW", 25),
    ("fleet_account_routing", "LOCK_SECONDS", "FLEET_ACCOUNT_ROUTING_LOCK_SECONDS", 10),
    ("fleet_acp_host", "TERM_GRACE", "FLEET_ACP_TERM_GRACE", 3.0),
    ("fleet_browse", "SWEEP_INSPECT_TIMEOUT", "FLEET_BROWSE_SWEEP_INSPECT_TIMEOUT", 5),
    ("fleet_browse", "SWEEP_CLOSE_TIMEOUT", "FLEET_BROWSE_SWEEP_CLOSE_TIMEOUT", 8),
    ("fleet_decide_lessons", "LOCK_WAIT", "FLEET_DECIDE_LESSONS_LOCK_WAIT", 2),
    ("fleet_decide_lessons", "READ_LIMIT", "FLEET_DECIDE_LESSONS_READ_LIMIT", 5),
    ("fleet_outbox_living", "TICK_ADAPTER_TIMEOUT", "FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT", 15),
    ("fleet_outbox_living", "LOOK_BUDGET", "FLEET_OUTBOX_LOOK_BUDGET", 10),
    ("fleet_outbox_living", "TICK_LOCK_WAIT", "FLEET_OUTBOX_TICK_LOCK_WAIT", 5),
    ("fleet_pr_grant", "DB_BUSY_TIMEOUT", "FLEET_PR_GRANT_DB_TIMEOUT", 5),
    ("fleet_relay_agent", "BACKOFF_START", "FLEET_RELAY_AGENT_BACKOFF_START", 1.0),
    ("fleet_relay", "RETRY_MAX_DELAY_S", "FLEET_RELAY_STORAGE_RETRY_MAX_S", 300),
]
SH = [("bin/fleet-desks-restart", "FLEET_DESKS_RESTART_POLL", "3")]

PROBE = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
out = {}
for mod, const in json.loads(sys.argv[2]):
    out[mod + "." + const] = getattr(importlib.import_module(mod), const)
print(json.dumps(out))
"""


def clean_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class Defaults(unittest.TestCase):
    def probe(self, env):
        want = [[m, c] for m, c, _, _ in PY]
        r = subprocess.run([sys.executable, "-c", PROBE, str(ROOT / "lib"), json.dumps(want)], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_unset_env_keeps_every_python_default(self):
        got = self.probe(clean_env())
        for mod, const, name, default in PY:
            with self.subTest(knob=name):
                self.assertEqual(got[mod + "." + const], default)

    def test_set_env_reaches_every_python_constant(self):
        # control: the probe can see a knob change, so the unset check above can fail
        env = clean_env()
        env.update({name: "0.25" for _, _, name, _ in PY})
        got = self.probe(env)
        for mod, const, name, _ in PY:
            with self.subTest(knob=name):
                self.assertEqual(got[mod + "." + const], 0.25)

    def test_shell_knob_defaults(self):
        for path, name, default in SH:
            text = (ROOT / path).read_text()
            with self.subTest(knob=name):
                self.assertRegex(text, r"\$\{%s:-%s\}" % (re.escape(name), re.escape(default)))

    def test_each_knob_is_read_in_one_place(self):
        names = [n for _, _, n, _ in PY] + [n for _, n, _ in SH]
        files = [p for d in ("bin", "lib") for p in (ROOT / d).iterdir() if p.is_file()]
        for name in names:
            # a read: os.environ[...] / .get(...), mesh._env_float(...) or ${NAME:-...}; comments and pass-through lists are not
            read = re.compile(r'environ(\[|\.get\()"%s"|_env_float\("%s"|\$\{%s:-' % (name, name, name))
            # one place = one statement in one file: the `environ[X] if environ.get(X)` form reads it twice in one expression
            reads = [str(p.relative_to(ROOT)) for p in files if read.search(p.read_text(errors="replace"))]
            with self.subTest(knob=name):
                self.assertEqual(len(reads), 1, reads)


if __name__ == "__main__":
    unittest.main()
