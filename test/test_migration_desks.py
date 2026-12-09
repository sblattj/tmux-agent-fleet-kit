#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: the old desks are closed, and come back with a rollback.

The scratch fleet is in migration_desks_base.py."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import Case, OLD  # noqa: E402


class Close(Case):
    def test_close_and_back_with_a_desk_the_human_had_turned_off(self):
        code, out = self.fleet("desks", "off", "LEARN", "--why", "mine", "--no-compact")
        self.assertEqual(code, 0, out)
        before, off = self.sessions(), self.get("desks-off.json")
        self.assertEqual([d for d in OLD if self.live(d)], ["WATCH", "LISTEN", "BROWSE"])
        self.status("WATCH", "shell")  # a standing Monitor: idle, and it ends with the pane
        self.ok("dry_run")
        self.assertEqual((self.get("desks-off.json"), self.live("WATCH")), (off, True))

        self.ok()
        self.assertEqual([d for d in OLD if self.live(d)], [])
        self.assertTrue(self.live("ROUTE") and self.live("DECIDE") and self.schedule_runs())
        self.assertEqual(self.sessions(), before)
        marks = self.get("desks-off.json")
        self.assertEqual({d: (marks[d]["retired"], marks[d]["prior"]) for d in OLD},
                         {"WATCH": (True, None), "LEARN": (True, off["LEARN"]), "LISTEN": (True, None), "BROWSE": (True, None)})
        self.assertEqual(self.phase(), "complete")
        code, out = self.fleet("reopen", "WATCH")
        self.assertEqual((code != 0, "WATCH was retired by the move to 1.0" in out, "desks on" in out), (True, True, False), out)

        self.damaged_off_file_refuses("rollback")
        self.ok("rollback")
        self.assertEqual([d for d in OLD if self.live(d)], ["WATCH", "LISTEN", "BROWSE"])
        self.assertEqual((self.get("desks-off.json"), self.sessions(), self.schedule_runs()), (off, before, False))
        starts = [ln for ln in (self.tmp / "starts").read_text().splitlines() if ln.startswith("WATCH ")]
        self.assertIn("--resume " + before["WATCH"], starts[-1])
        self.assertEqual(self.roster()["WATCH"].get("status") or "live", "live")
        self.assertNotEqual(self.roster()["LEARN"].get("status"), "live")

    def test_killed_around_the_park(self):
        before = self.sessions()
        for hook in ('at(" park WATCH", die)', 'at(" park LEARN", die, after=True)'):
            self.assertEqual(self.run_it(hook=hook)[0], 9)
            self.assertEqual(self.phase(), "applying")
        self.ok()
        self.assertEqual(([d for d in OLD if self.live(d)], self.sessions(), self.phase()), ([], before, "complete"))
        self.assertEqual(self.run_it("rollback", hook='at("desks restart BROWSE", die, after=True)')[0], 9)
        self.ok("rollback")
        self.assertEqual(([d for d in OLD if self.live(d)], self.get("desks-off.json"), self.sessions()), (list(OLD), {}, before))

    def test_open_tabs_are_not_closed(self):
        self.fake_tabs()
        for desk in ("WATCH", "BROWSE"):
            (self.tmp / "tabs" / desk).write_text(f"{desk} has 2 open tabs")
        for mode in (("dry_run",), ()):
            self.refused("WATCH has 2 open tabs(?s:.)*BROWSE has 2 open tabs", *mode)
        self.assertEqual((self.get("desks-off.json"), [d for d in OLD if self.live(d)]), ({}, list(OLD)))
        for desk in ("WATCH", "BROWSE"):
            (self.tmp / "tabs" / desk).unlink()
        self.refused("WATCH has 1 open tab", hook=f'at("_idle WATCH", {self.tab("WATCH")})')  # after the first check
        self.assertEqual((self.get("desks-off.json"), self.live("WATCH")), ({}, True))
        (self.tmp / "tabs/WATCH").unlink()
        self.ok()
        self.assertEqual([d for d in OLD if self.live(d)], [])

    def test_turned_off_after_a_rollback_that_could_not_bring_it_back(self):
        before = self.sessions()
        self.ok()
        transcript = self.tmp / f"claude/projects/slug/{before['WATCH']}.jsonl"
        text = transcript.read_text()
        transcript.unlink()
        self.refused("WATCH did not come back", "rollback")
        transcript.write_text(text)
        code, out = self.fleet("desks", "off", "WATCH", "--why", "mine", "--no-compact")
        self.assertEqual(code, 0, out)
        self.ok("rollback")
        self.assertEqual(([d for d in OLD if self.live(d)], self.phase()), (["LEARN", "LISTEN", "BROWSE"], "rolled-back"))
        self.assertEqual({d: e["why"] for d, e in self.get("desks-off.json").items()}, {"WATCH": "mine"})

    def test_refusals_leave_the_desk_open(self):
        self.damaged_off_file_refuses("dry_run")
        self.damaged_off_file_refuses()
        self.status("WATCH", "busy")
        self.refused("WATCH is still busy .*claude session status busy", FLEET_MIGRATION_IDLE_WAIT="2")
        self.assertEqual((self.live("WATCH"), self.get("desks-off.json")), (True, {}))
        self.status("WATCH", "idle")
        # a message that comes in after the first check, before the desk is closed
        row = {"id": "late-1", "ts": "2026-12-08T10:00:00Z", "from": "w1", "to": "WATCH", "text": "late work"}
        inbox = self.state / "inbox/WATCH.jsonl"
        inbox.parent.mkdir(exist_ok=True)
        late = f'at("_idle WATCH", lambda: Path({str(inbox)!r}).write_text({json.dumps(row) + chr(10)!r}))'
        self.refused("inbox/WATCH.jsonl#late-1", hook=late)
        self.assertEqual((self.live("WATCH"), self.get("desks-off.json")), (True, {}))
        late = {"desk": "WATCH", "id": "w1", "kind": "message", "source": "inbox/WATCH.jsonl#late-1", "what": "late work",
                "next": "do it", "to": "ROUTE"}
        self.save(late)
        (self.state / "browse/fg.lock").mkdir(parents=True)
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", self.tmp / "fleet_browse.py", "fg"])
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        (self.state / "browse/fg.lock/owner").write_text(f"w1 pid {job.pid} on here\n2026-12-08T00:00:00Z\n")
        (self.tmp / "live").mkdir()
        (self.tmp / "live/one.jsonl").write_text("{}\n")
        self.refused("a foreground browser job is running")
        self.refused("a call is live")
        self.assertTrue(all(map(self.live, OLD)))
        shutil.rmtree(self.tmp / "live")
        told = self.state / "inbox/LISTEN.jsonl"  # the call watcher may have announced that call by now
        self.save(late, *({"desk": "LISTEN", "id": f"l{n}", "kind": "message", "what": "a call", "next": "nothing", "to": "ROUTE",
                           "source": "inbox/LISTEN.jsonl#" + json.loads(ln)["id"]}
                          for n, ln in enumerate(told.read_text().splitlines() if told.exists() else ())))
        (self.state / "browse/fg.lock/owner").write_text(f"w1 pid {os.getpid()} on here\n2026-12-01T00:00:00Z\n")  # reused
        roster = self.state / "roster.json"
        good = roster.read_text()
        # the first one may also get the engine's refusal of a desk row without its CLI
        for damage, says in (("gone", "(WATCH's row|CLI desk WATCH runs on: its row) in .* is damaged"),
                             ({"session_id": "x", "cli": "claude"}, "WATCH runs, but not in the pane")):
            roster.write_text(json.dumps({**json.loads(good), "WATCH": damage}))
            self.refused(says)
            self.assertEqual((self.get("desks-off.json"), len(self.panes()) > 5), ({}, True))
        roster.write_text(good)
        self.refused("started in its pane", TMUX=f"/x/{self.sock},1,0", TMUX_PANE=self.roster()["BROWSE"]["pane"])
        self.ok()  # the control: the same fleet with nothing in the way, and the message saved
        self.assertEqual([d for d in OLD if self.live(d)], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
