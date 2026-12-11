"""Issue #606: a tmux Kiro goal lane has one actor. `/goal` runs Kiro's "goal" workflow in a wf-coder step session
that has the lane's FLEET_NAME, the fleet MCP and the fleet steering. While it runs, a typed `[fleet] message from`
line gave the idle main session a turn of its own, and main read the inbox (advancing the shared cursor) and worked
the goal beside the step. Now no typed wake reaches main while the goal workflow runs: the inbox and a tmux notice
hold the message for the step, which reads peer_inbox every iteration. Markers are the steer rows Kiro writes into
the main session's messages.jsonl (the shapes a live kiro-cli 3.10.1 lane wrote)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_mesh import MeshBase, calls, keys, mesh  # noqa: E402

WF = "wf_0123456789abcdef"


def steer(method, **kw):
    d = dict(method=method, workflowId=kw.pop("wid", WF), **kw)
    return {"timestamp": "2026-12-11T15:21:47.609Z", "payload": {"type": "user", "source": "steer",
                                                                 "content": json.dumps(d)}}


class KiroGoalOneActor(MeshBase):
    def setUp(self):
        super().setUp()
        self.sess = os.path.join(self.tmp, "kiro", "sessions", "cwdhash", "sess_fake-1")
        os.makedirs(self.sess)
        self.rows = []

    def write(self, *rows):
        self.rows.extend(rows)
        with open(os.path.join(self.sess, "messages.jsonl"), "w") as f:
            for r in [{"timestamp": "x", "payload": {"type": "user", "content": "/goal --max 3 do it"}}] + self.rows:
                f.write(json.dumps(r) + "\n")

    def typed(self):
        if not os.path.exists(self.tmux + ".argv"):
            return []
        got = keys(self.tmux)
        os.remove(self.tmux + ".argv")
        return got

    def deliver(self, text="hello"):
        return mesh.deliver("alpha", "ki", text)

    def test_no_typed_wake_while_the_goal_workflow_runs(self):
        self.write(steer("_kiro/workflow/run_start", workflowName="goal"),
                   steer("_kiro/workflow/node_start", nodeId="work"))
        res = self.deliver("ping while the step works")
        self.assertEqual(self.typed(), [], "typed into the main session while its goal workflow runs")
        self.assertIn("deferred", res)
        self.assertIn(WF, res)
        self.assertEqual(self.inbox_lines("ki")[-1]["text"], "ping while the step works", "the inbox holds it")

    def test_typed_again_once_the_run_completes_fails_or_pauses(self):
        self.write(steer("_kiro/workflow/run_start", workflowName="goal"))
        self.deliver()
        self.assertEqual(self.typed(), [])
        self.write(steer("_kiro/workflow/paused", reason="iteration limit"))
        self.deliver()
        self.assertEqual(len(self.typed()), 2, "a paused goal workflow is not running: main gets the wake")
        self.write(steer("_kiro/workflow/node_start", nodeId="work"))  # resumed
        self.deliver()
        self.assertEqual(self.typed(), [], "a resumed goal workflow is the actor again")
        self.write(steer("_kiro/workflow/run_complete", status="failed"))
        self.deliver()
        self.assertEqual(len(self.typed()), 2, "a finished goal workflow: main gets the wake")

    def test_controls_other_workflow_other_lane_no_session_file(self):
        self.deliver()
        self.assertEqual(len(self.typed()), 2, "control: no session file, typed as before")
        self.write(steer("_kiro/workflow/run_start", workflowName="spec", wid="wf_other"))
        self.deliver()
        self.assertEqual(len(self.typed()), 2, "control: a workflow other than goal does not hold the wake")
        self.write(steer("_kiro/workflow/run_start", workflowName="goal"),
                   steer("_kiro/workflow/run_complete", status="completed", wid="wf_other"))
        self.deliver()
        self.assertEqual(self.typed(), [], "another workflow's run_complete does not end the goal run")
        self.assertIsNone(mesh.kiro_goal_running(self.roster["cl"]), "control: a claude lane is never held")

    def test_a_waiting_waker_leaves_a_notice_instead_of_typing(self):
        self.write(steer("_kiro/workflow/run_start", workflowName="goal"))
        self.deliver("queued while busy")
        self.assertEqual(self.typed(), [])
        os.environ["FLEET_WAKE_DEFER_MAX"] = "1"
        try:
            out = mesh.wake_later("ki")
        finally:
            os.environ.pop("FLEET_WAKE_DEFER_MAX", None)
        self.assertEqual(out, "notice")
        self.assertEqual(self.typed(), [], "the waker typed into main while its goal workflow runs")


del MeshBase  # run only this file's tests, not test_mesh's base-class tests a second time

if __name__ == "__main__":
    unittest.main()
