#!/usr/bin/env python3
"""Issue #770: item_lane treats the configured human (FLEET_HUMAN, from the environment or rules.env) as not a lane,
with no person's name in the code. Control: with no name configured, the same sender is a lane."""
import os
import sys
import tempfile
import unittest

R = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(R, "lib"))
import fleet_learn as L  # noqa: E402


def row(asker):
    return {"source": {"type": "decisions-log", "asker": asker}}


class TestHumanNotLane(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.env = {k: os.environ.get(k) for k in ("FLEET_HUMAN", "FLEET_CONFIG_DIR", "XDG_CONFIG_HOME")}
        os.environ.pop("FLEET_HUMAN", None)
        os.environ["FLEET_CONFIG_DIR"] = self.d

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def write_rules(self, text):
        with open(os.path.join(self.d, "rules.env"), "w") as f:
            f.write(text)

    def test_rules_env_name_is_not_a_lane(self):
        self.write_rules("FLEET_HUMAN='Ann Lee'\n")
        self.assertIsNone(L.item_lane(row("ann")))
        self.assertIsNone(L.item_lane(row("Ann Lee")))
        self.assertEqual(L.item_lane(row("worker-x")), "worker-x")

    def test_env_name_wins(self):
        self.write_rules("FLEET_HUMAN='Ann Lee'\n")
        os.environ["FLEET_HUMAN"] = "Bo"
        self.assertIsNone(L.item_lane(row("bo")))
        self.assertEqual(L.item_lane(row("ann")), "ann")

    def test_no_name_configured_control(self):
        self.assertEqual(L.item_lane(row("ann")), "ann")
        self.assertEqual(L.item_lane(row("the")), "the")  # the default placeholder is not a name
        for generic in ("human", "manual", "questions-desk"):
            self.assertIsNone(L.item_lane(row(generic)), generic)


if __name__ == "__main__":
    unittest.main()
