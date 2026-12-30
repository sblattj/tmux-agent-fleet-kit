"""Issue #384: DECIDE closes a call that events have overtaken, with a reason.

The two real refusals that started it: a PR call whose PR was closed meanwhile (`subject moved: state open -> closed`)
and a call past its TTL (`the call is STALE ...; an irreversible pick needs <asker> to refresh it`). Nothing could close
them without waking the parked asker for a revise. `fleet decisions overtaken <id> --reason "<why>"` closes the call in
both stores. It is never the human's answer (no answer, no log row, no pick forwarded), it wakes nobody, and it can't
be turned into an answer later. A normal answer and a normal refusal stay as they were (the controls).

Temp FLEET_STATE, stub tmux/codex/fleet/gh; nothing reaches a live fleet. Run: python3 -m unittest test/test_overtaken.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from no_host_tick import no_host_tick  # noqa: E402
from answer_log_tools import relog, unlog  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TT = _load("test_call_ttl_base", os.path.join(ROOT, "test", "test_call_ttl.py"))
TD, mesh = TT.TD, TT.mesh
FLEET, DESK, GOAL = TD.FLEET, TD.DESK, TD.GOAL
PRL = "pr-acme-widget-12"
WHY = "acme/widget#12 was closed without a merge"
AS_DESK = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}


class OvertakenBase(TT.TtlBase):
    def close(self, cid, why=WHY, env=None):
        return self.fleet("overtaken", cid, "--reason", why, env=AS_DESK if env is None else env)

    def close_ok(self, cid, why=WHY, env=None):
        p = self.close(cid, why, env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def park(self, name, status="parked"):
        self.roster[name]["status"] = status
        self.write_roster()

    def stub_calls(self):
        return [b for b in ("tmux", "codex", "fleet") if os.path.exists(os.path.join(self.bin, b + ".argv"))]

    def touched(self, name):
        """Stub calls aimed at one lane: its tmux pane, or its name/thread for fleet reopen and codex. Opening a call starts
        a background waker for DECISIONS that keeps calling tmux, so "no tmux call at all" would be about that one."""
        ids = {str(v) for v in (name, self.roster[name].get("pane"), self.roster[name].get("session_id")) if v}
        out = []
        for b in ("tmux", "codex", "fleet"):
            p = os.path.join(self.bin, b + ".argv")
            if os.path.exists(p):
                with open(p) as f:
                    out += [(b, c) for c in f.read().split("--END--\n") if ids & set(c.split("\n"))]
        return out

    def assert_overtaken(self, cid, why=WHY, by="DECISIONS"):
        r = self.rows()[cid]
        self.assertEqual((r["status"], r.get("answer"), r.get("answeredAt")), ("overtaken", None, None))
        self.assertEqual((r["overtakenReason"], r["overtakenBy"]), (why, by))
        self.assertTrue(r["overtakenAt"])


class TestTheTwoRefusals(OvertakenBase):
    def test_subject_moved(self):
        cid = self.open_pr_call()
        self.park(PRL)
        self.pr(TT.HEAD1, state="CLOSED")
        res = self.answer(cid, "a")  # control: the normal refusal stays
        self.assertTrue(res["isError"])
        self.assertIn("not forwarded: subject moved: state open -> closed, refresh the call", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.close_ok(cid)
        self.assert_overtaken(cid)

    def test_stale(self):
        cid = self.open_pr_call(subject=False, hours=5)
        self.park(PRL)
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"])
        self.assertIn("not forwarded: the call is STALE", self.text(res))
        self.assertIn("an irreversible pick needs %s to refresh it" % PRL, self.text(res))
        self.close_ok(cid)
        self.assert_overtaken(cid)

    def test_the_close_itself_wakes_nobody(self):
        # no refused pick first: that one asks the asker to refresh, and its background waker keeps calling tmux
        moved = self.open_pr_call()
        stale = self.open_pr_call(subject=False, hours=5, question="Post the reply on acme/widget#12?")
        self.park(PRL)
        self.pr(TT.HEAD1, state="CLOSED")
        for cid in (moved, stale):
            with self.subTest(cid=cid):
                self.reset_stub_calls()
                self.close_ok(cid)
                time.sleep(1)
                self.assert_overtaken(cid)
                self.assertEqual(self.touched(PRL), [], "the asker is not reopened or typed into")
        # control: the same check sees the refresh ask of a refused pick on a call like these
        ctl = self.open_pr_call(subject=False, hours=5, question="Resolve the thread on acme/widget#12?")
        self.reset_stub_calls()
        self.assertTrue(self.answer(ctl, "a")["isError"])
        end = time.time() + 10
        while time.time() < end and not self.touched(PRL):
            time.sleep(0.2)
        self.assertNotEqual(self.touched(PRL), [])

    def test_subject_that_cannot_be_read_is_never_read(self):
        cid = self.open_pr_call()
        open(self.gh + ".fail", "w").close()
        if os.path.exists(self.gh + ".argv"):
            os.remove(self.gh + ".argv")
        self.close_ok(cid)
        self.assert_overtaken(cid)
        self.assertFalse(os.path.exists(self.gh + ".argv"), "the close needs no subject read")

    def test_control_a_normal_answer_is_logged_relayed_and_reopens_the_asker(self):
        self.park("lane-b")
        res = self.answer("Q1", "b")
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()["Q1"]["status"], "answered")
        self.assertEqual(self.answers_in("lane-b"), ["[answer Q1] b: retry once"])
        self.assertEqual([x["id"] for x in self.log_lines()], ["Q1"])
        self.assertIn("fleet", self.stub_calls(), "a real answer reopens the parked asker")


class TestNotAnAnswer(OvertakenBase):
    def test_no_log_row_no_pick_one_inbox_line_per_asker(self):
        self.close_ok("Q2", "the docs fix shipped with v1.2")  # asked by lane-a, relayTo lane-c
        self.assertEqual(self.log_lines(), [])
        for lane in ("lane-a", "lane-c"):
            self.assertEqual(self.answers_in(lane), [])
            got = [m for m in self.inbox(lane) if "Q2" in m["text"]]
            self.assertEqual(len(got), 1)
            self.assertTrue(got[0]["text"].startswith("[overtaken Q2 by DECISIONS] "), got[0]["text"])
            self.assertIn("the docs fix shipped with v1.2", got[0]["text"])
            self.assertIn("not an answer", got[0]["text"])
        self.assertEqual(self.inbox("ORCHESTRATOR"), [])
        gi = [g for g in self.goalfile()["openCalls"] if g["id"] == "Q2"][0]
        self.assertEqual((gi["status"], gi.get("answer")), ("overtaken", None))
        self.assertEqual(gi["overtakenReason"], "the docs fix shipped with v1.2")
        self.assertEqual(self.goalfile().get("decisions") or [], [], "no D<n> decision")
        self.assertEqual(self.run_ok([GOAL, "check", self.goal]).stdout[:2], "OK")

    def test_live_parked_and_done_askers_are_not_woken(self):
        for status in (None, "parked", "done"):
            with self.subTest(status=status):
                cid = self.open_pr_call(question="Post the review on acme/widget#12, %s?" % status)
                self.roster[PRL].pop("status", None)
                if status:
                    self.roster[PRL]["status"] = status
                self.write_roster()
                self.reset_stub_calls()
                self.close_ok(cid)
                self.assertEqual(self.touched(PRL), [])
                self.assertIn("[overtaken %s " % cid, self.inbox(PRL)[-1]["text"])

    def test_a_goal_wait_is_not_rearmed_by_the_close(self):
        d = os.path.join(self.state, "goal-wait")
        os.makedirs(d)
        p = os.path.join(d, "lane-b.json")
        with open(p, "w") as f:
            json.dump({"lane": "lane-b", "goal": self.goal, "calls": ["Q1"], "goalMtime": 1}, f)
        before = open(p).read()
        self.close_ok("Q1")
        time.sleep(0.5)
        self.assertEqual(os.listdir(d), ["lane-b.json"])
        self.assertEqual(open(p).read(), before)
        self.assertEqual(self.touched("lane-b"), [])

    def test_same_question_with_other_options_closes_only_selected_call(self):
        mesh.call_tool("decision_open", {"from": "lane-c", "question": TD.Q1, "options": ["retry once"]})
        self.close_ok("Q1")
        self.assert_overtaken("Q1")
        self.assertEqual(self.rows()["Q3"]["status"], "open")
        self.assertFalse(any("[overtaken Q3 " in item["text"] for item in self.inbox("lane-c")))

    def test_desk_verb_is_the_same_close(self):
        p = self.fleet("desk", "overtaken", "Q2", WHY, env=AS_DESK)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_overtaken("Q2")
        # a call the desk never took works too
        p = self.fleet("desk", "overtaken", "Q1", WHY, env=AS_DESK)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_overtaken("Q1")

    def test_goal_only_call_from_before_the_one_store(self):
        g = self.goalfile()
        g["openCalls"].append({"id": "Q40", "question": "Old one?", "status": "open", "from": "lane-a", "at": "2030-01-01T00:00:00Z"})
        with open(self.goal, "w") as f:
            json.dump(g, f)
        self.close_ok("Q40")
        gi = [x for x in self.goalfile()["openCalls"] if x["id"] == "Q40"][0]
        self.assertEqual((gi["status"], gi["overtakenReason"]), ("overtaken", WHY))


class TestWhoMayClose(OvertakenBase):
    def test_a_reason_is_required(self):
        for args in (["overtaken", "Q1"], ["overtaken", "Q1", "--reason"], ["overtaken", "Q1", "--reason", "  "],
                     ["desk", "overtaken", "Q2"], ["desk", "overtaken", "Q2", " "]):
            with self.subTest(args=args):
                p = self.fleet(*args, env=AS_DESK)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("reason", p.stderr)
        self.assertEqual({r["status"] for r in self.rows().values()}, {"open"})

    def test_other_roles_lanes_and_side_runs_are_refused(self):
        who = [{"FLEET_NAME": "ORCHESTRATOR", "FLEET_ROLE": "route"}, {"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker"},
               {"FLEET_NAME": "lane-b"}, {"FLEET_ROLE": "watch"}, {"FLEET_NAME": "lane-b", "FLEET_ROLE": "decide"},
               dict(AS_DESK, FLEET_SIDE="s1", FLEET_PARENT="DECISIONS")]
        for env in who:
            for args in (["overtaken", "Q2", "--reason", WHY], ["desk", "overtaken", "Q2", WHY]):
                with self.subTest(env=env, args=args):
                    p = self.fleet(*args, env=env)
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn("can't close", p.stderr)
                    self.assertEqual(self.rows()["Q2"]["status"], "open")
                    self.assertEqual(self.goalfile()["openCalls"][0]["status"], "open")
        self.assertEqual(self.close("Q2", env=who[1]).returncode, 4)

    def test_the_internal_desk_mirror_is_fenced_too(self):
        f = json.dumps({"status": "overtaken", "overtakenReason": "x", "overtakenBy": "lane-b", "overtakenAt": "x"})
        p = self.fleet("desk", "_overtaken", "Q2", f, env={"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker"})
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.goalfile()["openCalls"][0]["status"], "open")

    def test_the_human_in_their_own_shell_may(self):
        self.close_ok("Q1", env={})
        self.assertEqual(self.rows()["Q1"]["status"], "overtaken")

    def test_unknown_and_already_closed_calls(self):
        self.assertEqual(self.close("Q99").returncode, 1)
        self.answer("Q1", "b")
        p = self.close("Q1")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(self.rows()["Q1"]["answer"], "b: retry once", "an answer is never overwritten")
        self.close_ok("Q2")
        n = len(self.inbox("lane-a"))
        p = self.close("Q2", "another reason")
        self.assertEqual(p.returncode, 3)
        self.assertIn("overtaken", p.stderr)
        self.assert_overtaken("Q2")
        self.assertEqual(len(self.inbox("lane-a")), n)


class TestNeverApproval(OvertakenBase):
    """Every door that writes an answer refuses a call closed as overtaken."""

    def setUp(self):
        super().setUp()
        self.close_ok("Q2")
        self.reset_stub_calls()
        self.n = {x: len(self.inbox(x)) for x in ("lane-a", "lane-c")}

    def tearDown(self):
        try:
            self.assert_overtaken("Q2")
            self.assertEqual(self.goalfile()["openCalls"][0]["status"], "overtaken")
            self.assertEqual(self.log_lines(), [])
            self.assertEqual({x: len(self.inbox(x)) for x in self.n}, self.n)
            self.assertEqual(self.touched("lane-a") + self.touched("lane-c"), [])
        finally:
            super().tearDown()

    def refused(self, p, code=None):
        self.assertNotEqual(p.returncode, 0, p.stdout)
        if code is not None:
            self.assertEqual(p.returncode, code, p.stderr)
        self.assertIn("overtaken", p.stdout + p.stderr)
        self.assertNotIn("already answered", p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_decision_answer(self):
        res = self.answer("Q2", "a")
        self.assertTrue(res["isError"])
        self.assertIn("overtaken", self.text(res))

    def test_mark_under_the_lock(self):
        with self.assertRaises(mesh.AlreadyAnswered):
            mesh.mark_decision("Q2", "a: alone")

    def test_pick(self):
        self.refused(self.fleet("pick", "Q2", "a", env=AS_DESK), 3)

    def test_desk_answer_elsewhere_amend_revise_check(self):
        for args in (["answer", "Q2", "a: alone"], ["elsewhere", "Q2", "a (typed in ROUTE)"], ["amend", "Q2", "and more"],
                     ["revise", "Q2", TD.Q2 + " Now?", "why"], ["check", "Q2", "a"]):
            with self.subTest(args=args):
                self.refused(self.fleet("desk", *args, env=AS_DESK))

    def test_store_mark_cli(self):
        self.refused(self.sh(["python3", TD.MESH, "decision", "mark", "Q2", "a: alone"]))

    def test_refresh_and_revise(self):
        for tool, args in (("decision_refresh", {"id": "Q2", "from": "lane-a"}),
                           ("decision_revise", {"id": "Q2", "from": "lane-a", "question": TD.Q2 + " Now?", "why": "x"})):
            with self.subTest(tool=tool):
                res = mesh.call_tool(tool, args)
                self.assertTrue(res["isError"], res)
                self.assertIn("overtaken", self.text(res))

    def test_learn_forward_and_retry_find_no_answer(self):
        self.assertNotEqual(self.fleet("learn", "Q2", env=AS_DESK).returncode, 0)
        self.assertEqual(json.loads(self.fleet("forward", env=AS_DESK).stdout), [])
        self.assertNotEqual(self.fleet("retry", "Q2", env=AS_DESK).returncode, 0)


class TestUnderARule(OvertakenBase):
    """DECIDE closes a call under a standing rule of the human's: its own mark, never the human's pick."""

    def under(self, cid, *args, env=None):
        return self.fleet("overtaken", cid, *args, env=AS_DESK if env is None else env)

    def ids(self):
        return [k for k, r in self.rows().items() if r["status"] == "open"][:2]

    def test_the_row_keeps_the_rule_and_is_no_answer(self):
        yes, cid = self.ids()
        self.assertEqual(self.fleet("pick", yes, "a", env={"FLEET_NAME": "", "FLEET_ROLE": ""}).returncode, 0)
        before = self.log_lines()
        p = self.under(cid, "--rule", yes, "--option", "a")
        self.assertEqual(p.returncode, 0, p.stderr)
        row = self.rows()[cid]
        self.assertEqual(row["closedByRule"], {"rule": yes, "answers": [yes], "option": "a"})
        self.assert_overtaken(cid, why="DECIDE went by a standing rule, %s, option a" % yes)
        self.assertEqual(self.log_lines(), before)
        self.assertFalse(mesh.check_answer(row).ok)

    def test_the_answer_it_names_must_be_on_record_however_it_is_written(self):
        yes, cid = self.ids()
        self.assertEqual(self.fleet("pick", yes, "a", env={"FLEET_NAME": "", "FLEET_ROLE": ""}).returncode, 0)
        lines = unlog(self.state, yes)
        for name in (yes, yes.lower(), "ok_" + yes, "as in #%s." % yes.lower(), yes + "a", yes + "b wins",
                     "Q " + yes[1:], "Q-" + yes[1:], "Q. " + yes[1:], "Q(%s)" % yes[1:], "7" + yes):
            with self.subTest(name):
                p = self.under(cid, "--rule", name)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("nothing was closed", p.stderr)
                self.assertEqual(self.rows()[cid]["status"], "open")
        relog(self.state, lines)
        self.assertEqual(self.under(cid, "--rule", yes.lower()).returncode, 0)
        self.assertEqual(self.rows()[cid]["closedByRule"]["answers"], [yes])

    def test_a_rule_in_words(self):
        cid = self.ids()[0]
        self.assertEqual(self.under(cid, "--rule", "small fixes go ahead").returncode, 0)
        self.assertEqual(self.rows()[cid]["closedByRule"], {"rule": "small fixes go ahead"})

    def test_refused_and_nothing_closed(self):
        other, cid = self.ids()
        for args in (("--rule", other), ("--rule", "Q999"), ("--rule", cid), ("--rule", ""), ("--rule", "ok", "--option", "z"),
                     ("--option", "a"), ("--rule", "ok", "--reason", "x")):
            with self.subTest(args):
                self.assertNotEqual(self.under(cid, *args).returncode, 0)
                self.assertEqual(self.rows()[cid]["status"], "open")
        lane = {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"}
        self.assertEqual(self.under(cid, "--rule", "ok", env=lane).returncode, 4)
        self.assertEqual(self.rows()[cid]["status"], "open")


class TestMoreDoors(OvertakenBase):
    def test_desk_answer_when_only_the_row_says_overtaken(self):
        self.close_ok("Q2")
        g = self.goalfile()
        g["openCalls"][0] = {k: v for k, v in g["openCalls"][0].items() if not k.startswith("overtaken")}
        g["openCalls"][0]["status"] = "open"
        with open(self.goal, "w") as f:
            json.dump(g, f)
        p = self.fleet("desk", "answer", "Q2", "a: alone", env=AS_DESK)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.log_lines(), [])

    def test_take_refuses_a_closed_call(self):
        self.close_ok("Q1")
        p = self.fleet("desk", "take", "Q1", env=AS_DESK)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("overtaken", p.stderr)

    def test_ask_wait_does_not_exit_zero(self):
        scrub = TD.scrubbed_env(self.env)
        p = subprocess.Popen([FLEET, "decisions", "ask", "Deploy the preview?", "--options", "yes,no", "--wait",
                              "--timeout", "30s"], env=scrub, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            end = time.time() + 20
            while time.time() < end and "Q3" not in self.rows():
                time.sleep(0.1)
            self.close_ok("Q3", "the preview is gone")
            out, err = p.communicate(timeout=25)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.assertEqual(p.returncode, 3, out + err)
        self.assertIn("overtaken", out)
        self.assertIn("the preview is gone", out)
        self.assertNotIn("answered:", out)

    def test_asking_again_after_the_close_is_a_new_call(self):
        self.close_ok("Q1")
        p = self.fleet("ask", TD.Q1, "--options", "quarantine,retry once")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("opened Q3", p.stdout)
        self.assertNotIn("answered before", p.stdout)

    def test_repo_calls_write_nothing(self):
        W = _load("fleet_watch_repos_t", os.path.join(ROOT, "lib", "fleet_watch_repos.py"))
        P = _load("fleet_pr_repos_t", os.path.join(ROOT, "lib", "fleet_pr_repos.py"))
        self.close_ok("Q1")
        row = self.rows()["Q1"]
        for got in (W.apply_answer(self.state, {"changes": []}, row), P.apply_answer(self.state, {"offered": ["acme/x"]}, row)):
            self.assertIsNone(got[0])
            self.assertIn("overtaken", got[1])
            self.assertNotIn("answered by", got[1])


class TestReaders(OvertakenBase):
    def test_every_reader_says_closed(self):
        self.assertIn("Q2", self.fleet("ll").stdout)  # control: open, so it shows
        self.assertIn("Q2", self.fleet("desk", "open").stdout)
        self.close_ok("Q2", "the docs fix shipped")
        self.assertNotIn("Q2", self.fleet("ll").stdout)
        self.assertNotIn("Q2", self.fleet("desk", "open").stdout)
        self.assertEqual([r["id"] for r in json.loads(self.fleet("ll", "--json").stdout)["calls"]], ["Q1"])
        st = self.state_json()  # the web page's data
        self.assertEqual([c["id"] for c in st["open"]], ["Q1"])
        self.assertEqual(st["called"], [])
        state = self.fleet("state").stdout
        self.assertIn("Q1", state)
        self.assertNotIn("Q2", state)
        tui = self.fleet("tui", "--plain", stdin="q\n")
        self.assertEqual(tui.returncode, 0, tui.stderr)
        self.assertIn("Q1", tui.stdout)
        self.assertNotIn("Q2", tui.stdout)
        self.assertEqual(self.fleet("find", TD.Q2).returncode, 1)
        self.assertEqual(self.text(mesh.call_tool("decision_list", {"status": "open"})).count("Q2 ["), 0)
        self.assertNotIn("Q2", self.text(mesh.call_tool("decision_list", {"status": "answered"})))
        ln = self.text(mesh.call_tool("decision_list", {"status": "overtaken"}))
        self.assertIn("Q2 [overtaken]", ln)
        self.assertIn("the docs fix shipped", ln)
        self.assertNotIn("answered", ln)

    def doctor(self, *a):
        return self.fleet("doctor", *a)

    def test_doctor_agrees_and_never_reopens(self):
        self.run_ok([DESK, "take", "Q1"])
        self.close_ok("Q2")
        p = self.doctor()
        self.assertEqual(p.returncode, 0, p.stdout)
        # the desk copy missed the close: --apply closes the copy, never reopens the row
        g = self.goalfile()
        it = [x for x in g["openCalls"] if x["id"] == "Q2"][0]
        for k in ("overtakenReason", "overtakenBy", "overtakenAt"):
            it.pop(k)
        it["status"] = "open"
        with open(self.goal, "w") as f:
            json.dump(g, f)
        self.assertEqual(self.doctor().returncode, 1)
        self.assertEqual(self.doctor("--apply").returncode, 0)
        self.assert_overtaken("Q2")
        it = [x for x in self.goalfile()["openCalls"] if x["id"] == "Q2"][0]
        self.assertEqual((it["status"], it["overtakenReason"]), ("overtaken", WHY))

    def test_doctor_copies_the_desk_close_to_an_open_row(self):
        self.run_ok([DESK, "take", "Q1"])
        self.close_ok("Q2")
        mesh.update_decision("Q2", lambda r: (r.update(status="open"), [r.pop(k) for k in list(r) if k.startswith("overtaken")]))
        self.assertEqual(self.doctor().returncode, 1)
        self.assertEqual(self.doctor("--apply").returncode, 0)
        self.assert_overtaken("Q2")

    def test_doctor_rows_a_goal_only_overtaken_item_with_its_reason(self):
        self.run_ok([DESK, "take", "Q1"])
        self.close_ok("Q2")
        mesh._with_decisions(lambda rows: rows.__setitem__(slice(None), [r for r in rows if r["id"] != "Q2"]))
        self.assertEqual(self.doctor("--apply").returncode, 0)
        self.assert_overtaken("Q2")


class TestGoalWait(OvertakenBase):
    def lane_goal(self, calls, name="lane-b"):
        p = os.path.join(self.tmp, name + ".goal.json")
        self.run_ok([GOAL, "new", p, "--goal", "wait test", "--report-to", "ORCHESTRATOR"])
        with open(p) as f:
            d = json.load(f)
        d["phases"] = [{"id": "P1", "title": "land"}]
        d["gates"] = {"G1-land": "landed"}
        d["openCalls"] = [{"id": c, "question": "ok?", "status": "open", "blocks": ["P1", "G1-land"]} for c in calls]
        with open(p, "w") as f:
            json.dump(d, f)
        return p

    def wait(self, p, name="lane-b"):
        return self.sh([GOAL, "wait", p], env={"FLEET_NAME": name})

    def marker(self, name="lane-b"):
        return os.path.join(self.state, "goal-wait", name + ".json")

    def test_wait_refuses_an_overtaken_call_and_says_why(self):
        p = self.lane_goal(["Q1"])
        w = self.wait(p)  # control: an open call is a wait
        self.assertEqual(w.returncode, 0, w.stdout)
        self.assertIn("GOAL WAIT: Q1", w.stdout)
        os.remove(self.marker())
        self.close_ok("Q1", "the test was deleted")
        w = self.wait(p)
        self.assertEqual(w.returncode, 1, w.stdout)
        self.assertIn("NOT WAITING: Q1 ", w.stdout)
        self.assertIn("overtaken", w.stdout)
        self.assertIn("the test was deleted", w.stdout)
        self.assertNotIn("GOAL WAIT", w.stdout)
        self.assertFalse(os.path.exists(self.marker()))

    def test_wait_still_holds_for_an_open_call_once_the_goal_file_is_updated(self):
        p = self.lane_goal(["Q1", "Q2"])
        self.close_ok("Q1")
        self.assertEqual(self.wait(p).returncode, 1)
        with open(p) as f:
            d = json.load(f)
        d["openCalls"][0]["status"] = "overtaken"
        with open(p, "w") as f:
            json.dump(d, f)
        w = self.wait(p)
        self.assertEqual(w.returncode, 0, w.stdout)
        self.assertIn("GOAL WAIT: Q2 ", w.stdout)

    def test_wait_ignores_an_unreadable_store_and_ids_it_does_not_know(self):
        p = self.lane_goal(["A7"])
        self.assertEqual(self.wait(p).returncode, 0)
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write("not json\n[1]\n")
        self.assertEqual(self.wait(p).returncode, 0)

    def tick(self):
        e = no_host_tick(TD.scrubbed_env(self.env), self.tmp)  # #383
        e.update(FLEET_TICK_NO_MESH_SCAN="1", FLEET_TMUX_SESSION="nx")
        return subprocess.run(["bash", os.path.join(ROOT, "bin", "fleet-lifecycle"), "tick"], env=e, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def test_tick_names_the_lane_and_the_call(self):
        p = self.lane_goal(["Q1"])
        self.assertEqual(self.wait(p).returncode, 0)
        self.park("lane-b")
        self.assertNotIn("OVERTAKEN", self.tick().stdout)  # control
        self.reset_stub_calls()
        self.close_ok("Q1", "the test was deleted")
        t = self.tick()
        self.assertEqual(self.touched("lane-b"), [], "the unread line does not make tick wake the parked asker either")
        ln = [x for x in t.stdout.splitlines() if x.startswith("OVERTAKEN ")]
        self.assertEqual(len(ln), 1, t.stdout + t.stderr)
        self.assertIn("lane-b", ln[0])
        self.assertIn("Q1", ln[0])
        self.assertIn("the test was deleted", ln[0])
        self.assertIn("no longer waiting", ln[0])

    def test_tick_says_what_a_lane_still_waits_on(self):
        p = self.lane_goal(["Q1", "Q2"])
        self.assertEqual(self.wait(p).returncode, 0)
        self.close_ok("Q1")
        ln = [x for x in self.tick().stdout.splitlines() if x.startswith("OVERTAKEN ")]
        self.assertEqual(len(ln), 1)
        self.assertIn("still waits on Q2", ln[0])
        self.assertNotIn("no longer waiting", ln[0])


if __name__ == "__main__":
    sys.exit(unittest.main())
