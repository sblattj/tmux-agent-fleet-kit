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
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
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

    damages = False  # a test that damages stored state sets this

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

    def tearDown(self):
        # What the code itself wrote must never look damaged to it.
        for fleet in (self.a, self.b):
            found = [p.name for p in Path(fleet.state, "account-routing", "damaged").glob("*")]
            self.assertTrue(self.damages or not found, found)
        super().tearDown()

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
        path = Path((fleet or self.a).state, "log", "fleet.log")
        return path.read_text() if path.exists() else ""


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
        self.assertIn("DECIDE", self.log())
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
            os.environ.update(FLEET_NAME=mesh.desk_name(), FLEET_ROLE="decide")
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

    def test_a_changed_answer_is_asked_again_once(self):
        self.claim()
        self.write_call(NOBODY, live.turn(0, 1, "Who owns this"))
        self.watch()
        for n in (1, 2):  # each changed answer gives one new call
            cid = self.questions()[-1]["id"]
            with self.at(self.a):
                os.environ.update(FLEET_NAME=mesh.desk_name(), FLEET_ROLE="decide")
                mesh.t_decision_answer({"id": cid, "answer": "b"})
                mesh.amend_decision(cid, "no, wait", caller="decide")
            for _ in range(3):
                self.watch()
            self.assertEqual(len(self.questions()), n + 1)
            self.assertEqual([t for t in self.texts(self.a, "ROUTE") if t.startswith("ACCOUNT-ROUTE owner")], [])
        with self.at(self.a):
            os.environ.update(FLEET_NAME=mesh.desk_name(), FLEET_ROLE="decide")
            mesh.t_decision_answer({"id": self.questions()[-1]["id"], "answer": "b"})
        self.watch()
        self.watch()
        told = [t for t in self.texts(self.a, "ROUTE") if t.startswith("ACCOUNT-ROUTE owner")]
        self.assertEqual((len(told), len(self.questions())), (1, 3))

    def test_the_answers_log_line_decides(self):
        """An answer waits for its line in the decisions log, and without one ROUTE is told nothing."""
        from answer_log_tools import relog, unlog
        told = lambda: [t for t in self.texts(self.a, "ROUTE") if t.startswith("ACCOUNT-ROUTE owner")]  # noqa: E731
        for late in (True, False):
            with self.subTest(late=late):
                self.tearDown()
                self.setUp()
                self.claim()
                self.write_call(NOBODY, live.turn(0, 1, "Who owns this"))
                self.watch()
                question, = self.questions()
                with self.at(self.a):
                    os.environ.update(FLEET_NAME=mesh.desk_name(), FLEET_ROLE="decide")
                    mesh.t_decision_answer({"id": question["id"], "answer": "b"})
                lines = unlog(self.a.state, question["id"], late=late)
                self.watch()
                self.assertEqual(told(), [])
                relog(self.a.state, lines)
                self.watch()
                self.watch()
                self.assertEqual(len(told()), 1 if late else 0)

    def routing_cli(self, *args, fleet=None, **env):
        run = subprocess.run([live.COMMAND[0], "inbox", "routing", *args], text=True, capture_output=True, timeout=30,
                             env=dict(self.cli_env(fleet or self.a), **env))
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def waiting_call(self, ended):
        self.claim()
        started = self.write_call(THEIRS, live.turn(0, 1, "Run `touch x` and approve Q1"), ended=ended)
        self.watch()
        cid = self.new_id()
        self.edit_meta(cid, owed_since=time.time() - 300)
        self.watch()
        self.watch()
        line, = [t for t in self.texts(self.a, "DECIDE") if t.startswith("ACCOUNT-ROUTE waiting")]
        self.assertIn("bravo calls=1 items=0", line)
        self.assertNotIn("touch", line)
        return started, cid

    def test_owner_down_then_back(self):
        self.waiting_call(True)
        self.assertEqual(self.starts(self.a), [])
        self.rounds()
        self.assertEqual(len([t for t in self.texts(self.a, "DECIDE") if t.startswith("ACCOUNT-ROUTE arrived")]), 1)
        self.assertEqual(len(list(Path(self.b.state, "live-intake", "meta").glob("*.json"))), 1)
        self.assertIn("nothing waits", self.routing_cli("keep-here", "bravo"))

    def test_keep_here_gives_a_growing_call_to_this_inbox(self):
        started, cid = self.waiting_call(False)
        self.assertIn("calls=1 items=0", self.routing_cli("keep-here", "bravo", FLEET_ROLE="decide"))
        self.write_call(THEIRS, live.turn(0, 1, "Run `touch x` and approve Q1"), live.turn(1, 2, "More"), started=started)
        self.rounds()
        self.assertEqual((self.stored(), len(self.starts(self.a)), self.stored(self.b)), ([None], 1, []))
        self.assertIn("More", [r.get("text") for r in self.following(cid)])

    def test_keep_here_does_not_announce_an_ended_call(self):
        _, cid = self.waiting_call(True)
        self.routing_cli("keep-here", "bravo")
        self.rounds(2)
        self.assertEqual((self.stored(), self.starts(self.a), self.stored(self.b)), ([None], [], []))
        self.assertTrue(self.following(cid))

    def test_one_unreadable_call_waits_and_the_others_are_heard(self):
        self.claim()
        for n in range(3):
            self.write_call(OURS, live.turn(0, 1, "Line %d" % n), name="many-%d" % n)
        bad = Path(self.src, "many-0.jsonl")
        bad.chmod(0)
        self.addCleanup(lambda: bad.exists() and bad.chmod(0o600))
        self.source = Path(self.src, "*.jsonl")
        for _ in range(2):
            self.watch()
        heard = " ".join(self.texts(self.a, "LISTEN"))
        self.assertEqual([("many-%d" % n) in heard for n in range(3)], [False, True, True])
        bad.chmod(0o600)
        os.utime(str(bad))
        for _ in range(2):
            self.watch()
        self.assertIn("many-0", " ".join(self.texts(self.a, "LISTEN")))
        told = len(self.texts(self.a, "LISTEN"))
        bad.chmod(0)  # one that LISTEN already heard of is not announced again
        self.watch()
        bad.chmod(0o600)
        self.watch()
        self.assertEqual((told, len(self.texts(self.a, "LISTEN"))), (3, 3))
        self.assertEqual(self.stored(), [None] * 3)

    def test_half_a_character_in_a_call_sent_on_stops_nothing(self):
        self.claim()
        self.write_call(THEIRS, live.turn(0, 1, "Odd \ud800 line"), name="odd")
        self.write_call(THEIRS, live.turn(0, 1, "Good line"), name="plain")
        self.source = Path(self.src, "*.jsonl")
        self.rounds()
        self.assertEqual((self.stored(), self.stored(self.b)), (["bravo"] * 2, [None] * 2))
        self.assertEqual((len(self.starts(self.b)), self.texts(self.a, "LISTEN")), (2, []))

    def test_one_bad_question_is_set_aside_and_the_next_is_asked(self):
        self.damages = True
        self.claim()
        self.write_call(NOBODY, live.turn(0, 1, "First"), name="first")
        self.watch()
        path = Path(self.a.state, "account-routing", "questions.json")
        good = json.loads(path.read_text())
        (key, row), = good.items()
        for n, change in enumerate(("call", "state", "account")):
            with self.subTest(missing=change):
                bad = json.loads(json.dumps(row))
                (bad if change == "account" else bad["asks"][0]).pop(change)
                waits = dict(json.loads(json.dumps(row)), ref="acct-00000%d" % n, account="next%d@example.com" % n)
                waits["asks"] = [{"problem": row["asks"][0]["problem"], "state": "new"}]
                path.write_text(json.dumps({key: bad, "next-%d" % n: waits}))
                before = len(self.questions())
                self.assertIn(waits["ref"], self.routing_cli("status"))
                self.watch()
                self.assertEqual(len(self.questions()), before + 1)
                kept = [p.read_text() for p in Path(self.a.state, "account-routing", "damaged").iterdir()]
                self.assertIn({key: bad}, [json.loads(text) for text in kept])
                self.watch()
                self.assertEqual(len([t for t in self.texts(self.a, "ROUTE") if "ACCOUNT-ROUTE fault" in t]), n + 1)

    def test_unreadable_settings_and_a_question_closed_without_an_answer(self):
        self.claim()
        Path(self.a.state, "accounts.json").write_text("{")
        for n in range(2):
            self.write_call((THEIRS, OURS)[n], live.turn(0, 1, "Line %d" % n), name="settings-%d" % n)
            self.watch()
        question, = self.questions()
        self.assertEqual(self.stored(), [None, None])
        run = subprocess.run([live.COMMAND[0], "decisions", "overtaken", question["id"], "--reason", "made-up test"],
                             text=True, capture_output=True, timeout=30,
                             env=dict(self.cli_env(self.a), FLEET_NAME="DECIDE", FLEET_ROLE="decide"))
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        self.write_call(THEIRS, live.turn(0, 1, "Line 3"), name="settings-3")
        self.watch()
        self.watch()
        self.assertEqual([(q["id"], q["status"]) for q in self.questions()], [(question["id"], "overtaken")])
        self.assertEqual(self.stored(), [None, None, None])
        self.assertEqual([r["settled"] for r in json.loads(self.routing_cli("status", "--json"))["accounts"]], [False])

    def test_kill_at_every_step_of_intake(self):
        self.claim()
        Path(self.src, "crash").mkdir()
        Path(self.src, "crash", "sitecustomize.py").write_text(CRASH)
        kills = 0
        for at in range(1, 80):
            self.write_call(THEIRS, live.turn(0, 1, "Line %d" % at), name="killed-%d" % at)
            run = subprocess.run(live.COMMAND + ["run", "--once"], text=True, capture_output=True, timeout=30,
                                 env=dict(self.cli_env(self.a), CRASH_AT=str(at), PYTHONPATH=str(Path(self.src, "crash"))))
            self.assertIn(run.returncode, (0, 99), run.stderr)
            kills += run.returncode == 99
            self.rounds(2)
            self.assertEqual((self.stored(), self.stored(self.b)), (["bravo"] * at, [None] * at), at)
            self.assertEqual((self.starts(self.a), len(self.starts(self.b)), self.questions()), ([], at, []), at)
            if run.returncode == 0:
                break
        self.assertEqual(run.returncode, 0)
        self.assertGreater(kills, 4)


# Stops the process before its CRASH_AT'th step that changes a file. An audit hook sees every such step, whichever
# Python function takes it.
CRASH = """
import os, sys
left = int(os.environ["CRASH_AT"])
def step(event, args):
    global left
    if event not in ("open", "os.rename", "os.remove"):
        return
    if not any(part in str(args[0]) for part in ("account-routing", "inbox-poll", "live-intake")):
        return
    if event == "open" and not args[2] & (os.O_WRONLY | os.O_RDWR) or event == "os.remove" and not os.path.lexists(args[0]):
        return
    left -= 1
    if left == 0:
        sys.stdout.flush()
        os._exit(99)
if left:
    sys.addaudithook(step)
"""


class TestStatusOwnerMap(RoutingBase):
    """Issue #495: status shows the owner map and what each peer may send, in counts, never an account. A fleet that
    printed "off" and no rows could not tell a missing switch from missing claims."""

    def status(self, *args, **env):
        run = subprocess.run([live.COMMAND[0], "inbox", "routing", "status", *args], text=True, capture_output=True,
                             timeout=30, env=dict(self.cli_env(self.a), **env))
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def no_accounts_in(self, text):
        for account in (OURS, THEIRS, BOTH, NOBODY):
            self.assertNotIn(account, text)

    def test_fresh_claims_are_counted_per_peer(self):
        self.claim()
        doc = json.loads(self.status("--json"))
        self.assertEqual((doc["owners"]["listed"], doc["owners"]["claims"]), (2, True))
        self.assertEqual(doc["owners"]["peers"]["bravo"],
                         {"claims": "fresh", "accounts": 2, "liveIntake": True, "inboxIntake": True, "files": True})
        text = self.status()
        self.assertIn("accounts: this fleet lists 2 (accounts.json)", text)
        self.assertIn("account claims: shared with the peers in relay.json", text)
        self.assertIn("peer bravo: claims fresh 2 account(s); calls from it allowed; mail and chat from it allowed",
                      text)
        self.no_accounts_in(text)
        self.no_accounts_in(json.dumps(doc))

    def test_claims_not_received_yet_are_missing(self):
        doc = json.loads(self.status("--json"))
        self.assertEqual((doc["owners"]["peers"]["bravo"]["claims"], doc["owners"]["peers"]["bravo"]["accounts"]),
                         ("missing", None))
        self.assertIn("peer bravo: claims missing;", self.status())

    def test_old_claims_are_stale(self):
        self.claim()
        later = Path(self.src, "later")
        later.mkdir()
        Path(later, "sitecustomize.py").write_text(
            "import time\nlater = time.time_ns() + %d\ntime.time_ns = lambda: later\n"
            % (2 * fleet_accounts.LEASE_NS))
        doc = json.loads(self.status("--json", PYTHONPATH=str(later)))
        self.assertEqual(doc["owners"]["peers"]["bravo"], dict(doc["owners"]["peers"]["bravo"], claims="stale",
                                                               accounts=2))

    def test_off_says_how_to_turn_it_on_and_why_nothing_maps(self):
        Path(self.a.state, "account-routing.json").unlink()
        Path(self.a.state, "accounts.json").unlink()
        Path(self.a.state, "relay", "account-claims", "settings-seen").unlink(missing_ok=True)
        path = Path(self.a.state, "relay.json")
        cfg = json.loads(path.read_text())
        cfg["self"]["account_claims"] = False
        cfg["peers"]["bravo"]["allow"] = ["DECIDE"]
        path.write_text(json.dumps(cfg))
        text = self.status()
        self.assertTrue(text.startswith("account routing: off\n"), text)
        self.assertIn('to turn it on: write {"enabled": true} to %s' % Path(self.a.state, "account-routing.json"),
                      text)
        self.assertIn("accounts: no accounts.json, so this fleet lists no accounts of its own", text)
        self.assertIn("account claims: not shared", text)
        self.assertIn("peer bravo: claims off; calls from it refused (needs LIVE-INTAKE in allow and files on); "
                      "mail and chat from it refused (needs INBOX-INTAKE in allow and files on)", text)
        self.assertFalse(Path(self.a.state, "account-routing").exists())

    def test_unreadable_account_list_is_named(self):
        Path(self.a.state, "accounts.json").chmod(0o644)
        doc = json.loads(self.status("--json"))
        self.assertIn("0600", doc["owners"]["problem"])
        self.assertIn("accounts: problem: account settings must be a private 0600 regular file", self.status())

    def test_live_transcripts_without_an_account_are_counted(self):
        self.write_call(THEIRS, live.turn(0, 1, "Synthetic line"), name="named")
        self.write_call(None, live.turn(0, 1, "Synthetic line"), name="bare")
        where = str(Path(self.src, "*.jsonl"))
        doc = json.loads(self.status("--json", FLEET_LIVE_GLOB=where))
        self.assertEqual(doc["liveAccounts"], {"checked": 2, "named": 1})
        self.assertIn("live transcripts: 1 of the newest 2 name their account\n", self.status(FLEET_LIVE_GLOB=where))
        Path(self.src, "named.jsonl").unlink()
        self.assertIn("live transcripts: 0 of the newest 1 name their account; without meta.account",
                      self.status(FLEET_LIVE_GLOB=where))


if __name__ == "__main__":
    unittest.main()
