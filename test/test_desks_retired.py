#!/usr/bin/env python3
"""Part of #505: messages to a desk that 1.0 retired go to its successor and never reopen it.
Controls: the same names in a fleet where the desk is live, or only off, still go to the desk itself. Temp state only."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_decisions as decisions  # noqa: E402
import fleet_desks_off as desks_off  # noqa: E402
import fleet_desks_retired as retired  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

DESKS = ("ROUTE", "DECIDE", "INBOX", "WATCH", "LEARN", "LISTEN", "BROWSE")


class Box(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX"))}
        env["FLEET_STATE"] = self.state
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        # status parked, so nothing here looks for a pane
        self.put("roster.json", {d: {"cli": "claude", "status": "parked", "session_id": "s-" + d} for d in DESKS})

    def put(self, name, value):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump(value, f)

    def retire(self, *desks, **other):
        off = {d: {"since": "2026-01-01T00:00:00Z", "by": "fleet update", "why": None, "retired": True, "prior": None}
               for d in desks}
        off.update(other)
        self.put("desks-off.json", off)

    def rows(self, name):
        return mesh._parse_lines(mesh._inbox_path(name))


class Retired(Box):
    def test_names(self):
        old = ("WATCH", "LEARN", "LISTEN", "BROWSE")
        self.assertEqual([mesh.live_name(d) for d in old], list(old), "control: live desks keep their names")
        plain = {"since": "2026-01-01T00:00:00Z", "by": "human", "why": None}
        self.put("desks-off.json", {d: plain for d in old})
        self.assertEqual([mesh.live_name(d) for d in old], list(old), "control: off is not retired")
        self.retire(*old)
        self.assertEqual([mesh.live_name(d) for d in old], ["ROUTE", "DECIDE", "INBOX", "ROUTE"])
        self.retire(*old, INBOX=plain)
        self.assertEqual(mesh.live_name("LISTEN"), "DECIDE", "INBOX is off")
        self.put("desks-off.json", {"ROUTE": dict(plain, retired=True)})
        self.assertEqual(mesh.live_name("ROUTE"), "ROUTE", "a kept desk is never retired")

    def test_deliver_reaches_the_successor_and_never_reopens(self):
        with mock.patch.object(mesh, "reopen_or_heal", return_value=(None, None, "stub")) as reopen:
            mesh.deliver("w1", "WATCH", "before")
            self.assertEqual(reopen.call_args[0][1], "WATCH", "control: a parked desk is reopened today")
            reopen.reset_mock()
            self.retire("WATCH")
            out = mesh.deliver("w1", "WATCH", "after")
            self.assertEqual(reopen.call_args[0][1], "ROUTE")
        self.assertIn("w1 -> ROUTE", out)
        self.assertIn("WATCH was retired by the move to 1.0; messages to it go to ROUTE", out)
        self.assertEqual([r["text"] for r in self.rows("WATCH")], ["before"])
        self.assertEqual([r["text"] for r in self.rows("ROUTE")],
                         ["after\n[sent to WATCH: WATCH was retired by the move to 1.0; messages to it go to ROUTE]"])

    def test_native_send_to_browse_is_typed_and_names_the_command(self):
        live = {"cli": "claude", "status": "live", "pane": "%1"}
        self.put("roster.json", {"w1": live, "ROUTE": live, "BROWSE": dict(live, status="parked")})
        self.retire("BROWSE")
        os.environ.update(CLAUDECODE="1", FLEET_NAME="w1")
        with mock.patch.object(mesh, "wake", return_value=("typed", True, "")) as wake, \
                mock.patch.object(mesh, "stopped", return_value=False), \
                mock.patch.object(mesh, "spawn_waker"), mock.patch.object(mesh, "spawn_unread_watch"), \
                mock.patch.object(mesh, "_MCP_CALL", [True]):
            self.assertIn("call SendMessage", mesh.deliver("w1", "ROUTE", "direct"), "control: a plain send is native")
            wake.assert_not_called()
            out = mesh.deliver("w1", "BROWSE", "open a page")
            wake.assert_called_once()
            self.assertEqual(mesh._MCP_CALL, [True])
        for text in (out, self.rows("ROUTE")[-1]["text"]):
            self.assertIn("BROWSE was retired", text)
            self.assertIn("fleet browser-job request", text)
        self.assertNotIn("call SendMessage", out)
        self.assertNotIn("native", self.rows("ROUTE")[-1])

    def test_desks_on_and_off_say_retired(self):
        self.retire("WATCH")
        with mock.patch.object(desks_off, "_fleet", side_effect=AssertionError("ran a fleet command")):
            rc, lines = desks_off.on("WATCH")
            self.assertEqual(rc, 1)
            self.assertIn("retired by the move to 1.0; messages to it go to ROUTE", lines[0])
            self.assertEqual(desks_off.off("WATCH")[0], 0)
        self.assertTrue(desks_off.read()["WATCH"]["retired"])


class StoredAnswers(Box):
    """Answers to calls a retired desk asked, with the real commands. The stub fleet can't reopen the successor, so each
    answer stays owed a wake and every upkeep run looks at it again."""
    KIT = os.path.dirname(HERE)

    def setUp(self):
        super().setUp()
        stub = os.path.join(self.state, "stub-fleet")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(stub, 0o755)
        os.environ.update(FLEET_BIN=stub, FLEET_NO_DESKS="1", HOME=self.state, FLEET_WAKE_SPAWN="0",
                          FLEET_TMUX_SOCKET="retired-none-%d" % os.getpid())

    def run_kit(self, *args, name="DECIDE", role="decide", stdin="", code=0):
        out = subprocess.run(args, input=stdin, env=dict(os.environ, FLEET_NAME=name, FLEET_ROLE=role), text=True,
                             capture_output=True, timeout=60)
        self.assertEqual(out.returncode, code, out.stdout + out.stderr)
        return out.stdout + out.stderr

    def fleet(self, *args, **kw):
        return self.run_kit(os.path.join(self.KIT, "bin", "fleet"), *args, **kw)

    def ask(self, desk):
        out = self.fleet("decisions", "ask", "Which colour for the demo?", "--options", "red,blue", name=desk,
                         role=desk.lower())
        return re.search(r"opened (Q\d+)", out).group(1)

    def answer(self, cid):
        args = {"id": cid, "answer": "a", "version": mesh.decision_version(mesh.get_decision(cid))}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "decision_answer", "arguments": args}}
        out = self.run_kit(sys.executable, os.path.join(self.KIT, "lib", "fleet_mesh.py"), "serve",
                           stdin=json.dumps(call) + "\n")
        self.assertFalse(json.loads(out.splitlines()[0])["result"]["isError"], out)

    def script(self, body, code=0):
        return self.run_kit(sys.executable, "-c", "import os, sys\nsys.path.insert(0, %r)\nimport fleet_mesh as m\n%s" % (
            os.path.join(self.KIT, "lib"), body), code=code)

    def upkeep(self, times=2):
        for _ in range(times):
            self.fleet("decisions", "upkeep")

    def answers(self, *lanes):
        return [len([r for r in self.rows(lane) if r["text"].startswith("[answer ")]) for lane in lanes]

    def receipt(self, cid, desk):
        return mesh.get_decision(cid)["answerDelivery"]["lanes"][desk]

    def test_an_answer_arrives_once(self):
        live = self.ask("LEARN")
        cid = self.ask("WATCH")
        self.retire("WATCH")
        self.answer(live)
        self.answer(cid)
        self.upkeep()
        self.fleet("decisions", "retry", cid)
        self.assertEqual(self.answers("ROUTE", "WATCH"), [1, 0])
        self.assertEqual(self.answers("LEARN"), [1], "control: a live desk")
        self.assertTrue(self.receipt(cid, "WATCH")["inbox"])
        self.assertIn("[sent to WATCH: WATCH was retired", self.rows("ROUTE")[-1]["text"])

    def crash_after_write(self, cid, lane):
        self.script("""
write = m._append_record
def crash(stream, line):
    write(stream, line)
    stream.flush()
    if str(stream.name).endswith("/inbox/%s.jsonl"):
        os._exit(37)
m._append_record = crash
m.t_decision_answer({"id": %r, "answer": "a", "version": m.decision_version(m.get_decision(%r))})""" % (lane, cid, cid),
                    code=37)
        self.assertEqual(self.answers(lane), [1])
        self.assertFalse(self.receipt(cid, "LISTEN")["inbox"], "the crash was before the save")

    def test_a_crash_between_the_write_and_the_save_leaves_one_copy(self):
        cid = self.ask("LISTEN")
        self.retire("LISTEN")
        self.crash_after_write(cid, "INBOX")
        self.upkeep()
        self.assertEqual(self.answers("INBOX", "DECIDE", "LISTEN"), [1, 0, 0])
        self.assertTrue(self.receipt(cid, "LISTEN")["inbox"])

    def test_one_copy_when_the_successor_changes_after_a_crash(self):
        cid = self.ask("LISTEN")
        self.retire("LISTEN")
        self.crash_after_write(cid, "INBOX")
        self.retire("LISTEN", INBOX={"since": "2026-01-01T00:00:00Z", "by": "human", "why": None})
        self.assertEqual(mesh.live_name("LISTEN"), "DECIDE")
        self.upkeep()
        self.assertEqual(self.answers("INBOX", "DECIDE", "LISTEN"), [1, 0, 0])

    def test_an_answer_amended_before_the_write_is_not_sent(self):
        cid = self.ask("WATCH")
        self.retire("WATCH")
        self.script("""
send = m.deliver
def amend_first(frm, to, *a, **kw):
    if to == "WATCH":
        row = m.get_decision(%r)
        line = {"id": row["id"], "amend": True, "verbatim": "a: red | amended: no, blue", "amendmentId": "demo",
                "amendsIdentity": m.answer_delivery_identity(row)}
        m._append_line(m.decisions_log_path(), m.json.dumps(line))
    return send(frm, to, *a, **kw)
m.deliver = amend_first
m.t_decision_answer({"id": %r, "answer": "a", "version": m.decision_version(m.get_decision(%r))})""" % (cid, cid, cid))
        self.upkeep()
        self.assertEqual(self.answers("ROUTE", "WATCH"), [0, 0])
        self.assertIn("amended: no, blue", mesh.get_decision(cid)["answer"])

    def test_an_unreadable_file_keeps_the_answer_owed(self):
        cid = self.ask("WATCH")
        self.damage()
        self.answer(cid)
        self.upkeep()
        self.assertEqual(self.answers("ROUTE", "WATCH"), [0, 0])
        self.retire("WATCH")
        self.upkeep()
        self.assertEqual(self.answers("ROUTE", "WATCH"), [1, 0])

    def damage(self):
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            f.write('{"WATCH": {"retired": tr')

    def damaged(self):
        with open(os.path.join(self.state, "desks-off.json")) as f:
            return f.read() == '{"WATCH": {"retired": tr'

    def test_an_unreadable_file_refuses_and_is_not_written(self):
        self.damage()
        out = self.fleet("send", "WATCH", "hello", name="w1", role="worker", code=1)
        self.assertIn("desks-off.json can't be read (not valid JSON)", out)
        self.assertEqual(self.rows("WATCH") + self.rows("ROUTE"), [])
        self.fleet("send", "AUTH", "hello", name="w1", role="worker")
        self.assertEqual([r["text"] for r in self.rows("AUTH")], ["hello"], "control: another name")
        for args in (("desks", "off", "LISTEN"), ("desks", "on", "LISTEN"), ("launch", "WATCH", "prompt", os.devnull)):
            out = self.fleet(*args, name="", role="", code=1)
            self.assertIn("can't be read", out, args)
        for flip in (desks_off.off, desks_off.on):
            rc, lines = flip("INBOX")
            self.assertEqual(rc, 1)
            self.assertIn("can't be read", lines[0])
        self.assertTrue(self.damaged())
        self.assertEqual(mesh.live_name("WATCH"), "WATCH", "a display only reads the name")

    def test_a_file_damaged_during_a_failed_park_is_not_written(self):
        self.put("roster.json", {"INBOX": {"cli": "claude", "status": "live"}})

        def park(args, env=None):
            self.damage()
            return 1, "stub"
        with mock.patch.object(desks_off, "_fleet", side_effect=park):
            rc, lines = desks_off.off("INBOX", compact=False)
        self.assertEqual(rc, 1)
        self.assertIn("was not put back", lines[-1])
        self.assertTrue(self.damaged())

    def test_an_old_relay_is_retried_at_the_successor(self):
        """Answers from before the receipts: the shared log has only the result text."""
        cid = self.ask("WATCH")
        self.ask("LEARN")

        def old_row(row):
            row.pop("laneCall")
            row.update(status="answered", answer="a: red")
        mesh.update_decision(cid, old_row)

        def retry(result):
            mesh._append_line(mesh.decisions_log_path(), json.dumps(
                {"id": cid, "verbatim": "a: red", "delivery": {"WATCH": result}, "relayedTo": ["WATCH"]}))
            with mock.patch.object(mesh, "reopen_or_heal", return_value=(None, None, "stub")) as reopen:
                decisions._retry_legacy(cid, mesh.get_decision(cid))
            return [c[0][1] for c in reopen.call_args_list]
        self.assertEqual(retry("FAILED WATCH: disk"), ["WATCH"], "control: a live desk is only woken")
        self.assertEqual(self.answers("ROUTE", "WATCH"), [0, 0])
        self.retire("WATCH")
        self.assertEqual(retry("delivered DECIDE -> ROUTE (inbox written; reopen FAILED: x)"), ["ROUTE"])
        self.assertEqual(self.answers("ROUTE", "WATCH"), [0, 0])
        self.assertEqual(retry("FAILED WATCH: disk"), ["ROUTE"])
        self.assertEqual(self.answers("ROUTE", "WATCH"), [1, 0])
        self.damage()
        with self.assertRaises(retired.Unreadable):
            retry("FAILED WATCH: disk")
        self.assertEqual(self.answers("ROUTE", "WATCH"), [1, 0])


if __name__ == "__main__":
    unittest.main()
