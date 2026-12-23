"""A missing process tree cannot justify stopping a resumed desk (#1050)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import fleet_first_prompt as prompt


class SnapshotTest(unittest.TestCase):
    def test_wrapper_cannot_vouch_for_an_unreadable_cli(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home, "FLEET_CLAUDE_HOME": home}):
            row = dict(pid=222, resumedAt="now", session_id="sid")
            env = {111: ([], ["HOME=" + home]), 222: ([], ["HOME=" + home])}
            with patch.object(prompt.procs, "procargs", side_effect=env.get):
                self.assertFalse(prompt.prompt_seen(row, {111, 222}))
                env[222] = ([], [])
                self.assertTrue(prompt.prompt_seen(row, {111, 222}))
                self.assertTrue(prompt.prompt_seen(row, {111}))

    def test_relative_config_uses_lane_directory(self):
        with tempfile.TemporaryDirectory() as work, patch.object(prompt, "claude_homes", return_value={"cfg"}):
            row = dict(session_id="sid", dir=work)
            project = Path(work) / "cfg" / "projects" / "probe"
            project.mkdir(parents=True)
            self.assertFalse(prompt.prompt_seen(row, {111}))
            (project / "sid.jsonl").touch()
            self.assertTrue(prompt.prompt_seen(row, {111}))
            del row["dir"]
            self.assertTrue(prompt.prompt_seen(row, {111}))

    def test_missing_vs_unreadable(self):
        fresh = dict(session_id="sid")
        resumed = dict(fresh, resumedAt="now")
        with tempfile.TemporaryDirectory() as home, patch.object(prompt, "claude_homes", return_value={home}):
            self.assertFalse(prompt.prompt_seen(fresh, {111}))
            self.assertFalse(prompt.prompt_seen(resumed, {111}))
            for error in [PermissionError(), OSError("I/O error")]:
                with self.subTest(error=error, mode="fresh"), patch("os.scandir", side_effect=error):
                    self.assertTrue(prompt.prompt_seen(fresh, {111}))
                with self.subTest(error=error, mode="resume"), patch("builtins.open", side_effect=error):
                    self.assertTrue(prompt.prompt_seen(resumed, {111}))
            (Path(home) / "sessions").mkdir()
            (Path(home) / "sessions" / "111.json").write_text("{")
            self.assertTrue(prompt.prompt_seen(resumed, {111}))

    def test_recheck_before_stop(self):
        row = dict(launchPending=True, cli="claude", pane="%1", session_id="sid", resumedAt="now")
        with tempfile.TemporaryDirectory() as home:
            sessions = Path(home) / "sessions"
            sessions.mkdir()
            (sessions / "222.json").write_text('{"pid":222}')
            with patch.dict(os.environ, {"HOME": home, "FLEET_CLAUDE_HOME": home}), \
                    patch.object(prompt.panes, "_roster", return_value={"ROUTE": row}), \
                    patch.object(prompt.panes, "snapshot", return_value={"%1": SimpleNamespace(pid=111)}), \
                    patch.object(prompt.panes, "state", return_value=prompt.panes.OWN), \
                    patch.object(prompt, "lifecycle_running", return_value=False), \
                    patch.object(prompt.procs, "procargs", return_value=([], ["HOME=" + home])):
                for rc, output, stuck in [(0, "111 1\n", True), (0, "111 1\n222 111\n", False),
                                          (1, "111 1\n", False), (0, "", False), (0, "333 1\n", False)]:
                    with self.subTest(rc=rc, output=output):
                        result = subprocess.CompletedProcess(["ps"], rc, stdout=output)
                        with patch.object(subprocess, "run", return_value=result):
                            self.assertEqual(prompt.stuck_now(), ["ROUTE"] if stuck else [])
                            self.assertEqual(prompt.main(["still-stuck", "ROUTE", "%1", "sid"]), 0 if stuck else 3)


if __name__ == "__main__":
    unittest.main()
