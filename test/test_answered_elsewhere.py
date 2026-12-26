"""Issue #741: a call answered outside the DECIDE pane tells DECIDE, and the log names the real frontend.

A pick from the info pane's calls view, the `lc --tui` pane or the human's own shell sends DECIDE one inbox line
`ANSWERED-ELSEWHERE Qn <letter> (<frontend>)` with a wake (a row that is not quiet); DECIDE's own pick sends none.
A later pick or queue input on that call refuses and names the answer, where it was given and when. Every test runs
on the decisions test fixture's temp FLEET_STATE with stub binaries (test/test_decisions.py Base), so nothing
reaches a live fleet. Run: python3 -m unittest test/test_answered_elsewhere.py
"""
import importlib.util
import os
import re
import subprocess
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


TD = _load("test_decisions_base_answered_elsewhere", os.path.join(ROOT, "test", "test_decisions.py"))
import fleet_decisions as decisions  # noqa: E402
import fleet_info_views as iv  # noqa: E402
import fleet_lc_tui as lt  # noqa: E402

DECIDE_ENV = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}


class AnsweredElsewhere(TD.Base):
    def version(self, cid):
        return decisions.find_open(cid)["pickVersion"]

    def notices(self):
        return [m for m in self.inbox("DECISIONS") if m["text"].startswith("ANSWERED-ELSEWHERE")]

    def told(self):
        """The start of each notice. The rest asks whether it was the human (issue #1045): these run with no terminal."""
        texts = [m["text"] for m in self.notices()]
        for text in texts:
            self.assertRegex(text, r"^[^)]*\)\. Ask the human once, was this you\? .* Caller: no-terminal ")
        return [text.split(". Ask the human", 1)[0] for text in texts]

    def log_row(self, cid):
        rows = [r for r in self.log_lines() if r.get("id") == cid]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def info_pane_pick(self, cid, *rest):
        return iv.UI().run(["decisions", "pick", cid, "--version", self.version(cid)] + list(rest))

    def test_info_pane_pick_tells_decide_and_logs_info_pane(self):
        rc, out, err = self.info_pane_pick("Q2", "a")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])
        notes = self.notices()
        self.assertEqual(self.told(), ["ANSWERED-ELSEWHERE Q2 a (info-pane)"])
        self.assertFalse(notes[0].get("quiet"), "the notice must wake DECIDE, not sit quiet: %r" % notes[0])
        told = re.search(r'"DECISIONS \(answered elsewhere\)": "([^"]*)"', out)
        self.assertTrue(told, out)
        self.assertNotIn("no wake", told.group(1))
        self.assertIn("human -> DECISIONS", told.group(1))  # issues #1033, #1045: signed by the shell that picked
        self.assertEqual(self.log_row("Q2")["frontend"], "info-pane")
        self.assertEqual(self.rows()["Q2"]["answerFrontend"], "info-pane")

    def test_a_reopened_call_answered_again_elsewhere_tells_decide_again(self):
        rc, out, err = self.info_pane_pick("Q1", "a")
        self.assertEqual(rc, 0, out + err)
        TD.mesh.update_decision("Q1", TD.mesh.reopen_decision)
        rc, out, err = self.info_pane_pick("Q1", "b")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.told(),
                         ["ANSWERED-ELSEWHERE Q1 a (info-pane)", "ANSWERED-ELSEWHERE Q1 b (info-pane)"])

    def test_lc_tui_pick_logs_lc_tui(self):
        card = {"id": "Q2", "pickVersion": self.version("Q2")}
        rc, out, err = lt.run_fleet(lt.answer_args(card, "a"))
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.told(), ["ANSWERED-ELSEWHERE Q2 a (lc-tui)"])
        self.assertEqual(self.log_row("Q2")["frontend"], "lc-tui")

    def test_shell_pick_tells_decide(self):
        p = self.fleet("pick", "Q2", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.told(), ["ANSWERED-ELSEWHERE Q2 a (cli)"])
        self.assertEqual(self.log_row("Q2")["frontend"], "cli")

    def test_own_words_from_the_info_pane_name_the_kind(self):
        rc, out, err = self.info_pane_pick("Q2", "--text", "ship it alone, today")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.told(), ["ANSWERED-ELSEWHERE Q2 own (info-pane)"])

    def test_decides_own_pick_sends_no_notice(self):
        # A DECIDE session the roster knows; one it can't vouch for is asked once (issue #1093).
        p = subprocess.run([sys.executable, os.path.join(ROOT, "test", "fleet_as.py"), "lane:decide:DECISIONS", "--",
                            TD.FLEET, "decisions", "pick", "Q2", "a"], env=dict(os.environ, **DECIDE_ENV), text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])
        self.assertEqual(self.rows()["Q2"]["answerCaller"], "decide")
        self.assertEqual(self.notices(), [])

    def test_in_process_pick_with_a_frontend_tells_decide(self):  # the web page and the curses TUI call pick()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_NAME", None)
            res = decisions.pick("Q2", option="a", via="ui", frontend="web")
        self.assertEqual(res["status"], "relayed", res)
        self.assertEqual(self.told(), ["ANSWERED-ELSEWHERE Q2 a (web)"])

    def test_repick_names_the_earlier_answer_and_frontend(self):
        rc, out, err = self.info_pane_pick("Q2", "a")
        self.assertEqual(rc, 0, out + err)
        p = self.fleet("pick", "Q2", "b", env=DECIDE_ENV)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("a: alone", p.stderr)
        self.assertIn("info-pane", p.stderr)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])

    def test_queue_input_on_a_call_answered_elsewhere_refuses_and_says_so(self):
        q = self.fleet("queue", "--receipt", env=DECIDE_ENV)
        self.assertEqual(q.returncode, 0, q.stdout + q.stderr)
        m = re.search(r"View receipt: (\S+)", q.stdout)
        self.assertTrue(m, q.stdout)
        rc, out, err = self.info_pane_pick("Q2", "a")
        self.assertEqual(rc, 0, out + err)
        p = self.fleet("queue", "input", "--shown", m.group(1), "--", "Q2b", env=DECIDE_ENV)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        text = p.stdout + p.stderr
        self.assertIn("already answered", text)
        self.assertIn("a: alone", text)
        self.assertIn("info-pane", text)
        self.assertEqual(self.rows()["Q2"]["answer"], "a: alone")
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q2] a: alone"])

    def test_decide_role_says_reread_the_queue(self):
        for name in ("decide.md", "decide.codex.toml"):
            with open(os.path.join(ROOT, "roles", name)) as f:
                text = f.read()
            self.assertIn("ANSWERED-ELSEWHERE", text, name)
            self.assertIn("fleet decisions queue --receipt", text.split("ANSWERED-ELSEWHERE", 1)[1][:600], name)


if __name__ == "__main__":
    unittest.main()
