"""refs #853: `fleet cost doctor`, read-only cost checks C1-C11 per desk and lane from made-up transcripts (acme/widget
only) in a mktemp home. Each check has a fixture that must flag and a control that must stay clean; the doctor must write
nothing (mtimes and the file list unchanged), print no message text and no money, and exit 0 clean, 1 with findings,
2 on a bad flag. Tokens only, no model call.

Run: python3 -m unittest test/test_cost_doctor.py
"""
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_burn import FLEET, NOW, SECRET, Base, iso  # noqa: E402

MIN = 60
OPUS, SONNET = "claude-opus-9-9", "claude-sonnet-9-9"


def call(mid, ago, i=0, cw=0, cr=0, o=0, ttl="5m", model=SONNET, **kw):
    m = Base.msg(mid, ago, i, cw, cr, o, **kw)
    m["message"]["model"] = model
    m["message"]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": cw if ttl == "5m" else 0,
                                               "ephemeral_1h_input_tokens": cw if ttl == "1h" else 0}
    return m


def timer(uid, ago):
    return Base.user(uid, ago, turnOrigin="scheduled")


def attach(ago, a):
    return {"type": "attachment", "timestamp": iso(NOW - ago), "uuid": "at-%d-%s" % (ago, a.get("type")),
            "attachment": a}


def cost_state(models):
    return {"type": "cost-state", "modelUsage": {m: {"inputTokens": t, "outputTokens": 0, "cacheReadInputTokens": 0,
                                                     "cacheCreationInputTokens": 0, "costUSD": 99.5}
                                                 for m, t in models.items()}, "totalCostUSD": 99.5}


class Doctor(Base):
    def env(self):
        e = super().env()
        for k in ("FORCE_PROMPT_CACHING_5M", "ENABLE_PROMPT_CACHING_1H"):
            e.pop(k, None)
        return e

    def roles(self, text):
        with open(os.path.join(self.dir, "roles.toml"), "w") as f:
            f.write(text)

    def settings(self, env):
        with open(os.path.join(self.claude, "settings.json"), "w") as f:
            json.dump({"env": env}, f)

    def run_doctor(self, *args, code=None, roster=True):
        if roster:
            with open(os.path.join(self.state, "roster.json"), "w") as f:
                json.dump(self.roster, f)
        p = subprocess.run([FLEET, "cost", "doctor"] + list(args), env=self.env(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        if code is not None:
            self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.assertNotIn(SECRET, p.stdout + p.stderr)
        self.assertNotIn("$", p.stdout)
        self.assertNotIn("99.5", p.stdout)
        return p

    def doctor(self, *args):
        p = self.run_doctor("--json", *args)
        self.assertIn(p.returncode, (0, 1), p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual(p.returncode, 1 if d["findings"] else 0)
        return d

    def flags(self, d, check, seat=None):
        return [f for f in d["findings"] if f["check"] == check and (seat is None or f["seat"] == seat)]

    # ---- fixtures

    def idle_desk(self, name, role, sid, gap, ttl, n=6, model=SONNET):
        """N full-context rewrites, each GAP seconds after the last call, ending 100s ago."""
        recs, ago = [], 100 + n * gap
        recs.append(call(sid + "0", ago, 2, 50000, 0, 50, ttl, model))
        for k in range(1, n + 1):
            ago -= gap
            recs.append(call("%s%d" % (sid, k), ago, 2, 52000, 0, 50, ttl, model))
        self.lane(name, sid, role=role)
        self.claude_file(sid, recs)


class C1(Doctor):
    def test_desk_idle_over_an_hour_flags_with_the_park_fix(self):
        self.idle_desk("INBOX", "inbox", "d1", 70 * MIN, "1h")
        f = self.flags(self.doctor(), "C1", "INBOX")
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["evidence"]["rewrites"], 6)
        self.assertEqual(f[0]["evidence"]["over1h"], 6)
        self.assertEqual(f[0]["tokens"], 6 * 52000)
        self.assertIn("park INBOX while idle", f[0]["fix"])

    def test_worker_on_5m_with_short_gaps_flags_cache_1h_and_the_1h_control_is_clean(self):
        self.idle_desk("widget-5m", "worker", "w5", 7 * MIN, "5m")
        self.idle_desk("widget-1h", "worker", "w1", 7 * MIN, "1h")
        d = self.doctor()
        f = self.flags(d, "C1", "widget-5m")
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["evidence"]["under1hOn5m"], 6)
        self.assertIn('[cache] worker = "1h"', f[0]["fix"])
        self.assertEqual(self.flags(d, "C1", "widget-1h"), [])

    def test_four_rewrites_stay_under_the_bar(self):
        self.idle_desk("INBOX", "inbox", "d1", 70 * MIN, "1h", n=4)
        self.assertEqual(self.flags(self.doctor(), "C1"), [])

    def test_since_window_leaves_old_rewrites_out(self):
        self.idle_desk("INBOX", "inbox", "d1", 70 * MIN, "1h")
        self.assertEqual(self.flags(self.doctor("--since", "3h"), "C1"), [])


class C2(Doctor):
    def setUp(self):
        super().setUp()
        self.lane("INBOX", "d1", role="inbox")
        self.claude_file("d1", [call("a", 600, 1, 1000, 0, 10)])

    def test_cron_wake_longer_than_a_5m_cache_flags(self):
        self.roles('[wake]\ninbox = "cron:15m"\n[cache]\ninbox = "5m"\n')
        f = self.flags(self.doctor(), "C2", "INBOX")
        self.assertEqual(len(f), 1)
        self.assertIn("worst band", f[0]["text"])
        self.assertEqual(f[0]["evidence"]["cacheSecs"], 300)

    def test_the_same_wake_on_a_1h_cache_is_clean(self):
        self.roles('[wake]\ninbox = "cron:15m"\n[cache]\ninbox = "1h"\n')
        self.assertEqual(self.flags(self.doctor(), "C2"), [])

    def auto(self, wake, cache='[cache]\ninbox = "auto"\n', **env):
        """(the doctor's stdout, its C2 findings) for INBOX on this cron wake with [cache] inbox = "auto" (issue #920:
        with no key INBOX gets the kit's explicit 1h; CACHE="" tests that), under ENV."""
        self.roles('[wake]\ninbox = "cron:%s"\n' % wake + cache)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "cost", "doctor", "--json"], env=dict(self.env(), **env), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertIn(p.returncode, (0, 1), p.stderr)  # 1: it has findings
        return p.stdout, [f for f in json.loads(p.stdout)["findings"] if f["check"] == "C2"]

    def test_auto_on_an_api_key_counts_as_5m(self):
        out, found = self.auto("15m", ANTHROPIC_API_KEY="test-not-a-key")
        self.assertEqual(len(found), 1)
        self.assertNotIn("test-not-a-key", out)

    def test_no_cache_key_is_the_kits_explicit_1h_for_inbox(self):
        """Issue #920: no [cache] key, an API key in the env: INBOX's kit default is an explicit 1h, so a 15m wake fits."""
        out, found = self.auto("15m", cache="", ANTHROPIC_API_KEY="test-not-a-key")
        self.assertEqual(found, [])
        found = self.auto("90m", cache="", ANTHROPIC_API_KEY="test-not-a-key")[1]
        self.assertEqual([(f["evidence"]["cache"], f["evidence"]["cacheSource"]) for f in found], [("1h", "kit")])

    def test_auto_on_bedrock_is_the_kits_own_1h_pick_for_a_desk(self):
        self.assertEqual(self.auto("15m", CLAUDE_CODE_USE_BEDROCK="1")[1], [])  # 5m if read as Claude's own default
        found = self.auto("90m", CLAUDE_CODE_USE_BEDROCK="1")[1]
        self.assertEqual(len(found), 1)
        ev = found[0]["evidence"]
        self.assertEqual((ev["cache"], ev["cacheSource"], ev["cacheSecs"]), ("1h", "auto", 3600))
        self.assertNotIn("[cache]", found[0]["fix"])  # already on the longest cache

    def test_auto_on_bedrock_with_5m_forced_counts_as_5m(self):
        found = self.auto("15m", CLAUDE_CODE_USE_BEDROCK="1", FORCE_PROMPT_CACHING_5M="1")[1]
        self.assertEqual([f["evidence"]["cacheSecs"] for f in found], [300])

    def fix(self, toml):
        self.roles(toml)
        f = self.flags(self.doctor(), "C2", "INBOX")
        self.assertEqual(len(f), 1)
        return f[0]["fix"]

    def test_the_fix_never_offers_a_1h_cache_to_a_desk_already_on_one(self):
        for cache in ('[cache]\ninbox = "1h"\n', ""):  # set in the file, and auto on a subscription
            fix = self.fix('[wake]\ninbox = "cron:90m"\n' + cache)
            self.assertNotIn("[cache]", fix)
            self.assertIn('[wake] inbox = "cron:60m" or less', fix)

    def test_the_fix_for_a_wake_over_1h_on_a_5m_cache_needs_both(self):
        fix = self.fix('[wake]\ninbox = "cron:90m"\n[cache]\ninbox = "5m"\n')
        self.assertIn('[cache] inbox = "1h" and [wake] inbox = "cron:60m" or less', fix)

    def test_the_fix_for_a_wake_under_1h_on_a_5m_cache_is_either(self):
        fix = self.fix('[wake]\ninbox = "cron:15m"\n[cache]\ninbox = "5m"\n')
        self.assertIn('[cache] inbox = "1h" or [wake] inbox = "cron:5m" or less', fix)


class C3(Doctor):
    def desk(self, out):
        recs = []
        for k in range(8):
            ago = 20000 - k * 15 * MIN
            recs += [timer("t%d" % k, ago), call("m%d" % k, ago - 5, 2, 1000, 40000, out, "1h")]
        self.lane("INBOX", "d1", role="inbox")
        self.claude_file("d1", recs)

    def test_idle_timer_wakes_flag_and_say_the_source_is_off(self):
        self.desk(100)
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({"INBOX": {"by": "ROUTE", "since": iso(NOW - 90000)}}, f)
        f = self.flags(self.doctor(), "C3", "INBOX")
        self.assertEqual(len(f), 1)
        self.assertEqual((f[0]["evidence"]["timerWakes"], f[0]["evidence"]["idleWakes"]), (8, 8))
        self.assertIn("input source off", f[0]["text"])
        self.assertIn("park INBOX", f[0]["fix"])

    def test_busy_timer_wakes_are_clean(self):
        self.desk(5000)
        self.assertEqual(self.flags(self.doctor(), "C3"), [])


class C4(Doctor):
    def test_large_context_flags_and_small_is_clean(self):
        self.lane("widget-big", "s1")
        self.claude_file("s1", [call("b%d" % k, 3000 - k * 60, 2, 1000, 199000, 10) for k in range(10)])
        self.lane("widget-small", "s2")
        self.claude_file("s2", [call("s%d" % k, 3000 - k * 60, 2, 1000, 49000, 10) for k in range(10)])
        d = self.doctor()
        f = self.flags(d, "C4", "widget-big")
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0]["evidence"]["over"], 10)
        self.assertEqual(f[0]["tokens"], 10 * (200002 - 120000))
        self.assertEqual(self.flags(d, "C4", "widget-small"), [])

    def test_threshold_comes_from_roles_toml(self):
        self.roles("cost_fresh_context_tokens = 40000\n")
        self.lane("widget-small", "s2")
        self.claude_file("s2", [call("s%d" % k, 3000 - k * 60, 2, 1000, 49000, 10) for k in range(10)])
        self.assertEqual(len(self.flags(self.doctor(), "C4", "widget-small")), 1)


class C5C6(Doctor):
    def test_routing_desk_on_the_top_tier_shows_tokens_and_changes_nothing(self):
        self.lane("ROUTE", "r1", role="route")
        self.claude_file("r1", [call("a", 600, 3, 1000, 5000, 70, model=OPUS)])
        self.lane("DECIDE", "x1", role="decide")
        self.claude_file("x1", [call("b", 600, 3, 1000, 5000, 70, model=OPUS)])
        self.lane("OUTBOX", "o1", role="outbox")
        self.claude_file("o1", [call("c", 600, 3, 1000, 5000, 70, model=SONNET)])
        d = self.doctor()
        f = self.flags(d, "C5")
        self.assertEqual([x["seat"] for x in f], ["ROUTE"])
        self.assertEqual(f[0]["evidence"]["tokens"], {"in": 3, "cacheWrite": 1000, "cacheRead": 5000, "out": 70})
        self.assertIn("a choice, shown only", f[0]["fix"])

    def test_top_tier_subagents_flag_unless_a_subagent_model_is_set(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [call("a", 600, 1, 100, 0, 1)])
        self.claude_file("s1", [call("h%d" % k, 500 - k, 1, 2000, 0, 10, model=OPUS, isSidechain=True)
                                for k in range(3)], helper="agent-a")
        self.assertEqual(self.flags(self.doctor(), "C6", "widget")[0]["evidence"]["calls"], 3)
        self.settings({"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"})
        self.assertEqual(self.flags(self.doctor(), "C6"), [])


class FleetWide(Doctor):
    def test_c7_retired_background_model_and_uncounted_models(self):
        self.settings({"ANTHROPIC_SMALL_FAST_MODEL": "claude-3-5-haiku-x"})
        self.lane("widget", "s1")
        self.claude_file("s1", [call("a", 600, 1000, 0, 0, 10), cost_state({SONNET: 1010, "claude-tiny-9": 400})])
        d = self.doctor()
        texts = [f["text"] for f in self.flags(d, "C7")]
        self.assertEqual(len(texts), 2, texts)
        self.assertTrue(any("retired" in t for t in texts))
        self.assertTrue(any("claude-tiny-9" in t for t in texts))

    def test_c7_clean_control(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [call("a", 600, 1000, 0, 0, 10), cost_state({SONNET: 1010})])
        d = self.doctor()
        self.assertEqual(self.flags(d, "C7") + self.flags(d, "C11"), [])
        self.assertEqual(d["findings"], [])

    def test_c11_gap_over_ten_percent(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [call("a", 600, 1000, 0, 0, 10), cost_state({SONNET: 2020})])
        f = self.flags(self.doctor(), "C11")
        self.assertEqual(len(f), 1)
        self.assertEqual((f[0]["evidence"]["costState"], f[0]["evidence"]["transcript"]), (2020, 1010))

    def starts(self, ctx, spread):
        for k in range(12):
            sid = "b%02d" % k
            self.lane("widget-%02d" % k, sid)
            ago = 5000 - k * spread
            self.claude_file(sid, [attach(ago + 2, {"type": "instructions", "files": [{"content": "x" * 8000}]}),
                                   call(sid + "m", ago, 2, ctx, 0, 10)])

    def test_c8_and_c10_flag_a_heavy_burst(self):
        self.starts(60000, 20)
        d = self.doctor()
        c8, c10 = self.flags(d, "C8"), self.flags(d, "C10")
        self.assertEqual(len(c8), 1)
        self.assertEqual(c8[0]["evidence"]["starts"], 12)
        self.assertIn("instructions", c8[0]["text"])
        self.assertEqual(len(c10), 1)
        self.assertEqual(c10[0]["evidence"]["sessions"], 12)

    def test_c8_and_c10_clean_when_light_and_spread(self):
        self.starts(20000, 15 * MIN)
        d = self.doctor()
        self.assertEqual(self.flags(d, "C8") + self.flags(d, "C10"), [])

    def test_c9_hook_text_flags_and_empty_hooks_are_clean(self):
        for name, sid, body in (("widget-loud", "s1", "y" * 8000), ("widget-quiet", "s2", "")):
            self.lane(name, sid)
            recs = []
            for k in range(4):
                recs += [call(sid + str(k), 900 - k * 60, 2, 100, 1000, 5),
                         attach(890 - k * 60, {"type": "hook_success", "hookEvent": "PostToolUse",
                                               "hookName": "PostToolUse:Grep", "command": "/opt/acme/augment --x",
                                               "content": body})]
            self.claude_file(sid, recs)
        d = self.doctor()
        f = self.flags(d, "C9")
        self.assertEqual([x["seat"] for x in f], ["widget-loud"])
        self.assertEqual(f[0]["evidence"]["perCall"], 2000)
        self.assertIn("augment", f[0]["text"])
        self.assertNotIn("/opt/acme", f[0]["text"])


class Behaviour(Doctor):
    def test_clean_box_exits_0_and_says_clean(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [call("a", 600, 1, 100, 1000, 5)])
        p = self.run_doctor(code=0)
        self.assertIn("clean: no check flagged anything", p.stdout)

    def test_findings_exit_1_with_a_fix_line(self):
        self.idle_desk("INBOX", "inbox", "d1", 70 * MIN, "1h")
        p = self.run_doctor(code=1)
        self.assertIn("INBOX", p.stdout)
        self.assertIn("fix: ", p.stdout)

    def test_missing_transcript_is_unknown_never_an_error(self):
        self.lane("widget", "gone")
        self.lane("cx", "c1", cli="codex")
        d = self.doctor()
        self.assertEqual(sorted(u["seat"] for u in d["unknown"]), ["cx", "widget"])
        self.assertEqual(d["findings"], [])

    def test_lane_filter(self):
        self.idle_desk("INBOX", "inbox", "d1", 70 * MIN, "1h")
        self.idle_desk("widget", "worker", "w5", 7 * MIN, "5m")
        d = self.doctor("--lane", "widget")
        self.assertEqual({f["seat"] for f in d["findings"]}, {"widget"})

    def test_bad_flags_exit_2(self):
        self.run_doctor("--since", "soon", code=2)
        self.run_doctor("--lane", "nobody", code=2)
        self.run_doctor("--bogus", code=2)

    def test_writes_nothing(self):
        self.roles('[wake]\ninbox = "cron:15m"\n[cache]\ninbox = "5m"\n')
        self.settings({"ANTHROPIC_SMALL_FAST_MODEL": "claude-3-5-haiku-x"})
        self.idle_desk("INBOX", "inbox", "d1", 70 * MIN, "1h")
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

        def snap():
            out = {}
            for root, _, files in os.walk(self.dir):
                for n in files:
                    p = os.path.join(root, n)
                    st = os.stat(p)
                    out[p] = (st.st_mtime_ns, st.st_size)
            return out
        before = snap()
        self.run_doctor(code=1, roster=False)
        self.run_doctor("--json", code=1, roster=False)
        self.assertEqual(snap(), before)


if __name__ == "__main__":
    unittest.main()
