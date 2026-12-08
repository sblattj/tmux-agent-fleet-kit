"""Replay one call through the quiet queue, call upkeep and the standing PR grant with the real fleet commands.

Each piece has its own tests. These cover what happens between them: two lanes ask the same thing, the human answers
once on the quiet queue, and that one answer is what the grant has to accept or refuse. State is temporary and tmux,
gh and the lanes are stubs. Run: python3 -m unittest test/test_replay_calls.py
"""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from no_host_tick import no_host_tick  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location("replay_" + name, str(ROOT / "test" / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


G = _load("test_pr_grant")
TD = _load("test_decisions")
PR, HEAD, NEXT, YES = G.PR, G.HEAD, G.NEXT, G.YES
QUESTION = "Authorize standing PR actions for %s until stopped or closed?" % PR
READER = "#!/bin/sh\ncat \"$0.json\"\n"


class Box(unittest.TestCase):
    def setUp(self):
        # The grant tests' box: fake GitHub host, request log and state. Used as a fixture, its tests don't run here.
        self.box = G.GrantCLI("cli")
        self.box.setUp()
        self.addCleanup(self.box.doCleanups)
        no_host_tick(self.box.env, str(self.box.root))
        self.state = self.box.state
        for name in ("tmux", "codex", "fleet", "notify"):
            stub = self.box.root / name
            stub.write_text(TD.FAKE_TMUX if name == "tmux" else TD.FAKE)
            stub.chmod(0o755)
        self.reader = self.box.root / "gh-reader"
        self.reader.write_text(READER)
        self.reader.chmod(0o755)
        self.box.env.update(FLEET_TMUX_SOCKET="replay-none", FLEET_CODEX_BIN=str(self.box.root / "codex"),
                            FLEET_BIN=str(self.box.root / "fleet"), FLEET_GH_BIN=str(self.reader),
                            FLEET_WAKE_SPAWN="0", FLEET_GOAL_REARM_SPAWN="0")
        clis = {"lane-a": "claude", "lane-b": "opencode", "lane-c": "kiro"}
        roster = {name: {"name": name, "cli": cli, "mode": "goal", "pane": "%%%d" % i, "session_id": "s-" + name}
                  for i, (name, cli) in enumerate(clis.items(), 3)}
        roster["DECIDE"] = {"name": "DECIDE", "cli": "claude", "mode": "desk", "pane": "%9"}
        (self.state / "roster.json").write_text(json.dumps(roster))
        self.head(HEAD)

    def head(self, sha, state="OPEN"):
        """Move the PR everywhere it can be read from."""
        self.box.set_pr(head=sha, state=state.lower())
        Path(str(self.reader) + ".json").write_text(json.dumps(
            {"headRefOid": sha, "state": state, "reviewDecision": "", "updatedAt": "2030-01-02T10:00:00Z"}))

    def fleet(self, *argv, name="DECIDE", role="decide", code=0):
        env = dict(self.box.env, FLEET_ROLE=role, FLEET_NAME=name)
        p = subprocess.run([str(G.FLEET), *argv], env=env, capture_output=True, text=True, timeout=30)
        if code is not None:
            self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def rpc(self, tool, lane, error=False, **arguments):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        p = subprocess.run([sys.executable, str(ROOT / "lib" / "fleet_mesh.py"), "serve"], text=True, timeout=30,
                           env=dict(self.box.env, FLEET_NAME=lane, FLEET_ROLE="worker"),
                           input=json.dumps(request) + "\n", capture_output=True)
        result = json.loads(p.stdout)["result"]
        self.assertEqual(bool(result.get("isError")), error, result)
        return result["content"][0]["text"]

    def ask(self, lane, head=HEAD, question=QUESTION, **extra):
        out = self.rpc("decision_open", lane, question=question, options=[YES, "Decline the grant"],
                       subject={"ref": PR, "host": "github", "headSha": head, "state": "open"}, **extra)
        return re.search(r"\bQ\d+", out).group(0)

    def draw(self):
        return self.fleet("decisions", "queue", "--receipt")

    def type(self, words, screen, code=0):
        receipts = []
        for flag, label in (("--shown", "View"), ("--card", "Card")):
            found = re.findall(r"^%s receipt: (\S+)$" % label, screen, re.M)
            receipts += [flag, found[-1]] if found else []
        self.assertTrue(receipts, screen)
        return self.fleet("decisions", "queue", "input", *receipts, "--", words, code=code)

    def answer(self, words, screen, cid):
        """Answer once, then type it again on the same screen and retry delivery: nobody may hear it twice."""
        self.type(words, screen)
        self.assertEqual(self.row(cid)["status"], "answered")
        heard = {lane: self.answers(lane) for lane in ("lane-a", "lane-b", "lane-c")}
        self.type(words, screen, code=None)
        self.fleet("decisions", "retry", cid, code=None)
        self.assertEqual({lane: self.answers(lane) for lane in heard}, heard)

    def row(self, cid):
        rows = [json.loads(x) for x in (self.state / "decisions.jsonl").read_text().splitlines()]
        return next(r for r in rows if r["id"] == cid)

    def answers(self, lane):
        path = self.state / "inbox" / (lane + ".jsonl")
        lines = path.read_text().splitlines() if path.exists() else []
        return [m["text"] for m in map(json.loads, lines) if m["text"].startswith("[answer ")]


class Replay(Box):
    def test_one_letter_answers_both_askers_and_backs_one_grant(self):
        cid = self.ask("lane-a")
        self.assertEqual(self.ask("lane-b"), cid)
        self.answer("a", self.draw(), cid)
        for lane in ("lane-a", "lane-b"):
            self.assertEqual(len(self.answers(lane)), 1, lane)
        self.assertEqual(self.answers("lane-c"), [])
        self.assertEqual(self.box.mutations(), [])
        self.assertEqual(self.box.cli("grant", PR, "--call", cid)["state"], "active")

    def test_a_lane_that_joins_after_the_screen_was_drawn_gets_the_same_answer(self):
        cid = self.ask("lane-a")
        screen = self.draw()
        self.assertEqual(self.ask("lane-b"), cid)
        self.answer("a", screen, cid)
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b")], [1, 1])
        self.box.cli("grant", PR, "--call", cid)

    def test_an_option_that_changed_after_the_screen_was_drawn_is_not_answered(self):
        cid = self.ask("lane-a")
        screen = self.draw()
        self.rpc("decision_revise", "lane-a", id=cid, why="clearer choice", options=[YES, "Decline and close the PR"])
        out = self.type("a", screen, code=4)
        self.assertIn("The shown calls changed", out)
        self.assertEqual((self.row(cid)["status"], self.answers("lane-a")), ("open", []))

    def test_a_revision_splits_the_call_and_the_old_screen_answers_neither(self):
        cid = self.ask("lane-a")
        self.ask("lane-b")
        screen = self.draw()
        self.rpc("decision_revise", "lane-b", id=cid, why="one more fact", claims=[{"text": "CI is green"}])
        out = self.type("a", screen, code=None)
        rows = [json.loads(x) for x in (self.state / "decisions.jsonl").read_text().splitlines()]
        self.assertEqual([r["status"] for r in rows], ["open", "open"], out)
        self.assertEqual(self.answers("lane-a") + self.answers("lane-b"), [])
        self.box.cli("grant", PR, "--call", cid, error="no answered standing grant")

    def test_stop_also_ends_the_split_calls_earlier_yes(self):
        cid = self.ask("lane-a")
        self.ask("lane-b")
        self.rpc("decision_revise", "lane-b", id=cid, why="one more fact", claims=[{"text": "CI is green"}])
        rows = [json.loads(x) for x in (self.state / "decisions.jsonl").read_text().splitlines()]
        other = next(r["id"] for r in rows if r["id"] != cid)
        for number in (cid, other):
            self.fleet("decisions", "pick", number, "--version", self.version(number), "a")
        self.box.cli("grant", PR, "--call", cid)
        self.box.cli("stop", PR)
        out = self.fleet("pr-grant", "grant", PR, "--call", other, code=None)
        self.assertIn("grant predates the stop", out)

    def version(self, cid):
        return G.mesh.decision_version(self.row(cid))

    def test_a_new_commit_while_the_call_waits(self):
        cid = self.ask("lane-a")
        self.ask("lane-b")
        screen = self.draw()
        self.head(NEXT)
        out = self.type("a", screen, code=None)
        self.assertEqual(self.row(cid)["status"], "open", out)
        self.assertEqual(self.answers("lane-a") + self.answers("lane-b"), [])
        self.box.cli("grant", PR, "--call", cid, error="no answered standing grant")

    def test_both_lanes_ask_again_on_the_new_commit_and_only_that_head_is_approved(self):
        old = self.ask("lane-a")
        self.ask("lane-b")
        old_screen = self.draw()
        self.head(NEXT)
        for lane in ("lane-a", "lane-b"):
            out = self.fleet("decisions", "refresh-call", old, name=lane, role="worker", code=None)
            self.assertIn("other askers on the prior subject", out)
        new = self.ask("lane-a", head=NEXT)
        self.assertNotEqual(new, old)
        self.assertEqual(self.ask("lane-b", head=NEXT), new)
        self.type("a", old_screen, code=None)
        self.assertEqual([self.row(c)["status"] for c in (old, new)], ["open", "open"])
        self.answer("a", self.draw(), new)
        self.assertEqual([self.row(c)["status"] for c in (old, new)], ["open", "answered"])
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b")], [1, 1])
        self.box.cli("grant", PR, "--call", old, error="no answered standing grant")
        self.box.cli("grant", PR, "--call", new)
        reviews = self.box.pr_path + "/reviews"
        self.box.responses["POST " + reviews] = {"id": 43, "commit_id": NEXT}
        self.box.cli("run", PR, "approve", "--head", HEAD, error="differs from the head")
        self.assertEqual(self.box.mutations(), [])
        self.box.cli("run", PR, "approve", "--head", NEXT)
        self.assertEqual([(m, path, body["commit_id"]) for m, path, body in self.box.mutations()],
                         [("POST", reviews, NEXT)])

    def test_a_lane_whose_inbox_failed_gets_the_answer_once_after_a_retry(self):
        cid = self.ask("lane-a")
        self.ask("lane-b")
        self.ask("lane-c")
        screen = self.draw()
        blocked = self.state / "inbox" / "lane-b.jsonl"
        blocked.parent.mkdir(exist_ok=True)
        blocked.mkdir()  # the append fails, as on a full or read-only disk
        self.type("a", screen, code=None)
        self.assertEqual(self.row(cid)["status"], "answered")
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-c")], [1, 1])
        blocked.rmdir()
        for _ in range(2):
            self.fleet("decisions", "retry", cid, code=None)
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b", "lane-c")], [1, 1, 1])
        self.box.cli("grant", PR, "--call", cid)

    def test_a_yes_amended_to_a_no_before_delivery_never_arrives_as_a_yes(self):
        cid = self.ask("lane-a")
        self.assertEqual(cid, "Q1")  # the grant box amends Q1
        screen = self.draw()
        blocked = self.state / "inbox" / "lane-a.jsonl"
        blocked.parent.mkdir(exist_ok=True)
        blocked.mkdir()  # the append fails, so the yes is recorded and not delivered
        self.type("a", screen, code=None)
        self.assertEqual(self.row(cid)["status"], "answered")
        self.box.amend_grant_call()
        blocked.rmdir()
        for _ in range(2):
            self.draw()  # recovery
            self.fleet("decisions", "retry", cid, code=None)
        self.assertEqual([t for t in self.answers("lane-a") if "Withdraw the grant" not in t], [])
        self.box.cli("grant", PR, "--call", cid, error="Open a fresh call and answer it again")

    def test_a_stale_call_leaves_the_other_shown_call_answerable(self):
        stale = self.ask("lane-a")
        self.ask("lane-b")
        out = self.rpc("decision_open", "lane-c", question="Which name should the example use?",
                       options=["The short one", "The long one"])
        other = re.search(r"\bQ\d+", out).group(0)
        screen = self.draw()
        self.assertEqual(set(re.findall(r"^Q\d+", screen, re.M)), {stale, other})
        self.head(NEXT)
        self.type("a", screen, code=None)
        self.assertEqual(self.row(stale)["status"], "open")
        screen = self.draw()
        self.assertEqual(re.findall(r"^Q\d+", screen, re.M), [other])
        self.answer("b", screen, other)
        self.assertEqual([self.row(c)["status"] for c in (stale, other)], ["open", "answered"])
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b", "lane-c")], [0, 0, 1])


if __name__ == "__main__":
    unittest.main()
