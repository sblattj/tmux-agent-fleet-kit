"""A line the ACP agent should not have written never ends the host's reader (issue #494 follow-up): the turn it came in
ends, and the next prompt works. A real host runs, so its own pipe settings count. Also: a half-written permission row
does not take the next one with it."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib")
sys.path.insert(0, LIB)
import fleet_acp_host as h  # noqa: E402
import fleet_acp_perm as perm  # noqa: E402

BAD = {
    "a byte that is no UTF-8": b"\xff",
    "one inside a frame": b'{"method": "session/update", "params": {"update": {"title": "caf\xe9"}}}',
    "half a character": b"\xe2\x82",
    "an id that is a list": b'{"id": [1], "result": {}}',
    "params that are a list": b'{"method": "session/update", "params": [1]}',
    "a permission request without its parts": b'{"id": 7, "method": "session/request_permission", "params": [1]}',
    "an answer that is no object": b"{}",
    "very deep JSON": b"[" * 200000,
}
AGENT = r"""
import json, sys
sid, path = sys.argv[1:]
with open(path) as f:
    bad = {k: v.encode("latin-1") for k, v in json.load(f).items()}
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    res = {"session/new": {"sessionId": sid}, "session/prompt": {"stopReason": "end_turn"}}.get(m.get("method"), {})
    if m.get("method") == "session/prompt":
        text = m["params"]["prompt"][0]["text"]
        line = bad.get(text, b"{}")
        if text == "an answer that is no object":
            res = [1]
        sys.stdout.buffer.write(line + b"\n")
        if b'"id": 7' in line:  # a request: the turn goes on once it is answered
            sys.stdout.buffer.flush()
            if json.loads(sys.stdin.readline())["id"] != 7:
                sys.exit(1)
    sys.stdout.buffer.write(json.dumps({"id": m["id"], "result": res}).encode() + b"\n")
    sys.stdout.buffer.flush()
"""


class BadLines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_STATE": tmp.name, "FLEET_ACP_STOP_WAIT": "1", "FLEET_STOP_WAIT": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.makedirs(h.acp_dir())

    def start(self, name):
        bad = os.path.join(h.acp_dir(), "bad")
        with open(bad, "w") as f:
            json.dump({k: v.decode("latin-1") for k, v in BAD.items()}, f)
        with open(h.paths(name)["config"], "w") as f:
            json.dump({"name": name, "cli": "claude", "cwd": h.acp_dir(), "argv": [sys.executable, "-c", AGENT, name, bad]}, f)
        p = subprocess.Popen([sys.executable, os.path.join(LIB, "fleet_acp_host.py"), "serve", name],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait, 20)
        self.addCleanup(h.end, name)
        self.until(name, lambda s: s.get("state") == "ready", "the host did not start")

    def until(self, name, ok, why):
        end, st = time.time() + 10, {}
        while time.time() < end:
            try:
                st = h.request(name, {"verb": "status"}, 3.0)
                if ok(st):
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        self.fail("%s: %s" % (why, st))

    def prompt(self, name, text, n):
        self.assertTrue(h.request(name, {"verb": "prompt", "text": text})["ok"])
        self.until(name, lambda s: s["prompts"] == n and s["turn"] == "idle" and not s["queue"], "the turn did not end")

    def test_the_turn_ends_and_the_next_prompt_works(self):
        self.start("ok")
        self.prompt("ok", "control", 1)
        for i, text in enumerate(BAD):
            with self.subTest(text):
                name = "L%d" % i  # a host of its own: one that hangs can't fail the others
                self.start(name)
                self.prompt(name, text, 1)
                self.prompt(name, "next", 2)

    def test_a_bad_byte_costs_only_itself(self):
        self.start("L")
        self.prompt("L", "one inside a frame", 1)
        with open(h.paths("L")["frames"]) as f:
            titles = [((r["msg"].get("params") or {}).get("update") or {}).get("title")
                      for r in map(json.loads, f) if r["dir"] == "<"]
        self.assertIn("caf�", titles)


class HalfRow(unittest.TestCase):
    def test_the_next_row_has_its_own_line(self):
        ask = {"toolCall": {"toolCallId": "t", "kind": "execute", "title": "x"}, "options": []}
        writers = {"asked": lambda st: perm.handle({"role": "worker", "cli": "codex"}, "L", ask, state=st),
                   "unasked": lambda st: perm.unasked_row({"cli": "agy"}, "L", "s", {"toolCallId": "t", "title": "x"}, state=st)}
        for label, write in writers.items():
            for before in (None, "", '{"t": 1}\n', '{"t": 1}\n{"t": 2, "na'):
                with self.subTest(label, before=before), tempfile.TemporaryDirectory() as st:
                    p = perm.perm_path("L", st)
                    if before is not None:
                        os.makedirs(os.path.dirname(p))
                        with open(p, "w") as f:
                            f.write(before)
                    write(st)
                    write(st)
                    with open(p) as f:
                        got = f.read()
                    whole = (before or "") + ("\n" if before and not before.endswith("\n") else "")
                    self.assertTrue(got.startswith(whole))
                    rows = got[len(whole):].split("\n")
                    self.assertEqual((len(rows), rows[-1]), (3, ""))
                    self.assertEqual([json.loads(r)["toolCallId"] for r in rows[:2]], ["t", "t"])
                    self.assertEqual(len(perm.tick_lines(st)), 1)  # the flagged rows are seen


if __name__ == "__main__":
    unittest.main()
