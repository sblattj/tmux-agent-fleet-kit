#!/usr/bin/env python3
"""When an unsent draft needs a fresh look (issue #557, the engine): per-claim TTLs and the draft's minimum, the defaults
file and the per-draft override, backoff with a cap, events, the cheap ref check (no model call), the dry-run plan, and the
hand-off to the dispatcher.

Everything runs through bin/fleet with scratch state, FLEET_NOW for the clock, a fake ref checker (a script that prints
the file named after the ref, or fails when it is missing) and a fake fleet_outbox_dispatch that records what it was
handed. Each claim has a control that must differ. usage: test_outbox_refresh.py [unittest args]
"""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lane_env import run_as_person  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

run_as_person()  # issue #999: bare fleet calls here play the human

FLEET = str(HERE.parent / "bin" / "fleet")
OUTBOX_PY = str(HERE.parent / "lib" / "fleet_outbox.py")
T0 = 1_800_000_000
MIN = 60
HOUR = 3600


def sleep_for(secs):
    """#638: a `sleep` command line no other process on the box has: SECS with this process's pid in its fraction
    (`sleep 30.4711`, `sleep 47.254711`). no_orphans pkills its marker box-wide, and a generic `sleep 30` there SIGTERMed
    other test files' `sh -c "sleep 30 & ..."` running in the same run_all pool."""
    return "sleep %s%s%d" % (secs, "" if "." in secs else ".", os.getpid())


def marker_pattern(marker):
    """The pgrep/pkill -f pattern for a sleep_for() marker: the whole command line, so `sleep 30.47` never matches
    `sleep 30.471` or `sh -c "sleep 30.47 & wait"`."""
    assert re.fullmatch(r"sleep [0-9.]+", marker), marker  # only what sleep_for() makes: a dot is the one ERE metachar
    return "^" + marker.replace(".", "\\.") + "$"


# Prints refs/<number or ref>, or exits 3 when there is none: a fingerprint that moves when the file changes.
CHECKER = '#!/bin/sh\necho "$1" >> "$FIXTURE/checked"\ncat "$FIXTURE/refs/$1" 2>/dev/null || exit 3\n'

# Loaded before bin/fleet's python: dispatch() is a fake that writes down each call. When lib/ has the real
# fleet_outbox_dispatch (the other half of #557), only its dispatch() is swapped, so the rest of it (verbs, hooks) stays.
SITE = r'''
import importlib.abc, importlib.machinery, json, os, sys, types

def dispatch(rows):
    with open(os.path.join(os.environ["FIXTURE"], "dispatch.jsonl"), "a") as f:
        f.write(json.dumps(rows) + "\n")
    if os.path.exists(os.path.join(os.environ["FIXTURE"], "dispatch-fails")):
        raise RuntimeError("down")
    busy = os.path.exists(os.path.join(os.environ["FIXTURE"], "dispatch-busy"))
    fault = os.path.exists(os.path.join(os.environ["FIXTURE"], "dispatch-row-fails"))
    return [{"id": r["id"], "to": r.get("owners") or [], "via": "owner", "stale": False,
             "skipped": "being sent; offer it again at the next check" if busy else "failed: boom" if fault else None}
            for r in rows]

class Swap(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name != "fleet_outbox_dispatch":
            return None
        real = importlib.machinery.PathFinder.find_spec(name, path)
        if real:
            inner = real.loader
            class Wrap(importlib.abc.Loader):
                def create_module(self, spec):
                    return inner.create_module(spec)
                def exec_module(self, module):
                    inner.exec_module(module)
                    module.dispatch = dispatch
            real.loader = Wrap()
            return real
        return importlib.machinery.ModuleSpec(name, self)
    def create_module(self, spec):
        return None
    def exec_module(self, module):  # no dispatcher in lib/: a stand-in with the agreed names
        if os.path.exists(os.path.join(os.environ["FIXTURE"], "dispatch-broken")):
            raise ModuleNotFoundError("No module named 'yaml'", name="yaml")  # its own import fails
        module.dispatch = dispatch
        module.bind = lambda names: None
        module.add_parsers = lambda sp: {}
        module.rechecked = lambda *a, **k: None

sys.meta_path.insert(0, Swap())
'''


class Refresh(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="outbox-refresh-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state"
        self.odir = self.state / "outbox"
        self.odir.mkdir(parents=True)
        (self.root / "refs").mkdir()
        (self.root / "site").mkdir()
        (self.root / "site" / "sitecustomize.py").write_text(SITE)
        checker = self.root / "checker.sh"
        checker.write_text(CHECKER)
        checker.chmod(0o755)
        self.checker = str(checker)
        self.env = no_host_tick({k: v for k, v in os.environ.items() if k not in (
            "FLEET_ROLE", "FLEET_NAME", "FLEET_BIN", "FLEET_NOW", "FLEET_DECIDE", "FLEET_ROUTE", "TMUX", "TMUX_PANE",
            "PYTHONPATH")}, str(self.root))
        (self.root / "tmux").mkdir()
        self.env.update(FLEET_STATE=str(self.state), FLEET_OUTBOX_CONFIG=str(self.root / "none.json"),
                        FIXTURE=str(self.root), PYTHONPATH=str(self.root / "site"), PYTHONDONTWRITEBYTECODE="1",
                        TMUX_TMPDIR=str(self.root / "tmux"), FLEET_TMUX_SOCKET="outbox-refresh-%d" % os.getpid(),
                        FLEET_NAME="lane-a")
        self.defaults()

    # ---- helpers

    def defaults(self, **extra):
        cfg = {"checkers": {k: [self.checker, "{number}"] for k in ("pr-head", "pr-ci", "pr-threads", "pr-state")}}
        cfg["checkers"]["ticket"] = [self.checker, "{ref}"]
        cfg.update(extra)
        (self.odir / "refresh-defaults.json").write_text(json.dumps(cfg))

    def fleet(self, *args, at=T0, rc=0, text=None):
        p = subprocess.run([FLEET, "outbox", *args], env=dict(self.env, FLEET_NOW=str(at)), input=text,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        if rc is not None:
            self.assertEqual(p.returncode, rc, "%s: %s" % (args, p.stdout))
        return p.stdout

    def add(self, mid, text="The report is done.\n", chat=None, at=T0):
        return self.fleet("add", mid, "--chat", chat or "chat-" + mid, "--text-file", "-", text=text, at=at)

    def claims(self, mid, claims, at=T0, rc=0):
        return self.fleet("refresh", "claims", mid, "--file", "-", text=json.dumps(claims), at=at, rc=rc)

    def ref(self, name, value):
        (self.root / "refs" / name).write_text(value)

    def gone(self, name):
        (self.root / "refs" / name).unlink()

    def plan(self, at=T0):
        return {r["id"]: r for r in json.loads(self.fleet("refresh", "plan", "--json", at=at))["drafts"]}

    def check(self, *ids, at=T0, force=False):
        return json.loads(self.fleet("refresh", "check", "--json", *(["--force"] if force else []), *ids, at=at))

    def dispatched(self):
        path = self.root / "dispatch.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def checked(self):
        path = self.root / "checked"
        return path.read_text().split() if path.exists() else []

    def pr(self, n=12, kind="pr-head", cid="c1"):
        return {"id": cid, "text": "PR %d is green" % n, "cites": [{"kind": kind, "ref": "o/r#%d" % n}]}

    # ---- TTL

    def test_draft_ttl_is_the_shortest_claim_ttl_and_fixed_facts_have_none(self):
        self.ref("12", "sha1 OPEN")
        self.ref("ABC-1", "In progress")
        for mid in ("both", "ticket", "fixed", "bare"):
            self.add(mid)
        self.claims("both", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}, self.pr()])
        self.claims("ticket", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}])
        self.claims("fixed", [{"id": "f", "text": "x", "cites": [{"kind": "commit", "ref": "o/r@abcdef1"},
                                                                {"kind": "pr-merged", "ref": "o/r#9"}]}])
        self.claims("bare", [{"id": "n", "text": "nobody cited anything"},
                             {"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}])
        p = self.plan()
        self.assertEqual((p["both"]["ttl"], p["both"]["claim"], p["both"]["cite"]["kind"]), (30 * MIN, "c1", "pr-head"))
        self.assertEqual(p["ticket"]["ttl"], 4 * HOUR)  # control: without the PR claim the ticket's TTL counts
        self.assertEqual((p["fixed"]["ttl"], p["fixed"]["nextAt"]), (None, None))
        self.assertIn("never", p["fixed"]["next"])
        self.assertEqual((p["bare"]["ttl"], p["bare"]["claim"]), (30 * MIN, "n"))  # no source: the shortest TTL
        self.assertEqual(p["both"]["nextAt"], T0 + 30 * MIN)

    def test_the_defaults_file_and_the_per_draft_override_change_the_ttl(self):
        self.ref("12", "sha1")
        self.add("d1"), self.add("d2")
        self.claims("d1", [self.pr()]), self.claims("d2", [self.pr()])
        self.assertEqual(self.plan()["d1"]["ttl"], 30 * MIN)
        self.defaults(ttl={"pr-head": 45 * MIN}, unsourced=10 * MIN)
        p = self.plan()
        self.assertEqual((p["d1"]["ttl"], p["d2"]["ttl"]), (45 * MIN, 45 * MIN))
        self.fleet("refresh", "override", "d1", "--ttl", str(5 * MIN))
        p = self.plan()
        self.assertEqual((p["d1"]["ttl"], p["d2"]["ttl"]), (5 * MIN, 45 * MIN))  # d2 is the control
        self.fleet("refresh", "override", "d1", "--clear")
        self.assertEqual(self.plan()["d1"]["ttl"], 45 * MIN)
        (self.odir / "refresh-defaults.json").write_text('{"ttl": {"pr-hed": 1}}')
        out = self.fleet("refresh", "plan")
        self.assertIn("defaults ignored", out)  # a typo is named, and the built-in defaults go on
        self.assertIn("unknown kind 'pr-hed'", out)

    def test_the_shipped_example_defaults_load_with_their_comments(self):
        example = json.loads((HERE.parent / "docs" / "outbox-refresh.example.json").read_text())
        example["checkers"]["ticket"] = [self.checker, "{ref}"]  # the example's tracker CLI isn't installed here
        (self.odir / "refresh-defaults.json").write_text(json.dumps(example))
        self.ref("ABC-1", "open")
        self.add("d1")
        self.claims("d1", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}])
        out = self.fleet("refresh", "plan")
        self.assertNotIn("defaults ignored", out)
        self.assertIn("TTL 4h", out)
        (self.odir / "refresh-defaults.json").write_text('{"backoff": {"_why": "x", "cap": 3600, "cop": 1}}')
        self.assertIn("backoff takes after, factor and cap", self.fleet("refresh", "plan"))  # control: a real typo still trips

    def test_backoff_grows_after_unchanged_checks_up_to_the_cap(self):
        self.defaults(backoff={"after": 2, "factor": 2, "cap": 2 * HOUR})
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        t, seen = T0, []
        for _ in range(5):
            t = self.plan(at=t)["d1"]["nextAt"]
            self.check(at=t)
            seen.append(self.plan(at=t)["d1"]["effectiveTtl"])
        self.assertEqual(seen, [30 * MIN, 60 * MIN, 120 * MIN, 120 * MIN, 120 * MIN])
        self.ref("12", "sha2")  # a move starts over at the plain TTL
        self.check(at=t + 2 * HOUR)
        self.assertEqual(self.plan(at=t + 2 * HOUR)["d1"]["effectiveTtl"], 30 * MIN)

    # ---- the cheap check

    def test_a_moved_ref_hands_the_draft_to_dispatch_and_an_unchanged_one_does_not(self):
        self.ref("12", "sha1 OPEN")
        self.add("d1"), self.add("d2")
        self.claims("d1", [self.pr(12)]), self.claims("d2", [self.pr(13)])
        self.ref("13", "sha9 OPEN")
        self.check(at=T0 + 31 * MIN)
        self.assertEqual([r for call in self.dispatched() for r in call], [])
        self.assertEqual(self.dispatched()[-1], [])  # every pass calls dispatch, also with nothing to hand over
        self.ref("12", "sha2 OPEN")
        out = self.check(at=T0 + 62 * MIN)
        rows = self.dispatched()[-1]
        self.assertEqual([r["id"] for r in rows], ["d1"])  # d2's ref didn't move: the control
        moved = rows[0]["moved"][0]
        self.assertEqual((moved["claim"], moved["kind"], moved["ref"], moved["reason"]), ("c1", "pr-head", "o/r#12", "moved"))
        self.assertNotEqual(moved["was"], moved["now"])
        self.assertEqual((rows[0]["owner"], rows[0]["state"]), ("lane-a", "drafted"))
        self.assertEqual(out["dispatched"][0]["id"], "d1")
        self.check(at=T0 + 63 * MIN, force=True)
        self.assertEqual(self.dispatched()[-1], [])  # the move was handed over once

    def test_a_ref_that_cannot_be_checked_is_unknown_never_moved_never_unchanged(self):
        self.defaults(backoff={"after": 1, "factor": 2, "cap": 8 * HOUR})
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.gone("12")  # gh signed out, or the PR is gone: the checker fails
        self.check(at=T0 + 31 * MIN)
        p = self.plan(at=T0 + 31 * MIN)["d1"]
        self.assertEqual((p["unchanged"], p["effectiveTtl"]), (0, 30 * MIN))
        self.assertTrue(any("unknown" in w for w in p["why"]))
        self.assertEqual([r for call in self.dispatched() for r in call], [])
        self.ref("12", "sha1")  # control: the same ref, readable again, counts as unchanged and backs off
        self.check(at=T0 + 62 * MIN)
        p = self.plan(at=T0 + 62 * MIN)["d1"]
        self.assertEqual((p["unchanged"], p["effectiveTtl"]), (1, 60 * MIN))

    def test_external_refs_wait_for_the_timer_and_local_refs_are_read_every_pass(self):
        self.ref("12", "sha1")
        self.add("dep")
        self.add("d1")
        self.claims("d1", [self.pr(), {"id": "c2", "text": "after dep", "cites": [{"kind": "draft", "ref": "dep"}]}])
        before = len(self.checked())
        self.check(at=T0 + 5 * MIN)
        self.assertEqual(len(self.checked()), before)  # no gh call before the TTL
        self.fleet("drop", "dep", "--reason", "not needed", at=T0 + 6 * MIN)
        self.check(at=T0 + 7 * MIN)
        rows = self.dispatched()[-1]
        self.assertEqual([(r["id"], r["moved"][0]["kind"], r["moved"][0]["ref"]) for r in rows], [("d1", "draft", "dep")])
        self.assertEqual(len(self.checked()), before)  # the drop was seen with no checker run and no timer

    def test_an_answered_decide_call_is_seen_on_the_next_pass(self):
        decisions = self.state / "decisions.jsonl"
        decisions.write_text(json.dumps({"id": "Q41", "status": "open", "question": "ship it?"}) + "\n")
        self.add("d1"), self.add("d2")
        self.claims("d1", [{"id": "q", "text": "Q41 is open", "cites": [{"kind": "decision", "ref": "Q41"}]}])
        self.claims("d2", [{"id": "q", "text": "Q42", "cites": [{"kind": "decision", "ref": "Q42"}]}])
        self.check(at=T0 + MIN)
        self.assertEqual(self.dispatched()[-1], [])
        decisions.write_text(json.dumps({"id": "Q41", "status": "answered", "question": "ship it?", "answer": "a"}) + "\n")
        self.check(at=T0 + 2 * MIN)
        self.assertEqual([(r["id"], r["moved"][0]["ref"]) for r in self.dispatched()[-1]], [("d1", "Q41")])

    # ---- events

    def test_an_event_checks_the_citing_drafts_at_once_and_no_others(self):
        self.ref("12", "sha1"), self.ref("13", "sha1")
        self.add("d1"), self.add("d2")
        self.claims("d1", [self.pr(12)]), self.claims("d2", [self.pr(13)])
        self.ref("12", "sha2"), self.ref("13", "sha2")
        out = json.loads(self.fleet("refresh", "event", "pr-push", "o/r#12", "--json", at=T0 + MIN))
        self.assertEqual(out["drafts"], ["d1"])
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # d2 moved too, but no event and no timer yet
        out = self.fleet("refresh", "event", "pr-merge", "o/r#99", at=T0 + 2 * MIN)
        self.assertIn("no draft cites it", out)

    def test_an_event_on_a_ref_nobody_can_check_is_the_news_itself(self):
        self.add("d1")
        self.claims("d1", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "XYZ-9"}]}])  # no refs/XYZ-9
        self.check(at=T0 + 5 * HOUR)
        self.assertEqual(self.dispatched()[-1], [])  # unknown on the timer: not a move
        self.fleet("refresh", "event", "ticket", "XYZ-9", at=T0 + 5 * HOUR + MIN)
        rows = self.dispatched()[-1]
        self.assertEqual([(r["id"], r["moved"][0]["reason"]) for r in rows], [("d1", "event")])

    def test_a_claim_with_no_source_asks_for_a_recheck_when_its_ttl_runs_out_and_backs_off(self):
        self.defaults(backoff={"after": 1, "factor": 2, "cap": 4 * HOUR})
        self.add("d1")
        self.claims("d1", [{"id": "n", "text": "the team agreed"}])
        self.check(at=T0 + 10 * MIN)
        self.assertEqual(self.dispatched()[-1], [])
        self.check(at=T0 + 31 * MIN)
        self.assertEqual([(r["id"], r["moved"][0]["reason"]) for r in self.dispatched()[-1]], [("d1", "expired-no-source")])
        self.assertEqual(self.plan(at=T0 + 31 * MIN)["d1"]["effectiveTtl"], 60 * MIN)  # it backs off, it doesn't nag

    # ---- the tick, the full re-check, finished drafts

    def test_the_outbox_tick_runs_the_check(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        out = self.fleet("tick", at=T0 + 10 * MIN)
        self.assertNotIn("REFRESH d1", out)  # control: before the TTL nothing is checked
        out = self.fleet("tick", at=T0 + 31 * MIN)
        self.assertIn("REFRESH d1 needs a full re-check", out)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])

    def test_the_owners_recheck_restarts_the_timer_and_new_text_restarts_the_backoff(self):
        self.defaults(backoff={"after": 1, "factor": 2, "cap": 8 * HOUR})
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.check(at=T0 + 31 * MIN)
        self.check(at=T0 + 92 * MIN)
        self.assertEqual(self.plan(at=T0 + 92 * MIN)["d1"]["unchanged"], 2)
        self.fleet("recheck", "d1", at=T0 + 100 * MIN)
        self.check(at=T0 + 101 * MIN)
        p = self.plan(at=T0 + 101 * MIN)["d1"]
        self.assertEqual((p["unchanged"], p["nextAt"]), (2, T0 + 100 * MIN + 120 * MIN))  # timer from the recheck
        self.add("d1", text="New facts.\n", chat="chat-d1", at=T0 + 110 * MIN)
        self.check(at=T0 + 111 * MIN)
        p = self.plan(at=T0 + 111 * MIN)["d1"]
        self.assertEqual((p["unchanged"], p["effectiveTtl"]), (0, 30 * MIN))
        self.assertTrue(any("older text" in w for w in p["why"]))

    def test_drafts_without_claims_are_untracked_and_finished_drafts_leave(self):
        self.ref("12", "sha1")
        self.add("d1"), self.add("plain")
        self.claims("d1", [self.pr()])
        plan = json.loads(self.fleet("refresh", "plan", "--json"))
        self.assertEqual(plan["untracked"], ["plain"])
        self.fleet("drop", "d1", "--reason", "done")
        self.check(at=T0 + MIN)
        self.assertNotIn("d1", json.loads((self.odir / "refresh.json").read_text())["drafts"])
        self.claims("d1", [self.pr()], rc=1)  # a dropped draft gets no claims

    def test_a_failed_dispatch_keeps_the_row_for_the_next_pass(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        (self.root / "dispatch-fails").touch()
        out = self.check(at=T0 + 31 * MIN)
        self.assertTrue(any("dispatch failed" in n for n in out["notes"]))
        (self.root / "dispatch-fails").unlink()
        self.check(at=T0 + 32 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])
        self.check(at=T0 + 33 * MIN)
        self.assertEqual(self.dispatched()[-1], [])

    def test_bad_claims_are_refused_with_the_reason(self):
        self.add("d1")
        for claims, words in (([{"id": "c1", "cites": [{"kind": "pr-head", "ref": "not a pr"}]}], "one word"),
                              ([{"id": "c1", "cites": [{"kind": "pr-head", "ref": "notapr"}]}], "owner/repo#NUMBER"),
                              ([{"id": "c1", "cites": [{"kind": "rumor", "ref": "x"}]}], "unknown kind"),
                              ([{"id": "c1"}, {"id": "c1"}], "unique"),
                              ([], "non-empty")):
            with self.subTest(words=words):
                self.assertIn(words, self.claims("d1", claims, rc=1))
        self.assertFalse((self.odir / "refresh.json").exists())

    def test_the_plan_says_why_in_words(self):
        self.ref("12", "sha1")
        self.add("d1"), self.add("dep")
        self.claims("d1", [self.pr(), {"id": "c2", "text": "x", "cites": [{"kind": "draft", "ref": "dep"}]}])
        out = self.fleet("refresh", "plan", at=T0 + MIN)
        self.assertIn("d1 (drafted): next check", out)
        self.assertIn("TTL 30m from claim c1 cite pr-head o/r#12", out)
        self.assertIn("read every pass: draft dep", out)
        self.assertIn("dep: untracked", out)
        self.fleet("refresh", "event", "pr-push", "o/r#12", "--no-check", at=T0 + 2 * MIN)
        self.assertIn("due now: event pr-push o/r#12", self.fleet("refresh", "plan", at=T0 + 2 * MIN))


    def test_a_draft_being_sent_is_offered_again_on_the_next_pass(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        (self.root / "dispatch-busy").touch()
        self.check(at=T0 + 31 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])
        self.check(at=T0 + 32 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # dispatch recorded nothing: still queued
        (self.root / "dispatch-busy").unlink()
        self.check(at=T0 + 33 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # taken this time
        self.check(at=T0 + 34 * MIN)
        self.assertEqual(self.dispatched()[-1], [])  # control: a taken row is not offered again

    def thread(self, mid, thread, text="x\n", at=T0, join=None):
        return self.fleet("add", mid, "--chat", "Pat", "--app", "teams", "--thread", thread, *(["--join", join] if join else []),
                          "--text-file", "-", text=text, at=at)

    def test_claims_follow_a_draft_merged_into_another(self):
        self.ref("12", "sha1"), self.ref("13", "sha1")
        self.thread("d1", "t-1")
        self.claims("d1", [self.pr(12)])
        self.thread("d2", "t-2", at=T0 + MIN)
        self.claims("d2", [self.pr(13)], at=T0 + MIN)
        out = self.thread("d2", "t-1", text="y\n", at=T0 + 2 * MIN, join="d1")  # same thread now: d2 joins d1
        self.assertIn("MERGE d2 into d1", out)
        res = self.check(at=T0 + 3 * MIN)
        self.assertTrue(any("d2 merged into d1" in n for n in res["notes"]), res)
        state = json.loads((self.odir / "refresh.json").read_text())["drafts"]
        self.assertEqual((sorted(state), [c["id"] for c in state["d1"]["claims"]]), (["d1"], ["c1", "d2.c1"]))
        self.ref("13", "sha2")  # d2's PR moves: the host is the draft to re-check
        self.check(at=T0 + 40 * MIN)
        self.assertEqual([(r["id"], r["moved"][0]["ref"]) for r in self.dispatched()[-1]], [("d1", "o/r#13")])

    def test_claims_for_a_merged_away_id_sit_beside_the_hosts(self):
        self.ref("12", "sha1"), self.ref("13", "sha1")
        self.thread("d1", "t-1")
        self.thread("d2", "t-1", at=T0 + MIN, join="d1")  # joins d1 when it is added
        self.claims("d1", [self.pr(12)], at=T0 + MIN)
        self.claims("d2", [self.pr(13)], at=T0 + 2 * MIN)
        ids = [c["id"] for c in json.loads(self.fleet("refresh", "claims", "d1", "--show"))["claims"]]
        self.assertEqual(ids, ["c1", "d2.c1"])  # d1's own claim is still there
        self.claims("d2", [self.pr(13, cid="c9")], at=T0 + 3 * MIN)
        ids = [c["id"] for c in json.loads(self.fleet("refresh", "claims", "d1", "--show"))["claims"]]
        self.assertEqual(ids, ["c1", "d2.c9"])  # d2's claims are replaced, d1's kept

    def test_refs_over_the_per_pass_limit_wait_for_the_next_pass(self):
        self.defaults(maxRefs=2)
        for n in (1, 2, 3):
            self.ref(str(n), "sha1")
        self.add("d1")
        self.claims("d1", [self.pr(1, cid="a"), self.pr(2, cid="b"), self.pr(3, cid="c")])  # the baseline is forced
        for n in (1, 2, 3):
            self.ref(str(n), "sha2")
        before = len(self.checked())
        res = self.check(at=T0 + 31 * MIN)
        self.assertEqual(len(self.checked()) - before, 2)
        self.assertIn("deferred", json.dumps(res["unknown"]))
        self.assertEqual(len(self.dispatched()[-1][0]["moved"]), 2)
        res = self.check(at=T0 + 32 * MIN)  # deferred: the timer stays due, and the ref left over is read first
        self.assertEqual([x["ref"] for x in self.dispatched()[-1][0]["moved"]], ["o/r#3"])

    def test_two_claims_on_one_ref_read_it_once_and_both_move(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr(cid="a"), self.pr(cid="b")])
        self.ref("12", "sha2")
        before = len(self.checked())
        self.check(at=T0 + 31 * MIN)
        self.assertEqual(len(self.checked()) - before, 1)
        self.assertEqual([x["claim"] for x in self.dispatched()[-1][0]["moved"]], ["a", "b"])

    def test_a_checker_that_hangs_is_unknown_after_its_timeout(self):
        slow = self.root / "slow.sh"
        slow.write_text("#!/bin/sh\nsleep 20\necho late\n")
        slow.chmod(0o755)
        self.defaults(timeout=1, checkers={"pr-head": [str(slow), "{number}"]})
        self.add("d1")
        self.claims("d1", [self.pr()])
        res = self.check(at=T0 + 31 * MIN)
        self.assertEqual(res["unknown"], {"d1": {"pr-head o/r#12": "check failed or no checker"}})
        self.assertEqual(self.dispatched()[-1], [])

    def test_override_cap_and_json_file_change_only_that_draft(self):
        self.defaults(backoff={"after": 1, "factor": 4, "cap": 8 * HOUR})
        self.ref("12", "sha1")
        self.add("d1"), self.add("d2")
        self.claims("d1", [self.pr()]), self.claims("d2", [self.pr()])
        self.fleet("refresh", "override", "d1", "--cap", str(HOUR))
        f = self.root / "o.json"
        f.write_text(json.dumps({"ttl": {"pr-head": 20 * MIN}}))
        self.fleet("refresh", "override", "d2", "--json-file", str(f))
        for t in (T0 + 31 * MIN, T0 + 3 * HOUR):
            self.check(at=t, force=True)
        p = self.plan(at=T0 + 3 * HOUR)
        self.assertEqual((p["d1"]["ttl"], p["d1"]["effectiveTtl"]), (30 * MIN, HOUR))  # 30m x 4^2 capped at 1h
        self.assertEqual((p["d2"]["ttl"], p["d2"]["effectiveTtl"]), (20 * MIN, 320 * MIN))  # no cap override: 20m x 16
        f.write_text('{"ttl": {"pr-hed": 1}}')
        self.assertIn("unknown kind", self.fleet("refresh", "override", "d2", "--json-file", str(f), rc=1))

    def test_local_events_name_the_drafts_that_cite_them(self):
        decisions = self.state / "decisions.jsonl"
        decisions.write_text(json.dumps({"id": "Q41", "status": "open"}) + "\n")
        self.add("dep"), self.add("d1"), self.add("d2")
        self.claims("d1", [{"id": "q", "text": "x", "cites": [{"kind": "decision", "ref": "Q41"}]}])
        self.claims("d2", [{"id": "c", "text": "x", "cites": [{"kind": "draft", "ref": "dep"}]}])
        for kind, ref, who in (("decision-answered", "Q41", ["d1"]), ("draft-sent", "dep", ["d2"]),
                               ("draft-dropped", "dep", ["d2"]), ("draft-sent", "d1", [])):
            with self.subTest(kind=kind, ref=ref):
                out = json.loads(self.fleet("refresh", "event", kind, ref, "--json", at=T0 + MIN))
                self.assertEqual(out["drafts"], who)

    def test_spooled_pr_events_from_the_poller_mark_the_citing_drafts(self):
        self.ref("12", "sha1"), self.ref("13", "sha1")
        self.add("d1"), self.add("d2")
        self.claims("d1", [self.pr(12)]), self.claims("d2", [self.pr(13)])
        self.ref("12", "sha2"), self.ref("13", "sha2")
        (self.odir / "refresh-events.jsonl").write_text(
            json.dumps({"event": "pr-push", "ref": "o/r#12", "at": T0}) + "\nnot json\n"
            + json.dumps({"event": "rumor", "ref": "o/r#13"}) + "\n")
        res = self.check(at=T0 + MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # d2 moved too: no event, no timer yet
        self.assertTrue(any("event pr-push o/r#12: d1" in n for n in res["notes"]), res["notes"])
        self.assertEqual(sum("spooled event ignored" in n for n in res["notes"]), 2)
        self.assertFalse((self.odir / "refresh-events.jsonl").exists())  # read once
        self.check(at=T0 + 2 * MIN)
        self.assertEqual(self.dispatched()[-1], [])

    # ---- review fixes (B1, S1, B2, PJ1, M1-M4, nits)

    def script(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def no_orphans(self, marker):
        """No process left whose command line is marker, a sleep_for() line (a checker's grandchild). Matched whole
        (marker_pattern), never a substring: the cleanup pkill is box-wide (#638)."""
        pat = marker_pattern(marker)
        self.addCleanup(subprocess.run, ["pkill", "-f", pat], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(.3)
        return subprocess.run(["pgrep", "-f", pat], stdout=subprocess.PIPE, encoding="utf-8").stdout.split()

    def test_the_orphan_marker_matches_only_its_own_sleep(self):
        """#638: the cleanup pkill reaches no other process: not a foreign `sleep 30`, not a shell whose argv names
        the marker, only the sleep_for() line itself."""
        mine = sleep_for("30")
        foreign = [subprocess.Popen(["sleep", "30"]), subprocess.Popen(["sh", "-c", mine + " & wait"])]
        own = subprocess.Popen(mine.split())
        self.addCleanup(subprocess.run, ["pkill", "-f", marker_pattern(mine)])  # the sh's own child, last
        for p in foreign + [own]:
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
        seen = []
        for _ in range(50):
            seen = subprocess.run(["pgrep", "-f", marker_pattern(mine)], stdout=subprocess.PIPE,
                                  encoding="utf-8").stdout.split()
            if str(own.pid) in seen:
                break
            time.sleep(.1)
        self.assertIn(str(own.pid), seen)  # control: the marker does find its own sleep
        self.assertNotIn(str(foreign[0].pid), seen)
        self.assertNotIn(str(foreign[1].pid), seen)
        self.assertRegex(mine, r"^sleep 30\.%d$" % os.getpid())

    def start_check(self, at):
        """refresh check as fleet tick runs outbox code: python straight on lib/fleet_outbox.py, so a signal reaches it."""
        return subprocess.Popen([sys.executable, OUTBOX_PY, "refresh", "check", "--json"],
                                env=dict(self.env, FLEET_NOW=str(at)), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding="utf-8")

    def state_now(self):
        return json.loads((self.odir / "refresh.json").read_text())

    def test_a_pass_killed_part_way_keeps_the_drafts_it_already_checked(self):
        slow = self.script("hang.sh", sleep_for("30") + "\n")
        cfg = {"ttl": {"ticket": 30 * MIN}, "timeout": 1,
               "checkers": {"pr-head": [self.checker, "{number}"], "ticket": [slow, "{ref}"]}}
        self.defaults(**cfg)
        self.ref("12", "sha1")
        self.add("d1"), self.add("d2")
        self.claims("d1", [self.pr()])
        self.claims("d2", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}])
        self.ref("12", "sha2")
        self.defaults(**dict(cfg, timeout=30))
        p = self.start_check(T0 + 31 * MIN)  # d1 first (same due time, by id), then d2 hangs
        try:
            for _ in range(100):
                if self.state_now()["drafts"]["d1"]["lastCheck"] == T0 + 31 * MIN:
                    break
                time.sleep(.1)
            time.sleep(.3)
        finally:
            p.kill()  # SIGKILL: no handler, no finally
            p.communicate()
        self.no_orphans(sleep_for("30"))
        st = self.state_now()
        self.assertEqual(st["drafts"]["d1"]["lastCheck"], T0 + 31 * MIN)  # saved before d2 was read
        self.assertEqual([q["id"] for q in st["queue"]], ["d1"])
        self.assertEqual(st["drafts"]["d2"]["lastCheck"], T0)  # control: d2 never finished
        self.defaults(**dict(cfg, timeout=1))
        self.check(at=T0 + 32 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # the next pass delivers what it kept

    def test_a_pass_stops_reading_at_its_time_budget_and_kills_the_checkers_children(self):
        wrapper = self.script("wrap.sh", sleep_for("47.25") + " &\nwait\n")  # a wrapper whose real work is a child
        self.defaults(timeout=15, passSeconds=2, checkers={"pr-head": [wrapper, "{number}"]})
        self.add("d1"), self.add("d2")
        self.defaults(timeout=1, passSeconds=2, checkers={"pr-head": [self.checker, "{number}"]})
        self.claims("d1", [self.pr(12)]), self.claims("d2", [self.pr(13)])
        self.defaults(timeout=15, passSeconds=2, checkers={"pr-head": [wrapper, "{number}"]})
        began = time.monotonic()
        res = self.check(at=T0 + 31 * MIN)
        took = time.monotonic() - began
        self.assertLess(took, 10, "the pass ran %.1fs" % took)  # not 2 x 15 s
        self.assertEqual(res["unknown"], {"d1": {"pr-head o/r#12": "check failed or no checker"},
                                          "d2": {"pr-head o/r#13": "deferred: pass time used up"}})
        self.assertEqual(self.no_orphans(sleep_for("47.25")), [])  # the timed-out wrapper's child went too

    def test_a_stopped_check_ends_its_checker_and_its_children(self):
        wrapper = self.script("wrap.sh", sleep_for("47.5") + " &\nwait\n")
        self.defaults(timeout=1, checkers={"pr-head": [self.checker, "{number}"]})
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.defaults(timeout=30, checkers={"pr-head": [wrapper, "{number}"]})
        p = self.start_check(T0 + 31 * MIN)
        for _ in range(50):
            if subprocess.run(["pgrep", "-f", marker_pattern(sleep_for("47.5"))], stdout=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(.1)
        p.send_signal(signal.SIGTERM)  # what fleet tick sends a slow outbox tick
        p.communicate(timeout=10)
        self.assertEqual(p.returncode, 128 + signal.SIGTERM)
        self.assertEqual(self.no_orphans(sleep_for("47.5")), [])

    def test_spooled_events_survive_a_pass_that_is_killed(self):
        slow = self.script("hang.sh", sleep_for("30") + "\n")
        self.add("d1")
        self.claims("d1", [self.pr(99, kind="pr-state")])  # no refs/99: nobody can read it, the event is the news
        self.defaults(timeout=30, checkers={"pr-state": [slow, "{number}"]})
        (self.odir / "refresh-events.jsonl").write_text(json.dumps({"event": "pr-push", "ref": "o/r#99"}) + "\n")
        p = self.start_check(T0 + MIN)
        try:
            for _ in range(100):
                if self.state_now()["drafts"]["d1"]["events"]:
                    break
                time.sleep(.1)
            time.sleep(.3)
        finally:
            p.kill()
            p.communicate()
        self.no_orphans(sleep_for("30"))
        self.assertEqual([e["event"] for e in self.state_now()["drafts"]["d1"]["events"]], ["pr-push"])
        self.defaults()
        self.check(at=T0 + 2 * MIN)
        rows = self.dispatched()[-1]
        self.assertEqual([(r["id"], r["moved"][0]["reason"]) for r in rows], [("d1", "event")])
        self.assertEqual([x for x in os.listdir(self.odir) if x.startswith("refresh-events")], [])

    def test_a_spool_left_by_a_killed_pass_is_read_by_the_next(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        (self.odir / "refresh-events.jsonl.4242").write_text(json.dumps({"event": "pr-push", "ref": "o/r#12"}) + "\n")
        self.check(at=T0 + MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])
        self.assertFalse((self.odir / "refresh-events.jsonl.4242").exists())

    def test_a_long_spool_says_how_many_lines_it_dropped(self):
        self.add("d1")
        self.claims("d1", [self.pr()])
        line = json.dumps({"event": "pr-push", "ref": "o/r#5"}) + "\n"
        (self.odir / "refresh-events.jsonl").write_text(line * 1005)
        res = self.check(at=T0 + MIN)
        self.assertTrue(any("dropped 5 older" in n for n in res["notes"]), res["notes"])

    def test_a_claim_with_no_source_backs_off_next_to_a_ref_nobody_can_read(self):
        cfg = {"checkers": {"ticket": None}}  # no ticket command: ABC-1 is unknown on every pass
        self.defaults(**cfg)
        self.add("d1"), self.add("ctl")
        self.claims("d1", [{"id": "n", "text": "the team agreed"},
                           {"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}])
        self.claims("ctl", [{"id": "n", "text": "the team agreed"}])
        both = {}
        for t in range(T0 + 30 * MIN, T0 + 8 * HOUR + 1, 30 * MIN):
            self.check(at=t)
            for r in self.dispatched()[-1]:
                for x in r["moved"]:
                    if x["reason"] == "expired-no-source":
                        both.setdefault(r["id"], []).append(((t - T0) // MIN, x["now"]))
        self.assertEqual([m for m, _ in both["ctl"]][:4], [30, 60, 90, 150])  # control: backs off after 3
        self.assertEqual([m for m, _ in both["d1"]], [m for m, _ in both["ctl"]])  # not every 30 minutes
        self.assertLess(len(both["d1"]), 16)
        nows = [n for _, n in both["d1"]]
        self.assertEqual(len(set(nows)), len(nows))  # each expiry is new to dispatch, never "already answered"

    def test_each_event_on_an_unreadable_ref_is_new_to_dispatch(self):
        self.add("d1")
        self.claims("d1", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "XYZ-9"}]}])
        self.fleet("refresh", "event", "ticket", "XYZ-9", at=T0 + HOUR)
        first = self.dispatched()[-1][0]["moved"][0]["now"]
        self.fleet("refresh", "event", "ticket", "XYZ-9", at=T0 + 2 * HOUR)
        second = self.dispatched()[-1][0]["moved"][0]["now"]
        self.assertTrue(first.startswith("event ") and second.startswith("event "), (first, second))
        self.assertNotEqual(first, second)  # the owner answered the first: the second must not look answered
        (self.root / "dispatch-busy").touch()
        self.fleet("refresh", "event", "ticket", "XYZ-9", at=T0 + 3 * HOUR)
        self.check(at=T0 + 3 * HOUR + MIN)
        replays = [rows[0]["moved"][0]["now"] for rows in self.dispatched()[-2:]]
        self.assertEqual(replays[0], replays[1])  # control: offering the same queued row again keeps its key

    def test_setting_claims_again_after_a_move_still_reports_the_move(self):
        self.ref("12", "sha1"), self.ref("13", "sha1")
        self.add("d1"), self.add("ctl")
        self.claims("d1", [self.pr(12)]), self.claims("ctl", [self.pr(13)])
        self.ref("12", "sha2")
        self.claims("d1", [self.pr(12)], at=T0 + 5 * MIN)  # same claims again: kept cite, old baseline
        self.check(at=T0 + 6 * MIN)
        rows = self.dispatched()[-1]
        self.assertEqual([(r["id"], r["moved"][0]["was"] is not None) for r in rows], [("d1", True)])

    def test_a_row_dispatch_failed_on_stays_queued(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        (self.root / "dispatch-row-fails").touch()
        self.check(at=T0 + 31 * MIN)
        self.check(at=T0 + 32 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # failed: offered again
        (self.root / "dispatch-row-fails").unlink()
        self.check(at=T0 + 33 * MIN)
        self.check(at=T0 + 34 * MIN)
        self.assertEqual(self.dispatched()[-1], [])  # control: taken once it went through

    @unittest.skipIf((HERE.parent / "lib" / "fleet_outbox_dispatch.py").exists(),
                     "with the dispatcher in lib/, fleet_outbox imports it at the top: a broken one fails the CLI")
    def test_a_broken_dispatcher_is_a_failure_not_a_missing_one(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        (self.root / "dispatch-broken").touch()
        res = self.check(at=T0 + 31 * MIN)
        self.assertTrue(any("dispatch failed" in n for n in res["notes"]), res)
        (self.root / "dispatch-broken").unlink()
        self.check(at=T0 + 32 * MIN)
        self.assertEqual([r["id"] for r in self.dispatched()[-1]], ["d1"])  # the row waited

    def test_an_undelivered_move_is_merged_with_a_newer_one(self):
        self.ref("12", "sha1"), self.ref("13", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr(12, cid="a"), self.pr(13, cid="b")])
        self.ref("12", "sha2")
        (self.root / "dispatch-busy").touch()
        self.check(at=T0 + 31 * MIN)
        self.ref("13", "sha2"), self.ref("12", "sha3")
        self.check(at=T0 + 32 * MIN, force=True)
        row = self.dispatched()[-1][0]
        got = {x["ref"]: (x["was"], x["now"]) for x in row["moved"]}
        self.assertEqual(sorted(got), ["o/r#12", "o/r#13"])
        fp = lambda v: "sha256:" + hashlib.sha256(v.encode()).hexdigest()[:32]
        self.assertEqual(got["o/r#12"], (fp("sha1"), fp("sha3")))  # the oldest was, the newest now

    def test_a_queued_row_for_a_dropped_draft_is_let_go(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        self.ref("12", "sha2")
        (self.root / "dispatch-busy").touch()
        self.check(at=T0 + 31 * MIN)
        self.fleet("drop", "d1", "--reason", "done")
        self.check(at=T0 + 32 * MIN)
        self.assertEqual(self.dispatched()[-1], [])

    def test_a_ref_starting_with_a_dash_is_refused(self):
        self.add("d1")
        out = self.claims("d1", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "--exec=x"}]}], rc=1)
        self.assertIn("not starting with -", out)
        self.claims("d1", [{"id": "t", "text": "x", "cites": [{"kind": "ticket", "ref": "ABC-1"}]}])  # control

    def test_missing_files_and_bad_json_are_plain_errors(self):
        self.ref("12", "sha1")
        self.add("d1")
        out = self.fleet("refresh", "claims", "d1", "--file", str(self.root / "nope.json"), rc=1)
        self.assertIn("cannot read", out)
        self.assertNotIn("Traceback", out)
        self.claims("d1", [self.pr()])
        bad = self.root / "bad.json"
        bad.write_text("{nope")
        out = self.fleet("refresh", "override", "d1", "--json-file", str(bad), rc=1)
        self.assertIn("not JSON", out)
        self.assertNotIn("Traceback", out)

    def test_override_cap_survives_a_file_with_other_backoff_keys(self):
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        f = self.root / "o.json"
        f.write_text(json.dumps({"backoff": {"factor": 4}}))
        out = self.fleet("refresh", "override", "d1", "--cap", str(HOUR), "--json-file", str(f))
        self.assertIn('"backoff": {"cap": 3600, "factor": 4}', out)

    def test_a_huge_backoff_factor_stops_at_the_cap(self):
        self.defaults(backoff={"after": 1, "factor": 1e300, "cap": 8 * HOUR})
        self.ref("12", "sha1")
        self.add("d1")
        self.claims("d1", [self.pr()])
        for i in range(1, 4):
            self.check(at=T0 + i * 10 * HOUR, force=True)
        self.assertEqual(self.plan(at=T0 + 31 * HOUR)["d1"]["effectiveTtl"], 8 * HOUR)

    def test_the_plan_creates_nothing_on_a_box_with_no_claims(self):
        self.add("d1")
        self.fleet("refresh", "plan")
        self.assertFalse((self.odir / ".refresh.lock").exists())
        self.assertFalse((self.odir / "refresh.json").exists())

    def test_setting_claims_waits_at_most_four_pass_budgets_for_a_hung_checker(self):
        slow = self.script("hang.sh", sleep_for("20") + "\n")
        self.defaults(timeout=15, passSeconds=1, checkers={"pr-head": [slow, "{number}"]})
        self.add("d1")
        began = time.monotonic()
        self.claims("d1", [self.pr(12, cid="a"), self.pr(13, cid="b"), self.pr(14, cid="c")])
        took = time.monotonic() - began
        self.no_orphans(sleep_for("20"))
        self.assertLess(took, 12, "claims took %.1fs" % took)  # not 3 x 15 s

if __name__ == "__main__":
    unittest.main()
