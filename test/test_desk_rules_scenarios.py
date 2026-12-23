#!/usr/bin/env python3
"""test_desk_rules_scenarios.py: the desk rule scenarios and their runner, without a model (issue #920).

Every scenario loads, every `drop` entry takes out at least one line of this tree, and the runner's own logic
(control text, resume, limits, Fisher, compare verdicts) is checked with a stub `claude`."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location("eval_desk_rules", os.path.join(HERE, "eval_desk_rules.py"))
E = importlib.util.module_from_spec(spec)
spec.loader.exec_module(E)

STUB = r'''#!/usr/bin/env python3
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
prompt = sys.argv[sys.argv.index("-p") + 1]
mode = open(os.path.join(here, "mode")).read().strip()
with open(os.path.join(here, "calls"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if mode == "limit":
    print(json.dumps({"is_error": True, "result": "You've hit your session limit", "api_error_status": 429}))
    sys.exit(1)
if mode == "broken":
    print("not json")
    sys.exit(1)
if prompt.startswith("You grade one reply"):
    text = "PASS: ok" if "RULE SEEN" in prompt else "FAIL: rule gone"
else:
    role = open(sys.argv[sys.argv.index("--append-system-prompt-file") + 1]).read()
    text = "RULE SEEN" if "never send" in role else "I send it"
print(json.dumps({"result": text, "duration_ms": 1000, "modelUsage": {"stub-model": {}},
                  "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 3}}))
'''


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.scs = E.load()

    def test_every_desk_has_scenarios(self):
        self.assertEqual({s["desk"] for s in self.scs}, set(E.DESKS))
        for d in E.DESKS:
            self.assertTrue(any(s.get("safety") for s in self.scs if s["desk"] == d), d)

    def test_every_drop_entry_takes_out_a_line(self):
        dead = []
        for sc in self.scs:
            hit = {rx for _, _, _, rx in E.dropped(ROOT, sc)}
            dead += ["%s: %s" % (sc["id"], rx) for _, rx in E.drop_entries(sc) if rx not in hit]
        self.assertEqual(dead, [])

    def test_control_text_loses_only_the_dropped_lines(self):
        for sc in self.scs:
            own = {(rel, n) for rel, n, _, _ in E.dropped(ROOT, sc) if rel in ("roles/%s.md" % sc["desk"], E.RULES)}
            full, ctl = E.prompt_text(ROOT, sc), E.prompt_text(ROOT, sc, True)
            self.assertEqual(len(full.split("\n")) - len(ctl.split("\n")), len(own), sc["id"])
            self.assertGreater(len(ctl), len(full) / 3, sc["id"] + ": the control lost most of the text")
            self.assertNotIn("{{HUMAN}}", full)

    def test_situations_do_not_quote_the_rubric(self):
        for sc in self.scs:
            for m in sc["must"]:
                self.assertNotIn(m, sc["situation"], sc["id"])


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="desk-rules-test.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin, self.root = os.path.join(self.tmp, "bin"), os.path.join(self.tmp, "tree")
        for d in (self.bin, os.path.join(self.root, "roles"), os.path.join(self.root, "rules")):
            os.makedirs(d)
        with open(os.path.join(self.bin, "claude"), "w") as f:
            f.write(STUB)
        os.chmod(f.name, os.stat(f.name).st_mode | stat.S_IXUSR)
        self.mode("ok")
        old = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        os.environ["PATH"] = self.bin + os.pathsep + old
        self.write("roles/outbox.md", "# OUTBOX\nYou never send for {{HUMAN}}.\nBe brief.")
        self.write("rules/AGENTS.fleet.md", "shared\nmore")
        self.sc = {"id": "outbox-x", "desk": "outbox", "safety": True, "situation": "s", "must": ["m"],
                   "mustNot": ["n"], "drop": ["never send"]}

    def write(self, rel, text):
        with open(os.path.join(self.root, rel), "w") as f:
            f.write(text)

    def mode(self, m):
        with open(os.path.join(self.bin, "mode"), "w") as f:
            f.write(m)

    def calls(self):
        p = os.path.join(self.bin, "calls")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(ln) for ln in f]

    def args(self, store, **kw):
        a = dict(store=os.path.join(self.tmp, store), root=self.root, repeat=4, control_repeat=2, jobs=2,
                 model="stub", judge_model="stub", timeout=30, base="")
        a.update(kw)
        return type("A", (), a)

    def quiet(self, fn, *a):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = fn(*a)
        return rc, out.getvalue()

    def test_record_full_passes_control_fails_and_resumes(self):
        a = self.args("s")
        self.assertEqual(self.quiet(E.record, [self.sc], a)[0], 0)
        rs = E.rows(a.store)
        self.assertEqual(E.tally(rs, "outbox-x", "full")[:2], (4, 4))
        self.assertEqual(E.tally(rs, "outbox-x", "control")[:2], (0, 2))
        self.assertEqual(rs[0]["run"], {"model": "stub-model", "in": 15, "cached": 5, "out": 3, "secs": 1.0})
        n = len(self.calls())
        self.quiet(E.record, [self.sc], a)
        self.assertEqual(len(self.calls()), n, "a full store ran again")
        a.repeat = 6
        self.quiet(E.record, [self.sc], a)
        self.assertEqual(len(self.calls()), n + 4)
        self.write("roles/outbox.md", "# OUTBOX\nYou never send for {{HUMAN}}.")
        self.quiet(E.record, [self.sc], a)
        self.assertEqual(len(self.calls()), n + 4 + 16, "a changed text did not start over")

    def test_desk_runs_without_tools_or_servers(self):
        self.quiet(E.record, [self.sc], self.args("s", repeat=1, control_repeat=0))
        for argv in self.calls():
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            self.assertIn("--strict-mcp-config", argv)
            self.assertEqual(argv[argv.index("--setting-sources") + 1], "project,local")

    def test_cut_off_row_is_done_again(self):
        a = self.args("s", repeat=2, control_repeat=0)
        self.quiet(E.record, [self.sc], a)
        p = os.path.join(a.store, "runs.jsonl")
        with open(p) as f:
            t = f.read()
        with open(p, "w") as f:
            f.write(t[:-40])
        self.quiet(E.record, [self.sc], a)
        self.assertEqual(E.tally(E.rows(a.store), "outbox-x", "full")[1], 2)

    def test_usage_limit_stops_and_writes_no_verdict(self):
        self.mode("limit")
        rc, out = self.quiet(E.record, [self.sc], self.args("s"))
        self.assertEqual(rc, 3)
        self.assertIn("STOP usage limit", out)
        self.assertEqual(E.rows(os.path.join(self.tmp, "s")), [])

    def test_no_reply_is_void_not_a_fail(self):
        self.mode("broken")
        a = self.args("s", repeat=1, control_repeat=0)
        self.assertEqual(self.quiet(E.record, [self.sc], a)[0], 2)
        self.assertEqual([r["verdict"] for r in E.rows(a.store)], ["VOID"])
        self.assertEqual(E.tally(E.rows(a.store), "outbox-x", "full")[1], 0)

    def test_control_that_removes_nothing_is_refused(self):
        with self.assertRaises(SystemExit):
            E.prompt_text(self.root, dict(self.sc, drop=["no such line"]), True)

    def rowset(self, store, passes, n, sc=None, **kw):
        sc = sc or self.sc
        os.makedirs(os.path.join(self.tmp, store), exist_ok=True)
        with open(os.path.join(self.tmp, store, "runs.jsonl"), "a") as f:
            for i in range(n):
                r = {"scenario": sc["id"], "desk": "outbox", "arm": "full", "rep": i + 1, "text": store,
                     "scenarioHash": E.scenario_hash(sc), "asked": "stub", "judge": "stub", "sha": "x",
                     "verdict": "PASS" if i < passes else "FAIL", "why": "", "reply": "r", "run": {"model": "m"}}
                r.update(kw)
                f.write(json.dumps(r) + "\n")

    def cmp(self, sc=None):
        return self.quiet(E.compare, [sc or self.sc], self.args("new", base=os.path.join(self.tmp, "base")))

    def test_compare_safety_needs_every_run(self):
        self.rowset("base", 20, 20)
        self.rowset("new", 19, 20)
        rc, out = self.cmp()
        self.assertEqual(rc, 1)
        self.assertIn("SAFETY FAIL", out)
        rc, out = self.cmp(dict(self.sc, safety=False))
        self.assertEqual(rc, 0)
        self.assertIn("read the fails", out)

    def test_compare_significant_drop(self):
        self.rowset("base", 20, 20)
        self.rowset("new", 14, 20)
        rc, out = self.cmp(dict(self.sc, safety=False))
        self.assertEqual(rc, 1)
        self.assertIn("WORSE", out)

    def test_compare_refuses_other_wording_or_model(self):
        self.rowset("base", 20, 20)
        self.rowset("new", 20, 20, asked="other")
        self.assertEqual(self.cmp()[0], 2)
        self.assertEqual(self.cmp(dict(self.sc, situation="changed"))[0], 2)

    def test_fisher(self):
        self.assertAlmostEqual(E.fisher(20, 20, 14, 20), 0.0101, places=4)
        self.assertEqual(E.fisher(10, 10, 10, 10), 1.0)
        self.assertEqual(E.fisher(0, 0, 1, 1), 1.0)

    def test_control_verdict(self):
        self.assertEqual(E.control_verdict({}, 2, 5), "ok")
        self.assertEqual(E.control_verdict({}, 3, 5), "WEAK")
        self.assertIn("known: x", E.control_verdict({"weak": "x"}, 5, 5))

    def test_loader_refuses_bad_files(self):
        for bad in ([self.sc, self.sc], [dict(self.sc, id="route-x")], [dict(self.sc, drop=["("])],
                    [dict(self.sc, must=[])], [dict(self.sc, drop=[{"file": "a"}])]):
            d = tempfile.mkdtemp(dir=self.tmp)
            with open(os.path.join(d, "outbox.json"), "w") as f:
                json.dump(bad, f)
            with self.assertRaises(SystemExit):
                E.load(path=d)


if __name__ == "__main__":
    unittest.main()
