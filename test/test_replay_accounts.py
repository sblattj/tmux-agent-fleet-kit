"""Replay live calls across two fleets with INBOX's real on/off switch, and an account conflict up to its answer.

Account routing, live intake and INBOX's settings have their own tests, where the switch is a stand-in. Here one call is
heard by both fleets, a fleet's switch goes off and on while a call runs, and an account that two fleets list is asked
about and answered in DECIDE's quiet queue. The relay and the panes are stand-ins.
Run: python3 -m unittest test/test_replay_accounts.py
"""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_account_routing as R  # noqa: E402
live = R.live
FLEET = live.COMMAND[0]


class ReplayAccounts(R.RoutingBase):
    def setUp(self):
        super().setUp()
        self.switch = Path(FLEET)  # the real `fleet inbox source-enabled live`, not the fixture's script
        for fleet in (self.a, self.b):
            self.live(fleet, True)
        self.claim()

    def fleet(self, fleet, *argv, code=0, **env):
        p = subprocess.run([FLEET, *argv], env=dict(self.cli_env(fleet), **env), capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout

    def live(self, fleet, on):
        path = Path(self.fleet(fleet, "inbox", "path").strip())
        self.assertIn(fleet.root, str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[switches]\nlive = %s\n" % str(on).lower())
        self.fleet(fleet, "inbox", "source-enabled", "live", code=0 if on else 1)

    def desk(self, *argv):
        return self.fleet(self.a, "decisions", *argv, FLEET_NAME="DECIDE", FLEET_ROLE="decide")

    def events(self, fleet):
        return [(r["event"], r.get("text")) for r in self.following(self.new_id(fleet), fleet=fleet)]

    def test_each_call_is_announced_once_by_the_fleet_that_owns_the_account(self):
        for account, owner, other in ((R.THEIRS, self.b, self.a), (R.OURS, self.a, self.b)):
            with self.subTest(owner=owner.name):
                before = len(self.starts(owner)), len(self.starts(other))
                self.write_call(account, live.turn(0, 1, "First line"), name="call-" + owner.name)
                self.rounds()
                self.rounds()
                self.assertEqual((len(self.starts(owner)), len(self.starts(other))), (before[0] + 1, before[1]))
        self.assertEqual(self.questions(), [])

    def test_a_call_that_runs_while_the_owner_is_switched_off_arrives_whole_after_it(self):
        started = self.write_call(R.THEIRS, live.turn(0, 1, "Before"))
        self.rounds()
        self.assertEqual(self.events(self.b), [("start", None), ("line", "Before")])
        self.live(self.b, False)
        self.write_call(R.THEIRS, live.turn(0, 1, "Before"), live.turn(1, 2, "While off"), started=started)
        self.rounds()
        stored = Path(self.b.state, "live-intake", "calls", self.new_id(self.b) + ".jsonl")
        self.assertNotIn("While off", stored.read_text())
        self.assertEqual((len(self.starts(self.b)), self.starts(self.a)), (1, []))
        self.live(self.b, True)
        self.edit_meta(self.new_id(self.a), queue_after=0)  # the sender's wait after the refusal is over
        self.rounds()
        self.rounds()  # nothing new was said: the refused line itself has to come
        self.assertEqual(self.events(self.b), [("start", None), ("line", "Before"), ("line", "While off")])
        self.write_call(R.THEIRS, live.turn(0, 1, "Before"), live.turn(1, 2, "While off"), live.turn(2, 3, "After"),
                        started=started, ended=True)
        self.rounds()
        self.rounds()
        self.assertEqual(self.events(self.b), [("start", None), ("line", "Before"), ("line", "While off"),
                                               ("line", "After"), ("end", None)])
        self.assertEqual((len(self.starts(self.b)), self.starts(self.a)), (1, []))

    def test_a_conflict_stays_here_with_one_question_and_its_answer_reaches_route_once(self):
        self.write_call(R.BOTH, live.turn(0, 1, "Whose call"))
        self.rounds()
        question, = self.questions()
        shown = self.desk("queue", "--receipt")
        self.assertIn(question["id"], shown)
        self.assertNotIn("example.com", shown)
        self.assertEqual((len(self.starts(self.a)), self.starts(self.b)), (1, []))
        receipt = re.findall(r"^View receipt: (\S+)$", shown, re.M)[-1]
        self.desk("queue", "input", "--shown", receipt, "--", "b")
        self.rounds()
        self.write_call(R.BOTH, live.turn(0, 1, "Same account again"), name="second")
        self.rounds()
        told = [t for t in self.texts(self.a, "ROUTE") if t.startswith("ACCOUNT-ROUTE owner")]
        self.assertEqual((len(told), len(self.questions()), self.starts(self.b)), (1, 1, []))
        self.assertNotIn("example.com", told[0])
        self.assertEqual(len(self.starts(self.a)), 2)

    def test_texts_stay_here_while_the_same_accounts_call_and_mail_go_to_its_owner(self):
        item = {"from": "Person", "body": "Can you check the widget?"}
        items = {"mail": [dict(item, id="m-1", subject="Widget", account=R.THEIRS)],
                 "texts": [dict(item, id="t-1", chat="Person", account=R.THEIRS), dict(item, id="t-2", chat="Person"),
                           dict(item, id="t-3", chat="Person", account=R.NOBODY)]}
        config = Path(self.fleet(self.a, "inbox", "path").strip())
        for name, rows in items.items():
            export = Path(self.a.root, name + ".jsonl")
            export.write_text("".join(json.dumps(r) + "\n" for r in rows))
            with config.open("a") as out:
                out.write("[sources.%s]\ncmd = %s\n" % (name, json.dumps(["cat", str(export)])))
        self.write_call(R.THEIRS, live.turn(0, 1, "First line"))
        shown = []
        for _ in range(2):
            shown += [json.loads(x) for x in self.fleet(self.a, "inbox", "poll", "--json").splitlines()]
            self.rounds()
        self.assertEqual([r.get("id") for r in shown], ["t-1", "t-2", "t-3"], shown)
        there = [json.loads(x) for x in self.fleet(self.b, "inbox", "poll", "--json").splitlines()]
        self.assertEqual([(r.get("source"), str(r.get("id")).split("~")[0]) for r in there], [("relay-mail", "m-1")])
        self.assertEqual((len(self.starts(self.b)), self.starts(self.a), self.questions()), (1, [], []))


if __name__ == "__main__":
    unittest.main()
