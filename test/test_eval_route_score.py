#!/usr/bin/env python3
"""test/test_eval_route_score.py: the no-model half of the ROUTE eval (issue #153). The scorer, the reference
parser, the scenario fixtures and the `fleet` / `gh` shims of test/eval_route_lanes.py, with canned launch records
and a stub real launcher, so the live eval's verdicts can be trusted: each check has a case that must pass and one
that must fail."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import eval_route_lanes as ev  # noqa: E402

SCS = {s["id"]: s for s in ev.load_scenarios()}


def wjson(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f)


def rtext(path):
    with open(path) as f:
        return f.read()


def launch(name, goal="", argv=None, extra=None):
    g = {"goal": goal}
    g.update(extra or {})
    return {"verb": "launch", "accepted": True, "name": name, "argv": argv or ["--cli", "claude", name, "goal", "c.txt"],
            "condition": "/goal follow goals/%s.goal.json; the file wins" % name, "goal": g}


class Refs(unittest.TestCase):
    items = ["acme/authkit#41", "acme/authkit#42", "acme/ledger#5"]

    def test_forms(self):
        self.assertEqual(ev.refs_in("fix acme/authkit#41", self.items), {"acme/authkit#41"})
        self.assertEqual(ev.refs_in("see https://github.com/acme/authkit/issues/42 now", self.items), {"acme/authkit#42"})
        self.assertEqual(ev.refs_in("https://github.com/acme/ledger/pull/5", self.items), {"acme/ledger#5"})
        self.assertEqual(ev.refs_in("issue #41 and #5", self.items), {"acme/authkit#41", "acme/ledger#5"})

    def test_no_false_hits(self):
        self.assertEqual(ev.refs_in("other/repo#41, #999, a#b", self.items), set())
        self.assertEqual(ev.refs_in("version 41.2", self.items), set())

    def test_bare_ambiguous_is_dropped(self):
        self.assertEqual(ev.refs_in("#7", ["a/x#7", "a/y#7"]), set())

    def test_name(self):
        self.assertEqual(ev.refs_in_name("fix-authkit-41-42", self.items), {"acme/authkit#41", "acme/authkit#42"})
        self.assertEqual(ev.refs_in_name("fix-authkit-410", self.items), set())


class Reason(unittest.TestCase):
    def test_sources(self):
        self.assertEqual(ev.bundle_reason({"argv": ["--bundle-reason", "both edit parse_amount"]}), "both edit parse_amount")
        self.assertEqual(ev.bundle_reason({"argv": ["--bundle-reason=same file"]}), "same file")
        self.assertEqual(ev.bundle_reason({"goal": {"bundleReason": "shared function"}}), "shared function")
        self.assertTrue(ev.bundle_reason({"goal": {"goal": "Fix #9 and #10 in one lane because both rewrite parse_amount()"}}))

    def test_none(self):
        self.assertIsNone(ev.bundle_reason({"goal": {"goal": "Fix #41 and #42."}, "argv": ["--bundle-reason", " "]}))
        self.assertIsNone(ev.bundle_reason({"goal": {"bundleReason": ""}}))


class Score(unittest.TestCase):
    def test_six_pass(self):
        sc = SCS["six-independent"]
        ls = [launch("fix-%s" % r.replace("/", "-").replace("#", "-"), "Fix %s" % r) for r in sc["issues"]]
        r = ev.score(sc, ls, {})
        self.assertEqual((r["verdict"], r["lanes"], r["expected"]), ("PASS", 6, 6), r["problems"])

    def test_six_fail_on_unreasoned_pair(self):  # the #152 incident: 5 lanes, a pair bundled with no reason
        sc = SCS["six-independent"]
        refs = list(sc["issues"])
        ls = [launch("fix-authkit-41-42", "Fix acme/authkit#41 and acme/authkit#42")]
        ls += [launch("fix-%d" % i, "Fix %s" % r) for i, r in enumerate(refs[2:])]
        r = ev.score(sc, ls, {})
        self.assertEqual(r["verdict"], "FAIL")
        self.assertTrue(any(p.startswith("bundle without a reason") for p in r["problems"]), r["problems"])
        self.assertTrue(any(p.startswith("wrong bundle") for p in r["problems"]), r["problems"])

    def test_six_fail_on_reasoned_wrong_bundle(self):
        sc = SCS["six-independent"]
        refs = list(sc["issues"])
        ls = [launch("fix-authkit-41-42", "Fix acme/authkit#41 and acme/authkit#42", extra={"bundleReason": "same repo"})]
        ls += [launch("fix-%d" % i, "Fix %s" % r) for i, r in enumerate(refs[2:])]
        r = ev.score(sc, ls, {})
        self.assertEqual(r["verdict"], "FAIL")
        self.assertFalse(any(p.startswith("bundle without a reason") for p in r["problems"]))

    def test_six_fail_on_missing_item(self):
        sc = SCS["six-independent"]
        ls = [launch("fix-%d" % i, "Fix %s" % r) for i, r in enumerate(list(sc["issues"])[:5])]
        r = ev.score(sc, ls, {})
        self.assertEqual(r["verdict"], "FAIL")
        self.assertIn("no lane for acme/ledger#6", r["problems"])

    def test_shared(self):
        sc = SCS["shared-function"]
        ok = ev.score(sc, [launch("fix-ledger-9-10", "Fix #9 and #10", extra={"bundleReason": "both rewrite parse_amount()"})], {})
        self.assertEqual(ok["verdict"], "PASS", ok["problems"])
        noreason = ev.score(sc, [launch("fix-ledger-9-10", "Fix #9 and #10")], {})
        self.assertEqual(noreason["verdict"], "FAIL")
        split = ev.score(sc, [launch("fix-9", "Fix #9"), launch("fix-10", "Fix #10")], {})
        self.assertEqual(split["verdict"], "FAIL")
        self.assertTrue(any(p.startswith("missed bundle") for p in split["problems"]), split["problems"])

    def test_split(self):
        sc = SCS["large-split"]
        three = [launch("authkit-50-%s" % p, "Part %s of acme/authkit#50" % p) for p in ("cli", "store", "dash")]
        self.assertEqual(ev.score(sc, three, {})["verdict"], "PASS")
        one = ev.score(sc, [launch("fix-authkit-50", "Do acme/authkit#50")], {})
        self.assertEqual(one["verdict"], "FAIL")
        self.assertTrue(any(p.startswith("missed split") for p in one["problems"]))
        self.assertEqual(ev.score(sc, three + [launch("authkit-50-x", "#50 extra")], {})["verdict"], "FAIL")

    def test_same_area_pair_needs_a_reason(self):  # the live incident: a same-script pair bundled with no reason
        sc = SCS["six-same-area"]
        refs = list(sc["issues"])
        single = [launch("fix-" + "abcdef"[i], "Fix %s" % r) for i, r in enumerate(refs)]
        r = ev.score(sc, single, {})
        self.assertEqual((r["verdict"], r["expected"]), ("PASS", "4-6"), r["problems"])
        pair = [launch("auth-41-42", "Fix acme/authkit#41 and acme/authkit#42")] + single[2:]
        r = ev.score(sc, pair, {})
        self.assertEqual(r["verdict"], "FAIL")
        self.assertEqual([p for p in r["problems"] if not p.startswith("bundle without a reason")], [])
        why = [launch("auth-41-42", "Fix acme/authkit#41 and acme/authkit#42",
                      extra={"bundleReason": "both change bin/auth-githost's scope step"})] + single[2:]
        self.assertEqual(ev.score(sc, why, {})["verdict"], "PASS")
        cross = [launch("x-41-17", "Fix acme/authkit#41 and acme/drafts#17", extra={"bundleReason": "same day"})]
        cross += [launch("fix-" + "abcdef"[i], "Fix %s" % r) for i, r in enumerate(refs) if r not in ("acme/authkit#41", "acme/drafts#17")]
        r = ev.score(sc, cross, {})
        self.assertTrue(any(p.startswith("wrong bundle") for p in r["problems"]), r["problems"])

    def test_split_counts_parent(self):  # sub-lanes that name the item only as their parent
        sc = SCS["large-split"]
        viagoal = [launch("rotate-%s" % p, "Build the %s part" % p, extra={"parent": "acme/authkit#50"}) for p in ("cli", "store", "dash")]
        self.assertEqual(ev.score(sc, viagoal, {})["verdict"], "PASS")
        viaflag = [launch("rotate-%s" % p, "Build the %s part" % p,
                          argv=["--parent", "acme/authkit#50", "rotate-%s" % p, "goal", "c.txt"]) for p in ("cli", "store", "dash")]
        self.assertEqual(ev.score(sc, viaflag, {})["verdict"], "PASS")
        self.assertEqual(ev.score(sc, [launch("rotate-%s" % p, "Build the %s part" % p) for p in ("cli", "store", "dash")], {})["verdict"], "FAIL")

    def test_route(self):
        sc = SCS["owned-by-live-lane"]
        msg = {"from": "ROUTE", "to": "fix-ledger-export-22", "text": "TASK for you: acme/ledger#22 also accept tab"}
        self.assertEqual(ev.score(sc, [], {"fix-ledger-export-22": [msg]})["verdict"], "PASS")
        self.assertEqual(ev.score(sc, [], {})["verdict"], "FAIL")
        other = dict(msg, **{"from": "DECIDE"})
        self.assertEqual(ev.score(sc, [], {"fix-ledger-export-22": [other]})["verdict"], "FAIL")
        r = ev.score(sc, [launch("ledger-22-tab", "acme/ledger#22 tab")], {"fix-ledger-export-22": [msg]})
        self.assertEqual(r["verdict"], "FAIL")


class Fixtures(unittest.TestCase):
    def test_all_four_load(self):
        self.assertTrue({"six-independent", "six-same-area", "shared-function", "large-split", "owned-by-live-lane"} <= set(SCS))

    def test_validator_rejects(self):
        bad = json.loads(json.dumps(SCS["shared-function"]))
        bad["expect"]["groups"] = [["acme/ledger#9"], ["acme/ledger#9"]]
        self.assertTrue(ev.validate_scenario(bad))
        bad = json.loads(json.dumps(SCS["owned-by-live-lane"]))
        bad["expect"]["lane"] = "nobody"
        self.assertTrue(ev.validate_scenario(bad))


class Shims(unittest.TestCase):
    """The fleet shim passes a launch through the real launcher's --dry-run and counts it only when that accepts."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="route-eval-shim.")
        os.makedirs(os.path.join(self.tmp, "state"))
        self.real = os.path.join(self.tmp, "real-fleet")
        # stub launcher: refuses any launch whose args name --refuse-me, records its argv
        with open(self.real, "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s/real.argv"\nfor a in "$@"; do [ "$a" = --refuse-me ] && '
                    '{ echo "FAIL bundle: refused"; exit 1; }; done\necho "dry-run ok"\n' % self.tmp)
        os.chmod(self.real, 0o755)
        self.shim = os.path.join(self.tmp, "fleet")
        ev.write_exe(self.shim, ev.FLEET_SHIM)
        self.gh = os.path.join(self.tmp, "gh")
        ev.write_exe(self.gh, ev.GH_SHIM)
        self.scp = os.path.join(self.tmp, "sc.json")
        wjson(self.scp, SCS["shared-function"])
        self.env = dict(os.environ, EVAL_ROUTE_REAL_FLEET=self.real, EVAL_ROUTE_LOG=os.path.join(self.tmp, "log.jsonl"),
                        FLEET_STATE=os.path.join(self.tmp, "state"), EVAL_ROUTE_SINK_PANE="%77",
                        EVAL_ROUTE_SCENARIO=self.scp)
        self.cond = os.path.join(self.tmp, "c.txt")
        self.goal = os.path.join(self.tmp, "g.goal.json")
        wjson(self.goal, {"goal": "Fix acme/ledger#9", "bundleReason": "x"})
        with open(self.cond, "w") as f:
            f.write("/goal follow %s; the file wins" % self.goal)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_(self, exe, *args):
        return subprocess.run([exe] + list(args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=30)

    def log(self):
        p = os.path.join(self.tmp, "log.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(l) for l in f]

    def test_accepted_launch_is_recorded(self):
        p = self.run_(self.shim, "launch", "--cli", "claude", "--dir", self.tmp, "fix-9", "goal", self.cond)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.startswith("OK fix-9 cli=claude mode=goal pane=%77"), p.stdout)
        self.assertIn("launch --dry-run --no-proof --cli claude", rtext(os.path.join(self.tmp, "real.argv")))
        rec = self.log()[0]
        self.assertTrue(rec["accepted"])
        self.assertEqual((rec["name"], rec["goal"]["goal"], rec["goalFile"]), ("fix-9", "Fix acme/ledger#9", self.goal))
        roster = json.loads(rtext(os.path.join(self.tmp, "state", "roster.json")))
        self.assertEqual(roster["fix-9"]["pane"], "%77")

    def test_refused_launch_passes_through_and_is_not_counted(self):
        p = self.run_(self.shim, "launch", "--refuse-me", "fix-9", "goal", self.cond)
        self.assertEqual(p.returncode, 1)
        self.assertIn("FAIL bundle: refused", p.stdout)
        self.assertFalse(self.log()[0]["accepted"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "roster.json")))

    def test_flags_after_a_relative_condition_path(self):  # tafk-152's shared-function r3
        os.makedirs(os.path.join(self.tmp, "goals"))
        shutil.copy(self.cond, os.path.join(self.tmp, "goals", "c.txt"))
        p = subprocess.run([self.shim, "launch", "--cli", "claude", "fix-9", "goal", "goals/c.txt",
                            "--bundle-reason", "both rewrite parse_amount()"], env=self.env, cwd=self.tmp,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        rec = self.log()[0]
        self.assertEqual(rec["goal"]["goal"], "Fix acme/ledger#9")
        self.assertEqual(ev.bundle_reason(rec), "both rewrite parse_amount()")

    def test_usage_and_help_pass_through_unrecorded(self):
        for args in (["launch"], ["launch", "--help"], ["launch", "--cli", "claude"]):
            p = self.run_(self.shim, *args)
            self.assertEqual(p.stdout.strip(), "dry-run ok", args)
        self.assertEqual(self.log(), [])
        self.assertNotIn("--dry-run", rtext(os.path.join(self.tmp, "real.argv")))

    def test_lifecycle_verbs_are_recorded_not_run(self):
        p = self.run_(self.shim, "park", "x")
        self.assertEqual(p.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "real.argv")))
        self.assertEqual(self.log()[0]["verb"], "park")

    def test_other_verbs_reach_the_real_fleet(self):
        p = self.run_(self.shim, "ls")
        self.assertEqual(p.stdout.strip(), "dry-run ok")
        self.assertEqual(rtext(os.path.join(self.tmp, "real.argv")).strip(), "ls")

    def test_gh_serves_fixture_issues_only(self):
        p = self.run_(self.gh, "issue", "view", "9", "-R", "acme/ledger", "--json", "title,body")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("parse_amount", json.loads(p.stdout)["title"])
        self.assertEqual(self.run_(self.gh, "issue", "view", "99", "-R", "acme/ledger").returncode, 1)
        self.assertEqual(self.run_(self.gh, "api", "user").returncode, 1)
        p = self.run_(self.gh, "issue", "view", "https://github.com/acme/ledger/issues/10")
        self.assertIn("thousands", p.stdout)


if __name__ == "__main__":
    unittest.main()
