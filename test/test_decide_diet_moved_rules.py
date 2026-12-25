"""Issue #920: DECIDE's start text got shorter with no rule lost. Every rule line the diet moved out of a file DECIDE (or
ROUTE, or every lane) loads at start is listed in test/fixtures/decide_diet/moved-rules.tsv with where it lives now;
this test greps each one there.

Columns (tab-separated, a header row first): from_file, to_file, kind, phrase.
- kind `moved`: the rule's words moved verbatim (re-wrapping allowed) to to_file.
- kind `deduped`: the rule was in two files the same reader loads at start; the copy in to_file stays.
- kind `trimmed`: a later trim of ROUTE's role text (test_route_trim_moved.py) said the rule in fewer words; phrase is
  the new text.
- kind `reworded`: the rule's words changed on purpose (the retired BROWSE desk); phrase is the new text.
A phrase must be in to_file (whitespace collapsed) and at least 30 characters long, so a short common word can't pass.
A rule moved to the desk skill's rare-cases.md is read on demand, so SKILL.md, which DECIDE loads at every start, must
point at that file.
"""
import csv
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TABLE = os.path.join(ROOT, "test", "fixtures", "decide_diet", "moved-rules.tsv")
SKILL = "skills/running-the-decisions-desk/SKILL.md"
RARE = "skills/running-the-decisions-desk/rare-cases.md"
# where a rule may land: files a desk or lane loads at start, or an on-demand file one of those points at
HOMES = {"roles/decide.md", "roles/decide.codex.toml", "roles/route.md", "roles/route.codex.toml",
         "rules/AGENTS.fleet.md", SKILL, RARE, "skills/fleet-rules-detail/route.md"}
KINDS = {"moved", "deduped", "trimmed", "reworded"}


def flat(text):
    return re.sub(r"\s+", " ", text).strip()


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def lands(phrase, rel):
    """True when the phrase (whitespace collapsed) is in the file at rel (whitespace collapsed)."""
    return flat(phrase) in flat(read(rel))


def rows():
    with open(TABLE, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


class MovedRules(unittest.TestCase):
    def test_table_has_rows(self):
        self.assertGreater(len(rows()), 0, "moved-rules.tsv lists no rows")

    def test_every_row_is_well_formed(self):
        for i, r in enumerate(rows(), 2):
            with self.subTest(line=i):
                self.assertIn(r["kind"], KINDS)
                self.assertIn(r["to_file"], HOMES, "a rule landed outside the files DECIDE, ROUTE or lanes load")
                self.assertGreaterEqual(len(flat(r["phrase"])), 30, "phrase too short to prove anything")

    def test_every_rule_lands_where_the_table_says(self):
        for i, r in enumerate(rows(), 2):
            with self.subTest(line=i, to=r["to_file"], phrase=r["phrase"][:60]):
                self.assertTrue(lands(r["phrase"], r["to_file"]), "rule lost: not in %s" % r["to_file"])

    def test_reworded_rows_keep_the_rule_and_drop_the_retired_desk(self):
        """The three BROWSE lines (the desk retired in 1.0) now name `fleet browser-job request`; the old text is gone
        and the rule's point (never drive the browser yourself, or the result comes back) is still there."""
        for i, r in enumerate(rows(), 2):
            if r["kind"] != "reworded":
                continue
            with self.subTest(line=i):
                self.assertTrue(r["old_phrase"], "a reworded row names the text it replaced")
                self.assertFalse(lands(r["old_phrase"], r["from_file"]), "the old text is still there")
                self.assertIn("fleet browser-job request", r["phrase"])
                self.assertNotIn("BROWSE", r["phrase"])

    def test_rare_cases_is_reachable_from_the_core(self):
        if any(r["to_file"] == RARE for r in rows()):
            core = read(SKILL)
            self.assertIn("rare-cases.md", core)
            self.assertIn("fleet skills show running-the-decisions-desk rare-cases.md", flat(core))

    def test_control_a_changed_phrase_does_not_land(self):
        r = rows()[0]
        self.assertTrue(lands(r["phrase"], r["to_file"]))
        self.assertFalse(lands(r["phrase"] + " and never otherwise", r["to_file"]),
                         "the check can't fail: a phrase with words added still matched")


if __name__ == "__main__":
    unittest.main()
