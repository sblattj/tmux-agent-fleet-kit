"""refs #915: `fleet burn`'s opt-in dollar estimate. roles.toml [burn] dollars = true adds an estimated dollar column per
lane and desk and a total for the last 24 hours, priced offline per call from the kit's price table
(lib/fleet_burn_prices.py), times price_multiplier, with a WARN past daily_cap_usd. Off (the kit default) the text and
--json output are byte-identical to a box with no [burn] table. Every expected dollar figure is a hand count over
made-up transcripts (acme/widget only) in a mktemp home; no model call, no network.

Run: python3 -m unittest test/test_burn_dollars.py
"""
import json
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))

from test_burn import FLEET, NOW, Base, iso  # noqa: E402

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
# list prices per million tokens (lib/fleet_burn_prices.py): in, 5m write (1.25x in), 1h write (2x in), read, out
# opus-5-5: 4, 5, 8, 0.2, 20. One call: 1000 in, 4000 5m + 6000 1h writes, 100000 read, 2000 out
#   = 0.004 + 0.020 + 0.048 + 0.020 + 0.040 = 0.132
# sonnet-5-5: 2, 2.5, 4, 0.1, 10. One call: 2000 in, 20000 writes with no TTL split (priced at 5m), 1000000 read,
#   10000 out = 0.004 + 0.050 + 0.100 + 0.100 = 0.254
OPUS_USD, SONNET_USD = 0.132, 0.254
MONEY = re.compile(r"\$\d")


class Dollars(Base):
    def call(self, mid, ago, model, i=0, cw=0, cr=0, o=0, w5=None, w1h=None):
        m = self.msg(mid, ago, i, cw, cr, o)
        m["message"]["model"] = model
        if w5 is not None or w1h is not None:
            m["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": w5 or 0,
                                                       "ephemeral_1h_input_tokens": w1h or 0}
        return m

    def roles(self, text):
        with open(os.path.join(self.dir, "roles.toml"), "w") as f:
            f.write(text)

    def fixture(self):
        self.lane("acme", "s1")
        self.lane("widget", "s2")
        self.lane("mystery", "s3")
        self.lane("cx", "c1", cli="codex")
        self.claude_file("s1", [self.call("m1", 600, OPUS, 1000, 10000, 100000, 2000, w5=4000, w1h=6000),
                                self.call("old", 90000, OPUS, 5000, 0, 0, 5000)])  # older than 24 hours: not in it
        self.claude_file("s2", [self.call("m2", 1200, SONNET, 2000, 20000, 1000000, 10000)])
        self.claude_file("s3", [self.call("m3", 300, "claude-x", 700, 0, 0, 70)])
        meta = {"type": "session_meta", "timestamp": iso(NOW - 9000), "payload": {"id": "c1"}}
        cnt = {"timestamp": iso(NOW - 600), "type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 300, "cached_input_tokens": 100, "output_tokens": 30}}}}
        self.write(os.path.join(self.codex, "sessions", "2026", "12", "01", "rollout-x-c1.jsonl"), [meta, cnt])

    def run_raw(self, *args):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        return subprocess.run([FLEET, "burn"] + list(args), env=self.env(), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def both(self):
        """(text, --all text, json) of one run each, with exit 0 and an empty stderr."""
        out = []
        for a in ((), ("--all",), ("--json",)):
            p = self.run_raw(*a)
            self.assertEqual((p.returncode, p.stderr), (0, ""), p.stdout + p.stderr)
            out.append(p.stdout)
        return out

    def on(self, mult=None, cap=None):
        lines = ["[burn]", "dollars = true"]
        if mult is not None:
            lines.append("price_multiplier = %s" % mult)
        if cap is not None:
            lines.append("daily_cap_usd = %s" % cap)
        self.roles("\n".join(lines) + "\n")
        text, _, js = self.both()
        d = json.loads(js)
        self.rows = {r["name"]: r for r in d["lanes"] + d["desks"]}
        return text, d

    # ---- off by default

    def test_off_by_default_shows_no_money(self):
        self.fixture()
        text, every, js = self.both()
        d = json.loads(js)
        self.assertNotIn("dollars", d)
        for r in d["lanes"] + d["desks"]:
            self.assertNotIn("estimateUsd24", r)
        self.assertNotIn("estimateUsd24", d["totals"])
        self.assertIsNone(MONEY.search(text + every))

    def test_keys_with_the_switch_off_change_nothing(self):
        self.fixture()
        base = self.both()
        self.roles("[burn]\ndollars = false\nprice_multiplier = 1.1\ndaily_cap_usd = 0.01\n")
        self.assertEqual(self.both(), base)

    # ---- on

    def test_on_prices_each_call_by_model_and_kind(self):
        self.fixture()
        text, d = self.on()
        self.assertAlmostEqual(self.rows["acme"]["estimateUsd24"]["usd"], OPUS_USD, places=9)
        self.assertAlmostEqual(self.rows["widget"]["estimateUsd24"]["usd"], SONNET_USD, places=9)
        dl = d["dollars"]
        self.assertTrue(dl["estimate"])
        self.assertEqual(dl["window"], "last 24 hours")
        self.assertEqual(dl["multiplier"], 1.0)
        self.assertAlmostEqual(dl["usd"], OPUS_USD + SONNET_USD, places=9)
        self.assertRegex(dl["pricesAsOf"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(dl["source"])
        self.assertIn("$0.13 estimate", text)
        self.assertIn("$0.25 estimate", text)
        self.assertIn("$0.39+ estimate", text)  # + : some calls had no price

    def test_unknown_model_and_codex_print_unknown_never_zero(self):
        self.fixture()
        text, d = self.on()
        for n in ("mystery", "cx"):
            e = self.rows[n]["estimateUsd24"]
            self.assertIsNone(e["usd"], n)
            self.assertGreater(e["unpricedTokens"], 0, n)
        self.assertEqual(self.rows["mystery"]["estimateUsd24"]["unpricedModels"], ["claude-x"])
        self.assertEqual(d["dollars"]["unpricedTokens"], 770 + 330)
        for ln in text.splitlines():
            if ln.startswith(("mystery ", "cx ")):
                self.assertIn("unknown", ln)
                self.assertIsNone(MONEY.search(ln), ln)
        self.assertNotIn("$0.00", text)
        self.assertIn("priced calls only", text)

    def test_multiplier_changes_only_the_money(self):
        self.fixture()
        _, one = self.on()
        _, more = self.on(mult="1.1")
        self.assertAlmostEqual(more["dollars"]["usd"], 1.1 * (OPUS_USD + SONNET_USD), places=9)
        self.assertAlmostEqual(more["dollars"]["multiplier"], 1.1)

        def strip(d):
            d = json.loads(json.dumps(d))
            d.pop("dollars")
            d["totals"].pop("estimateUsd24")
            d["other"].pop("estimateUsd24")
            for r in d["lanes"] + d["desks"]:
                r.pop("estimateUsd24")
            return d
        self.assertEqual(strip(one), strip(more))

    def test_cap_passed_warns_and_exits_zero(self):
        self.fixture()
        text, d = self.on(cap="0.3")
        self.assertTrue(d["dollars"]["overCap"])
        self.assertEqual(d["dollars"]["dailyCapUsd"], 0.3)
        warn = [ln for ln in text.splitlines() if ln.startswith("WARN")]
        self.assertEqual(len(warn), 1, text)
        self.assertIn("estimate", warn[0])
        self.assertIn("1.3x", warn[0])

    def test_cap_under_says_so_and_zero_cap_says_nothing(self):
        self.fixture()
        text, d = self.on(cap="10")
        self.assertFalse(d["dollars"]["overCap"])
        self.assertNotIn("WARN", text)
        self.assertIn("cap", text)
        text, d = self.on(cap="0")
        self.assertIsNone(d["dollars"]["dailyCapUsd"])
        self.assertNotIn("cap", text.lower().replace("cache", ""))

    def test_every_money_line_says_estimate(self):
        self.fixture()
        for mult, cap in ((None, None), ("1.1", "0.3"), (None, "10")):
            text, _ = self.on(mult, cap)
            lines = [ln for ln in text.splitlines() if MONEY.search(ln)]
            self.assertTrue(lines)
            for ln in lines:
                self.assertIn("estimate", ln)

    def test_pane_report_never_carries_money(self):
        """The info pane calls report(now, hours=...): money is only for `fleet burn` itself."""
        self.fixture()
        self.roles("[burn]\ndollars = true\n")
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        with mock.patch.dict(os.environ, self.env(), clear=True):
            import fleet_burn
            d = fleet_burn.report(NOW, hours=6)
        self.assertNotIn("dollars", d)
        self.assertNotIn("estimateUsd24", json.dumps(d))

    def test_zero_token_rows_are_neither_priced_nor_listed(self):
        import fleet_burn
        from types import SimpleNamespace as E
        evs = [E(ts=NOW - 60, model="<synthetic>", v=[0, 0, 0, 0], w1h=0),
               E(ts=NOW - 60, model="opus", v=[10, 0, 0, 5], w1h=0)]  # a bare alias names no version: no price
        d = fleet_burn.dollars(evs, NOW - 86400, 1.0)
        self.assertEqual((d["usd"], d["unpricedTokens"], d["unpricedModels"]), (None, 15, ["opus"]))
        self.assertEqual(fleet_burn.dollars(evs[:1], NOW - 86400, 1.0)["usd"], 0.0)  # nothing used: a real zero

    def test_price_table_is_offline_and_dated(self):
        import fleet_burn_prices as p
        self.assertRegex(p.AS_OF, r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(p.SOURCE)
        src = open(p.__file__).read()
        for mod in ("urllib", "http.client", "socket", "requests", "subprocess"):
            self.assertNotIn("import " + mod, src)
        self.assertIsNone(p.price("claude-x"))
        self.assertEqual(p.price(OPUS + "-20261101"), p.price(OPUS))

    def test_opus_and_sonnet_5_6_have_their_list_prices(self):
        import fleet_burn_prices as p
        # platform.claude.com/docs/en/about-claude/pricing, 2026-12-21: in, 5m write, 1h write, read, out per million
        for model, want in (("claude-opus-5-6", (4, 5, 8, 0.2, 20)), ("claude-opus-5-6-fast", (8, 10, 16, 0.4, 40)),
                            ("claude-sonnet-5-6", (2, 2.5, 4, 0.1, 10)), ("claude-opus-5-6[1m]", (4, 5, 8, 0.2, 20))):
            got = p.price(model)
            self.assertIsNotNone(got, model)
            for g, w in zip(got, want):
                self.assertAlmostEqual(g * 1e6, w, places=9, msg=model)

    # ---- roles.toml

    def roles_check(self):
        return subprocess.run([FLEET, "roles", "check"], env=self.env(), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)

    def test_roles_check_takes_the_burn_table(self):
        self.roles("[burn]\ndollars = true\nprice_multiplier = 1.1\ndaily_cap_usd = 25\n")
        p = self.roles_check()
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_roles_check_refuses_bad_burn_keys(self):
        for line, key in (("dollars = \"yes\"", "burn.dollars"), ("price_multiplier = 0", "burn.price_multiplier"),
                          ("price_multiplier = true", "burn.price_multiplier"), ("daily_cap_usd = -1", "burn.daily_cap_usd"),
                          ("colour = 3", "burn.colour")):
            self.roles("[burn]\n%s\n" % line)
            p = self.roles_check()
            self.assertEqual(p.returncode, 1, line + "\n" + p.stdout)
            self.assertIn(key, p.stdout)

    def test_a_bad_burn_key_drops_only_itself(self):
        self.fixture()
        self.roles("[burn]\ndollars = true\nprice_multiplier = -2\n")
        p = self.run_raw("--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["dollars"]["multiplier"], 1.0)


class HaikuSteps(Base):
    """Haiku 5.5 has two price steps: a request whose prompt (input + cache writes + cache reads) is over 100,000
    tokens pays the higher one on all its tokens. platform.claude.com/docs/en/about-claude/pricing, 2026-12-21,
    per million: in, 5m write, 1h write, read, out = 0.1, 0.125, 0.2, 0.01, 0.5 then 0.5, 0.625, 1, 0.05, 2.5."""
    HAIKU = "claude-haiku-5-5"
    call, roles, run_raw, both, on = Dollars.call, Dollars.roles, Dollars.run_raw, Dollars.both, Dollars.on

    def usd(self, *recs):
        self.lane("acme", "s1")
        self.claude_file("s1", list(recs))
        self.on()
        return self.rows["acme"]["estimateUsd24"]["usd"]

    def parts(self, mid, model, *its):
        """A message of several requests, (type, in, cache read, out) each: the top level sums the `message` ones."""
        top = [sum(x[k] for x in its if x[0] == "message") for k in (1, 2, 3)]
        m = self.call(mid, 600, model, top[0], 0, top[1], top[2])
        m["message"]["usage"]["iterations"] = [
            {"type": t, "input_tokens": i, "cache_creation_input_tokens": 0, "cache_read_input_tokens": r,
             "output_tokens": o} for t, i, r, o in its]
        return m

    def test_exactly_100000_is_the_low_step(self):
        got = self.usd(self.call("m1", 600, self.HAIKU, 1000, 9000, 90000, 2000, w5=4000, w1h=5000))
        self.assertAlmostEqual(got, 0.0035, places=9)

    def test_100001_is_the_high_step_for_every_kind_with_output(self):
        got = self.usd(self.call("m1", 600, self.HAIKU, 1001, 9000, 90000, 2000, w5=4000, w1h=5000))
        self.assertAlmostEqual(got, 0.0175005, places=9)

    def test_cache_reads_alone_push_a_dated_id_over(self):
        got = self.usd(self.call("m1", 600, self.HAIKU + "-20261001", 1, 0, 100000, 1000))
        self.assertAlmostEqual(got, 0.0075005, places=9)

    def test_cache_writes_push_a_context_tagged_id_over(self):
        got = self.usd(self.call("m1", 600, self.HAIKU + "[1m]", 1, 100000, 0, 0, w5=60000, w1h=40000))
        self.assertAlmostEqual(got, (0.5 + 60000 * 0.625 + 40000 * 1.0) / 1e6, places=9)

    def test_each_call_takes_its_own_step(self):
        got = self.usd(self.call("m1", 600, self.HAIKU, 0, 0, 100000, 0), self.call("m2", 500, self.HAIKU, 0, 0, 100001, 0))
        self.assertAlmostEqual(got, (100000 * 0.01 + 100001 * 0.05) / 1e6, places=9)

    def test_two_short_requests_in_one_message_are_not_one_long_one(self):
        got = self.usd(self.parts("m1", self.HAIKU, ("message", 0, 60000, 100), ("message", 0, 60000, 100)))
        self.assertAlmostEqual(got, 0.0013, places=9)

    def test_one_message_with_a_request_on_each_side(self):
        got = self.usd(self.parts("m1", self.HAIKU, ("message", 0, 50000, 100), ("message", 0, 150000, 100)))
        self.assertAlmostEqual(got, 0.0083, places=9)

    def test_an_advisor_request_is_not_added_to_the_prompt(self):
        got = self.usd(self.parts("m1", self.HAIKU, ("message", 0, 60000, 100), ("advisor_message", 50000, 0, 100)))
        self.assertAlmostEqual(got, 0.0057, places=9)

    def test_a_partial_row_then_the_whole_one(self):
        partial = self.call("m1", 600, self.HAIKU, 0, 0, 60000, 1)
        got = self.usd(partial, self.parts("m1", self.HAIKU, ("message", 0, 60000, 100), ("message", 0, 60000, 100)))
        self.assertAlmostEqual(got, 0.0013, places=9)

    def test_other_models_keep_one_price_at_any_length(self):
        got = self.usd(self.call("m1", 600, OPUS, 0, 0, 500000, 0),
                       self.parts("m2", OPUS, ("message", 0, 150000, 0), ("advisor_message", 1000, 0, 0)))
        self.assertAlmostEqual(got, (650000 * 0.2 + 1000 * 4) / 1e6, places=9)


if __name__ == "__main__":
    unittest.main()
