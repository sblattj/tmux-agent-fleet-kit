"""Draft cards next to open calls (issue #503): no way to answer a call approves a send. Same harness as
test_decide_send.py, kept apart so the two files run side by side."""
import json
import re
import subprocess
import sys
import unittest
import urllib.error
import urllib.request

import test.test_decide_send as desk
from test.lane_env import run_as_person

run_as_person()  # issue #1034: a lane can't start the page or answer on it, so no lane may be above these tests

ROOT, FLEET = desk.ROOT, desk.FLEET


class Calls(desk.Base):
    """A card next to open calls, and every other way to answer a call (from the review of #444 and #470)."""

    def setUp(self):
        super().setUp()
        self.env["FLEET_DECIDE"] = "DECIDE"
        (self.state / "roster.json").write_text(json.dumps(
            {"lane-a": {"name": "lane-a", "cli": "claude", "mode": "goal", "pane": "%3"}}))
        subprocess.run([str(ROOT / "bin/fleet-goal"), "new", self.env["FLEET_DESK_GOAL"], "--goal", "Run the decisions desk"],
                       env=self.env, stdout=subprocess.DEVNULL, check=True)
        self.draft()
        self.number, self.version, _ = self.card()
        self.words = "send %s" % self.number

    def mcp(self, who, tool, **arguments):
        rows = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}]
        path = self.tmp / "stdin"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return self.raw(who, ["bash", "-c", 'exec "$@" < "$0"', str(path), sys.executable, str(ROOT / "lib/fleet_mesh.py"),
                              "serve"])

    def call(self, kind):
        who, more = {"draft": ("outbox", {"sendApproval": True, "outboxDraftId": "d1"}),
                     "wording": ("outbox", {"sendApproval": False}), "plain": ("worker", {}),
                     # An OUTBOX question with no send marker, and a lane's call that names OUTBOX as its source.
                     "unmarked": ("outbox", {}), "relayed": ("worker", {"source": "OUTBOX"})}[kind]
        self.asked = getattr(self, "asked", 0) + 1
        out = self.mcp(who, "decision_open", question="Which one, take %s?" % self.asked,
                       options=[self.words, "send", "drop"], **more)
        cid = re.search(r"opened (Q\d+)", out)
        self.assertIsNotNone(cid, out)
        self.desk("decide", "decisions", "desk", "take", cid[1])
        return cid[1]

    def row(self, cid):
        rows = [json.loads(line) for line in (self.state / "decisions.jsonl").read_text().splitlines() if line.strip()]
        return next(row for row in rows if row["id"] == cid)

    def call_version(self, cid):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh as m; "
                "print(m.decision_version(next(r for r in m.decisions() if r['id'] == sys.argv[2])))")
        return subprocess.run([sys.executable, "-c", code, str(ROOT / "lib"), cid], env=self.env, check=True,
                              stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def receipt(self):
        out = self.desk("decide", "decisions", "queue", "--receipt")
        self.assertIn("Drafts: 1 to send.", out)
        return re.search(r"View receipt: (\S+)", out)[1]

    def answer(self, how, cid):
        version = self.call_version(cid)
        if how == "letter":
            self.desk("decide", "decisions", "pick", cid, "--version", version, "a", rc=None)
        elif how == "text":
            self.desk("decide", "decisions", "pick", cid, "--version", version, "--text", self.words, rc=None)
        elif how == "queue letter":
            self.desk("decide", "decisions", "queue", "input", "--shown", self.receipt(), cid + "a", rc=None)
        elif how == "queue letter and card":
            self.desk("decide", "decisions", "queue", "input", "--shown", self.receipt(), "--send-card", str(self.number), "d1",
                      self.version, "--", cid + "a", rc=None)
        elif how == "queue batch":
            other = self.call("plain")
            self.desk("decide", "decisions", "queue", "input", "--shown", self.receipt(), cid + "a " + other + "a", rc=None)
            self.close(other)
        elif how == "mcp":
            self.mcp("decide", "decision_answer", id=cid, answer=self.words, version=version)
        elif how == "tui":
            path = self.tmp / "keys"
            path.write_text("a\n")
            self.raw("human", ["bash", "-c", 'exec "$@" < "$0"', str(path), FLEET, "decisions", "tui", "--plain"], rc=None)
        elif how == "desk answer":
            self.desk("decide", "decisions", "desk", "answer", cid, self.words, rc=None)
        elif how == "mark":
            self.raw("decide", [sys.executable, str(ROOT / "lib/fleet_mesh.py"), "decision", "mark", cid, self.words,
                                "--version", version], rc=None)
        elif how == "elsewhere":
            self.desk("decide", "decisions", "desk", "elsewhere", cid, self.words, rc=None)
        else:
            self.web(cid, how)

    def web(self, cid, how):
        env = {k: v for k, v in self.env.items() if k not in ("FLEET_ROLE", "FLEET_NAME")}
        with (self.tmp / "web.err").open("w") as err:
            server = subprocess.Popen([sys.executable, str(ROOT / "lib/fleet_decisions.py"), "serve", "--port", "0"], env=env,
                                      stdout=subprocess.PIPE, stderr=err, universal_newlines=True)
        try:
            url = re.search(r"(http://\S+)/\?t=(\S+)", server.stdout.readline())
            state = self.run_("human", "decisions", "state", "--json")
            found = json.loads(state[state.index("{"):])
            shown = next(card for card in found.get("open", found.get("cards", [])) if card["id"] == cid)
            body = {"id": cid, "pickVersion": shown["pickVersion"], "rev": 1}
            body.update({"option": "a"} if how == "web letter" else {"text": self.words, "kind": "own"})
            request = urllib.request.Request(url[1] + "/api/pick", data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "X-Fleet-Token": url[2]})
            try:
                urllib.request.urlopen(request, timeout=20).close()
            except urllib.error.HTTPError as error:
                error.close()
        finally:
            server.terminate()
            server.wait(20)
            server.stdout.close()

    def close(self, cid):
        if self.row(cid)["status"] == "open":
            self.desk("decide", "decisions", "overtaken", cid, "--reason", "test done")

    def no_answer_approves(self, kind):
        for how in ("letter", "text", "queue letter", "queue letter and card", "queue batch", "mcp", "tui", "desk answer",
                    "mark", "elsewhere", "web letter", "web text"):
            with self.subTest(kind=kind, how=how):
                cid = self.call(kind)
                self.answer(how, cid)
                # A call about sending this draft stays open, unless DECIDE notes it was settled elsewhere. The control,
                # any other call, takes the answer.
                self.assertEqual(self.row(cid)["status"] == "open", kind == "draft" and how != "elsewhere", self.row(cid))
                self.assertEqual(self.approvals(), [])
                self.send(rc=1)
                self.assertEqual(self.sent(), [])
                self.close(cid)

    def test_no_answer_to_a_send_call_approves(self):
        self.no_answer_approves("draft")

    def test_no_answer_to_a_wording_call_approves(self):
        self.no_answer_approves("wording")

    def test_no_answer_to_a_plain_call_approves(self):
        self.no_answer_approves("plain")

    def test_no_answer_to_an_unmarked_outbox_question_approves(self):
        self.no_answer_approves("unmarked")

    def test_no_answer_to_a_call_relayed_from_outbox_approves(self):
        self.no_answer_approves("relayed")

    def test_only_a_send_call_needs_send_number(self):
        """Issue #597: an OUTBOX question that sends nothing is answered with decision_answer; a send call still is not,
        and send NUMBER on the shown card is the one way to approve the draft."""
        question, card = self.call("unmarked"), self.call("draft")
        out = self.mcp("decide", "decision_answer", id=question, answer="c", version=self.call_version(question))
        self.assertNotIn("explicit send path", out)
        self.assertEqual(self.row(question)["status"], "answered", out)
        out = self.mcp("decide", "decision_answer", id=card, answer="a", version=self.call_version(card))
        self.assertIn("explicit send path", out)
        self.assertEqual((self.row(card)["status"], self.approvals()), ("open", []))
        self.send(rc=1)
        self.type_send(self.number, self.version)
        self.send()
        self.assertEqual(len(self.sent()), 1)
        self.close(card)

    def test_doctor_and_retry_approve_nothing(self):
        for kind in ("draft", "wording"):
            cid = self.call(kind)
            store = self.state / "decisions.jsonl"
            store.write_text("".join(line + "\n" for line in store.read_text().splitlines()
                                     if line.strip() and json.loads(line)["id"] != cid))
            self.desk("decide", "decisions", "doctor", "--apply", rc=None)
            self.assertEqual(self.row(cid)["id"], cid)
            self.desk("decide", "decisions", "pick", cid, "--version", self.call_version(cid), "a", rc=None)
            self.desk("decide", "decisions", "retry", rc=None)
            self.assertEqual(self.approvals(), [])
            self.close(cid)
        self.send(rc=1)
        self.assertEqual(self.sent(), [])

    def test_send_number_next_to_two_calls(self):
        first, second = self.call("draft"), self.call("plain")
        shown = (self.number, "d1", self.version)
        out = self.desk("decide", "decisions", "queue", "input", "--shown", self.receipt(), "--send-card", *map(str, shown),
                        "--", "a", rc=None)
        self.assertNotIn('"route": "send"', out)
        self.assertEqual(self.approvals(), [])
        route = self.route(self.words, shown, receipt=self.receipt())
        self.assertEqual((route["route"], route["words"], route["version"]), ("send", self.words, self.version))
        self.desk("decide", "outbox", "approve", "d1", "--version", route["version"], "--words", route["words"],
                  "--decision", first)
        self.assertEqual(self.row(first)["status"], "open")
        self.send()
        self.send(rc=1)
        self.assertEqual(len(self.sent()), 1)
        self.close(first)
        self.assertEqual(self.row(first)["status"], "overtaken")
        self.close(second)

    def test_a_bare_sent_could_be_the_answer_to_a_call(self):
        self.sending(False)
        number = self.card()[0]
        self.assertEqual(self.route("sent")["id"], "d1")  # control: no call on screen
        cid = self.call("plain")
        out = self.desk("decide", "decisions", "queue", "--receipt")
        self.assertIn("Drafts: 1 to copy.", out)
        receipt = re.search(r"View receipt: (\S+)", out)[1]
        out = self.route("sent", rc=None, receipt=receipt)
        self.assertNotEqual(self.rc, 0)
        self.assertIn("Type the number: sent %s (d1)" % number, out)
        self.assertEqual((self.row(cid)["status"], self.ledger()["d1"]["state"]), ("open", "verified"))

    def test_an_unreadable_queue_file_counts_as_a_call_on_screen(self):
        self.sending(False)
        number = self.card()[0]
        path = self.state / "decisions-queue.json"
        self.assertEqual(self.route("sent")["id"], "d1")  # control: no file
        path.write_text('{"slots": []}')
        self.assertEqual(self.route("sent")["id"], "d1")  # control: a good file with no call
        for damage in (b"", b'{"slots": ["q', b'{"slots": ["\xff"]}', b"[]", b'{"slots": "q1"}', b'{"slots": [1]}'):
            with self.subTest(damage):
                path.write_bytes(damage)
                for words in ("sent", "not sent"):
                    out = self.route(words, rc=None)
                    self.assertNotEqual(self.rc, 0)
                    self.assertIn("Type the number: %s %s (d1)" % (words, number), out)
                self.assertEqual(self.route("sent %s" % number)["id"], "d1")
        self.assertEqual(self.ledger()["d1"]["state"], "verified")


if __name__ == "__main__":
    unittest.main()
