"""Issue #552: a PR action policy file the human edits prefills each PR call's suggested action.

The policy only moves the call's rec to the option whose `action` the first matching row names, and the card shows
that row. Nothing posts until the human picks in DECIDE, and the STALE and subject-moved refusals (#140) still refuse
a prefilled pick. `fleet pr-policy dry-run` prints what the current file would pick per open call, read-only.

Every test runs on a temp FLEET_STATE and FLEET_CONFIG_DIR with the stub gh of test_call_ttl.py, so nothing reaches a
live fleet or GitHub. Run: python3 -m unittest test/test_pr_policy.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
EXAMPLE = os.path.join(ROOT, "docs", "pr-policy.example.json")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TT = _load("test_call_ttl_base", os.path.join(ROOT, "test", "test_call_ttl.py"))
mesh = TT.mesh
sys.path.insert(0, os.path.join(ROOT, "lib"))

Q = "Post the review on acme/widget#12 (draft attached)?"
OPTS = [{"letter": "a", "text": "approve, risk table as the body", "action": "approve", "rec": True},
        {"letter": "b", "text": "comment review", "action": "comment"},
        {"letter": "c", "text": "request changes", "action": "request-changes"},
        {"letter": "d", "text": "hold: post nothing"}]
REVIEW = {"ask": "review", "role": "reviewer", "draft": False, "findings": "medium", "severe": False}


def policy():
    import fleet_pr_policy
    return fleet_pr_policy


class PolicyBase(TT.TtlBase):
    def setUp(self):
        super().setUp()
        self.cfg = os.path.join(self.tmp, "config")
        os.makedirs(self.cfg)
        self.env["FLEET_CONFIG_DIR"] = self.cfg
        self._saved.setdefault("FLEET_CONFIG_DIR", os.environ.get("FLEET_CONFIG_DIR"))
        os.environ["FLEET_CONFIG_DIR"] = self.cfg
        self.use_example()

    def use_example(self):
        shutil.copy(EXAMPLE, os.path.join(self.cfg, "pr-policy.json"))

    def write_policy(self, doc):
        with open(os.path.join(self.cfg, "pr-policy.json"), "w") as f:
            f.write(doc if isinstance(doc, str) else json.dumps(doc))

    def open_call(self, facts=None, options=None, **kw):
        args = {"pr": dict(REVIEW, **(facts or {}))} if facts is not False else {}
        return self.open_pr_call(options=options or OPTS, **args, **kw)

    def opts(self, cid):
        return {o["letter"]: o for o in self.rows()[cid]["options"]}

    def pp(self, *args):
        return subprocess.run([FLEET, "pr-policy"] + list(args), capture_output=True, text=True, env=os.environ.copy(),
                              timeout=60)


# ------------------------------------------------------------------ 1. the file: load, validate, the shipped example

class TestPolicyFile(PolicyBase):
    def test_shipped_example_loads_clean_in_documented_order(self):
        rows, err = policy().load(EXAMPLE)
        self.assertIsNone(err)
        self.assertEqual([r["id"] for r in rows],
                         ["overtaken-closed", "overtaken-head-moved", "own-pr-merge", "own-pr-bot-threads",
                          "process-only", "draft-severe", "draft-default", "verified-high", "medium-low"])

    def test_missing_file_means_no_rows_and_no_error(self):
        os.remove(os.path.join(self.cfg, "pr-policy.json"))
        self.assertEqual(policy().load(), ([], None))

    def test_malformed_json_is_an_error_not_a_crash(self):
        self.write_policy("{not json")
        rows, err = policy().load()
        self.assertEqual(rows, [])
        self.assertIn("not valid JSON", err)

    def test_bad_rows_are_named(self):
        for doc, want in (({"rows": [{"id": "x", "when": {}, "action": "yolo"}]}, "row x: action"),
                          ({"rows": [{"id": "x", "when": {"colour": "red"}, "action": "approve"}]}, "row x: unknown fact"),
                          ({"rows": [{"id": "x", "when": {"draft": "yes"}, "action": "approve"}]}, "row x: draft"),
                          ({"rows": [{"when": {}, "action": "approve"}]}, "row 1: id"),
                          ({"rows": [{"id": "x", "when": {}, "action": "approve"}] * 2}, "row x: duplicate id")):
            self.write_policy(doc)
            rows, err = policy().load()
            self.assertEqual(rows, [], doc)
            self.assertIn(want, err or "", doc)

    def test_check_command(self):
        p = self.pp("check")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("OK: 9 rows", p.stdout)
        self.write_policy("{not json")
        p = self.pp("check")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not valid JSON", p.stdout + p.stderr)


# ------------------------------------------------------------------ 2. matching: first row wins, the human's rules

class TestMatching(PolicyBase):
    CASES = [
        # (facts, row id, action)
        (dict(REVIEW, findings="low"), "medium-low", "approve"),
        (dict(REVIEW, findings="none"), "medium-low", "approve"),
        (dict(REVIEW, findings="high", severe=True), "verified-high", "request-changes"),
        (dict(REVIEW, findings="high", severe=False), None, None),  # an unverified High: asked as today
        (dict(REVIEW, draft=True, findings="low"), "draft-default", "comment"),
        (dict(REVIEW, draft=True, findings="high", severe=False), "draft-default", "comment"),
        (dict(REVIEW, draft=True, findings="high", severe=True), "draft-severe", "request-changes"),
        (dict(REVIEW, processOnly=True, findings="none"), "process-only", "approve"),
        (dict(REVIEW, processOnly=True, findings="high", severe=True), "verified-high", "request-changes"),
        (dict(REVIEW, state="merged"), "overtaken-closed", "close-overtaken"),
        (dict(REVIEW, headMoved=True), "overtaken-head-moved", "refresh"),
        ({"ask": "merge", "role": "author", "reviewState": "approved", "build": "passing", "openThreads": 0},
         "own-pr-merge", "merge"),
        ({"ask": "merge", "role": "author", "reviewState": "approved", "build": "passing", "openThreads": 1},
         None, None),
        ({"ask": "merge", "role": "author", "reviewState": "approved", "build": "failing", "openThreads": 0},
         None, None),
        ({"ask": "threads", "role": "author", "botThreads": 3}, "own-pr-bot-threads", "reply-resolve"),
        ({"ask": "threads", "role": "reviewer", "botThreads": 3}, None, None),
        ({"ask": "review"}, None, None),  # a fact a row needs is missing: that row never matches
    ]

    def test_cases(self):
        rows, err = policy().load()
        self.assertIsNone(err)
        for facts, rid, action in self.CASES:
            row = policy().match(rows, facts)
            self.assertEqual((row or {}).get("id"), rid, facts)
            self.assertEqual((row or {}).get("action"), action, facts)

    def test_rule_text_reads_as_written(self):
        rt = policy().rule_text
        self.assertEqual(rt({"when": {"ask": "threads", "botThreads": {"min": 1}}, "action": "reply-resolve"}),
                         "ask=threads botThreads>=1 -> reply-resolve")
        self.assertEqual(rt({"when": {"openThreads": {"max": 3, "min": 1}}, "action": "merge"}),
                         "openThreads>=1 openThreads<=3 -> merge")
        self.assertEqual(rt({"when": {"draft": False, "findings": ["low", "medium"]}, "action": "approve"}),
                         "draft=false findings=low|medium -> approve")
        self.assertEqual(rt({"when": {}, "action": "comment"}), "any PR call -> comment")

    def test_first_row_wins_when_two_fit(self):
        rows = [{"id": "one", "when": {"draft": True}, "action": "comment"},
                {"id": "two", "when": {"draft": True, "severe": True}, "action": "request-changes"}]
        self.write_policy({"rows": rows})
        rows, err = policy().load()
        self.assertEqual(policy().match(rows, {"draft": True, "severe": True})["id"], "one")


# ------------------------------------------------------------------ 3. decision_open prefills the rec, letters fixed

class TestPrefillOnOpen(PolicyBase):
    def test_draft_call_prefills_comment_and_records_the_row(self):
        cid = self.open_call({"draft": True, "findings": "low"})
        o = self.opts(cid)
        self.assertEqual([k for k in "abcd" if o[k]["rec"]], ["b"])
        self.assertEqual([(k, o[k]["text"]) for k in "abcd"], [(x["letter"], x["text"]) for x in OPTS])
        pol = self.rows()[cid]["policy"]
        self.assertEqual((pol["row"], pol["action"], pol["letter"]), ("draft-default", "comment", "b"))
        self.assertEqual(pol["askerRec"], "a")
        self.assertIn("draft", pol["rule"])
        self.assertEqual(self.rows()[cid]["pr"]["draft"], True)

    def test_severe_draft_prefills_request_changes(self):
        cid = self.open_call({"draft": True, "findings": "high", "severe": True})
        self.assertTrue(self.opts(cid)["c"]["rec"])
        self.assertEqual(self.rows()[cid]["policy"]["row"], "draft-severe")

    def test_no_row_fits_is_asked_as_today(self):
        cid = self.open_call({"findings": "high", "severe": False})
        self.assertTrue(self.opts(cid)["a"]["rec"])
        self.assertNotIn("policy", self.rows()[cid])

    def test_row_fits_but_no_option_offers_it(self):
        cid = self.open_call({"draft": True}, options=[OPTS[0], OPTS[3]])
        self.assertTrue(self.opts(cid)["a"]["rec"])
        pol = self.rows()[cid]["policy"]
        self.assertEqual((pol["row"], pol["action"], pol["letter"]), ("draft-default", "comment", None))

    def test_call_without_pr_facts_is_untouched(self):
        cid = self.open_call(False)
        self.assertTrue(self.opts(cid)["a"]["rec"])
        self.assertNotIn("policy", self.rows()[cid])

    def test_missing_or_broken_policy_never_blocks_a_call(self):
        os.remove(os.path.join(self.cfg, "pr-policy.json"))
        cid = self.open_call({"draft": True})
        self.assertTrue(self.opts(cid)["a"]["rec"])
        self.assertNotIn("policy", self.rows()[cid])
        self.write_policy("{not json")
        cid2 = self.open_call({"draft": True, "findings": "low"}, question=Q + " again")
        self.assertTrue(self.opts(cid2)["a"]["rec"])
        self.assertNotIn("policy", self.rows()[cid2])

    def test_bad_facts_and_bad_actions_are_refused(self):
        for kw in ({"pr": {"draft": "yes"}}, {"pr": {"colour": 1}}, {"pr": "draft"},
                   {"options": [{"text": "x", "action": "yolo"}]}):
            args = {"from": "pr-acme-widget-12", "question": Q, "options": OPTS}
            args.update(kw)
            res = mesh.call_tool("decision_open", args)
            self.assertTrue(res["isError"], kw)

    def test_the_desk_notice_names_the_row(self):
        cid = self.open_call({"draft": True})
        notice = [m["text"] for m in self.inbox("DECISIONS") if ("[decision %s " % cid) in m["text"]]
        self.assertTrue(notice, self.inbox("DECISIONS"))
        self.assertIn("policy: row draft-default -> comment (b)", notice[0])
        self.assertIn("b: comment review (rec)", notice[0])

    def test_schemas_carry_pr_and_action(self):
        for schema in (mesh.DECISION_OPEN_SCHEMA, mesh.DECISION_OPEN_DISPATCH_SCHEMA):
            self.assertIn("pr", schema["properties"])
        props = mesh.DECISION_OPEN_SCHEMA["properties"]["pr"]["properties"]
        self.assertEqual(set(props), set(policy().FACTS))
        for fact, kind in policy().FACTS.items():
            if isinstance(kind, tuple):
                self.assertEqual(props[fact]["enum"], list(kind), fact)
        for tool in ("decision_open", "decision_revise"):
            opt = mesh.TOOL_MAP[tool][2]["properties"]["options"]["items"]["anyOf"][1]
            self.assertEqual(opt["properties"]["action"]["enum"], list(policy().ACTIONS), tool)

    def test_revised_options_are_prefilled_again(self):
        cid = self.open_call({"draft": True})
        res = mesh.call_tool("decision_revise", {"id": cid, "from": "pr-acme-widget-12", "why": "add a hold",
                                                  "options": [{k: v for k, v in o.items() if k != "letter"}
                                                              for o in (OPTS[3], OPTS[0], OPTS[1])]})
        self.assertFalse(res["isError"], res)
        o = self.opts(cid)
        self.assertEqual([k for k in o if o[k]["rec"]], ["c"])
        self.assertEqual(self.rows()[cid]["policy"]["letter"], "c")


# ------------------------------------------------------------------ 4. every view shows the matched row

class TestCards(PolicyBase):
    def test_state_card_and_text(self):
        cid = self.open_call({"draft": True})
        card = [c for c in self.state_json()["open"] if c["id"] == cid][0]
        self.assertEqual(card["policy"]["row"], "draft-default")
        txt = self.fleet("state").stdout
        self.assertIn("policy: row draft-default", txt)
        self.assertIn("[b, rec] comment review", txt)

    def test_ll_block_names_the_row(self):
        cid = self.open_call({"draft": True})
        p = self.fleet("ll", "--width", "200")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("rec b", p.stdout)
        self.assertIn("policy: row draft-default", p.stdout)
        j = json.loads(self.fleet("ll", "--json").stdout)
        entry = [e for e in (j["calls"] if isinstance(j, dict) else j) if e["id"] == cid][0]
        self.assertEqual(entry["policy"]["row"], "draft-default")

    def test_ui_card_carries_policy(self):
        cid = self.open_call({"draft": True})
        calls = _load("fleet_ui_calls_p", os.path.join(ROOT, "lib", "fleet_ui_calls.py"))
        self.assertEqual(calls._card(self.rows()[cid])["policy"]["row"], "draft-default")


# ------------------------------------------------------------------ 5. dry run: per open call, read-only

class TestDryRun(PolicyBase):
    def test_prints_pick_and_row_per_call_and_writes_nothing(self):
        a = self.open_call({"draft": True})
        b = self.open_call({"findings": "high", "severe": False}, question=Q + " (2)")
        c = self.open_call(False, question="Unrelated call?")
        store = os.path.join(self.state, "decisions.jsonl")
        before = open(store, "rb").read()
        p = self.pp("dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout
        self.assertIn("%s  pick b: comment review  (row draft-default:" % a, out)
        self.assertIn("%s  no row fits: asked as today" % b, out)
        self.assertNotIn(c + " ", out)
        self.assertRegex(out, r"\n\d+ open calls? without PR facts")
        self.assertEqual(open(store, "rb").read(), before)
        j = json.loads(self.pp("dry-run", "--json").stdout)
        self.assertEqual({e["id"]: e.get("row") for e in j["calls"]}, {a: "draft-default", b: None})

    def test_an_edited_file_shows_the_new_pick_against_the_card(self):
        a = self.open_call({"draft": True})
        rows, _ = policy().load()
        for r in rows:
            if r["id"] == "draft-default":
                r["action"] = "request-changes"
        self.write_policy({"rows": rows})
        out = self.pp("dry-run").stdout
        self.assertIn("%s  pick c: request changes  (row draft-default:" % a, out)
        self.assertIn("card shows b", out)

    def test_a_moved_subject_seen_by_the_store_reads_as_head_moved(self):
        a = self.open_call({"draft": True})
        self.set_row(a, subjectChangedAt="2030-01-02T10:00:00Z")
        self.assertIn("(row overtaken-head-moved:", self.pp("dry-run").stdout)

    def test_broken_file_is_loud(self):
        self.open_call({"draft": True})
        self.write_policy("{not json")
        p = self.pp("dry-run")
        self.assertEqual(p.returncode, 1)
        self.assertIn("not valid JSON", p.stdout + p.stderr)


# ------------------------------------------------------------------ 6. the #140 refusals still refuse a prefilled pick

class TestRefusalsUnchanged(PolicyBase):
    def test_prefilled_pick_on_a_moved_pr_is_refused(self):
        cid = self.open_call({"draft": True})
        self.pr(TT.HEAD2)
        res = self.answer(cid, "b")
        self.assertTrue(res["isError"], res)
        self.assertIn("subject moved: head abc1234 -> def5678", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertEqual(self.answers_in("pr-acme-widget-12"), [])

    def test_prefilled_pick_on_an_unchanged_pr_goes_through(self):
        cid = self.open_call({"draft": True})
        res = self.answer(cid, "b")
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["status"], "answered")
        self.assertIn("comment review", self.answers_in("pr-acme-widget-12")[0])

    def test_prefilled_pick_on_a_stale_call_without_subject_is_refused(self):
        cid = self.open_call({"draft": True}, subject=False, hours=5)
        res = self.answer(cid, "b")
        self.assertTrue(res["isError"], res)
        self.assertIn("STALE", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")



# ------------------------------------------------------------------ 7. review fixes: never fail a call, revise facts

OVERTAKE_OPTS = [{"letter": "a", "text": "approve", "action": "approve", "rec": True},
                 {"letter": "b", "text": "refresh the call and re-review", "action": "refresh"},
                 {"letter": "c", "text": "close as overtaken", "action": "close-overtaken"}]


class TestReviewFixes(PolicyBase):
    def test_a_file_that_is_not_utf8_never_fails_a_call(self):
        self.write_policy("")
        with open(os.path.join(self.cfg, "pr-policy.json"), "wb") as f:
            f.write(b'\xff\xfe{"rows": []}')
        cid = self.open_call({"draft": True})
        self.assertNotIn("policy", self.rows()[cid])
        self.assertTrue(self.opts(cid)["a"]["rec"])
        r = self.pp("check")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("BROKEN:", r.stdout)
        self.assertIn("not UTF-8", r.stdout)
        self.assertNotIn("Traceback", r.stderr)

    def test_deeply_nested_json_is_broken_not_a_crash(self):
        self.write_policy("[" * 100000 + "]" * 100000)
        rows, err = policy().load()
        self.assertEqual(rows, [])
        self.assertTrue(err)

    def test_check_on_a_named_file_that_is_missing_exits_1(self):
        r = self.pp("check", os.path.join(self.cfg, "typo.json"))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(self.pp("check").returncode, 0)

    def test_revise_with_new_facts_prefills_from_them(self):
        cid = self.open_call()  # medium-low -> approve (a)
        self.assertEqual(self.rows()[cid]["policy"]["row"], "medium-low")
        res = mesh.call_tool("decision_revise", {"id": cid, "from": "pr-acme-widget-12", "why": "re-review found a High",
                                                  "pr": dict(REVIEW, findings="high", severe=True)})
        self.assertFalse(res["isError"], res)
        row = self.rows()[cid]
        self.assertEqual(row["policy"]["row"], "verified-high")
        self.assertEqual([k for k, o in self.opts(cid).items() if o["rec"]], ["c"])
        self.assertEqual(row["pr"]["findings"], "high")
        self.assertIn("PR facts", row["revisions"][-1]["changed"])

    def test_revise_that_only_moves_the_rec_is_the_asker_overriding(self):
        cid = self.open_call({"draft": True})  # prefilled b over the asker's a
        res = mesh.call_tool("decision_revise", {"id": cid, "from": "pr-acme-widget-12", "why": "approve after all",
                                                  "options": [dict(o, rec=o["letter"] == "a") for o in OPTS]})
        self.assertFalse(res["isError"], res)
        self.assertEqual([k for k, o in self.opts(cid).items() if o["rec"]], ["a"])
        self.assertNotIn("policy", self.rows()[cid])

    def test_card_names_the_askers_rec_when_the_policy_moved_it(self):
        cid = self.open_call({"draft": True})
        self.assertIn("prefilled b (asker rec a)", policy().policy_line(self.rows()[cid]["policy"]))

    def test_revise_with_a_bad_fact_is_refused(self):
        cid = self.open_call()
        res = mesh.call_tool("decision_revise", {"id": cid, "from": "pr-acme-widget-12", "why": "x",
                                                  "pr": {"colour": "red"}})
        self.assertTrue(res["isError"], res)
        self.assertIn("unknown fact", self.text(res))

    def test_refresh_and_overtaken_picks_post_nothing_so_a_moved_pr_does_not_refuse_them(self):
        cid = self.open_call({"headMoved": True}, options=OVERTAKE_OPTS)
        self.assertEqual(self.rows()[cid]["policy"]["row"], "overtaken-head-moved")
        self.assertFalse(self.opts(cid)["b"]["irreversible"])
        self.assertNotIn("irreversible", self.opts(cid)["a"])
        self.pr(TT.HEAD2)
        res = self.answer(cid, "b")
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["status"], "answered")
        cid2 = self.open_call({"headMoved": True}, options=OVERTAKE_OPTS)
        self.pr("0" * 40)
        res = self.answer(cid2, "a")  # approve still re-reads the head and refuses
        self.assertTrue(res["isError"], res)
        self.assertIn("subject moved", self.text(res))

    def test_the_pick_version_on_the_card_is_the_one_a_pick_needs(self):
        cid = self.open_call({"draft": True})
        card = [c for c in self.state_json()["open"] if c["id"] == cid][0]
        self.assertEqual(card["pickVersion"], mesh.decision_version(mesh.get_decision(cid)))
        os.environ.update(FLEET_NAME="DECISIONS", FLEET_ROLE="decide")
        try:
            res = mesh.call_tool("decision_answer", {"id": cid, "answer": "b", "version": card["pickVersion"]})
        finally:
            os.environ.pop("FLEET_NAME", None)
            os.environ.pop("FLEET_ROLE", None)
        self.assertFalse(res["isError"], res)

    def test_draft_with_only_a_process_concern_gets_the_draft_default(self):
        cid = self.open_call({"draft": True, "processOnly": True, "findings": "low"})
        self.assertEqual(self.rows()[cid]["policy"]["row"], "draft-default")

if __name__ == "__main__":
    unittest.main()
