"""Issue #655: `fleet decisions lc` groups calls by subject (PR, ticket, lane, else one `other` group for lone calls),
marks STALE and due-in-30m calls, and gives each group with two or more cheap calls a batch line that never includes a
call whose answer could post outside the fleet. `--json` carries the grouping fields per call and a `groups` list.

Runs through the real entry point on a temp FLEET_STATE (no live fleet). Run: python3 -m unittest test/test_calls_lc_grouped.py
"""
import datetime
import importlib.util
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base_lc_grouped", os.path.join(ROOT, "test", "test_decisions.py"))

PR = {"ref": "acme/widget#12", "headSha": "3f9c2a1d0e", "state": "open"}
TICKET = {"ref": "acme/gadget#40", "state": "open"}  # an issue subject (#313): no head


def iso_ago(hours):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def opt(letter, text, rec=False, irreversible=None):
    o = {"letter": letter, "text": text}
    if rec:
        o["rec"] = True
    if irreversible is not None:
        o["irreversible"] = irreversible
    return o


def rows():
    return [
        # PR group (pr:acme/widget#12): a stale one, two cheap ones, one posting, one due soon, one with an unchecked
        # claim. The second asker joined one call.
        {"id": "Q987", "at": iso_ago(31), "from": "widget-pr12", "status": "open", "subject": PR,
         "question": "Keep the old config key as an alias for one release?",
         "options": [opt("a", "keep the alias", True, False), opt("b", "drop it now", irreversible=False)]},
        {"id": "Q1490", "at": iso_ago(1), "from": "widget-pr12", "status": "open", "subject": PR, "ttl": "3h",
         "question": "Rebuild the widget fixtures now or after the lint fix?",
         "options": [opt("a", "rebuild now", True, False), opt("b", "after the lint fix", irreversible=False)]},
        {"id": "Q1491", "at": iso_ago(1), "from": "widget-pr12", "status": "open", "subject": PR, "ttl": "80m",
         "question": "Accept the reviewer's 250ms floor on retry backoff?",
         "options": [opt("a", "accept it in a thread answer", True, True), opt("b", "hold", irreversible=False)]},
        {"id": "Q1493", "at": iso_ago(1), "from": "widget-pr12", "askers": ["widget-tests"], "status": "open",
         "subject": PR, "question": "Drop the flaky snapshot test, or quarantine it behind a skip marker?",
         "options": [opt("a", "drop it", irreversible=False), opt("b", "quarantine it", True, False)]},
        # option a has no flag on a pinned subject: the pick path counts it as posting
        {"id": "Q1495", "at": iso_ago(1), "from": "widget-pr12", "status": "open", "subject": PR,
         "question": "Approve widget#12 at head 3f9c2a1 after the rerun went green?",
         "options": [opt("a", "approve", True), opt("b", "hold", irreversible=False)]},
        {"id": "Q1496", "at": iso_ago(0.9), "from": "widget-tests", "status": "open", "subject": PR,
         "question": "Raise the widget test timeout from 30s to 60s for the slow runner?",
         "claims": [{"id": "c1", "text": "the slow runner takes 41s"}],
         "options": [opt("a", "raise it", True, False), opt("b", "leave it", irreversible=False)]},
        # lane group (lane:docs-sweep): no subject; one stale, two cheap with rec a, one posting
        {"id": "Q992", "at": iso_ago(26), "from": "docs-sweep", "status": "open",
         "question": "Keep the archived v1 docs online, or take them down?",
         "options": [opt("a", "keep them"), opt("b", "take them down", True, False)]},
        {"id": "Q1500", "at": iso_ago(0.5), "from": "docs-sweep", "status": "open",
         "question": "Rename the quick start page to getting started?",
         "options": [opt("a", "rename it", True), opt("b", "keep the old name")]},
        {"id": "Q1501", "at": iso_ago(0.45), "from": "docs-sweep", "status": "open",
         "question": "Remove 14 orphan images from the assets folder?",
         "options": [opt("a", "remove them from the live site", True, True), opt("b", "keep them")]},
        {"id": "Q1505", "at": iso_ago(0.44), "from": "docs-sweep", "status": "open",
         "question": "Add a check for broken internal links to the docs build?",
         "options": [opt("a", "add the check", True), opt("b", "skip it")]},
        # ticket group (ticket:acme/gadget#40): an issue subject, one stale cheap-looking call and one with no rec
        {"id": "Q1488", "at": iso_ago(3), "from": "gadget-fix", "status": "open", "subject": TICKET,
         "question": "Which failing CI job should I chase first on gadget#40?",
         "options": [opt("a", "the unit job", True, False), opt("b", "the lint job", irreversible=False)]},
        {"id": "Q1498", "at": iso_ago(0.75), "from": "gadget-fix", "status": "open", "subject": TICKET,
         "question": "Add a retry around the upload call, or fix the server's 502 first?",
         "options": [opt("a", "add a retry", irreversible=False), opt("b", "fix the 502", irreversible=False)]},
        # lone calls: one lane each, so they fold into `other`
        {"id": "Q1502", "at": iso_ago(0.33), "from": "api-retry", "status": "open",
         "question": "Client retry policy: exponential backoff with jitter, or a fixed 5s delay?",
         "options": [opt("a", "backoff with jitter", True), opt("b", "fixed 5s")]},
        {"id": "Q1503", "at": iso_ago(0.2), "from": "build-cache", "status": "open", "urgent": True,
         "question": "The build cache token expired mid-run; retry with the cached refresh token?",
         "options": [opt("a", "retry with it", True), opt("b", "wait")]},
        {"id": "Q1504", "at": iso_ago(0.1), "from": "report-lane", "status": "open",
         "question": "What name do you want for the new nightly report lane?"},
        {"id": "Q980", "at": iso_ago(40), "from": "docs-sweep", "status": "answered", "answer": "a",
         "question": "Closed calls stay out?", "options": [opt("a", "yes")]},
    ]


class TestLcGrouped(TD.Base):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in rows():
                f.write(json.dumps(r) + "\n")

    def run_cmd(self, *args):
        p = self.fleet("lc", *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def json(self):
        return json.loads(self.run_cmd("--json"))

    def groups(self):
        return {g["id"]: g for g in self.json()["groups"]}

    def text_groups(self, width="120"):
        """{header line: [call lines and batch line]} of the plain output."""
        out, cur = {}, None
        for ln in self.run_cmd("--width", width).splitlines():
            if re.match(r"^g\d+  ", ln):
                cur = ln
                out[cur] = []
            elif cur and ln.startswith("  "):
                out[cur].append(ln)
            else:
                cur = None
        return out

    def test_group_ids_by_pr_ticket_lane_and_solo(self):
        by = {c["id"]: c for c in self.json()["calls"]}
        self.assertEqual(by["Q1490"]["group"], "pr:acme/widget#12")
        self.assertEqual(by["Q1490"]["groupTitle"], "acme/widget#12")
        self.assertEqual(by["Q1488"]["group"], "ticket:acme/gadget#40")
        self.assertEqual(by["Q1500"]["group"], "lane:docs-sweep")
        self.assertEqual(by["Q1500"]["groupTitle"], "lane docs-sweep")
        self.assertEqual(by["Q1502"]["group"], "lane:api-retry")

    def test_groups_ordered_by_oldest_call_and_lone_calls_fold_into_other(self):
        groups = self.json()["groups"]
        self.assertEqual([g["id"] for g in groups],
                         ["pr:acme/widget#12", "lane:docs-sweep", "ticket:acme/gadget#40", "other"])
        self.assertEqual([c["id"] for c in groups[0]["calls"]], ["Q987", "Q1490", "Q1491", "Q1493", "Q1495", "Q1496"])
        self.assertEqual([c["id"] for c in groups[3]["calls"]], ["Q1502", "Q1503", "Q1504"])
        self.assertEqual(groups[0]["askers"], ["widget-pr12", "widget-tests"])
        self.assertEqual(groups[3]["askers"], ["api-retry", "build-cache", "report-lane"])

    def test_calls_stay_flat_in_ll_order(self):
        ll = [c["id"] for c in json.loads(self.fleet("ll", "--json").stdout)["calls"]]
        d = self.json()
        self.assertEqual([c["id"] for c in d["calls"]], ll)
        self.assertNotIn("Q980", ll)
        self.assertEqual(sorted(c["id"] for g in d["groups"] for c in g["calls"]), sorted(ll))

    def test_per_call_fields(self):
        by = {c["id"]: c for c in self.json()["calls"]}
        c = by["Q1493"]
        for key in ("asker", "askers", "options", "pickVersion", "group", "groupTitle", "cheap", "dueAt", "stale",
                    "posts", "unchecked", "urgent", "dueSoon"):
            self.assertIn(key, c)
        self.assertEqual(c["asker"], "widget-pr12")
        self.assertEqual(c["askers"], ["widget-pr12", "widget-tests"])
        self.assertEqual([o["letter"] for o in c["options"]], ["a", "b"])
        self.assertEqual(c["options"][1], {"letter": "b", "text": "quarantine it", "downside": None})
        ll = {e["id"]: e for e in json.loads(self.fleet("ll", "--json").stdout)["calls"]}
        self.assertEqual(c["pickVersion"], ll["Q1493"]["pickVersion"])
        self.assertTrue(c["dueAt"])
        self.assertEqual(by["Q1496"]["unchecked"], 1)
        self.assertTrue(by["Q1503"]["urgent"])

    def test_posting_call_never_in_a_batch(self):
        by = {c["id"]: c for c in self.json()["calls"]}
        self.assertTrue(by["Q1495"]["posts"], "approve on a pinned subject posts by the pick path's test")
        self.assertTrue(by["Q1491"]["posts"])
        self.assertTrue(by["Q1501"]["posts"])
        self.assertFalse(by["Q1490"]["posts"])
        g = self.groups()
        self.assertEqual(g["pr:acme/widget#12"]["batch"], "g1r")
        self.assertEqual(g["pr:acme/widget#12"]["batchExpands"], "1490a 1493b")
        self.assertEqual(g["lane:docs-sweep"]["batch"], "g2a")
        self.assertEqual(g["lane:docs-sweep"]["batchExpands"], "1500a 1505a")
        for grp in g.values():
            for token in (grp["batchExpands"] or "").split():
                self.assertFalse(by["Q" + token[:-1]]["posts"], token)

    def test_cheap_excludes_stale_unchecked_urgent_and_no_rec(self):
        by = {c["id"]: c for c in self.json()["calls"]}
        self.assertEqual(sorted(k for k, c in by.items() if c["cheap"]), ["Q1490", "Q1493", "Q1500", "Q1502", "Q1505"])
        self.assertFalse(by["Q987"]["cheap"])  # stale
        self.assertFalse(by["Q1488"]["cheap"])  # stale
        self.assertFalse(by["Q1496"]["cheap"])  # unchecked claim
        self.assertFalse(by["Q1503"]["cheap"])  # urgent
        self.assertFalse(by["Q1498"]["cheap"])  # no rec
        g = self.groups()
        self.assertIsNone(g["ticket:acme/gadget#40"]["batch"], "no cheap call, no batch")
        self.assertIsNone(g["other"]["batch"], "one cheap call, no batch")

    def test_stale_and_due_markers(self):
        by = {c["id"]: c for c in self.json()["calls"]}
        self.assertTrue(by["Q987"]["stale"])
        self.assertTrue(by["Q992"]["stale"])
        self.assertTrue(by["Q1491"]["dueSoon"], "due in about 20m")
        self.assertFalse(by["Q1490"]["dueSoon"], "due in about 2h")
        self.assertFalse(by["Q987"]["dueSoon"], "stale, not due")
        lines = {m.group(1): ln for ln in self.run_cmd("--width", "120").splitlines()
                 for m in [re.match(r"^\s+(Q\d+) ", ln)] if m}
        self.assertRegex(lines["Q987"], r"^\s+Q987\s+OPEN SINCE \d\d-\d\d\s+31h STALE ")
        self.assertRegex(lines["Q1491"], r"^\s+Q1491\s+OPEN SINCE \d\d-\d\d\s+1h due (19|20)m ")
        self.assertNotIn("due", lines["Q1490"].split("Rebuild")[0])
        self.assertNotIn("STALE", lines["Q1490"])

    def test_plain_layout_headers_rows_and_batch_lines(self):
        tg = self.text_groups()
        heads = list(tg)
        self.assertEqual(len(heads), 4, tg)
        self.assertEqual(heads[0], "g1  acme/widget#12  6 calls  1 STALE  by widget-pr12, widget-tests")
        self.assertEqual(heads[1], "g2  lane docs-sweep  4 calls  1 STALE  by docs-sweep")
        self.assertTrue(heads[2].startswith("g3  acme/gadget#40  2 calls  1 STALE"), heads[2])
        self.assertTrue(heads[3].startswith("g4  other  3 calls  by api-retry"), heads[3])
        self.assertEqual(tg[heads[0]][-1], "  batch 2 cheap: g1r = 1490a 1493b")
        self.assertEqual(tg[heads[1]][-1], "  batch 2 cheap: g2a = 1500a 1505a")
        self.assertFalse(any("batch" in ln for ln in tg[heads[2]] + tg[heads[3]]))
        rows_ = {m.group(1): ln for h in heads for ln in tg[h] for m in [re.match(r"^\s+(Q\d+) ", ln)] if m}
        self.assertTrue(rows_["Q1495"].endswith("posts [a]"), rows_["Q1495"])
        self.assertTrue(rows_["Q1490"].endswith("[a]") and "posts" not in rows_["Q1490"], rows_["Q1490"])
        self.assertTrue(rows_["Q1496"].endswith("1 unchecked [a]"), rows_["Q1496"])
        self.assertTrue(rows_["Q1503"].endswith("URGENT [a]"), rows_["Q1503"])
        self.assertTrue(rows_["Q1498"].endswith("[--]"), rows_["Q1498"])
        self.assertTrue(rows_["Q1504"].endswith("[??]"), rows_["Q1504"])
        out = self.run_cmd("--width", "120")
        self.assertIn("15 open calls, 4 groups, oldest first; 3 STALE.", out)

    def test_width_is_honored(self):
        for width in (60, 80, 120):
            out = self.run_cmd("--width", str(width))
            self.assertEqual([ln for ln in out.splitlines() if len(ln) > width], [], out)
            self.assertEqual(len(re.findall(r"(?m)^\s+Q\d+ ", out)), 15, out)
            self.assertRegex(out, r"(?m)^\s+Q1495 .*\[a\]$")


if __name__ == "__main__":
    unittest.main()
