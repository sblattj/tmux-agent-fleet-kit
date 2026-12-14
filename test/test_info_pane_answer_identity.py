"""Issue #757: a letter on a call in the info pane's calls view answers as the human, whatever lane started tmux.

The info pane is a tmux window the desk layout opens with `new-window -e KEY=VALUE` for each key of burn_env()
(lib/fleet_desk_layout.py ensure_burn_pane). Every other variable comes from the tmux server's own environment, and
that is the environment of whichever process started the server: often a lane, so FLEET_NAME=ROUTE (or any lane's
name) and its FLEET_ROLE. #683 blanked FLEET_ROLE there but not FLEET_NAME, so the pane's `decisions pick` child ran
as "ROUTE (role unset)" and human_only() refused it: "ROUTE (role unset) can't answer calls".

These tests build the pane's environment the way tmux does (the server's env, then burn_env() on top) and answer a
call through the pane's own run(), as the calls view does. A lane or desk process that is not the pane, also one that
names the info pane as its frontend, is still refused. Every test runs on the decisions test fixture's temp
FLEET_STATE with stub binaries (test/test_decisions.py Base) and no tmux, so nothing reaches a live fleet.
Run: python3 -m unittest test/test_info_pane_answer_identity.py
"""
import importlib.util
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base_info_pane_identity", os.path.join(ROOT, "test", "test_decisions.py"))
import fleet_decisions as decisions  # noqa: E402
import fleet_desk_layout as layout  # noqa: E402
import fleet_info_views as iv  # noqa: E402
import fleet_lc_tui as lt  # noqa: E402

ROUTE = "ORCHESTRATOR"  # the fixture's FLEET_ROUTE


def pane_env(server_env):
    """What the info pane's process sees: the tmux server's environment with burn_env()'s -e values on top."""
    env = dict(os.environ)
    env.update(server_env)
    env.update(layout.burn_env())
    return env


class InfoPaneAnswerIdentity(TD.Base):
    def version(self, cid):
        return decisions.find_open(cid)["pickVersion"]

    def log_row(self, cid):
        rows = [r for r in self.log_lines() if r.get("id") == cid]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def pane_pick(self, cid, letter):
        return iv.UI().run(["decisions", "pick", cid, "--version", self.version(cid), letter])

    def assert_pane_answers(self, server_env):
        with mock.patch.dict(os.environ, pane_env(server_env), clear=True):
            rc, out, err = self.pane_pick("Q2", "a")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("can't answer calls", out + err)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])
        row = self.log_row("Q2")
        self.assertEqual(row["frontend"], "info-pane")
        self.assertEqual(self.rows()["Q2"]["answerFrontend"], "info-pane")
        return row

    def test_burn_env_blanks_the_lane_identity(self):
        env = layout.burn_env()
        for key in ("FLEET_NAME", "FLEET_ROLE", "FLEET_SIDE"):
            self.assertEqual(env.get(key), "", "%s must be blanked for the info pane: %r" % (key, env))

    def test_pane_on_a_server_route_started_with_no_role_answers(self):
        # the reported case: FLEET_NAME=ROUTE reached the pane and FLEET_ROLE was empty
        self.assert_pane_answers({"FLEET_NAME": ROUTE, "FLEET_ROLE": ""})

    def test_pane_on_a_server_route_started_with_its_role_answers(self):
        self.assert_pane_answers({"FLEET_NAME": ROUTE, "FLEET_ROLE": "route"})

    def test_pane_on_a_server_a_worker_started_answers(self):
        self.assert_pane_answers({"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker"})

    def test_pane_on_a_server_a_side_run_started_answers(self):
        self.assert_pane_answers({"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker", "FLEET_SIDE": "S1"})

    def test_pane_answer_logs_like_a_human_shell_pick_but_for_the_frontend(self):
        row = self.assert_pane_answers({"FLEET_NAME": ROUTE, "FLEET_ROLE": ""})
        self.assertNotIn(ROUTE, [v for k, v in row.items() if k not in ("question", "verbatim")])

    # ---- the refusal for a caller that is not the info pane is kept

    def assert_refused(self, env, *pick_args):
        with mock.patch.dict(os.environ, env):
            rc, out, err = lt.run_fleet(["decisions", "pick", "Q2", "--version", self.version("Q2")] + list(pick_args))
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("can't answer calls", out + err)
        self.assertEqual(self.answers_in("lane-a"), [])
        self.assertEqual(decisions.find_open("Q2")["id"], "Q2")
        return out + err

    def test_route_naming_the_info_pane_as_frontend_is_refused(self):
        text = self.assert_refused({"FLEET_NAME": ROUTE, "FLEET_ROLE": ""}, "--frontend", "info-pane", "a")
        self.assertIn("%s (role unset) can't answer calls" % ROUTE, text)

    def test_route_with_its_role_is_refused(self):
        self.assert_refused({"FLEET_NAME": ROUTE, "FLEET_ROLE": "route"}, "--frontend", "info-pane", "a")

    def test_a_worker_lane_is_refused(self):
        self.assert_refused({"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker"}, "--frontend", "info-pane", "a")

    def test_a_worker_through_the_pane_code_in_its_own_env_is_refused(self):
        # the pane's run() itself adds no identity: run in a lane's process it is that lane's pick
        with mock.patch.dict(os.environ, {"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker"}):
            rc, out, err = self.pane_pick("Q2", "a")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("can't answer calls", out + err)
        self.assertEqual(self.answers_in("lane-a"), [])


if __name__ == "__main__":
    unittest.main()
