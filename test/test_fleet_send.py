"""Exercise the fleet CLI and inspect the real inbox JSONL for issue #432."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

FLEET = Path(__file__).resolve().parents[1] / "bin" / "fleet"
LIB = FLEET.parents[1] / "lib"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, str(LIB))

import fleet_mesh  # noqa: E402
import fleet_send_cli  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1045: a send with no lane name is signed by the processes above it


class TestFleetSend(unittest.TestCase):
    def test_help(self):
        result = subprocess.run([str(FLEET), "send", "--help"], capture_output=True, text=True, check=True, timeout=10)
        self.assertIn("fleet send <to> --file PATH", result.stdout)
        self.assertIn("fleet send <to> -", result.stdout)
        print("PASS fleet send: help")

    def test_inputs(self):
        payload = b"line one\r\nline two has 'quotes' and `backticks`\n\n"
        cases = [
            ("file", ["--file", "message text.txt"], b"", payload),
            ("stdin", ["-"], payload, payload),
            ("legacy", ["line", "one"], b"", b"line one"),
            ("empty stdin", ["-"], b"", b""),
            ("large stdin", ["-"], b"x" * 150000, b"x" * 150000),
            ("invalid UTF-8", ["-"], b"\xff", None),
            ("unreadable file", ["--file", "missing.txt"], b"", None),
            ("extra file argument", ["--file", "message text.txt", "extra"], b"", None),
        ]
        for label, args, stdin, expected in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "message text.txt").write_bytes(payload)
                env = {key: value for key, value in os.environ.items() if not key.startswith(("FLEET_", "TMUX"))}
                env.update(HOME=directory, FLEET_STATE=directory, TMUX_TMPDIR=directory, FLEET_NAME="sender")
                result = subprocess.run(
                    [str(FLEET), "send", "receiver", *args], cwd=root, env=env, input=stdin,
                    capture_output=True, timeout=10,
                )
                inbox = root / "inbox" / "receiver.jsonl"
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"fleet send", result.stderr)
                    self.assertFalse(inbox.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    record = json.loads(inbox.read_text())
                    self.assertEqual((record["from"], record["to"]), ("sender", "receiver"))
                    self.assertEqual(record["text"].encode(), expected)
                print(f"PASS fleet send: {label}")

    def send(self, directory, extra, script=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("FLEET_", "TMUX"))}
        env.update(HOME=directory, FLEET_STATE=directory, TMUX_TMPDIR=directory, **extra)
        result = subprocess.run([str(FLEET), "send", "receiver", "hi"], env=env, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads((Path(directory) / "inbox" / "receiver.jsonl").read_text().splitlines()[-1])

    def test_sender_name(self):
        cases = [
            ("plain shell", {}, "human"),
            ("plain shell that knows the desk's name", {"FLEET_ROUTE": "ROUTE"}, "human"),
            ("ROUTE", {"FLEET_NAME": "ROUTE", "FLEET_ROLE": "route"}, "ROUTE"),
            ("desk", {"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide"}, "DECIDE"),
            ("lane", {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"}, "lane-a"),
        ]
        for label, extra, expected in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                record = self.send(directory, extra)
                self.assertEqual(record["from"], expected)
                shown = subprocess.run(
                    [sys.executable, "-c", "import json, sys, fleet_mesh; "
                     "print(fleet_mesh.inbox_line(json.loads(sys.argv[1])))", json.dumps(record)],
                    env=dict(os.environ, PYTHONPATH=str(LIB), FLEET_STATE=directory), capture_output=True, text=True,
                    check=True, timeout=30).stdout
                self.assertIn(" from %s: hi" % expected, shown)
                print(f"PASS fleet send: sender, {label}")

    def test_adopted_desk_keeps_its_name(self):
        # issue #824: a desk resumed outside `fleet desks up` has no FLEET_NAME; its adopted row names it
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch("fleet_desk_adopt.identity", return_value=("ROUTE", "route")):
            os.environ.pop("FLEET_NAME", None)
            os.environ.pop("FLEET_SIDE", None)
            self.assertEqual(fleet_send_cli.sender_name(), "ROUTE")
        print("PASS fleet send: sender, adopted desk")

    def test_plain_shell_does_not_answer_a_route_hold(self):
        marker = {"calls": ["R1"], "holds": {"R1": "ROUTE"}}
        self.assertEqual(fleet_mesh.rearm_reason("ROUTE", "go", marker), "from ROUTE")
        self.assertIsNone(fleet_mesh.rearm_reason("human", "go", marker))
        self.assertIsNone(fleet_mesh.rearm_reason("human", "go", {"calls": ["Q1"]}))
        print("PASS fleet send: a plain shell does not re-arm a wait as ROUTE would")

    def test_what_a_message_text_still_rearms(self):
        # the name alone re-arms nothing, but a call id or a relayed answer does, whoever sent it
        marker = {"calls": ["Q1"]}
        self.assertEqual(fleet_mesh.rearm_reason("human", "[answer Q1] a", marker), "answer Q1")
        self.assertEqual(fleet_mesh.rearm_reason("human", "Q1 is in", marker), "names Q1")

    def test_scheduled_wake_still_rearms_a_loop_lane(self):
        # the scheduled wake used to arrive as ROUTE, which re-armed a hold on someone outside the fleet
        wake = "PR-LOOP WAKE acme/widget#5 (new commit): run one loop pass"
        loop = {"calls": ["R1"], "prLoop": "acme/widget#5"}
        for label, holds, expected in (("no hold", {}, "wake acme/widget#5"),
                                       ("outside hold", {"R1": "outside"}, "wake acme/widget#5"),
                                       ("ROUTE hold", {"R1": "ROUTE"}, None)):
            with self.subTest(label):
                self.assertEqual(fleet_mesh.rearm_reason("pr-loop", wake, dict(loop, holds=holds)), expected)
        other = dict(loop, holds={"R1": "outside"}, prLoop="acme/widget#50")
        self.assertIsNone(fleet_mesh.rearm_reason("pr-loop", wake, other))
        self.assertIsNone(fleet_mesh.rearm_reason("pr-loop", "look at this", dict(loop, holds={"R1": "outside"})))


if __name__ == "__main__":
    unittest.main()
