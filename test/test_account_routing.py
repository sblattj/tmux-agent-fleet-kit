"""Account routing through bin/fleet: scratch fleets, made-up accounts, the sealed relay protocol in memory."""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_live_intake as live  # noqa: E402
from test_relay import FakeClient, relay  # noqa: E402
import fleet_accounts  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

OURS = "ours@example.com"
THEIRS = "theirs@example.com"
NOBODY = "nobody@example.com"
BOTH = "both@example.com"


class RoutingBase(live.TestLiveIntake):
    """Alpha reads the sources; bravo owns THEIRS. The inherited tests are dropped below."""

    def setUp(self):
        super().setUp()
        for name in ("FLEET_NAME", "FLEET_ROLE"):  # the suite may run inside a lane
            if name in os.environ:
                self.addCleanup(os.environ.__setitem__, name, os.environ.pop(name))
        lanes = ["LIVE-INTAKE", "INBOX-INTAKE", "DECIDE"]
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": lanes}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": lanes}})
        for fleet in (self.a, self.b):
            path = Path(fleet.state, "relay.json")
            cfg = json.loads(path.read_text())
            cfg["self"]["account_claims"] = True
            path.write_text(json.dumps(cfg))
            for desk, pane in (("ROUTE", "%7"), ("DECIDE", "%8")):
                fleet.roster[desk] = dict(name=desk, cli="claude", mode="desk", pane=pane, status="live")
            Path(fleet.bin, "tmux.panes").write_text("%5\n%6\n%7\n%8\n")
            fleet.write_roster()
            Path(fleet.state, "live-nudge.json").write_text('{"inbox": true}')
            self.routing(fleet)
        self.accounts(self.a, OURS, BOTH)
        self.accounts(self.b, THEIRS, BOTH)

    def routing(self, fleet, text='{"enabled": true}'):
        path = Path(fleet.state, "account-routing.json")
        path.write_text(text)
        path.chmod(0o600)

    def accounts(self, fleet, *names):
        path = Path(fleet.state, "accounts.json")
        path.write_text(json.dumps({"accounts": names}))
        path.chmod(0o600)

    def claim(self, owner=None, reader=None):
        """The owner's signed account list reaches the reader."""
        owner, reader = owner or self.b, reader or self.a
        with self.at(owner):
            cfg = relay.load_config()
            for path in Path(owner.state, "relay").glob("account-claims/*/*/outgoing.json"):
                path.unlink()
            fleet_accounts.Publisher().publish(cfg, FakeClient(self.relay, relay.relay_token(cfg)))
        self.pump(reader)

    def write_call(self, account=None, *turns, ended=False, started=None, name=None):
        if name:
            self.source = Path(self.src, name + ".jsonl")
        now = time.time()
        meta = {"started": now - 5 if started is None else started, "updated": now, "ended": ended}
        if account is not None:
            meta["account"] = account
        tmp = self.source.with_suffix(".tmp")
        turns = [dict(t, t=meta["started"] + t["t"]) for t in turns]
        tmp.write_text("".join(json.dumps(r) + "\n" for r in [{"meta": meta}, *turns]))
        tmp.replace(self.source)
        return meta["started"]

    def watch(self, fleet=None):
        return self.run_cli("run", "--once", fleet=fleet or self.a)

    def rounds(self, n=4):
        for _ in range(n):
            self.watch(self.a)
            self.pump(self.a)
            self.pump(self.b)
            self.watch(self.b)
        self.pump(self.a)
        self.watch(self.a)

    def questions(self, fleet=None):
        with self.at(fleet or self.a):
            return [d for d in mesh.decisions() if str(d.get("question")).startswith("Account ")]

    def stored(self, fleet=None):
        out = []
        for path in Path((fleet or self.a).state, "live-intake", "meta").glob("*.json"):
            out.append(json.loads(path.read_text())["destination"])
        return out

    def tee(self, text, fleet=None, **env):
        run = subprocess.run(live.COMMAND + ["tee"], input=text, text=True, capture_output=True, timeout=30,
                             env=dict(self.cli_env(fleet or self.a), **env))
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def log(self, fleet=None):
        return "".join(p.read_text() for p in Path((fleet or self.a).state).glob("*.log"))


for _name in dir(live.TestLiveIntake):
    if _name.startswith("test_"):
        setattr(RoutingBase, _name, None)


class TestCalls(RoutingBase):
    def test_owned_call_arrives_once_at_the_owner_with_names(self):
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "Synthetic line", "Speaker A"))
        self.rounds()
        self.assertEqual(self.stored(), ["bravo"])
        self.assertEqual((self.starts(self.a), self.texts(self.a, "LISTEN"), self.questions()), ([], [], []))
        self.assertEqual(len(self.starts(self.b)), 1)
        cid = self.new_id(self.b)
        self.assertEqual([r.get("speaker") for r in self.following(cid, fleet=self.b)][1:], ["Speaker A"])

    def test_locally_owned_call_stays_and_listen_is_told(self):
        self.claim()
        self.write_call(OURS, live.turn(0, 1, "Synthetic line"))
        self.rounds(2)
        self.assertEqual(self.stored(), [None])
        self.assertEqual((len(self.starts(self.a)), self.starts(self.b), self.questions()), (1, [], []))
        message, = self.texts(self.a, "LISTEN")
        self.assertIn("--format jsonl", message)

    def test_off_is_as_before(self):
        self.claim()
        for n, text in enumerate((None, '{"enabled": false}', '{"enabled": "yes"}', '{}')):
            with self.subTest(switch=text):
                if text is None:
                    Path(self.a.state, "account-routing.json").unlink()
                else:
                    self.routing(self.a, text)
                self.write_call(THEIRS, live.turn(0, 1, "Synthetic line"), name="off-%d" % n)
                before = len(self.texts(self.a, "LISTEN"))
                self.watch()
                self.assertEqual(set(self.stored()), {None})
                added = self.texts(self.a, "LISTEN")[before:]
                self.assertEqual(len(added), 1)
                self.assertNotIn("jsonl`", added[0])
                self.assertFalse(Path(self.a.state, "account-routing").exists())
        self.assertEqual(self.starts(self.b), [])

    def test_unsettled_owners_stay_with_one_question_each(self):
        self.claim()
        cases = {"unknown": NOBODY, "conflict": BOTH, "missing": None, "malformed": "not an account"}
        for round_ in range(2):
            for name, account in cases.items():
                self.write_call(account, live.turn(0, 1, "Call %s %d" % (name, round_)), name="%s-%d" % (name, round_))
                self.watch()
                self.watch()
        self.assertEqual(self.stored(), [None] * 8)
        self.assertEqual(len(self.texts(self.a, "LISTEN")), 8)
        asked = self.questions()
        self.assertEqual(len(asked), 3)  # the two calls without a usable account share their source
        everything = json.dumps(asked) + json.dumps(self.texts(self.a, "DECIDE")) + self.log()
        self.assertNotIn("example.com", everything)
        self.assertIn("this answer alone moves nothing", json.dumps(asked[0]["options"]))

    def test_participant_address_changes_nothing(self):
        self.claim()
        self.write_call(OURS, live.turn(0, 1, "Write to " + THEIRS, THEIRS))
        self.watch()
        self.assertEqual(self.stored(), [None])

    def test_incomplete_is_held_then_settled(self):
        # Control: bravo's list has not arrived yet.
        started = self.write_call(THEIRS, live.turn(0, 1, "Held line"))
        run = self.watch()
        self.assertEqual(run.stderr, "")
        self.assertEqual((self.stored(), self.texts(self.a, "LISTEN"), self.questions()), ([], [], []))
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "Held line"), started=started)
        self.watch()
        self.assertEqual((self.stored(), self.texts(self.a, "LISTEN"), self.questions()), (["bravo"], [], []))

    def test_incomplete_for_too_long_stays_with_one_question(self):
        self.write_call(THEIRS, live.turn(0, 1, "Old line"), started=time.time() - 95)
        self.watch()
        self.assertEqual((self.stored(), len(self.questions())), ([None], 1))
        # The account has a question now, so the next call is not held.
        self.write_call(THEIRS, live.turn(0, 1, "New line"), name="next")
        self.watch()
        self.assertEqual((self.stored(), len(self.questions())), ([None, None], 1))

    def test_claim_change_does_not_move_a_running_call(self):
        self.claim()
        started = self.write_call(THEIRS, live.turn(0, 1, "First"))
        self.rounds(2)
        self.accounts(self.b)
        self.accounts(self.a, THEIRS)
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "First"), live.turn(1, 2, "Second"), started=started)
        self.rounds()
        self.assertEqual(self.stored(), ["bravo"])
        self.assertIn("Second", [r.get("text") for r in self.following(self.new_id(self.b), fleet=self.b)])
        self.write_call(THEIRS, live.turn(0, 1, "Later call"), name="later")
        self.watch()
        self.assertEqual(sorted(map(str, self.stored())), ["None", "bravo"])

    def test_call_listen_already_follows_stays(self):
        self.claim()
        self.routing(self.a, "{}")
        Path(self.a.state, "live-nudge.json").write_text("{}")
        self.write_call(THEIRS, live.turn(0, 1, "Already heard"))
        self.watch()
        self.assertEqual(len(self.texts(self.a, "LISTEN")), 1)
        self.routing(self.a)
        Path(self.a.state, "live-nudge.json").write_text('{"inbox": true}')
        self.watch()
        self.assertEqual(self.stored(), [None])

    def test_damaged_switch_routes_nothing_and_tells_route_once(self):
        self.claim()
        self.routing(self.a, "{broken")
        self.write_call(THEIRS, live.turn(0, 1, "Stays"))
        self.watch()
        self.watch()
        self.assertEqual(self.stored(), [None])
        self.assertEqual(len([t for t in self.texts(self.a, "ROUTE") if t.startswith("ACCOUNT-ROUTE fault")]), 1)

    def test_no_peers_asks_nothing(self):
        self.a.configure({})
        self.write_call(NOBODY, live.turn(0, 1, "Alone"))
        self.watch()
        self.assertEqual((self.stored(), self.questions(), len(self.texts(self.a, "LISTEN"))), ([None], [], 1))

    def events(self):
        return "".join(json.dumps({"event": "line", "session": self.source.stem, "text": t}) + "\n" for t in "xy")

    def test_tee_holds_drops_and_passes(self):
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "Away"), name="away")
        self.watch()
        self.assertEqual(self.tee(self.events()), "")
        self.routing(self.a, "{}")
        self.assertEqual(self.tee(self.events()), self.events())  # control: off
        self.routing(self.a)
        self.assertEqual(self.tee("plain text line\n"), "plain text line\n")
        self.write_call(OURS, live.turn(0, 1, "Here"), name="here")
        self.watch()
        self.assertEqual(self.tee(self.events()), self.events())

    def test_tee_waits_for_intake(self):
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "Away"))
        tee = subprocess.Popen(live.COMMAND + ["tee"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                               env=self.cli_env(self.a))
        tee.stdin.write(self.events())
        tee.stdin.close()
        time.sleep(1)
        self.assertIsNone(tee.poll(), "tee did not hold an unsettled call")
        self.watch()
        self.assertEqual(tee.stdout.read(), "")
        self.assertEqual(tee.wait(timeout=10), 0)
        tee.stdout.close()

    def test_call_that_is_never_settled_is_heard_and_stays(self):
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "No watcher runs"))
        self.assertEqual(self.tee(self.events(), FLEET_LIVE_ROUTE_WAIT_SECS="0.1"), self.events())
        self.watch()
        self.assertEqual(self.stored(), [None])

    def test_probe_hear_starts_nothing_from_a_call_that_went_away(self):
        self.claim()
        Path(self.a.state, "listener.json").write_text(json.dumps({"probe": {
            "minGapSec": 0, "callScope": "personal", "workOwners": ["acme"], "aliases": {"default": "acme/docs"}}}))
        for account, asks in ((THEIRS, 0), (OURS, 1)):
            self.write_call(account, live.turn(0, 1, "Probe line"), name="probe-%d" % asks)
            self.watch()
            heard = [{"event": "call_started", "session": self.source.stem, "clock": "10:00:00"},
                     {"event": "utterance", "session": self.source.stem, "clock": "10:00:10", "speaker": "Speaker A",
                      "text": "the date picker bug is PR 12"}]
            run = subprocess.run([live.COMMAND[0], "probe", "hear"], text=True, capture_output=True, timeout=60,
                                 input="".join(json.dumps(e) + "\n" for e in heard),
                                 env=dict(self.cli_env(self.a), FLEET_NAME="LISTEN", FLEET_ROLE="listen",
                                          FLEET_LIVE_SERVE_PATTERN="fleet-test-serve-495-%d" % os.getpid()))
            self.assertEqual(run.returncode, 0, run.stderr)
            got = [t for t in self.texts(self.a, "DECIDE") if t.startswith("PROBE-ASK")]
            self.assertEqual(len(got), asks, run.stdout + run.stderr)

    def test_hook_names_only_calls_that_stay(self):
        self.claim()
        for account, named in ((THEIRS, False), (OURS, True)):
            self.write_call(account, live.turn(0, 1, "Hook " + str(named)), name="hook-%s" % named)
            self.watch()
            run = subprocess.run(live.COMMAND + ["hook"], input="{}", text=True, capture_output=True, timeout=30,
                                 env=dict(self.cli_env(self.a), FLEET_PANE_RETRY="0"))
            self.assertEqual(str(self.source) in run.stdout, named, run.stdout + run.stderr)

    def test_answers_and_a_crash_after_the_call_was_opened(self):
        self.claim()
        self.write_call(NOBODY, live.turn(0, 1, "Who owns this"))
        self.watch()
        question, = self.questions()
        path = Path(self.a.state, "account-routing", "questions.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        saved = json.loads(path.read_text())
        row, = saved.values()
        row["asks"][0] = {"problem": "owner", "state": "new", "at": row["asks"][0]["at"]}
        path.write_text(json.dumps(saved))
        self.watch()
        self.assertEqual(len(self.questions()), 1)
        with self.at(self.a):
            os.environ["FLEET_NAME"] = mesh.desk_name()
            mesh.t_decision_answer({"id": question["id"], "answer": "b"})
        self.watch()
        self.watch()
        told = [t for t in self.texts(self.a, "ROUTE") if t.startswith("ACCOUNT-ROUTE owner")]
        self.assertEqual(len(told), 1)
        self.assertIn(row["ref"], told[0])
        self.assertNotIn(NOBODY, told[0])
        self.write_call(NOBODY, live.turn(0, 1, "Next day"), name="next-day")
        self.watch()
        self.assertEqual((self.stored(), len(self.questions())), ([None, None], 1))
        # The owner adds the account: later calls move, with no answer stored as an owner.
        self.accounts(self.b, THEIRS, NOBODY)
        self.claim()
        self.write_call(NOBODY, live.turn(0, 1, "Now owned"), name="owned")
        self.watch()
        self.assertEqual(sorted(map(str, self.stored())), ["None", "None", "bravo"])


if __name__ == "__main__":
    unittest.main()
