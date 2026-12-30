#!/usr/bin/env python3
"""The calls file and the roster are read once per change, and a watcher pass lists the panes once (#1184).

Counts, never seconds: file opens come from an audit hook, tmux calls from a stand-in. Made-up lanes and calls."""
import collections
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import own_state  # noqa: E402,F401  first: a state folder and a tmux name of our own
LIB = os.path.join(os.path.dirname(HERE), "lib")
sys.path.insert(0, LIB)
import fleet_account_dialog as ad  # noqa: E402
import fleet_cli_limit as cli_limit  # noqa: E402
import fleet_limit_resume as limit  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_pane_owner as po  # noqa: E402
import fleet_resume_dialog as resume  # noqa: E402

OPENS = collections.Counter()


def _count(event, args):
    if event == "open" and isinstance(args[0], str):
        OPENS[os.path.basename(args[0])] += 1


sys.addaudithook(_count)


class Records(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        env = mock.patch.dict(os.environ, {"FLEET_STATE": self.dir})
        env.start()
        self.addCleanup(env.stop)
        self.calls, self.roster = os.path.join(self.dir, "decisions.jsonl"), os.path.join(self.dir, "roster.json")

    def write(self, path, text, settle=True):
        """Replace the file's bytes in place, then wait until it is older than one clock step."""
        with open(path, "a+b") as f:
            f.truncate(0)
            f.write(text.encode())
        end = time.time() + 20
        while settle and time.time_ns() - max(os.stat(path).st_mtime_ns, os.stat(path).st_ctime_ns) <= (
                mesh._Kept.STEP_NS if os.stat(path).st_mtime_ns % 10 ** 9 else mesh._Kept.COARSE_NS):
            self.assertLess(time.time(), end)
            time.sleep(0.002)

    def write_calls(self, rows, **kw):
        self.write(self.calls, "".join(json.dumps(r) + "\n" for r in rows), **kw)

    def write_roster(self, rows, **kw):
        self.write(self.roster, json.dumps(rows), **kw)

    @staticmethod
    def call(i, **kw):
        return dict({"id": "Q%d" % i, "status": "open", "question": "q%d" % i, "options": [{"letter": "a"}]}, **kw)


class Calls(Records):
    def test_one_read_for_any_number_of_lookups(self):
        self.write_calls([self.call(i) for i in range(1, 51)])
        OPENS.clear()
        for i in range(1, 51):
            self.assertEqual(mesh.get_decision("Q%d" % i)["question"], "q%d" % i)
            self.assertEqual(len(mesh.decisions()), 50)
        self.assertEqual(OPENS["decisions.jsonl"], 1)
        self.write_calls([self.call(1)])
        self.assertEqual(len(mesh.decisions()), 1)
        self.assertIsNone(mesh.get_decision("Q2"))
        self.assertEqual(OPENS["decisions.jsonl"], 3)  # one is this test's own write

    def test_a_lookup_copies_only_its_own_row(self):
        self.write_calls([self.call(i) for i in range(1, 51)])
        mesh.decisions()
        with mock.patch.object(mesh.marshal, "loads", wraps=mesh.marshal.loads) as copied:
            self.assertEqual(mesh.get_decision("Q7")["question"], "q7")
        self.assertEqual(copied.call_count, 1)

    def test_a_caller_cannot_change_what_the_next_one_gets(self):
        self.write_calls([self.call(1), self.call(2)])
        for _ in range(3):  # the read that fills it, then the kept rows
            rows = mesh.decisions()
            self.assertEqual(rows, [self.call(1), self.call(2)])
            rows[0]["options"][0]["letter"] = "z"
            rows.pop()
            one = mesh.get_decision("Q2")
            self.assertEqual(one, self.call(2))
            one["options"].append("x")

    def test_every_write_of_another_process_is_seen_at_once(self):
        code = ("import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n"
                "for ln in sys.stdin:\n    m.update_decision('Q1', lambda r: r.update(question=ln.strip()))\n"
                "    print('ok', flush=True)\n" % LIB)
        self.write_calls([self.call(1, question="000")])
        p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            for i in range(1, 200):  # the same length every time, so the size never tells
                p.stdin.write("%03d\n" % i)
                p.stdin.flush()
                self.assertEqual(p.stdout.readline(), "ok\n")
                self.assertEqual(mesh.get_decision("Q1")["question"], "%03d" % i)
                self.assertEqual(mesh.decisions()[0]["question"], "%03d" % i)
        finally:
            p.stdin.close()
            p.wait(30)
            p.stdout.close()

    def test_two_writes_in_one_clock_step_are_told_apart(self):
        """The second write leaves the very same stat, as a coarse clock can."""
        self.write_calls([self.call(1, question="old")])
        st = os.stat(self.calls)
        newest = max(st.st_mtime_ns, st.st_ctime_ns)
        step = mesh._Kept.STEP_NS if st.st_mtime_ns % 10 ** 9 else mesh._Kept.COARSE_NS
        with mock.patch.object(mesh._Kept, "key", staticmethod(lambda st: (st.st_ino, st.st_size))):
            with mock.patch.object(mesh.time, "time_ns", return_value=newest + step):
                self.assertEqual(mesh.decisions()[0]["question"], "old")
                self.write(self.calls, json.dumps(self.call(1, question="new")) + "\n", settle=False)
                self.assertEqual(mesh.decisions()[0]["question"], "new")
                self.assertEqual(mesh.get_decision("Q1")["question"], "new")
            st = os.stat(self.calls)
            OPENS.clear()
            with mock.patch.object(mesh.time, "time_ns", return_value=max(st.st_mtime_ns, st.st_ctime_ns) +
                                   mesh._Kept.COARSE_NS + 1):  # control: an older file is kept
                mesh.decisions()
                mesh.decisions()
            self.assertEqual(OPENS["decisions.jsonl"], 1)

    def test_a_damaged_line_is_reported_on_every_read(self):
        self.write(self.calls, json.dumps(self.call(1)) + "\n{broken\n")
        for _ in range(3):
            with mock.patch.object(mesh, "stderr_write") as said:
                self.assertEqual(mesh.decisions(), [self.call(1)])
            self.assertEqual(said.call_count, 1)

    def test_an_unfinished_write_goes_to_the_locked_read(self):
        self.write_calls([self.call(1)])
        mesh.decisions()
        with open(self.calls + ".pending", "w") as f:
            f.write("not a recovery copy")
        with mock.patch.object(mesh.decision_store, "recover", wraps=mesh.decision_store.recover) as recover:
            mesh.decisions()
            self.assertEqual(recover.call_count, 1)

    def test_a_lookup_finds_the_row_a_full_read_finds(self):
        rows = [self.call(1, aliases=["D1", "D2"]), self.call(2, aliases=["D2", "Q1"]), self.call(3, aliases=["Q3"]),
                self.call(3, question="again"), {"id": "Q4", "aliases": None}]
        self.write_calls(rows)
        mesh.decisions()
        self.assertIsNotNone(mesh._calls_kept())
        for did in ("Q1", "Q2", "Q3", "Q4", "D1", "D2", "Q9", "", None, 3):
            self.assertEqual(mesh.get_decision(did), mesh._find_row([dict(r) for r in rows], did), did)

    def test_a_missing_file_has_no_calls(self):
        self.write_calls([self.call(1)])
        self.assertEqual(len(mesh.decisions()), 1)
        os.unlink(self.calls)
        self.assertEqual((mesh.decisions(), mesh.get_decision("Q1")), ([], None))


class Roster(Records):
    def test_one_read_until_it_is_replaced(self):
        self.write_roster({"rr-a": {"status": "live", "goal": {"n": 1}}, "rr-b": {}})
        OPENS.clear()
        for _ in range(20):
            row = mesh.roster_row("rr-a")
            self.assertEqual(row, {"status": "live", "goal": {"n": 1}})
            row["goal"]["n"] = 2
            full = mesh.load_roster()
            self.assertEqual(list(full), ["rr-a", "rr-b"])
            self.assertEqual(full["rr-a"]["goal"], {"n": 1})
            full.clear()
            self.assertIsNone(mesh.roster_row("rr-none"))
        self.assertEqual(OPENS["roster.json"], 1)
        mesh._atomic_write(self.roster, json.dumps({"rr-b": {"status": "parked"}}))
        self.assertIsNone(mesh.roster_row("rr-a"))
        self.assertEqual(mesh.load_roster(), {"rr-b": {"status": "parked"}})

    def test_a_roster_that_cannot_be_read(self):
        self.write_roster({"rr-a": {}})
        self.assertEqual(mesh.load_roster(), {"rr-a": {}})
        for bad in ("{broken", "[]"):
            self.write(self.roster, bad)
            self.assertEqual((mesh.load_roster(), mesh.roster_row("rr-a")), ({}, None))
        os.unlink(self.roster)
        self.assertEqual((mesh.load_roster(), mesh.roster_row("rr-a")), ({}, None))
        os.mkdir(self.roster)  # no answer is not an empty roster
        self.assertRaises(IsADirectoryError, mesh.load_roster)
        self.assertRaises(IsADirectoryError, mesh.roster_row, "rr-a")

    def test_peer_list_reads_each_shared_file_once_or_twice(self):
        self.write_roster({"rr-%02d" % i: {"cli": "claude", "status": "parked"} for i in range(40)})
        os.makedirs(os.path.join(self.dir, "inbox"))
        with open(os.path.join(self.dir, "inbox", "rr-07.jsonl"), "w") as f:
            f.write(json.dumps({"id": "m1", "from": "rr-08", "text": "hi"}) + "\n")
        OPENS.clear()
        lines = mesh.t_peer_list({}).split("\n")
        self.assertEqual(len(lines), 40)
        self.assertEqual([ln.split()[0] for ln in lines if not ln.endswith("unread=0")], ["rr-07"])
        self.assertEqual(OPENS["roster.json"], 1)
        self.assertLessEqual(OPENS["sides.jsonl"], 2)


class Pass(Records):
    """scan() over live lanes, with a stand-in for tmux: `panes` is what the server has now."""

    def setUp(self):
        super().setUp()
        self.names = ["rr-%02d" % i for i in range(12)]
        self.panes = {"%%%d" % i: n for i, n in enumerate(self.names, 1)}
        self.write_roster({n: {"cli": "claude", "status": "live", "pane": p, "session_id": "sid-" + n}
                           for p, n in self.panes.items()})
        self.lists, self.answer = 0, True
        self.on_dialog, self.picked = set(), []
        for p in (mock.patch.object(po, "_tmux", self.tmux), mock.patch.object(mesh, "_tmux_out", self.tmux_out),
                  mock.patch.object(resume, "shows", self.shows),
                  mock.patch.object(resume, "pick", lambda pane: self.picked.append(pane) or "picked"),
                  mock.patch.object(ad, "_shows", lambda pane: False),
                  mock.patch.object(ad, "_look", lambda pane: (None, None)),
                  mock.patch.object(ad, "mode", lambda: "continue")):
            p.start()
            self.addCleanup(p.stop)

    def tmux(self, *args):
        self.lists += args[0] == "list-panes"
        if not self.answer:
            return 1, "", "lost server"
        return 0, "".join("%s\t0\t1\t0\tbash %s/launch/%s.sh\n" % (p, self.dir, n) for p, n in self.panes.items()), ""

    def tmux_out(self, *args):
        self.lists += args[0] == "list-panes"
        return "\n".join(self.panes) if args[0] == "list-panes" else None

    def shows(self, pane):
        return pane in self.on_dialog

    def scan(self):
        self.lists = 0
        OPENS.clear()
        return ad.scan(ad.RIDERS + ad.WATCHES)

    def test_a_quiet_pass_lists_the_panes_once(self):
        self.assertEqual(self.scan(), [])
        self.assertEqual((self.lists, OPENS["roster.json"]), (1, 1))
        self.scan()
        self.assertEqual((self.lists, OPENS["roster.json"]), (1, 0))  # the next pass looks for itself

    def test_a_lane_is_read_again_right_before_a_key(self):
        self.on_dialog = {"%3"}
        self.assertEqual(self.scan(), [("rr-02", "resume-dialog: picked")])
        self.assertEqual(self.picked, ["%3"])
        self.assertEqual(self.lists, 3)  # the pass, the closer look, and the pass again after something was done

    def test_no_key_into_a_pane_that_changed_hands_since_the_list(self):
        def shows(pane):
            if pane == "%3":
                self.panes["%3"] = "rr-other"
                return True
            return False
        with mock.patch.object(resume, "shows", shows):
            self.assertEqual(self.scan(), [])
        self.assertEqual(self.picked, [])

    def both_ways(self, step, moves_at, acted):
        """Lane rr-02's pane %3 stays its own (the step acts: the control), then goes to another lane after the pass
        listed the panes, at the first call of `moves_at` for it: the step leaves it alone."""
        owner, name = moves_at
        real = getattr(owner, name)
        for moves in (False, True):
            self.panes["%3"] = "rr-02"

            def spy(*args, **kw):
                if moves:
                    self.panes["%3"] = "rr-other"
                return real(*args, **kw)
            with self.subTest(moves=moves), mock.patch.object(owner, name, spy):
                acted.clear()
                ad._PASS.look = po.Look()
                try:
                    ad.first_look("rr-01")  # the pass's list, from before the move
                    res = step("rr-02")
                finally:
                    ad._PASS.look = None
                self.assertEqual((bool(acted), res == "none"), (not moves, moves), (acted, res))

    def patch(self, owner, **kw):
        for k, v in kw.items():
            p = mock.patch.object(owner, k, v)
            p.start()
            self.addCleanup(p.stop)

    def account(self, **kw):
        self.patch(ad, _rollover_holds=lambda name: False, pick=lambda how, sid, explicit=False: how,
                   _save_try=lambda *a: None, _rearm_if_unblocked=lambda name: None, **kw)

    def test_account_dialog_key_needs_the_lane_still_there(self):
        acted = []
        self.account(_shows=lambda pane: True, press=lambda pane, *a: acted.append(pane) or "continued")
        self.both_ways(ad._watch_lane, (ad, "_shows"), acted)

    def test_account_dialog_message_needs_the_lane_still_there(self):
        acted = []
        self.account(_refused_turn=lambda sid: "row-1", _nudge=lambda name, *a: acted.append(name) or "went on")
        self.both_ways(ad._watch_lane, (ad, "_refused_turn"), acted)

    def test_account_dialog_adoption_needs_the_lane_still_there(self):
        acted = []
        self.account(mode=lambda: "copy", _refused_turn=lambda sid: None, refusal=lambda sid: None,
                     _pane_claude_session=lambda e, pane, **kw: (1, "sid-new"),
                     _adopt_copied_session=lambda name, *a: acted.append(name) or True)
        self.patch(mesh, _claude_transcript=lambda sid: "t")
        self.both_ways(ad._watch_lane, (ad, "_pane_claude_session"), acted)

    def test_account_dialog_state_needs_the_lane_still_there(self):
        """A row that gave up is cleared once someone got the dialog past, not because the pane changed hands."""
        acted = []
        self.account(gave_up=lambda *a: True)
        self.patch(ad, _save_try=lambda name, row: acted.append(name), _look=lambda pane: (None, None))
        self.patch(ad.stopped, stop=lambda *a: None)
        real = ad._watch_lane
        self.both_ways(lambda name: (real(name), "cleared" if acted else "none")[1], (ad, "_look"), acted)

    def test_account_dialog_rows_need_the_lane_still_there(self):
        """The wait for a background command, and the wake it went on after, end only for the lane's own pane."""
        acted = []
        real, self.row = ad._watch_lane, {}
        self.account(_row=lambda name, sid, pane: dict(self.row, sid=sid, pane=pane, fails=0),
                     _refused_turn=lambda sid: None, _dialog_gone=lambda pane: True)
        self.patch(ad, _save_try=lambda name, row: acted.append(name))
        self.patch(ad.stopped, since=lambda *a: "ok")
        for self.row, moves_at in (({"commandSince": 1}, (ad, "_dialog_gone")), ({"woke": "row-1"}, (ad.stopped, "since"))):
            with self.subTest(row=self.row):
                self.both_ways(lambda name: (real(name), "cleared" if acted else "none")[1], moves_at, acted)

    def limit_state(self, row=None):
        """The limit steps' state: none yet, or `row` for rr-02 from an earlier pass."""
        return {"lanes": {"rr-02": dict(row)} if row else {}, "xLanes": {"rr-02": dict(row)} if row else {}}

    ROW = {"sid": "sid-rr-02", "row": "row-1", "acct": "acct", "tries": 0, "hits": 0}

    def test_limit_resume_needs_the_lane_still_there(self):
        """Without a state row nothing is saved either; with one the lane is not woken."""
        acted = []
        self.patch(mesh, paused=lambda: False, claude_session_status=lambda sid: "idle", no_type=lambda e: False)
        self.patch(limit, stop_row=lambda sid: {"row": "row-1"}, acct_key=lambda ids: "acct", outcome=lambda *a: "pending",
                   note_block=lambda *a: None, blocked=lambda *a: False, _my_turn=lambda *a: True,
                   close_dialog=lambda *a: "none", save=lambda d: None)
        self.patch(limit.owner, signed_in_ids=lambda: None, session_owner_ids=lambda sid: None)
        self.patch(limit, wake=lambda name, *a: acted.append("wake") or (True, "typed"))
        with mock.patch.object(limit, "load", lambda: self.limit_state(self.ROW)):
            self.both_ways(limit.step, (limit, "blocked"), acted)
        with mock.patch.object(limit, "load", self.limit_state), \
                mock.patch.object(limit, "save", lambda d: acted.append("save")):
            self.both_ways(limit.step, (limit, "stop_row"), acted)
        with mock.patch.object(limit, "load", lambda: self.limit_state(self.ROW)), \
                mock.patch.object(limit, "save", lambda d: acted.append("save")), \
                mock.patch.object(limit, "note_block", lambda d, stop: d.update(blocks={"acct": 1})), \
                mock.patch.object(limit, "blocked", lambda *a: True):  # only the account's block is new
            self.both_ways(lambda name: (limit.step(name), "saved" if acted else "none")[1], (limit, "stop_row"), acted)

    def test_a_limit_row_is_dropped_only_for_the_lane_still_there(self):
        acted = []

        class Cli:
            FROM, KEY = "x-limit", "x"
            entry_of = staticmethod(ad.entry_of)
            stop_row = staticmethod(lambda sid, pane: None)
            outcome = staticmethod(lambda sid, row: "ok")
        self.patch(mesh, paused=lambda: False)
        self.patch(limit, stop_row=lambda sid: None, outcome=lambda *a: "ok", load=lambda: self.limit_state(self.ROW),
                   save=lambda d: acted.append("save"))
        for step, moves_at in ((limit.step, (limit, "outcome")), (lambda name: cli_limit.step(Cli, name), (Cli, "outcome"))):
            self.both_ways(lambda name: (step(name), "saved" if acted else "none")[1], moves_at, acted)

    def test_a_moved_lane_is_not_called_parking(self):
        acted = []
        self.account(_shows=lambda pane: True, press=lambda pane, *a: self.fail("a key while it is being parked"))
        self.patch(mesh, lane_parking=lambda name: acted.append(name) or True)
        self.both_ways(ad._watch_lane, (ad, "_shows"), acted)

    def test_the_other_clis_limit_step_needs_the_lane_still_there(self):
        acted = []

        class Cli:
            FROM, KEY, LABEL, NO_HOOK = "x-limit", "x", "X", None
            entry_of = staticmethod(ad.entry_of)
            stop_row = staticmethod(lambda sid, pane: {"row": "row-1"})
            outcome = staticmethod(lambda sid, row: "pending")
            quota_back = staticmethod(lambda stop, at, secs: (True, "over"))
            wake = staticmethod(lambda name, *a: acted.append("wake") or (True, "typed"))
        step = lambda name: cli_limit.step(Cli, name)  # noqa: E731
        self.patch(limit, save=lambda d: None, _tell=lambda *a: acted.append("tell"))
        with mock.patch.object(limit, "load", lambda: self.limit_state(self.ROW)):
            self.both_ways(step, (Cli, "quota_back"), acted)
        with mock.patch.object(limit, "load", lambda: self.limit_state(dict(self.ROW, tries=limit.MAX_TRIES))):
            self.both_ways(step, (Cli, "stop_row"), acted)  # it gives up and tells ROUTE
        with mock.patch.object(limit, "load", self.limit_state), \
                mock.patch.object(limit, "save", lambda d: acted.append("save")):
            self.both_ways(step, (Cli, "stop_row"), acted)

    def test_no_answer_from_tmux_is_asked_again_for_each_lane(self):
        self.answer = False
        self.on_dialog = set(self.panes)
        self.assertEqual(self.scan(), [])
        self.assertGreaterEqual(self.lists, len(self.names))
        self.assertEqual(self.picked, [])

    def test_a_command_outside_a_pass_always_asks(self):
        self.lists = 0
        for _ in range(3):
            self.assertEqual(ad.entry_of("rr-01")[1:], ("sid-rr-01", "%2"))
        self.assertEqual(self.lists, 3)


if __name__ == "__main__":
    unittest.main()
