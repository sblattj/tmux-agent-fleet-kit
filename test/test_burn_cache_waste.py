"""refs #851: `fleet burn` cache-expiry waste (a write of over half the context after a gap past the cache's 5m or 1h
time to live, compaction rewrites apart) and `fleet burn --compare A B` for an A/B. Every expected number is a hand
count over made-up transcripts (acme/widget only) in a mktemp home; tokens only, no model call.

Run: python3 -m unittest test/test_burn_cache_waste.py
"""
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_burn import FLEET, NOW, Base, iso  # noqa: E402

MIN = 60


def cm(mid, ago, i=0, cw=0, cr=0, o=0, ttl="5m", **kw):
    """An assistant message whose cache write is all at TTL (5m or 1h), as Claude Code writes usage.cache_creation."""
    m = Base.msg(mid, ago, i, cw, cr, o, **kw)
    m["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": cw if ttl == "5m" else 0,
                                               "ephemeral_1h_input_tokens": cw if ttl == "1h" else 0}
    return m


def boundary(ago):
    return {"type": "system", "subtype": "compact_boundary", "timestamp": iso(NOW - ago), "uuid": "cb-%d" % ago,
            "content": "Conversation compacted"}


def waste(rewrites=0, tokens=0, r5=0, r1=0, compactions=0, ctokens=0):
    return {"rewrites": rewrites, "tokens": tokens, "byTtl": {"5m": r5, "1h": r1}, "compactions": compactions,
            "compactionTokens": ctokens}


class Waste(Base):
    def got(self, name):
        w = self.rows[name]["cacheWaste24"]
        return {k: w[k] for k in ("rewrites", "tokens", "byTtl", "compactions", "compactionTokens")}

    def gap_lane(self, name, sid, gap, ttl, start=3000):
        """A warm call, then GAP seconds later a full-context write, then a warm read 80s after that."""
        self.lane(name, sid)
        self.claude_file(sid, [cm(sid + "a", start, 2, 20000, 0, 100, ttl),
                               cm(sid + "b", start - gap, 2, 21000, 0, 200, ttl),
                               cm(sid + "c", start - gap - 80, 1, 500, 21000, 300, ttl)])

    def test_seven_minute_gap_is_one_rewrite_on_5m_and_none_on_1h(self):
        self.gap_lane("widget-5m", "s5", 7 * MIN, "5m")
        self.gap_lane("widget-1h", "s1h", 7 * MIN, "1h")
        self.burn()
        self.assertEqual(self.got("widget-5m"), waste(1, 21000, r5=1))
        self.assertEqual(self.got("widget-1h"), waste())

    def test_inside_the_ttl_is_no_rewrite(self):
        self.gap_lane("widget", "s1", 4 * MIN, "5m")
        self.burn()
        self.assertEqual(self.got("widget"), waste())

    def test_past_an_hour_is_a_rewrite_on_1h(self):
        self.gap_lane("widget", "s1", 70 * MIN, "1h", start=6000)
        self.burn()
        self.assertEqual(self.got("widget"), waste(1, 21000, r1=1))

    def test_a_small_write_after_a_gap_is_not_a_rewrite(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [cm("a", 3000, 2, 20000, 0, 1), cm("b", 3000 - 10 * MIN, 2, 9000, 12000, 1)])
        self.burn()
        self.assertEqual(self.got("widget"), waste())

    def test_compaction_is_flagged_apart_never_as_expiry(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [cm("a", 3000, 2, 90000, 0, 1), boundary(2000), cm("b", 1990, 2, 23000, 0, 1)])
        self.burn()
        self.assertEqual(self.got("widget"), waste(compactions=1, ctokens=23000))

    def test_first_call_of_a_stream_is_never_judged(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [cm("a", 3000, 2, 20000, 0, 1)])
        self.claude_file("s1", [cm("h", 100, 2, 30000, 0, 1, isSidechain=True)], helper="agent-a")
        self.burn()
        self.assertEqual(self.got("widget"), waste())

    def test_ttl_comes_from_the_stream_last_write(self):
        """A 1h stream whose next call shows no cache split keeps 1h: a 7-minute gap is no rewrite."""
        self.lane("widget", "s1")
        plain = Base.msg("b", 3000 - 7 * MIN, 2, 21000, 0, 1)
        self.claude_file("s1", [cm("a", 3000, 2, 20000, 0, 1, "1h"), plain])
        self.burn()
        self.assertEqual(self.got("widget"), waste())

    def test_no_split_at_all_defaults_to_5m(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [Base.msg("a", 3000, 2, 20000, 0, 1), Base.msg("b", 3000 - 7 * MIN, 2, 21000, 0, 1)])
        self.burn()
        self.assertEqual(self.got("widget"), waste(1, 21000, r5=1))

    def test_window_is_24_hours(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [cm("a", 90000, 2, 20000, 0, 1), cm("b", 90000 - 7 * MIN, 2, 21000, 0, 1),
                                cm("c", 3000, 2, 500, 21000, 1)])
        self.burn()
        self.assertEqual(self.got("widget"), waste())

    def test_desk_totals_and_text(self):
        self.lane("ROUTE", "d1", role="route")
        self.claude_file("d1", [cm("a", 6000, 2, 100000, 0, 1, "1h"), cm("b", 6000 - 65 * MIN, 2, 110000, 0, 1, "1h")])
        self.gap_lane("widget", "s5", 7 * MIN, "5m")
        d = self.burn()
        self.assertEqual(self.got("ROUTE"), waste(1, 110000, r1=1))
        t = d["totals"]["cacheWaste24"]
        self.assertEqual((t["rewrites"], t["tokens"], t["byTtl"]), (2, 131000, {"5m": 1, "1h": 1}))
        out = self.run_burn()
        self.assertIn("cache waste 24h: 1 expiry rewrite (1 on 5m), 21k c.write (51% of c.write)", out)
        self.assertIn("cache waste 24h: 1 expiry rewrite (1 on 1h), 110k c.write (52% of c.write)", out)
        self.assertIn("Cache waste, last 24 hours", out)
        self.assertIn("2 expiry rewrites (1 on 5m, 1 on 1h), 131k c.write", out)
        self.assertNotIn("$", out)

    def test_codex_row_has_no_waste(self):
        self.lane("cx", "c1", cli="codex")
        self.burn()
        self.assertIsNone(self.rows["cx"]["cacheWaste24"])


class Compare(Base):
    def ab(self):
        """A on 5m and B on 1h, the same calls: 7200s, 6780s (7 minutes later, a full write) and 6700s ago."""
        for name, sid, ttl in (("widget-a", "sa", "5m"), ("widget-b", "sb", "1h")):
            self.lane(name, sid)
            self.claude_file(sid, [cm(sid + "1", 7200, 2, 20000, 0, 100, ttl),
                                   cm(sid + "2", 6780, 2, 21000, 0, 200, ttl),
                                   cm(sid + "3", 6700, 1, 500, 21000, 300, ttl)])

    def cmp(self, *args, code=0):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn", "--compare"] + list(args), env=self.env(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p

    def test_hand_counted_ab(self):
        self.ab()
        d = json.loads(self.cmp("widget-a", "widget-b", "--json").stdout)
        a, b = d["lanes"]
        tot = {"in": 5, "cacheWrite": 41500, "cacheRead": 21000, "out": 600}
        for r in (a, b):
            self.assertEqual((r["turns"], r["helperTurns"], r["activeHours"], r["spanHours"]), (3, 0, 1, 0.14))
            self.assertEqual(r["tokens"], tot)
            self.assertEqual(r["perTurn"], {"in": 2, "cacheWrite": 13833, "cacheRead": 7000, "out": 200})
            self.assertEqual(r["perActiveHour"], tot)
            self.assertEqual(r["perSpanHour"], tot)  # a span under an hour counts as one
        self.assertEqual((a["name"], a["cacheWrite1hShare"], a["cacheWaste"]["rewrites"], a["cacheWaste"]["tokens"]),
                         ("widget-a", 0.0, 1, 21000))
        self.assertEqual((b["name"], b["cacheWrite1hShare"], b["cacheWaste"]["rewrites"]), ("widget-b", 1.0, 0))
        out = self.cmp("widget-a", "widget-b").stdout
        self.assertIn("A/B: tokens per turn", out)
        self.assertRegex(out, r"c\.write per turn\s+14k\s+14k")
        self.assertRegex(out, r"expiry rewrites\s+1, 21k\s+0, 0")
        self.assertRegex(out, r"c\.write at 1h TTL\s+0%\s+100%")
        self.assertNotIn("$", out)

    def test_hours_window(self):
        self.ab()
        d = json.loads(self.cmp("widget-a", "widget-b", "--hours", "1", "--json").stdout)
        self.assertEqual([(r["turns"], r["tokens"]) for r in d["lanes"]], [(0, None), (0, None)])
        d = json.loads(self.cmp("widget-a", "widget-b", "--hours", "3", "--json").stdout)
        self.assertEqual([r["turns"] for r in d["lanes"]], [3, 3])

    def test_bad_input(self):
        self.ab()
        self.assertIn("not in the roster: nope", self.cmp("widget-a", "nope", code=2).stderr)
        self.cmp("widget-a", code=2)
        self.cmp("widget-a", "widget-b", "--hours", "0", code=2)
        self.cmp("widget-a", "widget-b", "--bogus", code=2)


if __name__ == "__main__":
    unittest.main()
