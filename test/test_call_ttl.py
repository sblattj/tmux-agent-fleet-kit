"""Issue #140: a default TTL on every call, its age and last refresh on every surface, and a re-check of the
subject before an irreversible pick.

The #140 example: a call asks to post "needs work" on a PR; the PR gets a new commit (or the call just sits for
hours) before the human answers. Before #140 the pick was relayed anyway and nothing showed how old the call was.

Every test runs on a temp FLEET_STATE with stub tmux/codex/fleet binaries and a stub gh ($FLEET_GH_BIN), so nothing
reaches a live fleet or GitHub. Run: python3 -m unittest test/test_call_ttl.py
"""
import datetime
import importlib.util
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base", os.path.join(ROOT, "test", "test_decisions.py"))
mesh = TD.mesh
sys.path.insert(0, os.path.join(ROOT, "lib"))
stale = _load("fleet_stale_t", os.path.join(ROOT, "lib", "fleet_stale.py"))

PRQ = "Post the needs-work review on acme/widget#12 (draft attached)?"
PR_OPTS = [{"letter": "a", "text": "post needs work", "rec": True}, {"letter": "b", "text": "hold: do not post"}]
HEAD1 = "abc1234aaaabbbbccccddddeeeeffff0000111122"
HEAD2 = "def5678aaaabbbbccccddddeeeeffff0000111122"
# a stub gh: `gh pr view ... --json ...` prints $0.json (exit 1 while $0.fail exists); argv logged to $0.argv
GH = ("#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done >> \"$0.argv\"\n"
      "[ -e \"$0.fail\" ] && { echo 'gh: HTTP 401' >&2; exit 1; }\ncat \"$0.json\"\n")


def iso_ago(hours):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class TtlBase(TD.Base):
    def setUp(self):
        super().setUp()
        self.gh = os.path.join(self.bin, "gh-stub")
        with open(self.gh, "w") as f:
            f.write(GH)
        os.chmod(self.gh, 0o755)
        self.pr(HEAD1)
        self.env["FLEET_GH_BIN"] = self.gh
        os.environ["FLEET_GH_BIN"] = self.gh
        self.roster["pr-acme-widget-12"] = {"name": "pr-acme-widget-12", "cli": "claude", "mode": "goal",
                                           "pane": "%6", "session_id": "u-pr"}
        self.write_roster()

    def tearDown(self):
        os.environ.pop("FLEET_GH_BIN", None)
        super().tearDown()

    def pr(self, head, state="OPEN", review="REVIEW_REQUIRED"):
        with open(self.gh + ".json", "w") as f:
            json.dump({"headRefOid": head, "state": state, "reviewDecision": review,
                       "updatedAt": "2030-01-02T10:00:00Z"}, f)

    def open_pr_call(self, subject=True, hours=0.0, **kw):
        args = {"from": "pr-acme-widget-12", "question": PRQ, "options": PR_OPTS}
        if subject:
            args["subject"] = subject if isinstance(subject, dict) else {"ref": "acme/widget#12"}
        args.update(kw)
        res = mesh.call_tool("decision_open", args)
        self.assertFalse(res["isError"], res)
        cid = res["content"][0]["text"].split()[1].rstrip(";")
        if hours:
            self.set_row(cid, at=iso_ago(hours))
        return cid

    def set_row(self, cid, **fields):
        mesh.update_decision(cid, lambda r: r.update(fields))

    def answer(self, cid, ans, who="DECISIONS"):
        os.environ.update(FLEET_NAME=who, FLEET_ROLE="decide")
        try:
            return mesh.call_tool("decision_answer", {"id": cid, "answer": ans,
                                                       "version": mesh.decision_version(mesh.get_decision(cid))})
        finally:
            os.environ.pop("FLEET_NAME", None)
            os.environ.pop("FLEET_ROLE", None)

    def text(self, res):
        return res["content"][0]["text"]


# ------------------------------------------------------------------ 1. a default TTL on every call

class TestDefaultTtl(TtlBase):
    def test_external_call_with_no_recheckafter_goes_stale_at_two_hours(self):
        cid = self.open_pr_call(subject=False, hours=5)
        row = self.rows()[cid]
        self.assertNotIn("recheckAfter", row)
        self.assertEqual([c["id"] for c in stale.recheck_due([row])], [cid])
        self.assertEqual(stale.call_kind(row), "external")
        self.assertTrue(stale.age_info(row)["stale"])
        self.assertIn("STALE: asked 5h ago, not refreshed", stale.age_text(row))

    def test_external_call_inside_its_ttl_is_not_stale(self):
        cid = self.open_pr_call(subject=False, hours=1)
        self.assertEqual(stale.recheck_due([self.rows()[cid]]), [])

    def test_local_call_gets_24h(self):
        self.set_row("Q1", at=iso_ago(5))
        self.assertEqual(stale.recheck_due([self.rows()["Q1"]]), [])
        self.set_row("Q1", at=iso_ago(25))
        self.assertEqual([c["id"] for c in stale.recheck_due([self.rows()["Q1"]])], ["Q1"])

    def test_asker_ttl_overrides_the_default(self):
        res = mesh.call_tool("decision_open", {"from": "lane-a", "question": "Rename the lane?", "ttl": "30m"})
        cid = self.text(res).split()[1].rstrip(";")
        self.set_row(cid, at=iso_ago(1))
        self.assertTrue(stale.age_info(self.rows()[cid])["stale"])
        bad = mesh.call_tool("decision_open", {"from": "lane-a", "question": "Rename it?", "ttl": "soon"})
        self.assertTrue(bad["isError"])

    def test_config_overrides_the_kind_defaults(self):
        with open(os.path.join(self.state, "decisions-ui.json"), "w") as f:
            json.dump({"callTtl": {"external": "8h"}}, f)
        cid = self.open_pr_call(subject=False, hours=5)
        self.assertFalse(stale.age_info(self.rows()[cid])["stale"])

    def test_watch_recheck_line_and_desk_intake_ping_the_asker_once(self):
        cid = self.open_pr_call(subject=False, hours=5)
        row = self.rows()[cid]
        line = stale.recheck_line(row)
        self.assertIn("RECHECK %s from pr-acme-widget-12: recheckAfter " % cid, line)
        os.environ["FLEET_NAME"] = "DECISIONS"
        try:
            dec = _load("fleet_decisions_t", os.path.join(ROOT, "lib", "fleet_decisions.py"))
            out = dec.intake(line)
            again = dec.intake(line)
        finally:
            os.environ.pop("FLEET_NAME", None)
        self.assertEqual([r["id"] for r in out.get("recheck", [])], [cid], out)
        self.assertFalse(again.get("recheck"), again)
        pings = [m["text"] for m in self.inbox("pr-acme-widget-12") if "recheck time" in m["text"]]
        self.assertEqual(len(pings), 1, pings)
        self.assertIn("decision_refresh", pings[0])


# ------------------------------------------------------------------ 2. age and last refresh on every surface

class TestAgeShown(TtlBase):
    def test_desk_open_shows_age_and_stale(self):
        cid = self.open_pr_call(subject=False, hours=5)
        self.run_ok([TD.DESK, "take", cid, "pr-acme-widget-12"])
        out = self.run_ok([TD.DESK, "open"]).stdout
        line = [ln for ln in out.splitlines() if ln.startswith(cid + "\t")][0]
        cols = line.split("\t")
        self.assertEqual(cols[:3], [cid, "pr-acme-widget-12", PRQ])  # the old columns, unchanged
        self.assertIn("STALE: asked 5h ago, not refreshed", cols[3])
        fresh = [ln for ln in out.splitlines() if ln.startswith("Q2\t")][0]
        self.assertRegex(fresh.split("\t")[3], r"^asked \d+s ago, not refreshed$")

    def test_decision_list_shows_age(self):
        cid = self.open_pr_call(subject=False, hours=5)
        out = self.text(mesh.call_tool("decision_list", {"status": "open"}))
        line = [ln for ln in out.splitlines() if ln.startswith(cid + " ")][0]
        self.assertIn("(STALE: asked 5h ago, not refreshed", line)

    def test_decision_find_shows_how_long_ago_it_was_answered(self):
        self.answer("Q1", "b")
        out = self.text(mesh.call_tool("decision_find", {"text": TD.Q1}))
        self.assertIn("answered ", out)
        self.assertIn(" ago", out)

    def test_cards_and_state_text_show_age_refresh_and_subject(self):
        cid = self.open_pr_call(subject=True, hours=5)
        st = self.state_json()
        card = [c for c in st["open"] if c["id"] == cid][0]
        self.assertEqual(card["openedAt"], self.rows()[cid]["at"])
        self.assertIsNone(card["refreshedAt"])
        self.assertTrue(card["staleTtl"])
        self.assertIn("STALE: asked 5h ago, not refreshed", card["ageText"])
        self.assertEqual(card["subject"]["headSha"], HEAD1)
        txt = self.fleet("state").stdout
        self.assertIn("STALE: asked 5h ago, not refreshed", txt)
        self.assertIn("subject: acme/widget#12 @ abc1234 (open)", txt)

    def test_ui_api_calls_carry_age(self):
        cid = self.open_pr_call(subject=False, hours=5)
        calls = _load("fleet_ui_calls_t", os.path.join(ROOT, "lib", "fleet_ui_calls.py"))
        card = calls._card(self.rows()[cid])
        self.assertEqual(card["openedAt"], self.rows()[cid]["at"])
        self.assertTrue(card["stale"])
        self.assertIn("STALE: asked 5h ago", card["ageText"])


# ------------------------------------------------------------------ 3. re-check the subject before an irreversible pick

class TestSubjectRecheck(TtlBase):
    def test_open_pins_the_subject(self):
        cid = self.open_pr_call()
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["ref"], subj["headSha"], subj["state"]), ("acme/widget#12", HEAD1, "open"))

    def test_needs_work_on_a_moved_pr_is_refused_not_forwarded(self):
        """#140's PR example: the head moved after the call opened, the human picks 'post needs work'."""
        cid = self.open_pr_call()
        self.pr(HEAD2)
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"], res)
        self.assertIn("subject moved: head abc1234 -> def5678, refresh the call", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertEqual([x for x in self.log_lines() if x["id"] == cid], [])
        self.assertEqual(self.answers_in("pr-acme-widget-12"), [])
        asks = [m["text"] for m in self.inbox("pr-acme-widget-12") if m["text"].startswith("[refresh %s]" % cid)]
        self.assertEqual(len(asks), 1)
        self.assertIn("decision_refresh", asks[0])

    def test_merged_pr_refuses_too(self):
        cid = self.open_pr_call()
        self.pr(HEAD1, state="MERGED")
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"])
        self.assertIn("state open -> merged", self.text(res))

    def test_unchanged_subject_forwards_with_a_note(self):
        cid = self.open_pr_call(hours=5)  # past its TTL, but the re-read proves the PR has not moved
        res = self.answer(cid, "a")
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["status"], "answered")
        self.assertIn("re-checked: unchanged", self.answers_in("pr-acme-widget-12")[0])

    def test_short_pinned_head_matching_the_full_head_goes_through(self):
        """#239: the asker pinned a 7-char head; gh returns the full oid of the same commit. Not a move."""
        cid = self.open_pr_call(subject={"ref": "acme/widget#12", "headSha": HEAD1[:7], "state": "open"})
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], HEAD1[:7])
        res = self.answer(cid, "a")
        self.assertFalse(res["isError"], res)
        self.assertNotIn("subject moved", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "answered")
        self.assertEqual(len([x for x in self.log_lines() if x["id"] == cid]), 1)
        self.assertIn("re-checked: unchanged", self.answers_in("pr-acme-widget-12")[0])

    def test_short_pinned_head_still_refuses_a_real_move(self):
        cid = self.open_pr_call(subject={"ref": "acme/widget#12", "headSha": HEAD1[:7], "state": "open"})
        cards = json.loads(self.fleet("state", "--json").stdout)["open"]
        version = next(card["pickVersion"] for card in cards if card["id"] == cid)
        self.pr(HEAD2)
        p = self.fleet("pick", cid, "--version", version, "a")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("subject moved: head abc1234 -> def5678", p.stdout + p.stderr)
        self.assertEqual(self.rows()[cid]["status"], "open")

    def test_unreadable_subject_fails_closed(self):
        cid = self.open_pr_call()
        open(self.gh + ".fail", "w").close()
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"])
        self.assertIn("could not be re-read", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")

    def test_hold_and_refuse_still_go_through_when_the_pr_moved(self):
        cid = self.open_pr_call()
        self.pr(HEAD2)
        self.assertFalse(self.answer(cid, "b")["isError"])
        cid2 = self.open_pr_call()
        version = mesh.decision_version(mesh.get_decision(cid2))
        res = self.fleet("pick", cid2, "--version", version, "--refuse", "not now")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_ui_pick_is_refused_the_same_way(self):
        cid = self.open_pr_call()
        cards = json.loads(self.fleet("state", "--json").stdout)["open"]
        version = next(card["pickVersion"] for card in cards if card["id"] == cid)
        self.pr(HEAD2)
        p = self.fleet("pick", cid, "--version", version, "a")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("subject moved: head abc1234 -> def5678", p.stdout + p.stderr)
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertEqual(self.answers_in("pr-acme-widget-12"), [])

    def test_desk_check_before_a_pane_relay(self):
        cid = self.open_pr_call()
        self.run_ok([TD.DESK, "take", cid, "pr-acme-widget-12"])
        cmd = [TD.DESK, "check", cid, "a", "--version", mesh.decision_version(mesh.get_decision(cid))]
        self.assertIn("ok", self.run_ok(cmd).stdout)
        self.pr(HEAD2)
        p = self.sh(cmd)
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertIn("subject moved", p.stdout + p.stderr)

    def test_stale_call_without_subject_refuses_irreversible_pick_only(self):
        cid = self.open_pr_call(subject=False, hours=5)
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"])
        self.assertIn("STALE: asked 5h ago, not refreshed", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        ok = self.answer(cid, "b")
        self.assertFalse(ok["isError"], ok)
        self.assertIn("answered while STALE", self.answers_in("pr-acme-widget-12")[0])


class TestFreeText(TtlBase):
    """Own words and edits are gated like the post they stand for; a hold in words still goes through."""
    def test_own_words_on_a_moved_pr_are_refused(self):
        cid = self.open_pr_call()
        self.pr(HEAD2)
        for words, reason in (("yes post it", "subject moved"), ("go ahead", "has changed facts")):
            res = self.answer(cid, words)
            self.assertTrue(res["isError"], (words, res))
            self.assertIn(reason, self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")

    def _check_cli_pick_refused_on_moved_pr(self, flag):
        cid = self.open_pr_call()
        cards = json.loads(self.fleet("state", "--json").stdout)["open"]
        version = next(card["pickVersion"] for card in cards if card["id"] == cid)
        self.pr(HEAD2)
        p = self.fleet("pick", cid, "--version", version, flag, "post it, with the nit about naming")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("subject moved", p.stdout + p.stderr)
        self.assertEqual(self.answers_in("pr-acme-widget-12"), [])

    def test_cli_text_is_refused_on_a_moved_pr(self):
        self._check_cli_pick_refused_on_moved_pr("--text")

    def test_cli_edit_is_refused_on_a_moved_pr(self):
        self._check_cli_pick_refused_on_moved_pr("--edit")

    def test_a_bare_yes_on_a_stale_external_call_is_refused(self):
        cid = self.open_pr_call(subject=False, hours=5)
        res = self.answer(cid, "yes")
        self.assertTrue(res["isError"], res)
        self.assertIn("STALE", self.text(res))

    def test_a_hold_in_words_goes_through(self):
        cid = self.open_pr_call()
        self.pr(HEAD2)
        res = self.answer(cid, "hold off until I look")
        self.assertFalse(res["isError"], res)


# ------------------------------------------------------------------ refresh: who refreshes, and what it resets

class TestRefresh(TtlBase):
    def refresh(self, cid, who="pr-acme-widget-12", **kw):
        os.environ["FLEET_NAME"] = who
        try:
            return mesh.call_tool("decision_refresh", dict({"id": cid}, **kw))
        finally:
            os.environ.pop("FLEET_NAME", None)

    def test_asker_refresh_repins_and_restarts_the_clock(self):
        cid = self.open_pr_call(hours=5)
        self.pr(HEAD2)
        self.assertTrue(self.answer(cid, "a")["isError"])
        res = self.refresh(cid, note="re-reviewed def5678, still needs work")
        self.assertFalse(res["isError"], res)
        row = self.rows()[cid]
        self.assertEqual(row["subject"]["headSha"], HEAD2)
        self.assertTrue(row["refreshedAt"])
        info = stale.age_info(row)
        self.assertFalse(info["stale"])
        self.assertRegex(info["text"], r"^asked 5h ago, refreshed \d+s ago$")
        told = [m["text"] for m in self.inbox("DECISIONS") if m["text"].startswith("[refreshed %s" % cid)]
        self.assertEqual(len(told), 1)
        self.assertIn("subject acme/widget#12 @ def5678", told[0])
        self.assertFalse(self.answer(cid, "a")["isError"])

    def test_a_lane_without_the_tool_refreshes_from_the_shell(self):
        cid = self.open_pr_call(hours=5)
        self.pr(HEAD2)
        self.assertTrue(self.answer(cid, "a")["isError"])
        ask = [m["text"] for m in self.inbox("pr-acme-widget-12") if m["text"].startswith("[refresh %s]" % cid)][0]
        self.assertIn("fleet decisions refresh-call %s" % cid, ask)
        env = dict(self.env, FLEET_NAME="pr-acme-widget-12", FLEET_ROLE="worker")
        p = self.sh([TD.FLEET, "decisions", "refresh-call", cid, "--note", "re-reviewed def5678"], env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], HEAD2)
        self.assertFalse(self.answer(cid, "a")["isError"])
        other = self.sh([TD.FLEET, "decisions", "refresh-call", cid], env=dict(env, FLEET_NAME="lane-c"))
        self.assertNotEqual(other.returncode, 0)

    def test_only_the_asker_or_desk_refreshes(self):
        cid = self.open_pr_call()
        self.assertTrue(self.refresh(cid, who="lane-c")["isError"])

    def test_revise_sets_refreshed_at(self):
        cid = self.open_pr_call(subject=False, hours=5)
        os.environ["FLEET_NAME"] = "pr-acme-widget-12"
        try:
            res = mesh.call_tool("decision_revise", {"id": cid, "why": "PR got a new commit; draft updated",
                                                     "question": PRQ + " Draft updated for def5678."})
        finally:
            os.environ.pop("FLEET_NAME", None)
        self.assertFalse(res["isError"], res)
        row = self.rows()[cid]
        self.assertTrue(row.get("refreshedAt"))
        self.assertFalse(stale.age_info(row)["stale"])



# ------------------------------------------------------------------ 5. WATCH re-checks a pinned PR itself (#280)

class TestWatchRechecksPinnedPr(TtlBase):
    """Issue #280: a due call pinned to a PR is re-read by WATCH. Unchanged: refreshed, nothing to DECIDE, one WATCH
    log line. Moved or unreadable: the RECHECK line as before, naming what changed or that the check failed."""

    def setUp(self):
        super().setUp()
        self.W = _load("fleet_watch_t280", os.path.join(ROOT, "lib", "fleet_watch.py"))
        self.eng = self.W.Engine(self.state, {})

    def run_stale(self):
        result = {}
        self.eng._stale([], datetime.datetime.now(datetime.timezone.utc), result)
        return result

    def rechecks(self):
        return [ln for m in self.inbox("DECISIONS") for ln in m["text"].splitlines() if ln.startswith("RECHECK ")]

    def gh_calls(self):
        try:
            with open(self.gh + ".argv") as f:
                return f.read().count("headRefOid,state,reviewDecision,updatedAt")
        except OSError:
            return 0

    def watch_log(self):
        try:
            with open(os.path.join(self.state, "watch", "watch.log")) as f:
                return f.read()
        except OSError:
            return ""

    def open_pinned(self):
        cid = self.open_pr_call(hours=5)  # pinned at HEAD1 on open, then aged past its 2h TTL
        self.assertTrue(stale.age_info(self.rows()[cid])["stale"])
        return cid

    def test_unchanged_head_is_refreshed_without_a_recheck(self):
        cid = self.open_pinned()
        plain = self.open_pr_call(subject=False, hours=5)  # control: an unpinned due call still gets its RECHECK
        was = stale.due_at(self.rows()[cid])
        res = self.run_stale()
        lines = self.rechecks()
        self.assertEqual([ln.split()[1] for ln in lines], [plain], lines)
        self.assertTrue(lines[0].endswith(" passed"), lines[0])  # an unpinned line is unchanged byte for byte
        row = self.rows()[cid]
        self.assertGreater(stale.due_at(row), was)
        self.assertFalse(stale.age_info(row)["stale"])
        self.assertEqual(row["refreshedBy"], "WATCH")
        self.assertEqual(row["subject"]["headSha"], HEAD1)
        self.assertEqual(row["subject"]["pinnedAt"], row["refreshedAt"])
        self.assertIsNone(row.get("factsRefreshedAt"))
        self.assertEqual(res.get("recheckRefreshed"), 1, res)
        self.assertIn("recheck %s: subject acme/widget#12 unchanged" % cid, self.watch_log())

    def test_watch_pin_refresh_does_not_clear_claims_comments_or_reviews(self):
        for ref, kind, explicit in (
                ("acme/other#9", "pr.updated", True),
                ("acme/widget#12", "pr.comment", False),
                ("acme/widget#12", "pr.review.dismissed", False)):
            with self.subTest(kind=kind):
                cid = self.open_pr_call(hours=5, question="Check " + kind)
                if explicit:
                    self.set_row(cid, claims=[{"id": "c1", "text": "Related PR", "refs": [ref]}])
                now = stale.utcnow()
                event_at = stale.iso(now - datetime.timedelta(minutes=1))
                self.eng._stale([{"ref": ref, "eid": kind, "type": kind, "at": event_at}], now, {})
                self.assertNotIn("refreshedBy", self.rows()[cid])
                result = self.answer(cid, "a")
                self.assertTrue(result["isError"], result)
                self.assertIn("changed facts", self.text(result))
                self.assertEqual(self.rows()[cid]["status"], "open")

    def test_late_change_is_still_visible_after_a_watch_pin_refresh(self):
        cid = self.open_pinned()
        ref = "acme/other#9"
        self.set_row(cid, claims=[{"id": "c1", "text": "Related PR", "refs": [ref]}],
                     refreshedAt=iso_ago(4), refreshedBy="pr-acme-widget-12",
                     factsRefreshedAt=iso_ago(4))
        self.assertEqual(self.run_stale().get("recheckRefreshed"), 1)
        now = stale.utcnow()
        event = {"ref": ref, "eid": "delayed", "type": "pr.updated", "at": iso_ago(1)}
        self.eng._stale([event], now, {})
        self.assertIn("changed facts", self.text(self.answer(cid, "a")))
        self.assertEqual(self.rows()[cid]["status"], "open")
        for who, answerable in (("DECISIONS", False), ("pr-acme-widget-12", True)):
            with mock.patch.object(mesh, "acting_name", lambda: who):  # as in a process that lane started
                result = mesh.call_tool("decision_refresh", {"id": cid, "from": who})
            self.assertFalse(result["isError"], result)
            result = self.answer(cid, "a")
            self.assertEqual(not result["isError"], answerable, result)

    def test_asker_refresh_and_revise_clear_checked_claims(self):
        self.roster["WATCH"] = {"name": "WATCH", "cli": "claude", "mode": "watch", "pane": "%7"}
        self.write_roster()
        ref = "acme/other#9"
        for asker in ("WATCH", "lane-a", "DECISIONS"):
            for pinned in (False, True):
                for verb in ("refresh", "revise"):
                    with self.subTest(asker=asker, pinned=pinned, verb=verb):
                        question = "Review the related request"
                        cid = self.open_pr_call(subject=pinned, hours=1, question=question, **{"from": asker})
                        self.set_row(cid, claims=[{"id": "c1", "text": "Related PR", "refs": [ref]}])
                        now = stale.utcnow()
                        self.eng._stale([{"ref": ref, "eid": cid + "-change", "type": "pr.updated",
                                          "at": stale.iso(now - datetime.timedelta(minutes=1))}], now, {})
                        refused = self.answer(cid, "a")
                        self.assertTrue(refused["isError"], refused)
                        self.assertIn("changed facts", self.text(refused))
                        args = {"id": cid, "from": asker}
                        if verb == "revise":
                            args.update(question=question + " after checking the new commit.", why="Checked the new commit")
                        with mock.patch.object(mesh, "acting_name", lambda: asker):  # as in a process that lane started
                            checked = mesh.call_tool("decision_" + verb, args)
                        self.assertFalse(checked["isError"], checked)
                        row = self.rows()[cid]
                        self.assertFalse(stale.current_fact_changes(row))
                        self.assertEqual(row.get("factsRefreshedAt"), row["refreshedAt"])
                        answered = self.answer(cid, "a")
                        self.assertFalse(answered["isError"], answered)

    def test_reviewer_request_does_not_block_a_pinned_call(self):
        for claims in ([], [{"id": "c1", "text": "Pinned PR", "refs": ["acme/widget#12"]}]):
            with self.subTest(claims=claims):
                cid = self.open_pr_call(hours=1)
                self.set_row(cid, claims=claims)
                now = stale.utcnow()
                self.eng._stale([{"ref": "acme/widget#12", "eid": cid + "-reviewer-added",
                                  "type": "pr.review_requested", "at": stale.iso(now)}], now, {})
                result = self.answer(cid, "a")
                self.assertFalse(result["isError"], result)

    def test_new_head_sends_a_recheck_naming_the_change(self):
        cid = self.open_pinned()
        self.pr(HEAD2)
        self.run_stale()
        lines = self.rechecks()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r"^RECHECK %s from pr-acme-widget-12: recheckAfter \S+ passed; "
                                   r"moved: head abc1234 -> def5678$" % cid)
        self.assertNotIn("refreshedBy", self.rows()[cid])
        n = self.gh_calls()
        self.run_stale()  # already flagged for this due time: no second gh read, no second line
        self.assertEqual(self.gh_calls(), n)
        self.assertEqual(len(self.rechecks()), 1)
        os.environ["FLEET_NAME"] = "DECISIONS"  # DECIDE intake still parses the longer line and pings the asker
        try:
            dec = _load("fleet_decisions_t280", os.path.join(ROOT, "lib", "fleet_decisions.py"))
            out = dec.intake(lines[0])
        finally:
            os.environ.pop("FLEET_NAME", None)
        self.assertEqual([r["id"] for r in out.get("recheck", [])], [cid], out)
        pings = [m["text"] for m in self.inbox("pr-acme-widget-12") if "recheck time" in m["text"]]
        self.assertEqual(len(pings), 1, pings)
        self.assertIn("head abc1234 -> def5678", pings[0])

    def test_merged_pr_sends_a_recheck_naming_the_state(self):
        cid = self.open_pinned()
        self.pr(HEAD1, state="MERGED")
        self.run_stale()
        self.assertEqual(len(self.rechecks()), 1)
        self.assertIn("moved: state open -> merged", self.rechecks()[0])
        self.assertIn(cid, self.rechecks()[0])

    def test_gh_failure_still_sends_a_recheck(self):
        cid = self.open_pinned()
        open(self.gh + ".fail", "w").close()
        self.run_stale()
        lines = self.rechecks()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r"^RECHECK %s .* passed; subject check failed: .*HTTP 401" % cid)
        self.assertNotIn("refreshedBy", self.rows()[cid])


if __name__ == "__main__":
    unittest.main()
