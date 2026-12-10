"""Q822: during a release push, DECIDE's two-card view shows the release's calls first and frees a slot for them.

Runs the production fleet CLI against isolated state. Answer handling is unchanged: a card already shown keeps
taking its answer, and only a redraw moves a release call into a slot.
"""

import datetime
import json
from pathlib import Path
import re
import sys
import unittest

from test.test_decisions import Base, FLEET, ROOT
import test.test_decide_queue as quiet  # module attribute, so unittest does not rerun its tests here

sys.path.insert(0, str(Path(ROOT, "lib")))
import fleet_decide_queue as queue


class TestDecideReleaseQueue(Base):
    fixture = quiet.TestDecideQueue.fixture
    opened = quiet.TestDecideQueue.opened
    store_rows = quiet.TestDecideQueue.store_rows
    queue = quiet.TestDecideQueue.queue
    ids = quiet.TestDecideQueue.ids
    receipt = quiet.TestDecideQueue.receipt
    operator_input = quiet.TestDecideQueue.operator_input

    def release(self, *args, name="kit-release", role="worker"):
        return self.fleet("queue", "release", *args, env={"FLEET_NAME": name, "FLEET_ROLE": role})

    def config(self):
        return json.loads(Path(self.state, "decisions-ui.json").read_text())

    def test_push_on_puts_release_calls_first_and_frees_non_release_slots(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])

        on = self.release("on", "--for", "3h")
        self.assertEqual(on.returncode, 0, on.stdout + on.stderr)
        self.assertIn("Release push on until", on.stdout)
        self.assertEqual(self.config()["releaseQueue"]["lanes"], ["kit-"])
        self.assertEqual(self.config()["releaseQueue"]["by"], "kit-release")

        self.opened("Q30", offset=1, **{"from": "kit-release"})
        self.opened("Q40", offset=2, **{"from": "ROUTE", "source": "kit-docs"})
        self.store_rows()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q30", "Q40"])
        self.assertTrue(out.startswith("Release push: release calls first. 2 others wait."), out)
        self.assertIn("2 more open.", out)

        off = self.release("off")
        self.assertEqual(off.returncode, 0, off.stdout + off.stderr)
        self.assertNotIn("releaseQueue", self.config())
        after = self.queue()
        self.assertEqual(self.ids(after), ["Q30", "Q40"])  # slots stay put once the push ends
        self.assertNotIn("Release push", after)

    def test_spare_slot_takes_the_best_other_call(self):
        self.opened("Q10", ttl="2h")
        self.opened("Q20", ttl="1h")
        self.opened("Q30", ttl="3h", **{"from": "kit-release"})
        self.store_rows()
        self.assertEqual(self.release("on").returncode, 0)
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q30", "Q20"])
        self.assertTrue(out.startswith("Release push: release calls first. 1 other waits."), out)

    def test_other_call_due_within_thirty_minutes_keeps_its_slot(self):
        self.opened("Q10", ttl="20m")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.assertEqual(self.release("on").returncode, 0)
        self.opened("Q30", **{"from": "kit-release"})
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q30"])

    def test_shown_other_card_still_takes_its_answer_after_a_release_call_opens(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.release("on").returncode, 0)
        shown = self.receipt()
        self.opened("Q30", **{"from": "kit-release"})
        self.store_rows()
        answer = self.operator_input("Q10b", shown)
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assertEqual([line["id"] for line in self.log_lines()], ["Q10"])
        self.assertEqual(self.ids(self.queue()), ["Q30", "Q20"])

    def test_an_empty_slot_goes_to_the_release_call_before_any_card_moves(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="3h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.opened("Q25", ttl="2h")
        self.opened("Q30", **{"from": "kit-release"})
        self.store_rows()  # rewrites the store, so it comes before the pick
        self.assertEqual(self.release("on").returncode, 0)
        self.run_ok([FLEET, "decisions", "pick", "Q10", "b"])
        self.assertEqual(self.ids(self.queue()), ["Q30", "Q20"])

    def test_push_with_no_release_call_waiting_moves_no_card(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.opened("Q25", ttl="3h")
        self.store_rows()
        self.assertEqual(self.release("on").returncode, 0)
        self.run_ok([FLEET, "decisions", "pick", "Q10", "b"])
        self.assertEqual(self.ids(self.queue()), ["Q25", "Q20"])

    def test_a_freed_slot_goes_only_to_a_release_call_not_an_urgent_other_call(self):
        self.opened("Q10", ttl="2h")
        self.opened("Q20", ttl="3h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.assertEqual(self.release("on").returncode, 0)
        self.opened("Q30", ttl="4h", **{"from": "kit-release"})
        self.opened("Q40", ttl="25m")  # due in 15 minutes
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q30"])
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q30"])  # a second redraw moves nothing

    def test_answer_to_a_card_a_redraw_moved_is_refused_and_records_nothing(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.release("on").returncode, 0)
        shown = self.receipt()
        self.opened("Q30", **{"from": "kit-release"})
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q30"])
        answer = self.operator_input("Q20b", shown)
        self.assertEqual(answer.returncode, 4, answer.stdout + answer.stderr)
        self.assertEqual(self.log_lines(), [])

    def test_push_off_expired_or_invalid_leaves_the_base_view(self):
        self.opened("Q10", ttl="2h")
        self.opened("Q20", ttl="1h")
        self.opened("Q30", ttl="3h", **{"from": "kit-release"})
        self.store_rows()
        base = self.queue()
        self.assertEqual(self.ids(base), ["Q20", "Q10"])
        self.slots.unlink()
        config = Path(self.state, "decisions-ui.json")
        past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        config.write_text(json.dumps({"releaseQueue": {"until": past, "lanes": ["kit-"]}}))
        self.assertEqual(self.queue(), base)
        self.slots.unlink()
        config.write_text(json.dumps({"releaseQueue": {"until": "soon", "lanes": "kit-"}}))
        bad = self.queue()
        self.assertEqual(self.ids(bad), ["Q20", "Q10"])
        self.assertIn("Invalid releaseQueue setting. Release push is off.", bad)

    def test_release_command_status_errors_and_preserves_settings(self):
        config = Path(self.state, "decisions-ui.json")
        config.write_text('{"notify": false, "quietQueue": true}')
        self.assertIn("Release push is off.", self.release().stdout)
        bad = self.release("on", "--for", "soon")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("--for takes a duration", bad.stderr + bad.stdout)
        huge = self.release("on", "--for", "9999999d")
        self.assertEqual(huge.returncode, 1)
        self.assertIn("--for takes a duration", huge.stderr + huge.stdout)
        self.assertNotIn("Traceback", huge.stderr + huge.stdout)
        before = config.stat().st_mtime_ns
        self.assertIn("Release push is off.", self.release("off").stdout)
        self.assertEqual(config.stat().st_mtime_ns, before)  # off with nothing on writes nothing
        on = self.release("on", "--for", "90m", "--repo", "acme/widget", "--lane-prefix", "widget-",
                          name="ROUTE", role="route")
        self.assertEqual(on.returncode, 0, on.stdout + on.stderr)
        saved = self.config()
        self.assertEqual((saved["notify"], saved["quietQueue"]), (False, True))
        self.assertEqual((saved["releaseQueue"]["repos"], saved["releaseQueue"]["lanes"]),
                         (["acme/widget"], ["widget-"]))
        until = datetime.datetime.strptime(saved["releaseQueue"]["until"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
        left = until - datetime.datetime.now(datetime.timezone.utc)
        self.assertTrue(datetime.timedelta(minutes=88) < left <= datetime.timedelta(minutes=90), left)
        empty = self.release("on", "--lane-prefix", "")
        self.assertEqual(empty.returncode, 1)
        self.assertIn("--repo and --lane-prefix take a non-empty value", empty.stderr + empty.stdout)
        status = self.release()
        self.assertRegex(status.stdout, r"Release push on until .*: repos acme/widget; lanes widget-")
        self.assertEqual(self.release("off").returncode, 0)
        self.assertEqual(self.config(), {"notify": False, "quietQueue": True})

    def test_docs_name_the_release_switch(self):
        for name in ("README.md", "INTERFACES.md", "CHANGELOG.md"):
            with self.subTest(doc=name):
                self.assertIn("fleet decisions queue release", Path(ROOT, name).read_text())
        self.assertIn("Release push: release calls first.",
                      Path(ROOT, "skills/running-the-decisions-desk/SKILL.md").read_text())

    def test_release_call_classifier(self):
        push = {"repos": ["tmux-agent-fleet-kit", "acme/widget"], "lanes": ["kit-"]}
        cases = [
            ({"from": "kit-release"}, True),
            ({"from": "ROUTE", "source": "kit-docs"}, True),
            ({"from": "ROUTE", "askers": ["lane-a", "kit-docs"]}, True),
            ({"from": "lane-a", "subject": {"ref": "someone/tmux-agent-fleet-kit#5", "headSha": "a" * 40}}, True),
            ({"from": "lane-a", "subject": {"ref": "acme/widget#12", "state": "open"}}, True),
            ({"from": "lane-a", "subject": {"ref": "acme/widget-docs#12"}}, False),
            ({"from": "lane-a", "subject": {"ref": "other/acme/widget#1"}}, False),
            ({"from": "ROUTE", "source": "human"}, False),  # kit work relayed by ROUTE with no subject: a known miss
            ({"from": "ROUTE", "source": "ROUTE@other"}, False),
            ({"from": "lane-a", "source": "kitchen"}, False),
        ]
        for row, expected in cases:
            with self.subTest(row=row):
                self.assertIs(queue.release_call(row, push), expected)


if __name__ == "__main__":
    unittest.main()
