"""Replay a PR that moves to another lane while its grant call waits on DECIDE's quiet queue.

PR lanes' own tests move a PR with a call written into the store. Here the first owner asks with the real command, the
human answers on the screen drawn before the move, and the poller reports a new commit after it. The host, the launcher
and the lanes are stubs. Run: python3 -m unittest test/test_replay_handoff.py
"""
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location("replay_" + name, str(ROOT / "test" / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C, L, S = _load("test_replay_calls"), _load("test_pr_lanes_grant"), _load("pr_lanes_box")
PR, FIRST = C.PR, L.AUTHORED


class ReplayHandoff(C.Box):
    def setUp(self):
        # PR lanes' box with the grant's fake host: the shared lane owns the PR, and a failing check lets it hand over.
        self.box = L.GrantAcrossLanes("post")
        self.box.setUp()
        self.addCleanup(self.box.doCleanups)
        self.state = self.box.state
        tmux = self.box.bin / "tmux"
        tmux.write_text(C.TD.FAKE_TMUX)
        tmux.chmod(0o755)
        self.reader = self.box.bin / "gh-reader"
        self.reader.write_text(C.READER)
        self.reader.chmod(0o755)
        self.box.env.update(FLEET_TMUX_SOCKET="replay-none", FLEET_GH_BIN=str(self.reader), FLEET_WAKE_SPAWN="0")
        roster = self.box.get("roster.json")
        roster["DECIDE"] = {"name": "DECIDE", "cli": "claude", "mode": "desk", "pane": "%9"}
        self.box.put("roster.json", roster)
        self.head(C.HEAD)

    def grant(self, cid, lane):
        return self.box.cli("grant", PR, "--call", cid, env=dict(FLEET_NAME=lane, FLEET_ROLE="worker"))["state"]

    def heard(self, *lanes):
        return [len(self.answers(lane)) for lane in lanes]

    def answer_twice(self, screen, cid):
        self.type("a", screen)
        self.assertEqual(self.row(cid)["status"], "answered")
        self.type("a", screen, code=None)
        self.fleet("decisions", "retry", cid, code=None)

    def test_without_a_move_the_first_owner_hears_the_yes_and_writes(self):
        cid = self.ask(FIRST)
        self.answer_twice(self.draw(), cid)
        self.assertEqual(self.heard(FIRST), [1])
        self.assertEqual(self.grant(cid, FIRST), "active")
        self.box.post(FIRST)
        self.assertEqual(len(self.box.mutations()), 1)

    def test_the_yes_to_a_call_asked_before_the_move_reaches_the_new_owner_who_alone_can_write(self):
        cid = self.ask(FIRST)
        screen = self.draw()
        self.box.dedicate(PR)
        new = self.box.owner(PR)
        self.assertNotEqual(new, FIRST)
        self.box.post(new, error="no active")
        self.answer_twice(screen, cid)
        self.assertEqual(self.heard(new, FIRST), [1, 0])
        self.assertEqual(self.grant(cid, new), "active")
        self.box.post(FIRST, "r1", error="belongs to " + new)
        self.assertEqual(self.box.mutations(), [])
        self.box.post(new, "r2")
        self.box.post(new, "r2")  # the same request again
        self.assertEqual(len(self.box.mutations()), 1)

        before = [len(self.box.wakes(lane, PR)) for lane in (new, FIRST)]
        self.head(C.NEXT)
        for _ in range(2):
            self.box.poll(S.snapshot(PR, headSha=C.NEXT, build="failing", reviewState="needs-work"))
        self.assertEqual([len(self.box.wakes(lane, PR)) for lane in (new, FIRST)], [before[0] + 1, before[1]],
                         json.dumps(self.box.inbox(new)))


if __name__ == "__main__":
    unittest.main()
