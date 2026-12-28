"""Lean tools, part 8 (#1166): the rules of a probe's ask that a real launch can't show at will: a yes that failed, a run
that was killed between two writes, a time or a record that is damaged, a probe that has reported, two asks for one tool.

Runs the kit's own functions on a state dir of its own; the mailbox's wake is a stub, its inbox is real.
PROBE_TOOLS_TEST_KIT runs another tree (a red run against an older commit).
Run: python3 -m unittest test/test_probe_ask_rules.py
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KIT = os.environ.get("PROBE_TOOLS_TEST_KIT") or ROOT
for k in list(os.environ):
    if k.startswith("FLEET_") or k in ("TMUX", "TMUX_PANE", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME"):
        del os.environ[k]
BASE = os.path.realpath(tempfile.mkdtemp(prefix="probe-rules."))
os.environ.update(FLEET_STATE=BASE + "/state", FLEET_CONFIG_DIR=BASE + "/config", HOME=BASE + "/home", FLEET_CLAUDE_JSON=BASE + "/claude.json",
                  FLEET_ROLES_FILE=BASE + "/config/roles.toml", FLEET_TMUX_SOCKET="probe-rules-%d" % os.getpid(),
                  FLEET_TOOLS_APPLY_SPAWN="0", FLEET_GOAL_REARM_SPAWN="0", FLEET_SIDE_WATCH_SPAWN="0")
sys.path.insert(0, os.path.join(KIT, "lib"))
import fleet_acp_check  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_probe as probe  # noqa: E402
import fleet_probe_contract as contract  # noqa: E402
import fleet_tools as sets  # noqa: E402
import fleet_tools_apply as apply  # noqa: E402
import fleet_tools_ask as asks  # noqa: E402
import fleet_tools_watch as watch  # noqa: E402

NOW = time.time()
UNANSWERED = asks.launch.UNANSWERED


def tearDownModule():
    shutil.rmtree(BASE, ignore_errors=True)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def an_ask(name="web", mins=0, state="open", i="T1", **more):
    return dict({"id": i, "name": name, "why": "x", "state": state, "at": iso(NOW - mins * 60), "by": "P1"}, **more)


def lane(role="probe", asked=(), answer=("base",), out=("advisor", "web", "mcp:docs"), adds=(), **more):
    return dict({"name": "P1", "role": role, "cli": "claude", "status": "live", "laneId": "L1", "session_id": "s", "dir": BASE,
                 "pane": "%1", "at": iso(NOW - 7200),
                 "tools": {"answer": answer if isinstance(answer, str) else list(answer), "out": list(out), "by": None, "at": None,
                           "adds": list(adds), "asks": list(asked)}}, **more)


class Rules(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(BASE + "/state", ignore_errors=True)
        for d in ("state/launch", "config", "home"):
            os.makedirs(os.path.join(BASE, d), exist_ok=True)
        open(BASE + "/config/roles.toml", "w").close()
        with open(BASE + "/config/mcp.json", "w") as f:
            json.dump({"servers": {"docs": {"command": "/bin/echo", "tools": ["docs_search"]}}, "roles": {"probe": ["docs"]}}, f)
        self.sent, self.broken, self.kill = [], False, False
        self.keys = keys = set()

        def deliver(frm, to, text, *a, **k):
            if self.broken:
                raise OSError("no mailbox")
            key = k.get("message_key")
            again = key and (to, key) in keys
            if not again:
                self.sent.append((to, text))
            keys.add((to, key))
            if self.kill:
                raise KeyboardInterrupt
            if not again or k.get("wake_existing"):
                self.woken.append(to)
            return "delivered x"
        self.woken = []
        for p in (mock.patch.object(mesh, "deliver", deliver), mock.patch.object(asks, "_answerer", lambda: ("route", "ROUTE"))):
            p.start()
            self.addCleanup(p.stop)
        self.question("running")

    def question(self, status, name="P1"):
        path = contract.state_paths(BASE + "/state")["rows"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(json.dumps(dict(contract.new_row(name, "o/r", name, "claude", iso(NOW - 7200)), status=status)) + "\n")

    def put(self, **rows):
        with open(BASE + "/state/roster.json", "w") as f:
            json.dump(rows, f)

    def row(self, name="P1"):
        with open(BASE + "/state/roster.json") as f:
            return json.load(f)[name]

    def ask_row(self, i="T1"):
        return next(a for a in self.row()["tools"]["asks"] if a["id"] == i)

    def run_(self, f, *a, **k):
        """-> (what it returned or raised, what it printed)"""
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                got = f(*a, **k)
            except (asks.Refused, asks.Nothing) as e:
                got = e
        return got, said.getvalue()

    def remind(self, mins=0):
        return self.run_(watch._remind, BASE + "/state", NOW + mins * 60)

    def heard(self, to, text):
        return sum(1 for t, x in self.sent if t == to and text in x)

    def holds(self, mins=0, name="P1"):
        r = self.row(name)
        try:
            return watch.holds(r, NOW + mins * 60, name)
        except TypeError:  # an older tree
            return watch.holds(r, NOW + mins * 60)


class Failed(Rules):
    def test_a_yes_that_failed_opens_the_ask_for_its_full_time_again(self):
        """Asked 32 minutes ago, yes at 25, and the reopen failed now."""
        m = dict(apply.new_mark(["web"], ["T1"], "", "route:ROUTE", [], "L1", {"web": ["web"]}))
        self.put(P1=lane(asked=[an_ask(mins=32, state="coming", answeredAt=iso(NOW - 420), answeredBy="route:ROUTE", answer="")],
                         adds=["web"], toolsPending=m))
        apply._give_back("P1", None, "the check failed", "telling", ["web"])
        self.assertEqual(self.ask_row()["state"], "open")
        self.remind(1)
        self.assertEqual(self.ask_row()["state"], "open", "closed one minute after ROUTE was told that it is open again")
        self.assertEqual(self.holds(35), "ask")
        self.remind(31)
        self.assertEqual(self.ask_row()["answeredBy"], "fleet:late")  # control: it does end
        self.assertEqual(self.holds(35), "")

    def test_a_worker_s_ask_stays_as_it_was(self):
        m = dict(apply.new_mark(["web"], ["T1"], "", "route:ROUTE", [], "L1", {"web": ["web"]}))
        self.put(P1=lane("worker", asked=[an_ask(mins=32, state="coming", answeredAt=iso(NOW), answeredBy="route:ROUTE", answer="")],
                         adds=["web"], toolsPending=m, out=["web"]))
        apply._give_back("P1", None, "the check failed", "telling", ["web"])
        self.assertEqual(sorted(self.ask_row()), ["at", "by", "id", "name", "state", "why"])


class OneAnswer(Rules):
    def late(self, name):
        self.put(P1=lane(asked=[an_ask(name, mins=31)]))
        self.remind()
        self.assertEqual(self.ask_row()["answeredBy"], "fleet:late")

    def test_a_wider_or_narrower_yes_after_the_close_is_refused(self):
        for asked, given in (("web", "all"), ("all", "web"), ("web", "web"), ("web", "advisor,web")):
            with self.subTest(asked=asked, given=given):
                self.late(asked)
                got, _ = self.run_(asks.add, "P1", given, "")
                self.assertIsInstance(got, asks.Refused)
                self.assertIn("closed unanswered", str(got))
                self.assertEqual((self.row()["tools"]["adds"], self.row().get("toolsPending")), ([], None))
        self.late("web")
        self.assertEqual(self.run_(asks.add, "P1", "advisor", "")[0], 0)  # control: another tool can still come

    def test_it_can_t_ask_for_the_same_under_a_wider_name(self):
        self.late("web")
        self.assertIsInstance(self.run_(asks.ask, "all", "x", lane="P1")[0], asks.Refused)
        self.assertEqual(self.run_(asks.ask, "advisor", "x", lane="P1")[0], 0)
        got, _ = self.run_(asks.ask, "all", "x", lane="P1")
        self.assertIsInstance(got, asks.Refused)
        for first, then in (("web", "all"), ("all", "web")):
            self.put(P1=lane(asked=[an_ask(first)]))
            got, _ = self.run_(asks.ask, then, "x", lane="P1")
            self.assertIsInstance(got, asks.Nothing)
            self.assertEqual(len(self.row()["tools"]["asks"]), 1)

    def test_no_advice_to_use_a_tool_it_does_not_have(self):
        self.put(P1=lane(answer=("base", "web"), out=[]))
        got = str(self.run_(asks.ask, "web", "x", lane="P1")[0])
        self.assertIn("didn't leave it out", got)
        self.assertNotIn("peer_send", got)

    def test_after_a_yes_to_a_part_of_all_everything_goes_as_after_a_plain_ask(self):
        seen = {}
        for name in ("all", "web"):
            self.sent.clear()
            self.keys.clear()
            got = seen[name] = {}
            start = lambda: (self.put(P1=lane(asked=[an_ask(name, mins=5)])), self.run_(asks.add, "P1", "web", "so"))
            start()
            row = self.row()
            m = row["toolsPending"]
            got["ask"] = (self.ask_row()["name"], self.ask_row()["state"], m["ids"], m["names"])
            got["wait"] = apply.agreed("P1", row, m, {})
            with mock.patch.object(apply, "_alive", lambda *a: False):
                got["opened"] = bool(apply._wanted("P1", row, m))
            row["tools"]["adds"] = []
            self.assertEqual(self.ask_row()["state"], "coming")
            apply._open_again(row, row["tools"], m["ids"])  # the yes failed
            self.assertEqual(row["tools"]["asks"][0]["state"], "open")
            row["toolsPending"] = None
            self.put(P1=row)
            self.remind(31)
            got["failed"] = (self.ask_row()["answeredBy"], self.heard("P1", "is closed"), self.heard("ROUTE", "T1 closed"))
            start()
            got["denied"] = self.run_(asks.deny, "T1", "no")[0], self.ask_row()["state"], self.row()["tools"]["adds"]
            start()
            row = self.row()
            row["toolsPending"] = None
            self.put(P1=row)
            got["lost"] = self.holds(0)
            self.run_(asks.add, "P1", "web", "again")
            got["said again"] = self.ask_row()["state"], self.row()["tools"]["adds"], bool(self.row().get("toolsPending"))
        self.assertEqual(seen["all"], seen["web"])
        self.assertEqual(seen["web"]["denied"][:2], (0, "denied"))
        self.assertEqual((seen["web"]["wait"], seen["web"]["opened"], seen["web"]["lost"]), (None, True, "add"))
        self.assertEqual(seen["web"]["failed"], ("fleet:late", 1, 1))

    def test_a_yes_to_a_name_whose_record_was_lost_is_the_answer_to_all_too(self):
        for answer in (("base",), UNANSWERED):
            with self.subTest(answer):
                self.put(P1=lane(answer=answer, adds=["web"], asked=[an_ask("all", mins=20)]))
                self.assertEqual(self.run_(asks.add, "P1", "web", "")[0], 0)
                self.assertEqual((self.ask_row()["name"], self.ask_row()["state"]), ("web", "coming"))
                self.assertEqual(self.row()["toolsPending"]["ids"], ["T1"])

    def test_a_worker_whose_yes_was_lost_still_hears_when_the_tool_is_there(self):
        for cli in ("claude", "codex", "kiro"):
            with self.subTest(cli):
                self.sent.clear()
                self.put(P1=lane(role="worker", cli=cli, answer=UNANSWERED, out=[],
                                 asked=[an_ask(state="coming", answeredAt=iso(NOW), answeredBy="route:ROUTE", answer="")]))
                self.assertEqual(self.run_(asks.add, "P1", "web", "")[0], 0)
                self.assertEqual((self.ask_row()["state"], self.heard("P1", "T1 approved")), ("approved", 1))

    def test_a_yes_that_changes_nothing_leaves_all_open(self):
        self.put(P1=lane(answer=("base", "web"), out=["advisor"], asked=[an_ask("all")]))
        self.run_(asks.add, "P1", "web", "")
        self.assertEqual((self.ask_row()["name"], self.ask_row()["state"]), ("all", "open"))

    def test_a_yes_to_a_part_of_all_is_the_answer_to_it(self):
        for given in ("web", "web,advisor,mcp:docs"):
            with self.subTest(given):
                self.sent.clear()
                self.put(P1=lane(asked=[an_ask("all", mins=29)]))
                self.assertEqual(self.run_(asks.add, "P1", given, "")[0], 0)
                self.remind(2)
                self.assertNotEqual(self.ask_row().get("answeredBy"), "fleet:late")
                self.assertEqual((self.heard("P1", "is closed"), self.heard("ROUTE", "T1 closed")), (0, 0))
                self.assertEqual(sorted(self.row()["tools"]["adds"]), sorted(given.split(",")))
                self.assertEqual(self.holds(2), "add")


class Killed(Rules):
    def test_a_close_that_was_written_but_woke_nobody_wakes_at_the_next_tick(self):
        self.put(P1=lane(asked=[an_ask(mins=31)]))
        self.kill = True
        with self.assertRaises(KeyboardInterrupt):
            self.remind()
        self.kill = False
        self.remind()
        self.assertIn("P1", self.woken)
        self.assertEqual((self.heard("P1", "T1 is closed"), self.heard("ROUTE", "T1 closed")), (1, 1))
        self.assertNotIn("tell", self.ask_row())
        self.woken.clear()
        self.remind()
        self.assertEqual(self.woken, [])

    def test_route_hears_of_a_close_though_the_probe_reported_first(self):
        self.put(P1=lane(asked=[an_ask(mins=31)]))
        self.broken = True
        self.remind()
        self.assertEqual(self.ask_row()["tell"], ["lane", "route"])
        self.broken = False
        self.question("done")
        self.remind()
        self.remind()
        self.assertEqual((self.heard("P1", "T1"), self.heard("ROUTE", "T1 closed")), (0, 1))
        self.assertNotIn("tell", self.ask_row())

    def test_a_no_reaches_the_probe_though_the_run_that_said_it_was_cut_off(self):
        for how in ("kill", "broken"):
            with self.subTest(how):
                self.sent.clear()
                self.put(P1=lane(asked=[an_ask(i="T%d" % (3 + (how == "broken")))]))
                i = self.row()["tools"]["asks"][0]["id"]
                setattr(self, how, True)
                with contextlib.suppress(KeyboardInterrupt):
                    self.assertEqual(self.run_(asks.deny, i, "no need")[0], 1)
                setattr(self, how, False)
                self.assertTrue(watch.to_say(self.row()))
                self.remind()
                self.assertEqual(self.heard("P1", "%s denied: web. Why: no need" % i), 1)
                self.remind()
                self.assertFalse(watch.to_say(self.row()))
        self.sent.clear()
        self.put(P1=lane(asked=[an_ask(i="T5")]))  # control: nothing goes wrong, so nothing is said twice
        self.assertEqual(self.run_(asks.deny, "T5", "no need")[0], 0)
        self.assertNotIn("tell", self.ask_row("T5"))
        self.remind()
        self.assertEqual(self.heard("P1", "T5 denied"), 1)


class Reported(Rules):
    def test_a_probe_whose_question_is_over_is_not_held_reminded_of_or_answered(self):
        self.put(P1=lane(asked=[an_ask(mins=15)]))
        self.assertEqual(self.holds(), "ask")  # control
        self.question("done")
        self.assertEqual(self.holds(), "")
        self.remind()
        self.remind(31)
        self.assertEqual(self.sent, [])
        for f, a in ((asks.add, ("P1", "web", "")), (asks.deny, ("T1", "no"))):
            got, _ = self.run_(f, *a)
            self.assertIsInstance(got, asks.Refused)
            self.assertIn("question is over", str(got))
        self.assertEqual(self.sent, [])
        self.assertNotIn("ask=", self.run_(watch.ls)[1])

    def test_a_yes_from_before_its_report_does_not_close_and_open_it(self):
        self.put(P1=lane(asked=[an_ask(mins=1)]))
        self.assertEqual(self.run_(asks.add, "P1", "web", "")[0], 0)
        self.assertEqual(self.row()["toolsPending"]["step"], "waiting")
        self.assertEqual(self.holds(), "add")
        self.question("done")
        self.assertEqual(self.holds(), "")
        with mock.patch.object(apply, "_open", side_effect=AssertionError("it was closed")), \
                mock.patch.object(apply, "_gates", side_effect=AssertionError("it was looked at")):
            self.run_(apply._run, "P1", None, True)
        self.assertIsNone(self.row().get("toolsPending"))

    def test_one_that_was_closed_for_it_and_whose_question_ended_since_is_not_opened(self):
        for step in ("closing", "opening", "back", "telling"):
            for status, opened in (("running", True), ("stalled", False)):
                with self.subTest(step=step, status=status):
                    self.question(status)
                    m = dict(apply.new_mark(["web"], ["T1"], "", "route:ROUTE", [], "L1", {"web": ["web"]}), step=step, snap=["web"], closed=True, start="s")
                    self.put(P1=lane(asked=[an_ask(state="coming", answeredAt=iso(NOW), answeredBy="route:ROUTE", answer="")],
                                     adds=["web"], toolsPending=m, status="parked"))
                    tried = []

                    def start(*a, **k):
                        tried.append(1)
                        raise apply.Wait("enough")
                    with mock.patch.object(apply, "_open", start), mock.patch.object(apply, "_start_it", start), \
                            mock.patch.object(apply, "_alive", lambda *a: False), mock.patch.object(apply, "_gates", lambda *a: None), \
                            contextlib.suppress(apply.Wait):
                        self.run_(apply._run, "P1", None, True)
                    self.assertEqual(bool(tried), opened)
                    self.assertEqual(self.row().get("toolsPending") is None, not opened)

    def test_one_that_no_probe_row_knows_is_taken_as_open(self):
        self.question("done", "P9")
        self.put(P1=lane(asked=[an_ask(mins=15)]))
        self.assertEqual(self.holds(), "ask")


class Times(Rules):
    def test_a_look_that_is_a_little_older_than_the_ask_holds_too(self):
        self.put(P1=lane(asked=[an_ask()]))
        self.assertEqual(self.holds(-1), "ask")

    def test_the_last_look_before_a_stop_sees_an_answer_that_has_just_come(self):
        r = {"lane": "P1"}
        no = dict(state="denied", answeredBy="route:ROUTE", answer="no")
        for mins, kept in ((0, True), (9, True), (12, False)):
            self.put(P1=lane(asked=[an_ask(mins=20, answeredAt=iso(NOW - mins * 60), **no)]))
            self.assertEqual(bool(probe.tool_wait(r, NOW)), kept, mins)
        self.put(P1=lane())
        self.assertFalse(probe.tool_wait(r, NOW))  # control: no ask at all
        self.put(P1=lane(asked=[an_ask(answeredAt=iso(NOW), **no)]))
        self.question("done")
        self.assertFalse(probe.tool_wait(r, NOW))

    def test_a_time_far_ahead_holds_nobody(self):
        far = "2099-01-01T00:00:00Z"
        coming = an_ask(mins=100, state="coming", answeredAt=far, answeredBy="route:ROUTE", answer="")
        mark = dict(apply.new_mark(["web"], ["T1"], "", "route:ROUTE", [], "L1", {"web": ["web"]}), at=far)
        for r in (lane(asked=[an_ask(at=far)]), lane(asked=[coming], adds=["web"]), lane(asked=[coming], adds=["web"], toolsPending=mark)):
            self.put(P1=r)
            self.assertEqual(self.holds(), "")
        try:
            self.assertEqual(watch.answered(self.row(), NOW), 0)
        except TypeError:
            self.fail("an older tree takes any time")


class Damaged(Rules):
    def test_one_damaged_ask_does_not_keep_other_reminders_back(self):
        late = an_ask(mins=60, state="denied", answeredBy="fleet:late", answer="nobody", answeredAt=iso(NOW), tell=["lane", "route"])
        for bad in (["junk", late], [dict(late, tell="lane")], [dict(late, name=5)], [an_ask(mins=60, why=None)]):
            with self.subTest(bad=bad):
                self.sent.clear()
                self.put(P1=lane(asked=bad), W1=lane("worker", asked=[an_ask(mins=11, i="T9")], name="W1"))
                with contextlib.suppress(OSError):
                    os.unlink(BASE + "/state/tools-remind.json")
                self.remind()
                self.assertEqual(self.heard("ROUTE", "TOOL-ASK T9"), 1)
                self.sent.clear(), self.woken.clear()
                self.remind()
                self.assertEqual(self.woken, [], "said again at every tick")

    def test_a_desk_gets_no_reminder_about_a_leftover_add(self):
        m = dict(apply.new_mark(["web"], [], "", "route:ROUTE", [], "L1", {"web": ["web"]}), at=iso(NOW - 7200))
        self.put(P1=lane("decide", toolsPending=m))
        self.assertIsNone(watch._add(self.row()))
        self.put(P1=lane("worker", toolsPending=m, adds=["web"]))
        self.assertIsNotNone(watch._add(self.row()))  # control


class List(Rules):
    BAD = {"claude": ("Bash", "Monitor", "Workflow", "Agent", "Edit", "ScheduleWakeup", "Skill", "mcp__fleet__peer_send"),
           "opencode": ("bash", "edit", "task", "fleet_peer_send", "fleet_decision_open", "fleet_*", "patch")}

    def test_a_tool_that_does_more_than_read_stays_out_though_the_list_names_it(self):
        for cli, bad in self.BAD.items():
            for tool in bad:
                for name in ("web", "advisor"):
                    with self.subTest(cli=cli, tool=tool, name=name), mock.patch.dict(
                            sets.PROBE_EXTRAS[name], {cli: tuple(sets.PROBE_EXTRAS["web"][cli]) + (tool,)}):
                        got = sets.resolve(role="probe", cli=cli, answer="all", servers=[], denied=[], probe_servers={}, adds=())["set"]["tools"]
                        self.assertFalse(got.get(tool) if cli == "opencode" else tool in got)
                        self.assertTrue(got.get("websearch") if cli == "opencode" else "WebSearch" in got)
                        if cli == "claude":
                            self.assertFalse(fleet_acp_check.probe_tools_ok(list(sets.PROBE_BASE["claude"]) + [tool]))
        self.assertTrue(fleet_acp_check.probe_tools_ok(list(sets.PROBE_BASE["claude"]) + ["WebSearch"]))

    def test_opencode_2_can_be_given_nothing_by_all_either(self):
        self.put(P1=dict(lane(), cli="opencode", opencodeApi="v2", tools=None))
        got, _ = self.run_(asks.add, "P1", "all", "")
        self.assertIsInstance(got, (asks.Refused, asks.Nothing))
        self.assertIsNone(self.row().get("toolsPending"))

    def test_a_reopen_without_an_answer_keeps_what_was_left_out(self):
        """The roster write of a start, as bin/fleet does it."""
        with open(os.path.join(KIT, "bin", "fleet"), encoding="utf-8") as f:
            src = f.read()
        code = src.split('roster_update --arg n "$lane" --argjson p "$payload" \'', 1)[1].split("' ||", 1)[0].split("'\n", 1)[0]
        for cli, role, want in (("opencode", "probe", ["web"]), ("claude", "probe", ["advisor", "web"]), ("opencode", "worker", [])):
            with self.subTest(cli=cli, role=role):
                old = lane(role, answer="unanswered", out=want, cli=cli)
                new = {"cli": cli, "role": role, "tools": dict(old["tools"])}
                r = subprocess.run(["jq", "-c", "--arg", "n", "P1", "--argjson", "p", json.dumps(new), code], input=json.dumps({"P1": old}),
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(r.stdout)["P1"]["tools"]["out"], want)


if __name__ == "__main__":
    unittest.main()
