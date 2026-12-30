"""One store, one id per call (issue #58): desk.sh take/add/answer, alias lookups, the id counter, the doctor.

Every test runs on a temp FLEET_STATE with stub tmux/fleet binaries, so nothing reaches a live fleet.
Run: python3 -m unittest test/test_decisions_store.py
"""
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
DECISIONS = os.path.join(ROOT, "lib", "fleet_decisions.py")
DESK = os.path.join(ROOT, "skills", "running-the-decisions-desk", "desk.sh")
GOAL = os.path.join(ROOT, "bin", "fleet-goal")
STUB = "#!/bin/sh\nexit 0\n"


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="storetest-")
        self.state = os.path.join(self.tmp, "state")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.state)
        os.makedirs(self.bin)
        for b in ("tmux", "codex", "fleet"):
            p = os.path.join(self.bin, b)
            with open(p, "w") as f:
                f.write(STUB)
            os.chmod(p, 0o755)
        self.goal = os.path.join(self.state, "desk.goal.json")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("FLEET_") and not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"}
        self.env.update({"FLEET_STATE": self.state, "FLEET_DESK_GOAL": self.goal, "FLEET_GOAL_BIN": GOAL,
                         "FLEET_MESH_PY": MESH, "FLEET_TMUX_SOCKET": "storetest-none", "FLEET_DECIDE": "DECIDE",
                         "FLEET_ROUTE": "ROUTE", "PATH": self.bin + os.pathsep + os.environ.get("PATH", "")})
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({}, f)
        subprocess.run([GOAL, "new", self.goal, "--goal", "Run the decisions desk", "--report-to", "ROUTE"],
                       env=self.env, check=True, stdout=subprocess.PIPE)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers
    def run_(self, argv, stdin=None):
        return subprocess.run(argv, env=self.env, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=60)

    def desk(self, *args):
        return self.run_(["bash", DESK] + list(args))

    def open_call(self, question, frm="lane-a", options=None):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "decision_open", "arguments": {"question": question, "from": frm,
                                                                 "options": options or []}}}
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        p = self.run_(["python3", MESH, "serve"], stdin=json.dumps(init) + "\n" + json.dumps(req) + "\n")
        last = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip()][-1]
        text = last["result"]["content"][0]["text"]
        self.assertTrue(text.startswith("opened Q"), text)
        return text.split()[1].rstrip(";")

    def rows(self):
        path = os.path.join(self.state, "decisions.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def row(self, did):
        return next(r for r in self.rows() if r["id"] == did)

    def goal_items(self):
        with open(self.goal) as f:
            g = json.load(f)
        return g.get("openCalls") or g.get("openForHuman") or []

    def write_rows(self, rows):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def write_goal_items(self, items, key="openForHuman"):
        with open(self.goal) as f:
            g = json.load(f)
        g.pop("openCalls", None)
        g[key] = items
        with open(self.goal, "w") as f:
            json.dump(g, f, indent=2)

    def doctor(self, *args):
        return self.run_(["python3", DECISIONS, "doctor"] + list(args))

    # ---- take / add / answer
    def test_take_copies_verbatim_under_the_same_id(self):
        cid = self.open_call("Ship the docs fix alone or bundle it?", options=["(a) alone", "(b, rec) bundle"])
        p = self.desk("take", cid, "ROUTE")
        self.assertEqual(p.returncode, 0, p.stderr)
        it = self.goal_items()[0]
        self.assertEqual(it["id"], cid)
        self.assertEqual(it["question"], "Ship the docs fix alone or bundle it?")
        self.assertEqual(it["options"], self.row(cid)["options"])
        self.assertEqual(it["relayTo"], ["ROUTE", "lane-a"])

    def test_take_refuses_unknown_and_repeat_ids(self):
        p = self.desk("take", "Q42")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not a decisions.jsonl call", p.stderr)
        cid = self.open_call("Retry once or quarantine?")
        self.assertEqual(self.desk("take", cid).returncode, 0)
        p = self.desk("take", cid)
        self.assertEqual(p.returncode, 1)
        self.assertIn("already on the desk", p.stderr)

    def test_answer_closes_both_stores(self):
        cid = self.open_call("Retry once or quarantine?")
        self.desk("take", cid)
        p = self.desk("answer", cid, "a: retry once", "lane-a")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.goal_items()[0]["status"], "answered")
        r = self.row(cid)
        self.assertEqual((r["status"], r["answer"]), ("answered", "a: retry once"))
        p = self.doctor()
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("CLEAN", p.stdout)

    def test_elsewhere_closes_the_row_too(self):
        cid = self.open_call("Retry once or quarantine?")
        self.desk("take", cid)
        self.assertEqual(self.desk("elsewhere", cid, "b (typed in ROUTE)").returncode, 0)
        self.assertEqual(self.row(cid)["status"], "answered-elsewhere")

    def test_add_appends_a_row_and_refuses_a_row_id(self):
        cid = self.open_call("Retry once or quarantine?")
        p = self.desk("add", cid, "ROUTE", "something else")
        self.assertEqual(p.returncode, 1)
        self.assertIn("different decisions.jsonl call", p.stderr)
        self.assertEqual(self.desk("add", cid, "lane-a", "retry once or quarantine").returncode, 0)  # same call
        self.assertEqual(len(self.rows()), 1)
        p = self.desk("add", "-", "ROUTE", "Goal-only: pause the sweep?")
        self.assertEqual(p.returncode, 0, p.stderr)
        new = p.stdout.strip().splitlines()[-1]
        self.assertEqual(new, "Q2")
        self.assertEqual(self.row(new)["origin"], "desk")
        self.assertEqual(self.goal_items()[-1]["id"], new)

    def test_alias_answers_the_one_row(self):
        self.write_rows([{"id": "Q5", "at": "2026-01-01T00:00:00Z", "from": "lane-a", "question": "Pick one?",
                          "options": [], "status": "open", "answer": None, "answeredAt": None,
                          "aliases": ["Q700"]}])
        self.write_goal_items([{"id": "Q5", "aliases": ["Q700"], "at": "2026-01-01T00:00:00Z", "from": "lane-a",
                                "status": "open", "question": "Pick one?", "relayTo": []}])
        p = self.desk("answer", "Q700", "b: the other", "lane-a")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.row("Q5")["status"], "answered")
        with open(os.path.join(self.state, "decisions-log.jsonl")) as f:
            self.assertEqual(json.loads(f.read().splitlines()[-1])["id"], "Q5")

    def test_next_id_skips_aliases_and_high_ids(self):
        self.write_rows([{"id": "Q3", "question": "x", "status": "answered"},
                         {"id": "Q640", "question": "y", "status": "answered", "origin": "desk"},
                         {"id": "Q4", "question": "z", "status": "open", "aliases": ["Q700"]}])
        self.assertEqual(self.open_call("A new call?"), "Q701")

    # ---- doctor
    def legacy(self):
        """A pre-#58 pair of stores: one twin per state, a desk-only call and a dropped row."""
        rows = [
            {"id": "Q1", "at": "2026-01-01T00:00:00Z", "from": "lane-a-01-02", "question": "Ship alone or bundle?",
             "options": ["alone", "bundle"], "status": "open", "answer": None, "answeredAt": None},
            {"id": "Q2", "at": "2026-01-01T00:00:00Z", "from": "lane-b", "question": "Retry or quarantine?",
             "options": [], "status": "open", "answer": None, "answeredAt": None},
            {"id": "Q3", "at": "2026-01-01T00:00:00Z", "from": "lane-c", "question": "Pause the sweep?",
             "options": [], "status": "answered", "answer": "yes, part 1", "answeredAt": "2026-01-01T01:00:00Z"},
            {"id": "Q4", "at": "2026-01-01T00:00:00Z", "from": "lane-d", "question": "Never taken?",
             "options": [], "status": "open", "answer": None, "answeredAt": None},
        ]
        items = [
            {"id": "Q700", "at": "2026-01-01T00:00:00Z", "from": "lane-a", "status": "open",
             "question": "mesh Q1: (a, rec) bundle (b) alone", "relayTo": ["lane-a"]},
            {"id": "Q701", "at": "2026-01-01T00:00:00Z", "from": "lane-b", "status": "answered",
             "question": "mesh Q2: retry or quarantine", "answer": "a", "relayTo": []},
            {"id": "Q702", "at": "2026-01-01T00:00:00Z", "from": "lane-c", "status": "open",
             "question": "mesh Q3: pause the sweep, parts 2-4 still open", "relayTo": []},
            {"id": "Q703", "at": "2026-01-01T00:00:00Z", "from": "ROUTE", "status": "answered",
             "question": "Desk-only call", "answer": "no", "relayTo": []},
            {"id": "Q704", "at": "2026-01-01T00:00:00Z", "from": "lane-x", "status": "answered",
             "question": "mesh Q1: mislabeled, other asker", "answer": "b", "relayTo": []},
        ]
        self.write_rows(rows)
        self.write_goal_items(items)

    def test_doctor_reports_each_kind(self):
        self.legacy()
        p = self.doctor("--json")
        self.assertEqual(p.returncode, 1)
        f = json.loads(p.stdout)
        self.assertEqual(sorted(t["id"] for t in f["twin"]), ["Q700", "Q701", "Q702"])
        self.assertEqual(sorted(u["id"] for u in f["unrowed"]), ["Q703", "Q704"])
        self.assertEqual([g["id"] for g in f["ghost"]], ["Q2"])
        self.assertEqual([s["id"] for s in f["stale"]], ["Q3"])
        self.assertEqual([d["id"] for d in f["dropped"]], ["Q4"])

    def test_doctor_apply_migrates_without_losing_open_calls_or_history(self):
        self.legacy()
        before_open = {i["id"] for i in self.goal_items() if i["status"] == "open"}
        p = self.doctor("--apply")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("CLEAN", p.stdout)
        self.assertIn("\nOK", p.stdout)
        backups = os.listdir(os.path.join(self.state, "archive"))
        self.assertEqual(len(backups), 1)
        self.assertTrue(os.path.exists(os.path.join(self.state, "archive", backups[0], "decisions.jsonl")))
        items = {i["id"]: i for i in self.goal_items()}
        # twins re-keyed onto the row id, the old id kept as an alias in both stores, old text kept in short
        self.assertEqual(items["Q1"]["aliases"], ["Q700"])
        self.assertEqual(items["Q1"]["question"], "Ship alone or bundle?")
        self.assertEqual(items["Q1"]["short"], "mesh Q1: (a, rec) bundle (b) alone")
        self.assertEqual(self.row("Q1")["aliases"], ["Q700"])
        # Q2 is joined, and stays open until it is answered
        self.assertEqual((self.row("Q2")["status"], self.row("Q2")["answer"]), ("open", None))
        self.assertEqual(items["Q2"]["keptAnswers"], [{"status": "answered", "answer": "a"}])
        # stale: the desk still holds it open, so the row reopens and keeps its earlier answer
        self.assertEqual(self.row("Q3")["status"], "open")
        self.assertEqual(self.row("Q3")["earlierAnswers"][0]["answer"], "yes, part 1")
        # desk-only items get rows under their own ids; the mislabeled one is not merged into Q1
        self.assertEqual(self.row("Q703")["origin"], "desk")
        self.assertEqual(self.row("Q704")["answer"], "b")
        # dropped: taken onto the desk verbatim
        self.assertEqual(items["Q4"]["question"], "Never taken?")
        # no open call lost: every open desk id before is open after (under its row id)
        alias = {a: i["id"] for i in items.values() for a in i.get("aliases", [])}
        after_open = {i["id"] for i in items.values() if i["status"] == "open"}
        self.assertTrue({alias.get(x, x) for x in before_open} <= after_open)
        self.assertEqual({r["id"] for r in self.rows() if r["status"] == "open"}, after_open)
        # the next call continues after the highest id seen, aliases included
        self.assertEqual(self.open_call("After the migration?"), "Q705")
        # idempotent
        p = self.doctor("--apply")
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("twin Q", p.stdout)

    def damaged_store(self, raw, *, last=False):
        path = Path(self.state, "decisions.jsonl")
        first, second = (json.dumps({"id": f"Q{i}", "from": "lane-a", "question": "Try a different layout?",
                                     "status": "open"}).encode() + b"\n" for i in (1, 2))
        path.write_bytes(first + (second + raw if last else raw + second))
        return path

    def mark_first(self, answer="hold"):
        return self.run_(["python3", MESH, "decision", "mark", "Q1", answer])

    def damage_notices(self):
        path = Path(self.state, "inbox", "ROUTE.jsonl")
        if not path.exists():
            return []
        return [row for row in map(json.loads, path.read_text().splitlines())
                if row["id"].startswith("decision-store-damage-")]

    def test_update_and_new_call_preserve_damaged_rows_and_reserve_their_ids(self):
        q9 = b'{"id":"Q9","question":"Later?"}'
        for name, line in (
                ("deep", b'{"id":"Q9","nested":' + b"[" * 200000 + b"0" + b"]" * 200000 + b"}\n"),
                ("cut", b'{"id":"Q9","question"\r\n'),
                ("missing comma", b'{"id":"Q9" "status":"open"}\n'),
                ("conflict", b'<<<<<<< Q9\n'),
                ("two objects", b'{"id":"Q8"} ' + q9 + b"\n"),
                ("BOM", b"\xef\xbb\xbf" + q9 + b"\n"),
                ("NUL", b"\x00" + q9 + b"\n"),
                ("control", b'{"id":"Q9","question":"x\x01y"}\n'),
                ("not a call object", b'["Q9"]\n')):
            with self.subTest(case=name):
                path = self.damaged_store(line)
                notices_before = len(self.damage_notices())
                mark = self.mark_first()
                self.assertEqual(mark.returncode, 0, mark.stdout + mark.stderr)
                records = path.read_bytes().splitlines(keepends=True)
                self.assertEqual(json.loads(records[0])["status"], "answered")
                self.assertEqual(records[1], line)
                self.assertEqual(json.loads(records[2])["id"], "Q2")
                before = path.read_bytes()
                taken = self.run_(["python3", MESH, "decision", "append"],
                                  stdin=json.dumps({"id": "Q9", "question": "Reused ID?"}))
                self.assertNotEqual(taken.returncode, 0, taken.stdout)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.open_call("Open a new call?"), "Q10")
                records = path.read_bytes().splitlines(keepends=True)
                self.assertEqual(records[1], line)
                self.assertEqual(json.loads(records[-1])["id"], "Q10")
                findings = self.doctor("--json")
                self.assertEqual(findings.returncode, 1, findings.stdout + findings.stderr)
                self.assertEqual([r["line"] for r in json.loads(findings.stdout)["damaged"]], [2])
                notices = self.damage_notices()
                self.assertEqual(len(notices), notices_before + 1)
                self.assertIn("decisions.jsonl line 2", notices[-1]["text"])

    def test_eof_damage_stays_separate_and_the_answer_log_reserves_ids(self):
        cut = b'{"id":"Q9","question":"cut off'
        path = self.damaged_store(cut, last=True)
        Path(self.state, "decisions-log.jsonl").write_text('{"id":"Q45","answer":"kept"}\n')
        first = self.mark_first()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue(path.read_bytes().endswith(cut))
        self.assertEqual(self.open_call("Open a separate row?"), "Q46")
        records = path.read_bytes().splitlines(keepends=True)
        self.assertEqual(records[-2], cut + b"\n")
        self.assertEqual(json.loads(records[-1])["id"], "Q46")
        self.assertEqual(len(self.damage_notices()), 1)

    def test_long_integer_and_nan_follow_the_interpreters_decoder(self):
        for value in (b"9" * 5000, b"NaN"):
            line = b'{"id":"Q9","value":' + value + b"}\n"
            with self.subTest(value=value[:5]):
                path = self.damaged_store(line)
                try:
                    json.loads(line)
                except ValueError:
                    readable = False
                else:
                    readable = True
                mark = self.mark_first()
                self.assertEqual(mark.returncode, 0, mark.stdout + mark.stderr)
                self.assertEqual(self.open_call("Keep the numeric row?"), "Q10")
                mid = path.read_bytes().splitlines(keepends=True)[1]
                if readable:
                    self.assertEqual(json.loads(mid, parse_int=str, parse_constant=str)["value"].encode(), value)
                else:
                    self.assertEqual(mid, line)

    def test_non_utf8_and_idless_rows_survive_answers_and_new_calls(self):
        for line, issue in ((b'{"id":"Q9","question":"\xff"}\n', "not valid UTF-8"),
                            (b'{"question":"The former Q9"}\n', "missing or invalid decision ID")):
            with self.subTest(issue=issue):
                path = self.damaged_store(line)
                notices_before = len(self.damage_notices())
                pick = self.run_(["python3", DECISIONS, "pick", "Q1", "--text", "hold"])
                self.assertEqual(pick.returncode, 0, pick.stdout + pick.stderr)
                overtake = self.run_(["python3", DECISIONS, "overtaken", "Q2", "--reason", "now moot"])
                self.assertEqual(overtake.returncode, 0, overtake.stdout + overtake.stderr)
                self.assertEqual(self.open_call("Another call?"), "Q10")
                self.assertEqual(path.read_bytes().split(b"\n")[1] + b"\n", line)
                self.assertEqual(len(self.damage_notices()), notices_before + 1)
                self.assertEqual(json.loads(self.doctor("--json").stdout)["damaged"],
                                 [{"line": 2, "issue": issue}])

    def test_damaged_log_does_not_block_picking_and_both_files_reserve_ids(self):
        store = self.damaged_store(b'{"id":"Q8', last=True)
        damaged_log = b'{"id":"Q70","verbatim":"\xff Q' + b"9" * 5000
        log = Path(self.state, "decisions-log.jsonl")
        log.write_bytes(damaged_log)
        self.assertEqual(self.open_call("After the log ID?"), "Q71")
        self.write_goal_items([{"id": "Q87", "status": "open", "question": "Still on the desk?"}])
        pick = self.run_(["python3", DECISIONS, "pick", "Q1", "--text", "hold"])
        self.assertEqual(pick.returncode, 0, pick.stdout + pick.stderr)
        before, answer = log.read_bytes().splitlines()
        self.assertEqual(before, damaged_log)
        self.assertEqual((json.loads(answer)["id"], json.loads(answer)["verbatim"]), ("Q1", "hold"))
        inbox = Path(self.state, "inbox", "lane-a.jsonl").read_text()
        self.assertIn("[answer Q1]", inbox)
        self.assertEqual(self.open_call("After the desk ID?"), "Q88")
        self.assertIn(b'\n{"id":"Q8\n', store.read_bytes())

    def test_notice_failure_does_not_fail_a_committed_write(self):
        path = self.damaged_store(b'{"id":"Q9",\n')
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m\n"
                "def fail(*args, **kwargs): raise RuntimeError('doorbell failed')\n"
                "m.deliver = m.log = fail\n"
                "print(m.update_decision('Q1', lambda r: r.update(question='updated'))['id'])"
                % os.path.dirname(MESH))
        result = self.run_(["python3", "-c", code])
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "Q1"), result.stderr)
        self.assertEqual(json.loads(path.read_bytes().splitlines()[0])["question"], "updated")

    def test_legacy_desk_only_keeps_reversible_answers(self):
        self.write_goal_items([{"id": "Q42", "status": "open", "from": "lane-a",
                                "question": "Merge the PR? (a) merge (b) wait"}])
        pick = self.run_(["python3", DECISIONS, "pick", "Q42", "a"])
        self.assertNotEqual(pick.returncode, 0, pick.stdout)
        self.assertIn("readable store row", pick.stderr)
        self.assertEqual(self.desk("check", "Q42", "b: wait").returncode, 0)
        answer = self.desk("answer", "Q42", "b: wait")
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.assertEqual(self.goal_items()[0]["status"], "answered")

    def test_readable_json_that_cannot_serialize_refuses_update_and_new_call(self):
        # The encoder and decoder can reach different depths depending on
        # the interpreter. The injected encoder failure below covers both.
        for depth in (110000, 985):
            line = b'{"id":"Q9","value":' + b'{"a":' * depth + b'0' + b'}' * depth + b'}\n'
            try:
                row = json.loads(line)
            except RecursionError:
                continue
            try:
                json.dumps(row)
            except RecursionError:
                break
        else:
            self.skipTest("No readable but unwritable JSON depth on this interpreter")
        path = self.damaged_store(line)
        before = path.read_bytes()
        mark = self.mark_first()
        self.assertNotEqual(mark.returncode, 0, mark.stdout + mark.stderr)
        self.assertIn("could not serialize", mark.stderr)
        self.assertEqual(path.read_bytes(), before)
        opened = self.run_(["python3", MESH, "decision", "append"], stdin='{"question":"Open another call?"}')
        self.assertNotEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        self.assertIn("could not serialize", opened.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_a_row_that_cannot_be_written_leaves_the_store_as_it_was(self):
        """Issue #472: the store was truncated before the new text was built, so a failure left 0 bytes."""
        self.open_call("Keep me?")
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, "rb") as f:
            before = f.read()
        self.assertTrue(before)
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m\n"
                "m._with_decisions(lambda rows: rows.append({'id': 'Q2', 'x': object()}))" % os.path.dirname(MESH))
        p = self.run_(["python3", "-c", code])
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not JSON serializable", p.stderr)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_backups_in_the_same_second_get_their_own_directories(self):
        """Issue #472: the second --apply in one second overwrote the first one's backup."""
        self.open_call("First?")
        code = ("import sys, os, datetime as real; sys.path.insert(0, %r); import fleet_decisions_doctor as d\n"
                "class T(real.datetime):\n"
                "    @classmethod\n"
                "    def now(cls, tz=None): return cls(2026, 1, 2, 3, 4, 5, tzinfo=tz)\n"
                "class M: datetime = T; timezone = real.timezone\n"
                "d.datetime = M\n"
                "a = d.backup(); open(d.mesh._decisions_path(), 'w').close(); b = d.backup(); c = d.backup()\n"
                "print(len({a, b, c}), *[os.path.getsize(os.path.join(x, 'decisions.jsonl')) > 0 for x in (a, b, c)])"
                % os.path.dirname(MESH))
        p = self.run_(["python3", "-c", code])
        self.assertEqual(p.stdout.strip(), "3 True False False", p.stderr)

    def test_ui_sees_one_call_after_migration(self):
        self.legacy()
        self.doctor("--apply")
        p = self.run_(["python3", DECISIONS, "state", "--json"])
        self.assertEqual(p.returncode, 0, p.stderr)
        ids = sorted(c["id"] for c in json.loads(p.stdout)["open"])
        self.assertEqual(ids, ["Q1", "Q2", "Q3", "Q4"])


if __name__ == "__main__":
    unittest.main()
