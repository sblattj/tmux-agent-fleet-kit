"""Issue #141: `fleet decisions ll` (and `--json`) prints every open call, oldest first: id, age (with the #140 TTL,
last refresh and STALE flag), asker, question, options with the asker's letters and `(rec)` where it sits, the rec (or
`no rec`), and each option's tradeoff. Issue #283: one block per call that fits the width (no column grid, so a "|" in
the text cannot break it), the full question, each downside under its own option, no filler when there is none.

Runs on a temp FLEET_STATE (no live fleet). Run: python3 -m unittest test/test_calls_ll.py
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


TD = _load("test_decisions_base_ll", os.path.join(ROOT, "test", "test_decisions.py"))


def block(out, cid):
    lines = out.splitlines()
    start = [i for i, ln in enumerate(lines) if ln.startswith(cid + " ")][0]
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].strip()), len(lines))
    return lines[start:end]


OPT = re.compile(r"^  ([a-z]): (.*)$")
DOWN = re.compile(r"^ +downside: (.*)$")


def options(blk):
    """{letter: [option text, downside text]} from a block: an option line is `  x: text`, its wrapped text lines are
    indented deeper, its downside starts at an indented `downside:` line and runs to the next option line."""
    out, cur, part = {}, None, 0
    for ln in blk[1:]:
        m = OPT.match(ln)
        if m:
            cur, part = m.group(1), 0
            out[cur] = [m.group(2).strip(), ""]
            continue
        if cur is None:
            continue
        d = DOWN.match(ln)
        if d:
            part = 1
            out[cur][1] = d.group(1).strip()
        elif ln.startswith("     "):
            out[cur][part] = (out[cur][part] + " " + ln.strip()).strip()
    return out


def iso_ago(hours):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def rows():
    return [
        # oldest: a PR post call, 5h old, so past its 2h external TTL
        {"id": "Q364", "at": iso_ago(5), "from": "pr-acme-widget-12", "status": "open",
         "question": "Post the needs-work review on acme/widget#12 (draft attached)?",
         "options": [{"letter": "a", "text": "post needs work", "rec": True,
                      "downside": "the author waits on another round"},
                     {"letter": "b", "text": "hold: do not post", "downside": "the PR sits unreviewed"}]},
        # the rec sits mid-list; option c has no downside
        {"id": "Q365", "at": iso_ago(3), "from": "lane-a", "status": "open",
         "question": "Which colour for the working dot in the widget panel header?",
         "options": [{"letter": "a", "text": "green", "downside": "clashes with the ok badge"},
                     {"letter": "b", "text": "mint", "rec": True, "downside": "low contrast on light themes"},
                     {"letter": "c", "text": "blue"}]},
        # no rec at all
        {"id": "Q367", "at": iso_ago(1), "from": "lane-b", "status": "open",
         "question": "Retry the flaky migration test once, or quarantine it?",
         "options": [{"letter": "a", "text": "retry once", "downside": "may flake again"},
                     {"letter": "b", "text": "quarantine it", "downside": "hides a real failure"}]},
        # closed calls stay out
        {"id": "Q360", "at": iso_ago(9), "from": "lane-c", "status": "answered", "answer": "a",
         "question": "Rename the widget lane?", "options": [{"letter": "a", "text": "yes"}]},
        {"id": "Q361", "at": iso_ago(8), "from": "lane-c", "status": "answered-elsewhere",
         "question": "Drop the old dashboard?", "options": [{"letter": "a", "text": "drop it"}]},
    ]


class TestLl(TD.Base):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in rows():
                f.write(json.dumps(r) + "\n")

    def ll(self, *args):
        p = self.fleet("ll", *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def block(self, out, cid):
        """The lines of one call's block: from the header line starting with its id to the blank line after it."""
        return block(out, cid)

    def header(self, out, cid):
        return self.block(out, cid)[0]

    def options(self, out, cid):
        """{letter: (option text, downside text)} of a call's block, wrapped lines joined with spaces."""
        return options(self.block(out, cid))

    def test_three_open_calls_three_rows_oldest_first(self):
        out = self.ll("--width", "80")
        ids = [m.group(1) for m in re.finditer(r"^(Q\d+) ", out, re.M)]
        self.assertEqual(ids, ["Q364", "Q365", "Q367"])

    def test_answered_and_closed_calls_are_left_out(self):
        out = self.ll("--width", "80")
        self.assertNotIn("Q360", out)
        self.assertNotIn("Q361", out)

    def test_letters_and_rec_position_are_kept(self):
        out = self.ll("--width", "120")
        opts = self.options(out, "Q365")
        self.assertEqual(list(opts), ["a", "b", "c"])
        self.assertEqual([opts[k][0] for k in "abc"], ["green", "mint (rec)", "blue"])
        self.assertIn("  rec b  ", self.header(out, "Q365"))
        self.assertIn("  no rec  ", self.header(out, "Q367"))
        self.assertNotIn("(rec)", " ".join(self.block(out, "Q367")))

    def test_every_option_carries_its_tradeoff(self):
        out = self.ll("--width", "120")
        opts = self.options(out, "Q365")
        self.assertEqual(opts["a"][1], "clashes with the ok badge")
        self.assertEqual(opts["b"][1], "low contrast on light themes")
        self.assertEqual(opts["c"][1], "", "no downside given: no line, no filler")
        self.assertNotIn("not given", out)

    def test_age_ttl_refresh_and_stale_flag(self):
        out = self.ll("--width", "80")
        age = self.header(out, "Q364")
        self.assertIn("5h", age)
        self.assertIn("STALE", age)
        self.assertIn("ttl 2h", age)
        self.assertIn("not refreshed", age)
        self.assertNotIn("STALE", self.header(out, "Q367"))

    def test_fits_80_columns(self):
        out = self.ll("--width", "80")
        long = [ln for ln in out.splitlines() if len(ln) > 80]
        self.assertEqual(long, [], "\n".join(long))

    def test_width_defaults_to_columns(self):
        p = self.fleet("ll", env={"COLUMNS": "72"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in p.stdout.splitlines() if len(ln) > 72], [])

    def test_json(self):
        d = json.loads(self.ll("--json"))
        self.assertEqual([c["id"] for c in d["calls"]], ["Q364", "Q365", "Q367"])
        q364, q365, q367 = d["calls"]
        self.assertTrue(q364["stale"])
        self.assertEqual(q364["ttl"], "2h")
        self.assertIsNone(q364["refreshedAt"])
        self.assertIn("STALE: asked 5h ago", q364["ageText"])
        self.assertEqual(q365["rec"], "b")
        self.assertIsNone(q367["rec"])
        self.assertEqual([(o["letter"], o["rec"]) for o in q365["options"]], [("a", False), ("b", True), ("c", False)])
        self.assertIsNone(q365["options"][2]["tradeoff"])
        self.assertEqual(q365["options"][0]["tradeoff"], "clashes with the ok badge")

    def test_rec_written_in_the_option_text_counts(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write(json.dumps({"id": "Q368", "at": iso_ago(0.5), "from": "lane-d", "status": "open",
                                "question": "Bump the widget pin?",
                                "options": ["Keep the pin", "Bump it now (Recommended: the fix is in)"]}) + "\n")
        d = {c["id"]: c for c in json.loads(self.ll("--json"))["calls"]}
        self.assertEqual(d["Q368"]["rec"], "b")
        self.assertIn("  rec b  ", self.header(self.ll("--width", "120"), "Q368"))

    def test_a_call_the_desk_already_closed_is_left_out(self):
        with open(self.goal) as f:
            g = json.load(f)
        key = "openCalls" if "openCalls" in g else "openForHuman"
        g[key].append({"id": "Q365", "status": "answered", "answer": "365b", "from": "lane-a"})
        with open(self.goal, "w") as f:
            json.dump(g, f)
        out = self.ll("--width", "80")
        self.assertNotRegex(out, r"(?m)^Q365 ")
        self.assertIn("already closed on the desk", out)
        self.assertIn("Q365", out.splitlines()[-1] + out.splitlines()[-2])
        d = json.loads(self.ll("--json"))
        self.assertEqual([c["id"] for c in d["calls"]], ["Q364", "Q367"])
        self.assertEqual(d["closedOnDesk"], ["Q365"])

    def test_no_open_calls(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps(rows()[3]) + "\n")
        self.assertIn("No open calls.", self.ll())
        self.assertEqual(json.loads(self.ll("--json"))["calls"], [])

    def test_a_lane_can_read_it(self):
        p = self.fleet("ll", env={"FLEET_ROLE": "worker", "FLEET_NAME": "lane-a"})
        self.assertEqual(p.returncode, 0, p.stderr)


# issue #283: made-up calls that broke the old 7-column table in a narrow pane
ASKER = "widget-release-oidc-cutover-for-the-dot-lane"  # 44 chars: cannot share a 60-col header line with the rest
LONG_Q = ("The widget package still publishes from a laptop token. Should the release workflow switch to trusted "
          "publishing over OIDC now, which means the next tag runs the hosted publish job and the old token is revoked "
          "the same day, or keep the token for one more release while the docs catch up? Pick one so the release "
          "lane can finish its checklist.")


def narrow_rows():
    return [
        {"id": "Q901", "at": iso_ago(5), "from": ASKER, "source": "probe", "status": "open", "question": LONG_Q,
         "options": [{"letter": "a", "text": "switch now and revoke the token", "rec": True,
                      "downside": "one failed tag run if the trust config has a typo in the workflow name"},
                     {"letter": "b", "text": "keep the token | one more release",
                      "downside": "a long-lived token stays on the laptop for another week | maybe two"},
                     {"letter": "c", "text": "ask each time |"}]},
        {"id": "Q902", "at": iso_ago(1), "from": "lane-b", "status": "open",
         "question": "Pick the colour for the working dot? (a, rec) mint keeps it | (b) green (c) blue"},
    ]


class TestLlNarrow(TD.Base):
    """Rendered through the real entry point (`fleet decisions ll`) with $COLUMNS, on a temp FLEET_STATE."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in narrow_rows():
                f.write(json.dumps(r) + "\n")

    def at(self, cols):
        p = self.fleet("ll", env={"COLUMNS": str(cols)})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def test_no_line_exceeds_the_width(self):
        for cols in (60, 160):
            out = self.at(cols)
            self.assertEqual([ln for ln in out.splitlines() if len(ln) > cols], [], out)

    def test_question_is_complete(self):
        for cols in (60, 160):
            out = self.at(cols)
            text = "".join("".join(block(out, "Q901")).split())
            self.assertIn("".join(LONG_Q.split()), text, out)
            self.assertNotIn("...", out)

    def test_each_tradeoff_sits_under_its_option(self):
        for cols in (60, 160):
            out = self.at(cols)
            opts = options(block(out, "Q901"))
            self.assertEqual(list(opts), ["a", "b", "c"], out)
            self.assertEqual(opts["a"][0], "switch now and revoke the token (rec)")
            self.assertEqual(opts["a"][1], "one failed tag run if the trust config has a typo in the workflow name")
            self.assertEqual(opts["b"][0], "keep the token | one more release")
            self.assertEqual(opts["b"][1], "a long-lived token stays on the laptop for another week | maybe two")
            self.assertEqual(opts["c"], ["ask each time", ""], out)
            self.assertNotIn("not given", out)
            inline = options(block(out, "Q902"))
            self.assertEqual([inline[k][0] for k in "abc"], ["mint keeps it (rec)", "green", "blue"], out)

    def test_asker_name_is_never_split(self):
        for cols in (60, 160):
            out = self.at(cols)
            self.assertTrue(any(re.search(r"(^|\s)by %s(\s|$)" % re.escape(ASKER), ln) for ln in block(out, "Q901")),
                            out)
            self.assertIn("from probe", " ".join(block(out, "Q901")))

    def test_no_pipe_separators(self):
        out = self.at(60)
        self.assertEqual([ln for ln in out.splitlines() if " | " in ln and "token | " not in ln
                          and "week | " not in ln], [], out)


def lc_rows():
    """Issue #612 fixture: a stale call, a joined call, a call with no rec, a long question, a closed call."""
    return [
        {"id": "Q364", "at": iso_ago(5), "from": "pr-acme-widget-12", "status": "open",
         "question": "Post the needs-work review on acme/widget#12 (draft attached)?",
         "options": [{"letter": "a", "text": "post needs work", "rec": True,
                      "downside": "the author waits on another round"},
                     {"letter": "b", "text": "hold: do not post"}]},
        {"id": "Q365", "at": iso_ago(3), "from": "lane-a", "askers": ["lane-e"], "status": "open",
         "question": "Which colour for the working dot in the widget panel header?",
         "options": [{"letter": "a", "text": "green"},
                     {"letter": "b", "text": "mint,\n  the calm one |", "rec": True},
                     {"letter": "c", "text": "blue"}]},
        {"id": "Q367", "at": iso_ago(1), "from": "lane-b", "status": "open",
         "question": "Retry the flaky migration test once, or quarantine it?",
         "options": [{"letter": "a", "text": "retry once"}, {"letter": "b", "text": "quarantine it"}]},
        {"id": "Q901", "at": iso_ago(0.5), "from": ASKER, "status": "open", "question": LONG_Q,
         "options": [{"letter": "a", "text": "switch now and revoke the token after the next tag runs clean",
                      "rec": True}, {"letter": "b", "text": "keep the token"}]},
        {"id": "Q360", "at": iso_ago(9), "from": "lane-c", "status": "answered", "answer": "a",
         "question": "Rename the widget lane?", "options": [{"letter": "a", "text": "yes"}]},
    ]


class TestLc(TD.Base):
    """Issue #612: `fleet decisions lc`, the ll calls one line each, through the real entry point."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in lc_rows():
                f.write(json.dumps(r) + "\n")

    def run_cmd(self, cmd, *args, env=None):
        p = self.fleet(cmd, *args, env=env) if env else self.fleet(cmd, *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def lines(self, out):
        return {m.group(1): ln for ln in out.splitlines() for m in [re.match(r"^\s*(Q\d+) ", ln)] if m}

    def test_lc_and_ll_list_the_same_ids_in_the_same_order(self):
        for width in ("60", "120"):
            ll_ids = re.findall(r"(?m)^(Q\d+) ", self.run_cmd("ll", "--width", width))
            # every fixture call is alone on its lane, so #655's grouping keeps them all in `other`, in ll order
            lc_ids = re.findall(r"(?m)^\s+(Q\d+) ", self.run_cmd("lc", "--width", width))
            self.assertEqual(lc_ids, ll_ids)
            self.assertEqual(lc_ids, ["Q364", "Q365", "Q367", "Q901"])
        ll_json = [c["id"] for c in json.loads(self.run_cmd("ll", "--json"))["calls"]]
        self.assertEqual([c["id"] for c in json.loads(self.run_cmd("lc", "--json"))["calls"]], ll_json)

    def test_one_line_per_call(self):
        out = self.run_cmd("lc", "--width", "100")
        calls = [ln for ln in out.splitlines() if re.match(r"^\s+Q\d+ ", ln)]
        self.assertEqual(len(calls), 4, out)
        self.assertEqual(len([ln for ln in out.splitlines() if re.match(r"^g\d+  ", ln)]), 1, out)
        self.assertIn("4 open calls, 1 group, oldest first; 1 STALE.", " ".join(out.split()))

    def test_stale_call_shows_age_and_stale(self):
        got = self.lines(self.run_cmd("lc", "--width", "100"))
        self.assertRegex(got["Q364"], r"^\s+Q364\s+OPEN SINCE \d\d-\d\d\s+5h STALE ")
        self.assertNotIn("STALE", got["Q367"])
        self.assertRegex(got["Q367"], r"^\s+Q367\s+OPEN SINCE \d\d-\d\d\s+1h ")

    def test_rec_letter_and_text_or_no_rec(self):
        got = self.lines(self.run_cmd("lc", "--width", "120"))
        # issue #655: the rec is a letter in brackets ([--] for options with no rec); its text is in --json
        self.assertTrue(got["Q364"].endswith("posts [a]"), got["Q364"])
        self.assertTrue(got["Q365"].endswith(" [b]"), got["Q365"])
        self.assertTrue(got["Q367"].endswith(" [--]"), got["Q367"])
        self.assertIn("Retry the flaky migration test once, or quarantine it?", got["Q367"])

    def test_joined_call_is_one_line(self):
        out = self.run_cmd("lc", "--width", "100")
        self.assertEqual(len(re.findall(r"(?m)^\s+Q365 ", out)), 1, out)

    def test_width_is_honored_and_key_parts_survive(self):
        for width in (40, 60, 80, 160):
            out = self.run_cmd("lc", "--width", str(width))
            self.assertEqual([ln for ln in out.splitlines() if len(ln) > width], [], out)
            got = self.lines(out)
            self.assertTrue(got["Q901"].endswith("[a]"), got["Q901"])
            self.assertTrue(got["Q367"].endswith("[--]"), got["Q367"])
            self.assertIn("STALE", got["Q364"])
        narrow = self.lines(self.run_cmd("lc", "--width", "60"))["Q901"]
        self.assertIn("…", narrow)
        self.assertRegex(narrow, r"^  Q901  30m +The widget package")

    def test_width_defaults_to_columns(self):
        out = self.run_cmd("lc", env={"COLUMNS": "72"})
        self.assertEqual([ln for ln in out.splitlines() if len(ln) > 72], [], out)
        self.assertIn("Q901", out)

    def test_json_shape(self):
        d = json.loads(self.run_cmd("lc", "--json"))
        self.assertEqual(sorted(d), ["calls", "closedOnDesk", "groups"])
        self.assertEqual(d["closedOnDesk"], [])
        for c in d["calls"]:  # issue #655 added the grouping fields, #947 recImpact and recPosts
            self.assertEqual(sorted(c), ["age", "asker", "askers", "callLabel", "cheap", "dueAt", "dueIn", "dueSoon", "group",
                                         "groupTitle", "id", "joinedWith", "options", "pickVersion", "posts",
                                         "question", "rec", "recImpact", "recPosts", "recText", "stale", "summary",
                                         "topic", "topicFrom", "unchecked", "urgent"])
        by = {c["id"]: c for c in d["calls"]}
        self.assertEqual({k: by["Q364"][k] for k in ("id", "age", "stale", "rec", "recText", "question")},
                         {"id": "Q364", "age": "5h", "stale": True, "rec": "a", "recText": "post needs work",
                          "question": "Post the needs-work review on acme/widget#12 (draft attached)?"})
        self.assertIsNone(by["Q367"]["rec"])
        self.assertIsNone(by["Q367"]["recText"])
        self.assertEqual(by["Q901"]["question"], " ".join(LONG_Q.split()), "json keeps the full question")

    def test_a_call_the_desk_already_closed_is_left_out(self):
        with open(self.goal) as f:
            g = json.load(f)
        key = "openCalls" if "openCalls" in g else "openForHuman"
        g[key].append({"id": "Q365", "status": "answered", "answer": "365b", "from": "lane-a"})
        with open(self.goal, "w") as f:
            json.dump(g, f)
        out = self.run_cmd("lc", "--width", "80")
        self.assertNotRegex(out, r"(?m)^\s+Q365 ")
        self.assertIn("already closed on the desk", out)
        self.assertEqual(json.loads(self.run_cmd("lc", "--json"))["closedOnDesk"], ["Q365"])

    def test_no_open_calls(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps(lc_rows()[4]) + "\n")
        self.assertIn("No open calls.", self.run_cmd("lc"))
        self.assertEqual(json.loads(self.run_cmd("lc", "--json"))["calls"], [])

    def test_a_lane_can_read_it(self):
        self.run_cmd("lc", env={"FLEET_ROLE": "worker", "FLEET_NAME": "lane-a"})

    def test_bad_flag_prints_usage(self):
        p = self.fleet("lc", "--wide")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("usage: lc [--json] [--width N]", p.stdout + p.stderr)


def lr_rows():
    """Issue #758 fixture: lc's calls plus a PR call whose rec the PR action policy moved (#552), a call written with
    "(Recommended)" in its option text, a call with no options, and a call whose rec text is long."""
    return lc_rows() + [
        {"id": "Q910", "at": iso_ago(0.4), "from": "pr-acme-widget-14", "status": "open",
         "question": "Review acme/widget#14 (draft attached)?",
         "options": [{"letter": "a", "text": "approve", "rec": False, "action": "approve"},
                     {"letter": "b", "text": "comment only", "rec": True, "action": "comment"}],
         "policy": {"row": "draft-default", "action": "comment", "letter": "b", "rule": "draft=true -> comment",
                    "askerRec": "a"}},
        {"id": "Q911", "at": iso_ago(0.3), "from": "lane-f", "status": "open",
         "question": "Which log level for the poller?",
         "options": [{"letter": "a", "text": "debug"}, {"letter": "b", "text": "info (Recommended: quiet enough)"}]},
        {"id": "Q912", "at": iso_ago(0.2), "from": "lane-g", "status": "open",
         "question": "What should the new lane be called?"},
        {"id": "Q913", "at": iso_ago(0.1), "from": "lane-h", "status": "open",
         "question": "Ship the rename?",
         "options": [{"letter": "a", "rec": True, "text": "ship the rename now and keep an alias for one release so "
                      "old scripts keep working while their owners move over to the new name"},
                     {"letter": "b", "text": "wait"}]},
    ]


class TestLr(TD.Base):
    """Issue #758: `fleet decisions lr`, every open call one line each with its rec letter and the rec's own text, plus
    the desk side's rec where it differs, through the real entry point."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in lr_rows():
                f.write(json.dumps(r) + "\n")

    def run_cmd(self, cmd, *args, env=None):
        p = self.fleet(cmd, *args, env=env) if env else self.fleet(cmd, *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def lines(self, out):
        return {m.group(1): ln for ln in out.splitlines() for m in [re.match(r"^(Q\d+) ", ln)] if m}

    def test_lr_lists_the_ll_ids_in_ll_order_one_line_each(self):
        for width in ("60", "120"):
            ll_ids = re.findall(r"(?m)^(Q\d+) ", self.run_cmd("ll", "--width", width))
            out = self.run_cmd("lr", "--width", width)
            self.assertEqual(re.findall(r"(?m)^(Q\d+) ", out), ll_ids, out)
            self.assertNotIn("Q360", out)

    def test_each_line_has_age_stale_and_the_rec_with_its_text(self):
        got = self.lines(self.run_cmd("lr", "--width", "120"))
        self.assertRegex(got["Q364"], r"^Q364 +OPEN SINCE \d\d-\d\d +5h +STALE +rec a: post needs work$")
        self.assertRegex(got["Q365"], r"^Q365 +OPEN SINCE \d\d-\d\d +3h +rec b: mint, the calm one$")
        self.assertNotIn("STALE", got["Q365"])

    def test_no_rec_and_no_options(self):
        got = self.lines(self.run_cmd("lr", "--width", "120"))
        self.assertRegex(got["Q367"], r" no rec$")
        self.assertRegex(got["Q912"], r" no options$")

    def test_rec_written_into_the_option_text_counts(self):
        got = self.lines(self.run_cmd("lr", "--width", "120"))
        self.assertIn("rec b: info (Recommended: quiet enough)", got["Q911"])

    def test_desk_rec_shown_only_where_it_differs(self):
        out = self.run_cmd("lr", "--width", "120")
        got = self.lines(out)
        self.assertRegex(got["Q910"], r"rec a: approve +DECIDE b: comment only$")
        self.assertEqual([cid for cid, ln in got.items() if "DECIDE" in ln], ["Q910"], out)

    def test_policy_that_agrees_with_the_asker_shows_no_desk_rec(self):
        rows = lr_rows()
        rows[5]["policy"]["askerRec"] = "b"
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        got = self.lines(self.run_cmd("lr", "--width", "120"))
        self.assertRegex(got["Q910"], r"rec b: comment only$")
        self.assertNotIn("DECIDE", got["Q910"])

    def test_fits_the_width_and_clips_with_an_ellipsis(self):
        for width in (40, 60, 100):
            out = self.run_cmd("lr", "--width", str(width))
            self.assertEqual([ln for ln in out.splitlines() if len(ln) > width], [], out)
            got = self.lines(out)
            self.assertTrue(got["Q913"].endswith("\u2026"), got["Q913"])
            self.assertRegex(got["Q913"], r"rec a: ship")
            self.assertRegex(got["Q910"], r"rec a: .*DECIDE b: ", out)
        self.assertNotIn("\u2026", self.lines(self.run_cmd("lr", "--width", "100"))["Q364"])

    def test_columns_env_sets_the_width(self):
        out = self.run_cmd("lr", env={"COLUMNS": "50"})
        self.assertEqual([ln for ln in out.splitlines() if len(ln) > 50], [], out)

    def test_json(self):
        d = json.loads(self.run_cmd("lr", "--json"))
        ll = [c["id"] for c in json.loads(self.run_cmd("ll", "--json"))["calls"]]
        self.assertEqual([c["id"] for c in d["calls"]], ll)
        self.assertEqual(d["closedOnDesk"], [])
        by = {c["id"]: c for c in d["calls"]}
        for c in d["calls"]:
            self.assertEqual(sorted(c), ["age", "callLabel", "cardRec", "deskRec", "deskRecText", "id", "joinedWith", "options",
                                         "pickVersion", "policyRow", "question", "rec", "recText", "stale",
                                         "summary", "topic", "topicFrom"])
        self.assertEqual({k: by["Q910"][k] for k in ("rec", "recText", "deskRec", "deskRecText", "cardRec",
                                                     "policyRow")},
                         {"rec": "a", "recText": "approve", "deskRec": "b", "deskRecText": "comment only",
                          "cardRec": "b", "policyRow": "draft-default"})
        self.assertEqual((by["Q364"]["rec"], by["Q364"]["deskRec"], by["Q364"]["cardRec"]), ("a", None, "a"))
        self.assertIsNone(by["Q367"]["rec"])
        self.assertEqual(by["Q912"]["options"], 0)
        self.assertEqual(by["Q913"]["recText"].split()[-1], "name", "json keeps the full rec text")

    def test_a_call_the_desk_already_closed_is_left_out(self):
        with open(self.goal) as f:
            g = json.load(f)
        key = "openCalls" if "openCalls" in g else "openForHuman"
        g[key].append({"id": "Q365", "status": "answered", "answer": "365b", "from": "lane-a"})
        with open(self.goal, "w") as f:
            json.dump(g, f)
        out = self.run_cmd("lr", "--width", "80")
        self.assertNotRegex(out, r"(?m)^Q365 ")
        self.assertIn("already closed on the desk", out)
        self.assertEqual(json.loads(self.run_cmd("lr", "--json"))["closedOnDesk"], ["Q365"])

    def test_footer_and_no_open_calls(self):
        out = self.run_cmd("lr", "--width", "100")
        self.assertIn("8 open calls, oldest first", out)
        self.assertIn("Type ll for the full text", out)
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps(lc_rows()[4]) + "\n")
        self.assertIn("No open calls.", self.run_cmd("lr"))
        self.assertEqual(json.loads(self.run_cmd("lr", "--json"))["calls"], [])

    def test_a_lane_can_read_it(self):
        self.run_cmd("lr", env={"FLEET_ROLE": "worker", "FLEET_NAME": "lane-a"})

    def test_ll_and_lc_output_unchanged_by_lr(self):
        """lr adds nothing to the ll or lc JSON (their key sets are pinned by TestLl and TestLc)."""
        lc = json.loads(self.run_cmd("lc", "--json"))["calls"]
        self.assertTrue(all("deskRec" not in c and "cardRec" not in c for c in lc))

    def test_bad_flag_prints_usage(self):
        p = self.fleet("lr", "--wide")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("usage: lr [--json] [--width N]", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
