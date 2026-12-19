#!/usr/bin/env python3
"""test_learn_adds_kept.py: rows made with `fleet learn add` survive `fleet learn rebuild` (issue #235).

No source re-derives a row LEARN added by hand (route-done, route-auth-fix, a DECIDE learn-this), so before the fix
a rebuild wiped them. adds.jsonl is now a kept file replayed on rebuild; a drop still wins and two rebuilds in a row
add nothing twice. `fleet learn keep-adds` backfills adds.jsonl from a ledger made before the fix.
Made-up text only (the repo is public). Run: python3 -m unittest test/test_learn_adds_kept.py -v
"""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")
sys.path.insert(0, LIB)

import fleet_learn as fl  # noqa: E402

DONE = "route-done: lane-a parked. Fixed the widget export so the CSV keeps its header row."
FIX = "route-auth-fix: the token helper now refreshes before the cached token expires."


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnadds-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed"}, f)
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-03T09:00:00Z"

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *args):
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=dict(os.environ),
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def add(self, source, quote, *extra):
        out = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", source, "--quote", quote, "--teach",
                       *extra)
        self.assertIn("OK added", out)
        return out.split()[2]

    def rebuild(self):
        return fl.rebuild(source_events={"events": []})

    def quotes(self, include_retired=False):
        return sorted(r["quote"] for r in fl.items(include_retired=include_retired))


class TestAddsSurviveRebuild(Tmp):
    def test_rebuild_keeps_an_added_route_done_row(self):
        self.add("route-done:lane-a", DONE)
        self.add("route-auth-fix:helper", FIX, "--status", "heard")
        self.assertEqual(self.quotes(), sorted([DONE, FIX]))
        self.rebuild()
        self.assertEqual(self.quotes(), sorted([DONE, FIX]))
        heard = [r for r in fl.items() if r["quote"] == FIX][0]
        self.assertEqual(heard["status"], "heard")
        self.assertEqual(heard["source"], {"type": "route-auth-fix", "ref": "helper"})

    def test_two_rebuilds_give_no_duplicates(self):
        self.add("route-done:lane-a", DONE)
        self.rebuild()
        self.rebuild()
        self.assertEqual([r["quote"] for r in fl.items(include_retired=True)], [DONE])
        with open(os.path.join(self.state, "learn", "adds.jsonl")) as f:
            self.assertEqual(len(f.read().splitlines()), 1)  # a replay does not record the row again

    def test_a_dropped_added_row_stays_dropped(self):
        keep = self.add("route-done:lane-a", DONE)
        gone = self.add("route-auth-fix:helper", FIX)
        self.cli("drop", gone, "--reason", "not a lesson")
        self.rebuild()
        self.assertEqual(self.quotes(), [DONE])
        self.rebuild()
        self.assertEqual(self.quotes(), [DONE])
        self.assertNotIn(FIX, [r["quote"] for r in fl.items(include_retired=True) if r["status"] != "dropped"])
        self.assertTrue(keep)

    def test_a_confirmed_heard_row_comes_back_confirmed(self):
        lid = self.add("route-auth-fix:helper", FIX, "--status", "heard")
        fl.confirm(lid, {"type": "route-done", "ref": "lane-b"}, "the helper refresh held overnight")
        self.rebuild()
        r = [r for r in fl.items() if r["quote"] == FIX][0]
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(r["confirmedBy"]["quote"], "the helper refresh held overnight")

    def test_a_row_moved_from_manual_to_auto_is_kept(self):
        lid = self.add("route-done:lane-a", DONE, "--manual")
        self.cli("stack", lid, "--auto")
        self.rebuild()
        self.assertEqual([(r["quote"], fl.stack_of(r)) for r in fl.items()], [(DONE, "auto")])

    def test_a_row_added_again_after_its_drop_is_kept(self):
        first = self.add("route-done:lane-a", DONE)
        self.cli("drop", first, "--reason", "dup")
        os.environ["FLEET_LEARN_NOW"] = "2026-02-04T09:00:00Z"
        self.add("route-done:lane-a", DONE)
        self.rebuild()
        self.assertEqual([r["quote"] for r in fl.items()], [DONE])

    def test_a_source_the_sync_just_derived_is_not_added_twice(self):
        fl.add_item("done", "fleet", "lane-a shipped the widget export", {"type": "goal", "ref": "lane-a:done[0]"},
                    keep=True)
        os.replace(os.path.join(self.state, "learn", "ledger.jsonl"), os.path.join(self.tmp, "old-ledger"))
        res = fl._replay_adds(fl._now(None), {("goal", "lane-a:done[0]")})
        self.assertEqual((res["added"], res["skipped"]), ([], 1))

    def test_replay_accepts_persisted_lane_teach_value(self):
        source = {"type": "goal", "ref": "fixture:item[1]"}
        row = fl.add_item("done", "fleet", DONE, source, teach="lane", keep=True)
        result = fl._replay_adds(fl._now(None), {("goal", source["ref"])})
        self.assertEqual((result["added"], result["skipped"]), ([], 1))
        self.assertEqual(fl.item(row["lid"])["teach"], "lane")
        with self.assertRaises(fl.Refused):
            fl.curate(row["lid"], teach="lane")

    def test_rebuild_failure_keeps_manual_drops_edits_and_pending_goals(self):
        manual = self.add("route-done:lane-a", DONE, "--manual")
        dropped = self.add("route-auth-fix:helper", FIX)
        self.cli("drop", dropped, "--reason", "fixture drop")
        self.cli("curate", manual, "--title", "Which rows retain their header?")
        self.rebuild()  # A failed rebuild must also preserve its predecessor's backup.
        root = Path(fl.learn_dir())
        goal = Path(self.tmp) / "fixture.goal.json"
        goal.write_text(json.dumps({"goal": "Ship PROJ-9", "createdAt": "2026-02-01T00:00:00Z",
                                    "done": ["PROJ-9: exports now include a CSV header"]}))
        entry = {"goalFile": str(goal), "goalLaunchAt": 1, "laneId": "lane-c"}
        self.assertTrue(fl._capture_parked_goal("lane-c", entry, 2)["goalSnapshot"])

        def snapshot():
            return {path.relative_to(root): path.read_bytes() for path in root.rglob("*")
                    if path.is_file() and not any(part.startswith(".") for part in path.relative_to(root).parts)}

        before = snapshot()
        for step in ("_replay_manual", "_replay_edits", "write_proof"):
            with self.subTest(step=step), mock.patch.object(fl, step, side_effect=OSError("fixture failure")):
                with self.assertRaisesRegex(OSError, "fixture failure"):
                    self.rebuild()
                self.assertEqual(snapshot(), before)

        replace = os.replace
        failed = False

        def fail_install(src, dst):
            nonlocal failed
            if not failed and Path(dst) == root / "ledger.jsonl":
                failed = True
                raise OSError("fixture publish failure")
            return replace(src, dst)

        with mock.patch.object(fl.os, "replace", fail_install):
            with self.assertRaisesRegex(OSError, "fixture publish failure"):
                self.rebuild()
        self.assertTrue(failed)
        self.assertEqual(snapshot(), before)

        self.rebuild()
        self.assertEqual(fl.item(manual)["title"], "Which rows retain their header?")
        self.assertEqual(fl.stack_of(fl.item(manual)), "manual")
        self.assertEqual(self.quotes(), sorted([DONE, "PROJ-9: exports now include a CSV header"]))
        self.assertNotIn(dropped, [row["lid"] for row in fl.items()])
        self.assertEqual(list((root / "pending-goals").glob("*.json")), [])

    def test_rebuild_retries_a_goal_queued_during_replay(self):
        lid = self.add("route-done:lane-a", DONE)
        goal = Path(self.tmp) / "fixture.goal.json"
        added = "PROJ-9: exports now include a CSV header"
        goal.write_text(json.dumps({"goal": "Ship PROJ-9", "createdAt": "2026-02-01T00:00:00Z",
                                    "done": [added]}))
        entry = {"goalFile": str(goal), "goalLaunchAt": 1, "laneId": "lane-c"}
        replay = fl._replay_manual
        calls = []

        def queue_during_replay(*args):
            calls.append(1)
            if len(calls) == 1:
                code = ("import fleet_learn as f; "
                        "assert f._capture_parked_goal('lane-c', %r, 2)['goalSnapshot']" % entry)
                subprocess.run([sys.executable, "-c", code], env=dict(os.environ, PYTHONPATH=LIB),
                               check=True, timeout=15)
            return replay(*args)

        with mock.patch.object(fl, "_replay_manual", queue_during_replay):
            self.rebuild()
        self.assertEqual(self.quotes(), sorted([DONE, added]))
        self.assertEqual(len(calls), 2)
        self.assertEqual(fl.item(lid)["quote"], DONE)
        self.assertEqual(list((Path(fl.learn_dir()) / "pending-goals").glob("*.json")), [])

    def test_rebuild_retries_store_changes_at_most_twice(self):
        self.add("route-done:lane-a", DONE)
        replay = fl._replay_manual
        writes = []

        def write_during_replay(*args):
            index = len(writes)
            quote = "PROJ-9: export keeps a header for format %d" % index
            self.add("route-done:writer-%d" % index, quote)
            writes.append(quote)
            return replay(*args)

        with mock.patch.object(fl, "_replay_manual", write_during_replay):
            with self.assertRaisesRegex(fl.Refused, "Learn state changed during rebuild"):
                self.rebuild()
        self.assertEqual(len(writes), 3)
        self.assertCountEqual(self.quotes(), [DONE] + writes)
        self.rebuild()
        self.assertCountEqual(self.quotes(), [DONE] + writes)

    def test_rebuild_preserves_symlinks_and_writes_their_targets(self):
        self.add("route-done:lane-a", DONE)
        root = Path(fl.learn_dir())
        ledger = root / "ledger.jsonl"
        target = Path(self.tmp) / "shared-ledger.jsonl"
        ledger.rename(target)
        with target.open("a") as f:
            f.write("\n")
        ledger.symlink_to(target)
        config = root / "learn.json"
        config.rename(root / "config.json")
        config.symlink_to("config.json")
        self.rebuild()
        self.assertEqual(ledger.readlink(), target)
        self.assertEqual(config.readlink(), Path("config.json"))
        self.assertFalse(target.read_text().endswith("\n\n"))
        self.assertEqual(self.quotes(), [DONE])
        before = target.read_bytes()
        unexpected = root / "unexpected.json"
        for referent in ("absent.json", str(root)):
            with self.subTest(referent=referent):
                unexpected.symlink_to(referent)
                with self.assertRaisesRegex(fl.Refused, "unexpected.json"):
                    self.rebuild()
                self.assertEqual(unexpected.readlink(), Path(referent))
                self.assertEqual(target.read_bytes(), before)
                unexpected.unlink()
        os.mkfifo(unexpected)
        with self.assertRaisesRegex(fl.Refused, "unexpected.json"):
            self.rebuild()
        self.assertEqual(target.read_bytes(), before)

    def test_rebuild_cleans_only_abandoned_workspaces_without_backups(self):
        self.add("route-done:lane-a", DONE)
        root = Path(fl.learn_dir())
        stale, active, backup = (root / (".rebuild-" + name) for name in ("stale", "active", "backup"))
        for path in (stale, active, backup):
            path.mkdir()
            (path / "lease").touch()
            (path / "backup").mkdir()
        (backup / "backup" / "ledger.jsonl").write_text("prior copy")
        with (active / "lease").open("rb") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            self.rebuild()
            self.assertFalse(stale.exists())
            self.assertTrue(active.is_dir())
        self.rebuild()
        self.assertFalse(active.exists())
        self.assertEqual((backup / "backup" / "ledger.jsonl").read_text(), "prior copy")
        self.assertEqual(self.quotes(), [DONE])

    def test_drop_and_confirm_hold_the_store_lock_during_writes(self):
        lid = self.add("route-done:lane-a", DONE, "--status", "heard")
        write = fl._append

        def check_locked(*args):
            with (Path(fl.learn_dir()) / ".lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return write(*args)

        with mock.patch.object(fl, "_append", check_locked):
            fl.confirm(lid, {"type": "route-done", "ref": "lane-b"}, "verified")
            self.assertEqual(fl.item(lid)["status"], "confirmed")
            fl.drop(lid, "fixture drop")
        self.assertEqual(self.quotes(), [])

    def test_manual_goal_identity_across_roster_creation_and_name_reuse(self):
        goal = Path(self.tmp) / "fixture.goal.json"
        quote = "PROJ-9: exports now include a CSV header"
        roster = Path(self.state) / "roster.json"

        def write(created):
            goal.write_text(json.dumps({"goal": "Ship PROJ-9", "createdAt": created, "done": [quote]}))

        write("2026-02-01T00:00:00Z")
        self.assertEqual(len(fl.sync_goal(str(goal), "sample")), 1)
        roster.write_text(json.dumps({"sample": {"laneId": "first"}}))
        self.assertEqual(fl.sync_goal(str(goal), "sample"), [])
        entry = {"goalFile": str(goal), "goalLaunchAt": 1, "laneId": "first"}
        self.assertTrue(fl._capture_parked_goal("sample", entry, 2)["goalSnapshot"])
        self.cli("sync", "--force")
        self.assertEqual(self.quotes(), [quote])
        write("2026-02-02T00:00:00Z")
        self.assertEqual(len(fl.sync_goal(str(goal), "sample")), 1)
        roster.write_text(json.dumps({"sample": {"laneId": "second"}}))
        self.assertEqual(fl.sync_goal(str(goal), "sample"), [])
        write("2026-02-03T00:00:00Z")
        self.assertEqual(len(fl.sync_goal(str(goal), "sample")), 1)
        self.assertEqual(self.quotes(), [quote] * 3)

    def test_sync_rows_are_not_recorded(self):
        fl.add_item("done", "fleet", "a synced line", {"type": "goal", "ref": "lane-a:done[0]"}, by="sync")
        self.assertFalse(os.path.exists(os.path.join(self.state, "learn", "adds.jsonl")))


class TestInterruptedRebuild(Tmp):
    def test_each_install_step_can_be_interrupted_before_sync(self):
        goal = Path(self.tmp) / "fixture.goal.json"
        keep = "PROJ-9: exports now include a CSV header"
        drop = "PROJ-9: the export limit is now 40 rows"
        watch = "Merged: retry the upload on 503"
        pending_item = "PROJ-7: exports now include the account column"
        now = "2026-02-02T00:00:00Z"

        def run(state, *args):
            return subprocess.run(args, capture_output=True, text=True, timeout=20,
                                  env=dict(os.environ, FLEET_STATE=str(state), PYTHONPATH=LIB))

        def checked(state, *args):
            result = run(state, *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        def rows(state):
            return json.loads(checked(state, FLEARN, "list", "--json"))

        install = """
import json
import os
import signal
import sys
from unittest.mock import patch
import fleet_learn as fl

steps = []
kill_at = int(sys.argv[1])
original = fl._install_rebuild

def syscall(name):
    real = getattr(os, name)
    def call(*args, **kwargs):
        steps.append((name, os.path.basename(args[-1])))
        if len(steps) == kill_at:
            print(json.dumps(steps[-1]), flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
        return real(*args, **kwargs)
    return call

def install(*args):
    with patch.multiple(os, **{name: syscall(name) for name in ("replace", "link", "unlink")}):
        return original(*args)

fl._install_rebuild = install
fl.rebuild(source_events={"events": []})
print(json.dumps(steps))
"""
        for revision in ("8c88dba", "10c3414", "fresh"):
            with self.subTest(revision=revision):
                area = Path(self.tmp) / revision
                seed = area / "seed"
                shutil.copytree(self.state, seed)
                goal.write_text(json.dumps({"goal": "Ship PROJ-9", "createdAt": now, "learn": "teach",
                                            "done": [keep, drop]}))
                if revision == "fresh":
                    checked(seed, FLEARN, "sync", "--force", "--goal", str(goal), "--lane", "lane-c")
                    cli = [FLEARN]
                else:
                    # The old CLI writes the ledger and cursor used to exercise the upgrade.
                    tree = area / "tree"
                    tree.mkdir()
                    archive = subprocess.run(["git", "archive", revision], cwd=ROOT, check=True,
                                             capture_output=True)
                    subprocess.run(["tar", "-xf", "-", "-C", str(tree)], input=archive.stdout, check=True)
                    cli = [str(tree / "bin" / "fleet-learn")]
                    (seed / "launch").mkdir()
                    (seed / "launch" / "lane-c.txt").write_text("/goal read %s\n" % goal)
                    (seed / "roster.json").write_text(json.dumps({"lane-c": {
                        "name": "lane-c", "status": "parked", "goalState": "achieved", "goalFile": str(goal),
                        "session_id": "s1", "parkedAt": "2026-02-03T00:00:00Z", "at": now,
                    }}))
                    checked(seed, *cli, "sync", "--force")
                seeded = rows(seed)
                self.assertCountEqual([row["quote"] for row in seeded], [keep, drop])
                drop_id = next(row["lid"] for row in seeded if row["quote"] == drop)
                checked(seed, *cli, "drop", drop_id, "--reason", "fixture drop")
                if revision == "fresh":
                    pending = area / "pending.json"
                    pending.write_text(json.dumps({"goal": "Ship PROJ-7", "createdAt": now,
                                                   "done": [pending_item]}))
                    code = ("import fleet_learn as f; assert f._capture_parked_goal('lane-d', "
                            "{'goalFile': %r, 'goalLaunchAt': 1}, 2)['goalSnapshot']") % str(pending)
                    checked(seed, sys.executable, "-c", code)
                goal.write_text(json.dumps({"goal": "Ship PROJ-9", "createdAt": now,
                                            "done": ["PROJ-8: unfinished export omits labels"]}))
                (seed / "watch").mkdir()
                event = {"eid": "github:acme/widget:7:merged", "source": "acme-gh", "sourceKind": "github",
                         "kind": "fyi", "at": now, "type": "pr.merged", "ref": "acme/widget#7",
                         "title": "Retry the upload on 503", "quote": watch, "origin": "outside",
                         "score": 2, "to": "DECIDE"}
                (seed / "watch" / "events.jsonl").write_text(json.dumps(event) + "\n")

                def check(state):
                    expected = [keep, watch] + ([pending_item] if revision == "fresh" else [])
                    self.assertCountEqual([row["quote"] for row in rows(state)], expected)

                control = area / "control"
                shutil.copytree(seed, control)
                steps = json.loads(checked(control, sys.executable, "-c", install, "0"))
                self.assertIn(["replace", "cursors.json"], steps)
                check(control)
                for i, step in enumerate(steps, 1):
                    with self.subTest(step=i, syscall=step):
                        state = area / ("interrupted-%d" % i)
                        shutil.copytree(seed, state)
                        result = run(state, sys.executable, "-c", install, str(i))
                        self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout + result.stderr)
                        self.assertEqual(json.loads(result.stdout), step)
                        checked(state, FLEARN, "sync", "--force")
                        check(state)
                        checked(state, FLEARN, "rebuild")
                        check(state)


class TestKeepAddsBackfill(Tmp):
    def test_backfill_keeps_rows_added_before_the_fix(self):
        self.add("route-done:lane-a", DONE)
        gone = self.add("route-auth-fix:helper", FIX)
        self.cli("drop", gone, "--reason", "noise")
        os.remove(os.path.join(self.state, "learn", "adds.jsonl"))  # as left by a kit before this fix
        dry = json.loads(self.cli("keep-adds", "--dry-run", "--json"))
        self.assertEqual((dry["kept"], dry["written"]), (1, 0))
        self.assertFalse(os.path.exists(os.path.join(self.state, "learn", "adds.jsonl")))
        res = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual((res["kept"], res["written"]), (1, 1))
        again = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual((again["kept"], again["written"]), (1, 0))  # idempotent
        self.rebuild()
        self.assertEqual(self.quotes(), [DONE])


if __name__ == "__main__":
    unittest.main()
