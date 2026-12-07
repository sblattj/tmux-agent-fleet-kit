"""Exercise the fleet CLI and inspect the real inbox JSONL for issue #432."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

FLEET = Path(__file__).resolve().parents[1] / "bin" / "fleet"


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
                env.update(HOME=directory, FLEET_STATE=directory, FLEET_NAME="sender")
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


if __name__ == "__main__":
    unittest.main()
