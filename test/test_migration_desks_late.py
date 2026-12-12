#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: a desk that could not come back, works late or is killed while it closes.

The scratch fleet is in migration_desks_base.py."""
import json
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import CLAUDE, Case, processes  # noqa: E402


class CantComeBack(Case):
    """A desk that could not be resumed is not stopped: nothing has changed yet, and the message names the way out."""
    modules = "fleet_migration_save fleet_migration_desks fleet_migration_desks:late_units"
    desks = "route,watch"

    def test_refused_before_anything_changed(self):
        roster = self.state / "roster.json"
        for desk in ("WATCH", "ROUTE"):
            session, file = self.roster()[desk]["session_id"], self.session_file(desk)
            transcript = self.tmp / f"claude/projects/slug/{session}.jsonl"
            no_id = {**self.roster(), desk: {**self.roster()[desk], "session_id": None}}
            swapped = json.dumps({**json.loads(file.read_text()), "sessionId": "another-one"})
            for path, text, why in (
                    (roster, json.dumps(no_id), f"{desk} has no session id .*fleet stop {desk} and fleet desks up --only {desk}"),
                    (transcript, None, f"{desk}'s transcript {session}.jsonl is gone"),
                    (file, swapped, f"{desk} runs session another-one, .*{session}; .*fleet desks restart {desk}"),
                    (file, None, f"{desk} has no session file .*fleet desks restart {desk}")):
                with self.subTest(desk=desk, why=why):
                    good, panes = path.read_text(), self.panes()
                    path.unlink() if text is None else path.write_text(text)
                    self.refused(why, "dry_run")
                    self.refused(why)
                    self.assertEqual((self.panes(), self.get("desks-off.json")), (panes, {}))
                    path.write_text(good)
        self.ok()  # the control: the same desks with everything in place
        self.assertEqual((self.live("WATCH"), self.live("ROUTE")), (False, True))
        self.ok("rollback")
        self.assertTrue(self.live("WATCH"))


class LateTurn(Case):
    """WATCH gets to work after the update has seen it idle."""
    desks = "route,decide,watch"

    def starts_at(self, place):
        job = (f"printf 'esc to interrupt\\n'; touch {self.tmp}/started; sleep 8; cp {self.state}/desks-off.json {self.tmp}/off; "
               f"touch {self.tmp}/finished; printf '\\033[2J\\033[H> '")
        return f"""
import time
seen = []
def turn():
    seen.append(1)
    if len(seen) != {2 if "_idle" in place else 1}: return
    Path({str(self.tmp / "cmd/WATCH")!r}).write_text({job + chr(10)!r})
    while not os.path.exists({str(self.tmp / "started")!r}): time.sleep(0.1)
    time.sleep(0.5)
at({place!r}, turn, after={"_idle" in place})"""

    def gets_to_its_end(self, place):
        with self.subTest(place):
            self.ok(hook=self.starts_at(place))
            self.assertTrue((self.tmp / "finished").exists())
            self.assertNotIn("WATCH", json.loads((self.tmp / "off").read_text()))  # its messages were its own again
            self.assertEqual((self.live("WATCH"), self.roster()["WATCH"]["status"]), (False, "parked"))
            self.ok("rollback")
            (self.state / "inbox/WATCH.jsonl").unlink()  # the restart's own message, which the stub never reads
            for name in ("started", "finished", "off"):
                (self.tmp / name).unlink()

    # one test per place, so that shards run them side by side (issue #611)
    def test_it_gets_to_its_end(self):
        self.gets_to_its_end("_idle WATCH")  # after the second idle read

    def test_it_gets_to_its_end_in_the_park(self):
        self.gets_to_its_end(" park WATCH")  # when the park command starts

    def test_refused_when_it_takes_too_long(self):
        self.refused("WATCH .*busy", hook=self.starts_at(" park WATCH"), FLEET_MIGRATION_IDLE_WAIT="2")
        self.assertEqual((self.live("WATCH"), self.get("desks-off.json")), (True, {}))
        self.assertFalse((self.state / "parking/WATCH").exists())

    def test_a_message_it_took_just_before_the_end_has_to_be_saved(self):
        row = {"id": "cut-1", "at": "2026-12-08T10:00:00Z", "from": "w1", "to": "WATCH", "text": "cut off", "via": "native"}
        inbox = self.state / "inbox/WATCH.jsonl"
        inbox.parent.mkdir(exist_ok=True)
        inbox.write_text(json.dumps({**row, "id": "before-1"}) + "\n")  # the control: read while the desk still worked
        took = f'at(" park WATCH", lambda: open({str(inbox)!r}, "a").write({json.dumps(row) + chr(10)!r}))'
        self.refused("inbox/WATCH.jsonl#cut-1", hook=took)
        self.assertFalse(self.live("WATCH"))
        self.refused("inbox/WATCH.jsonl#cut-1")  # also on the next try, when the desk is down
        self.save({"desk": "WATCH", "id": "w1", "kind": "message", "source": "inbox/WATCH.jsonl#cut-1", "what": "cut off",
                   "next": "do it", "to": "ROUTE"})
        self.ok()


class KilledInThePark(Case):
    """The update is killed and the park it started goes on. The next command comes at once and must wait for that park."""
    desks = "route,decide,watch"
    claude = CLAUDE.replace("n=; s=; prev=\n", "trap '' INT\nn=; s=; prev=\n")  # so the park takes its whole FLEET_PARK_WAIT

    def killed(self):
        self.before = self.sessions()
        code, out = self.run_it(FLEET_PARK_WAIT="12", hook="""
import threading, time
def kill():
    while not os.path.exists(os.environ["FLEET_STATE"] + "/parking/WATCH"): time.sleep(0.05)
    time.sleep(1)
    os.kill(os.getpid(), 9)
at("WATCH --no-compact", lambda: threading.Thread(target=kill).start())""")
        self.assertEqual(code, -9, out)
        pid = int((self.state / "parking/WATCH").read_text().split()[0])
        self.assertIn("fleet-lifecycle", processes()[pid][1])
        self.park = pid, processes()[pid][1]
        self.assertTrue(self.live("WATCH"))

    def park_left(self):
        """The park that was left running, and any fleet-lifecycle of this test's fleet still running with it."""
        table = processes()
        pid, command = self.park
        return [p for p, (_, c) in table.items() if (p == pid and c == command) or (f"{self.tmp}/" in c and "fleet-lifecycle" in c)]

    def test_run_again_at_once(self):
        self.killed()
        self.ok()
        self.assertEqual((self.live("WATCH"), self.roster()["WATCH"]["status"], self.phase()), (False, "parked", "complete"))
        self.ok("rollback")
        self.assertEqual((self.live("WATCH"), self.sessions(), self.get("desks-off.json")), (True, self.before, {}))

    def test_rolled_back_at_once(self):
        self.killed()
        self.ok("rollback")
        end = time.time() + 30  # the park that was left running has ended (it took up to 15 s); then nothing it does is left
        while self.park_left():
            self.assertLess(time.time(), end, f"the park left running still runs: {self.park_left()}")
            time.sleep(0.2)
        self.assertEqual((self.live("WATCH"), self.sessions(), self.get("desks-off.json")), (True, self.before, {}))

    def test_gives_up_after_its_limit(self):
        self.killed()
        self.refused("another fleet command is still closing, starting or moving WATCH", "rollback",
                     FLEET_MIGRATION_LANE_WAIT="1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
