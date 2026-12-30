"""Issue #1195: INBOX, AUTH and OUTBOX open a call with a recommended option only after `fleet reground` ran in that lane.

The record is $FLEET_STATE/reground/<lane>.json, written by `fleet reground` (bin/fleet) after a whole report that exited 0.
decision_open looks for one less than 60 minutes old, on every way in: the MCP tool, Kiro's fleet_call, `fleet decisions
ask`, and a call that would join another lane's. Never refused: a call without a rec, any other role, a lane with no known
role, a call the kit opens itself, a revise. roles.toml reground_check = "off" turns it off.

Everything runs through the real entry points in child processes: `fleet_mesh.py serve` over stdin and bin/fleet. No tmux, no
network: a mktemp dir with its own HOME, FLEET_STATE and FLEET_CONFIG_DIR, and stand-ins for tmux and the CLIs.
"""
import calendar
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FLEET = str(ROOT / "bin" / "fleet")
sys.path.insert(0, str(HERE))
from lane_env import run_as_person, without_lane  # noqa: E402

run_as_person()

REFUSED = "refused: you marked a rec"
DESKS = (("INBOX", "inbox"), ("AUTH", "auth"), ("OUTBOX", "outbox"))
REC = ["(rec) keep it on", "switch it off"]
PLAIN = ["keep it on", "switch it off"]


def start_of(pid):
    raw = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=True,
                         env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout
    return calendar.timegm(time.strptime(raw.strip(), "%a %b %d %H:%M:%S %Y"))


def stamp(minutes):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="rec-reground-"))
        self.addCleanup(shutil.rmtree, str(self.t), True)
        for d in ("home", "state", "config", "stubs"):
            (self.t / d).mkdir()
        for name in ("tmux", "claude", "codex", "whosaid", "osascript", "gh"):
            p = self.t / "stubs" / name
            p.write_text("#!/bin/sh\nexit 1\n")
            p.chmod(0o755)
        self.state = self.t / "state"
        self.env = {k: v for k, v in without_lane(os.environ).items() if not k.startswith(("FLEET_", "CLAUDE"))}
        self.env.update(HOME=str(self.t / "home"), FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.t / "config"),
                        CODEX_HOME=str(self.t / "home" / ".codex"), FLEET_TMUX_SOCKET="rec-reground-%d" % os.getpid(),
                        FLEET_SIDE_WATCH_SPAWN="0", FLEET_TEST_AS_PERSON="1",
                        PATH=str(self.t / "stubs") + os.pathsep + os.environ.get("PATH", ""))
        roster = {n: {"name": n, "cli": "codex", "mode": "desk", "role": r, "pane": "%%%d" % i, "session_id": n}
                  for i, (n, r) in enumerate(DESKS + (("DECIDE", "decide"), ("ROUTE", "route"), ("lane-a", "worker")), 3)}
        roster["odd"] = {"name": "odd", "cli": "codex", "pane": "%20", "session_id": "odd"}
        (self.state / "roster.json").write_text(json.dumps(roster))

    def lane(self, name=None, role=None, **more):
        e = dict(self.env, **more)
        if name:
            e["FLEET_NAME"] = name
        if role:
            e["FLEET_ROLE"] = role
        return e

    # ---- ways in
    def serve(self, tool, args, env, kiro=False):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        p = subprocess.run([sys.executable, str(ROOT / "lib" / "fleet_mesh.py"), "serve"] + (["--kiro"] if kiro else []),
                           input=json.dumps(msg) + "\n", capture_output=True, text=True, env=env, timeout=60)
        res = json.loads([ln for ln in p.stdout.splitlines() if ln.strip()][-1])["result"]
        return res["isError"], res["content"][0]["text"]

    def mcp(self, options, env, question="Should the team mail source stay on?", **kw):
        return self.serve("decision_open", dict({"question": question, "options": options}, **kw), env)

    def kiro(self, options, env, question="Should the team mail source stay on?"):
        return self.serve("fleet_call", {"operation": "decision_open", "arguments": {
            "question": question, "options": options}}, env, kiro=True)

    def cli(self, options, env, question="Should the team mail source stay on?"):
        p = subprocess.run([FLEET, "decisions", "ask", question, "--options", ",".join(options)],
                           capture_output=True, text=True, env=env, timeout=60)
        return p.returncode != 0, p.stdout + p.stderr

    def reground(self, env, *args):
        return subprocess.run([FLEET, "reground"] + list(args), capture_output=True, text=True, env=env, timeout=120)

    # ---- what is on disk
    def rows(self):
        p = self.state / "decisions.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []

    def inbox(self, name="DECIDE"):
        p = self.state / "inbox" / (name + ".jsonl")
        return p.read_text() if p.exists() else ""

    def record(self, name, body):
        d = self.state / "reground"
        d.mkdir(exist_ok=True)
        (d / (name + ".json")).write_text(body if isinstance(body, str) else json.dumps(body))

    def refused(self, got, msg=None):
        err, text = got
        self.assertTrue(err, (msg, text))
        self.assertIn(REFUSED, text, msg)
        self.assertEqual(self.rows(), [], msg)
        self.assertEqual(self.inbox(), "", msg)

    def opened(self, got, n=1, msg=None):
        err, text = got
        self.assertFalse(err, (msg, text))
        self.assertIn("opened Q", text, msg)
        self.assertEqual(len(self.rows()), n, msg)


class Refused(Base):
    def test_every_way_in_and_every_desk(self):
        for name, role in DESKS:
            for way in (self.mcp, self.kiro, self.cli):
                self.refused(way(REC, self.lane(name, role)), (name, way.__name__))

    def test_every_spelling_of_a_rec(self):
        for opts in (["keep it on (recommended)", "off"], ["[rec] keep it on", "off"], ["(a, rec) keep it on", "(b) off"],
                     [{"text": "keep it on", "rec": True}, {"text": "off"}],
                     [{"text": "keep it on (rec)"}, {"text": "off"}], ["keep it on (downside: costs more) (rec)", "off"]):
            self.refused(self.mcp(opts, self.lane("INBOX", "inbox")), opts)
        self.refused(self.cli(["(a, rec) keep it on", "(b) off"], self.lane("INBOX", "inbox")))

    def test_a_tag_after_the_downside_and_one_with_a_comma_are_stored_right(self):
        env = self.lane("lane-a", "worker")
        self.opened(self.mcp(["keep it on (downside: costs more) (rec)", "off"], env, question="One?"), 1)
        self.opened(self.cli(["(a, rec) keep it on", "(b) off"], env, question="Two?"), 2)
        one, two = (r["options"] for r in self.rows())
        self.assertEqual((one[0]["text"], one[0]["rec"], one[0]["downside"]), ("keep it on", True, "costs more"))
        self.assertEqual([(o["text"], o["rec"]) for o in two], [("keep it on", True), ("off", False)])

    def test_the_sender_counts_when_the_session_has_no_name(self):
        self.refused(self.mcp(REC, self.lane(), **{"from": "INBOX"}))

    def test_a_call_that_would_join_another_lanes(self):
        subject = {"ref": "acme/widget#12", "headSha": "a" * 40, "state": "open", "reviewDecision": "none"}
        kw = dict(question="Merge acme/widget#12 now?", subject=subject)
        self.opened(self.mcp(REC, self.lane("lane-a", "worker"), **kw))
        before = (self.rows(), self.inbox())
        err, text = self.mcp(REC, self.lane("INBOX", "inbox"), **kw)
        self.assertTrue(err, text)
        self.assertIn(REFUSED, text)
        self.assertEqual((self.rows(), self.inbox()), before)

    def test_another_sender_name_does_not_help(self):
        self.refused(self.mcp(REC, self.lane("INBOX", "inbox"), **{"from": "lane-a"}))

    def test_the_roster_knows_the_role_when_the_environment_does_not(self):
        self.refused(self.mcp(REC, self.lane("INBOX")))

    def test_a_record_that_does_not_count(self):
        cases = {"old": {"at": stamp(61), "topic": "x"}, "from the future": {"at": stamp(-10), "topic": "x"},
                 "cut short": '{"at": "20', "no time": {"topic": "x"}, "time is no text": {"at": 5}, "not an object": "[]",
                 "empty": "", "no zone": {"at": stamp(1)[:-1]}, "bytes": "\x00\x01"}
        for what, body in cases.items():
            self.record("INBOX", body)
            self.refused(self.mcp(REC, self.lane("INBOX", "inbox")), what)

    def test_a_record_that_cannot_be_read(self):
        (self.state / "reground" / "INBOX.json").mkdir(parents=True)
        self.refused(self.mcp(REC, self.lane("INBOX", "inbox")))

    def test_another_lanes_record(self):
        for other in ("AUTH", "lane-a", "inbox-2"):
            self.record(other, {"at": stamp(1), "topic": "x"})
        self.refused(self.mcp(REC, self.lane("INBOX", "inbox")))

    def test_the_message_says_both_ways_on(self):
        text = self.mcp(REC, self.lane("INBOX", "inbox"))[1]
        for part in ("fleet reground", "nothing was written", "take the (rec) out"):
            self.assertIn(part, text)

    def test_a_switch_that_cannot_be_read_is_on(self):
        for body in ('reground_check = "maybe"\n', "reground_check = [\n", 'reground_check = "on"\n'):
            (self.t / "config" / "roles.toml").write_text(body)
            self.refused(self.mcp(REC, self.lane("INBOX", "inbox")), body)


class NeverRefused(Base):
    def test_a_call_without_a_rec(self):
        n = 0
        for name, role in DESKS:
            for way in (self.mcp, self.kiro, self.cli):
                n += 1
                self.opened(way(PLAIN, self.lane(name, role), question="Question %d?" % n), n, (name, way.__name__))
        self.opened(self.mcp([], self.lane("INBOX", "inbox"), question="No options at all?"), n + 1)
        self.opened(self.mcp(["recommend it to them", "record it"], self.lane("INBOX", "inbox"), question="Words only?"), n + 2)

    def test_a_rec_the_pr_policy_file_adds(self):
        (self.t / "config" / "pr-policy.toml").write_text("")
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m, fleet_pr_policy as p; "
                "p.load = lambda *a, **k: ([{'name': 'r'}], None); "
                "p.prefill = lambda o, f, r: ([dict(x, rec=i == 0) for i, x in enumerate(o)], "
                "{'row': 'r', 'action': 'comment', 'letter': 'a'}); "
                "print(m.call_tool('decision_open', {'question': 'Post it?', 'options': ['post', 'wait'], "
                "'pr': {'draft': True}}))" % str(ROOT / "lib"))
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                           env=self.lane("INBOX", "inbox"))
        self.assertIn("opened Q1", p.stdout, p.stderr)
        self.assertTrue(self.rows()[0]["options"][0]["rec"], "the stand-in policy put a rec on the row")

    def test_any_other_role(self):
        for n, (name, role) in enumerate((("DECIDE", "decide"), ("ROUTE", "route"), ("lane-a", "worker")), 1):
            self.opened(self.mcp(REC, self.lane(name, role), question="Question %d?" % n), n, name)

    def test_a_lane_with_no_known_role_and_the_human(self):
        self.opened(self.mcp(REC, self.lane("odd"), question="Odd?"), 1)
        self.opened(self.cli(REC, self.lane(), question="Mine?"), 2)

    def test_a_call_the_kit_opens_itself(self):
        # what fleet outbox drop-ask and INBOX's own source questions do: in-process, under the desk's name and role
        for n, (name, role) in enumerate(DESKS, 1):
            code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m; print(m.t_decision_open({'from': %r, "
                    "'question': 'Leave it out, case %d?', 'options': [{'text': 'Drop it', 'rec': True}, {'text': 'Keep it'}]}))"
                    % (str(ROOT / "lib"), name, n))
            p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                               env=self.lane(name, role))
            self.assertIn("opened Q%d" % n, p.stdout, p.stderr)

    def test_a_revise(self):
        env = self.lane("INBOX", "inbox")
        self.opened(self.mcp(PLAIN, env))
        err, text = self.serve("decision_revise", {"id": "Q1", "why": "I looked again", "options": REC}, env)
        self.assertFalse(err, text)
        self.assertTrue(self.rows()[0]["options"][0]["rec"])

    def test_the_switch_turns_it_off_at_the_next_call(self):
        env = self.lane("INBOX", "inbox")
        self.refused(self.mcp(REC, env))
        (self.t / "config" / "roles.toml").write_text('reground_check = "off"\n')
        self.opened(self.mcp(REC, env))


class TheRecord(Base):
    def files(self):
        return sorted(p.name for p in (self.state / "reground").glob("*")) if (self.state / "reground").exists() else []

    def test_reground_then_the_call_opens(self):
        for n, (name, role) in enumerate(DESKS, 1):
            env = self.lane(name, role)
            p = self.reground(env, "--topic", "team mail source")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.opened(self.mcp(REC, env, question="Question %d?" % n), n, name)
        rec = json.loads((self.state / "reground" / "INBOX.json").read_text())
        self.assertEqual(sorted(rec), ["at", "topic"])
        self.assertEqual(rec["topic"], "team mail source")
        self.assertEqual((self.state / "reground" / "INBOX.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.files(), ["AUTH.json", "INBOX.json", "OUTBOX.json"])

    def test_59_minutes_counts(self):
        self.record("INBOX", {"at": stamp(59), "topic": None})
        self.opened(self.mcp(REC, self.lane("INBOX", "inbox")))

    def test_json_and_no_topic_count_too(self):
        env = self.lane("INBOX", "inbox")
        p = self.reground(env, "--json")
        self.assertIsInstance(json.loads(p.stdout), dict)
        self.assertEqual(self.files(), ["INBOX.json"])
        self.assertIsNone(json.loads((self.state / "reground" / "INBOX.json").read_text())["topic"])

    def test_what_is_no_report_leaves_no_record(self):
        env = self.lane("INBOX", "inbox")
        for args, rc in ((("--help",), 0), (("--json", "--help"), 0), (("help",), 0), (("sources",), 0),
                         (("sources", "--check"), 0), (("check-quote", "nothing", "text"), 2), (("--topic", "a"), 2),
                         (("--topic",), 2), (("everything",), 2)):
            p = self.reground(env, *args)
            self.assertEqual(p.returncode, rc, (args, p.stderr))
            self.assertEqual(self.files(), [], args)

    def test_no_lane_no_record(self):
        self.assertEqual(self.reground(self.lane()).returncode, 0)
        self.assertFalse((self.state / "reground").exists())

    def test_only_that_one_file_is_written(self):
        def tree():
            return {str(p): p.read_bytes() for r in ("state", "config", "home") for p in (self.t / r).rglob("*") if p.is_file()}
        before = tree()
        self.reground(self.lane("INBOX", "inbox"))
        after = tree()
        self.assertEqual(sorted(set(after) - set(before)), [str(self.state / "reground" / "INBOX.json")])
        self.assertEqual({k: after[k] for k in before}, before)

    def test_a_state_folder_that_cannot_be_written_changes_nothing_else(self):
        (self.state / "reground").write_text("a file where the folder goes")
        p = self.reground(self.lane("INBOX", "inbox"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.startswith("REGROUND "), p.stdout[:200])
        self.assertIn("could not note", p.stderr)

    def test_an_adopted_desk_has_no_name_in_its_shell(self):
        p = self.state / "roster.json"
        roster = json.loads(p.read_text())
        roster["INBOX"].update(pid=os.getpid(), adopted={"pid": os.getpid(), "start": start_of(os.getpid())})
        p.write_text(json.dumps(roster))
        env = self.lane()
        self.refused(self.mcp(REC, env))
        self.refused(self.cli(REC, env))
        self.reground(env)
        self.assertEqual(self.files(), ["INBOX.json"])
        self.opened(self.mcp(REC, env))

    def test_the_report_is_the_process_that_was_started(self):
        # a stop sent to `fleet reground` must reach the report: a source's parent is the pid the caller started
        d = self.t / "config" / "skills"
        d.mkdir()
        out = self.t / "parent"
        cmd = ["sh", "-c", "echo $PPID > '%s'; echo '{\"text\": \"x\"}'" % out]
        (d / "regrounding-on-every-source-before-recommending.local.md").write_text(
            "```reground\n%s\n```\n" % json.dumps({"sources": [{"name": "feed", "cmd": cmd}]}))
        p = subprocess.Popen([FLEET, "reground"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.lane("INBOX", "inbox"))
        p.communicate(timeout=120)
        self.assertEqual((p.returncode, int(out.read_text())), (0, p.pid))
        self.assertEqual(self.files(), ["INBOX.json"])

    def test_a_report_nobody_could_read_leaves_no_record(self):
        r, w = os.pipe()
        os.close(r)
        try:
            p = subprocess.run([FLEET, "reground"], stdout=w, stderr=subprocess.PIPE, env=self.lane("INBOX", "inbox"), timeout=120)
        finally:
            os.close(w)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.files(), [])

    def test_a_closed_stdout_is_no_crash(self):
        p = subprocess.run(["sh", "-c", 'exec "$0" reground sources >&-', FLEET], stderr=subprocess.PIPE, text=True,
                           env=self.lane("INBOX", "inbox"), timeout=120)
        self.assertEqual((p.returncode, p.stderr), (0, ""))

    def test_a_name_with_a_slash_stays_in_the_folder(self):
        self.reground(self.lane("../x/y", "inbox"))
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(sorted(p.name for p in self.state.iterdir() if p.is_dir()), ["reground"])


if __name__ == "__main__":
    unittest.main()
