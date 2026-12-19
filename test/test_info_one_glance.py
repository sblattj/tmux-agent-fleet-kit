"""Issue #856 (Q1191 pick c): the info pane opens on the simple mode's one-glance view; d toggles dev mode (today's
five views), t shows tokens by your yes, and a sign-in AUTH runs takes the pane over. Drawn at 100x34 and 48x34.

In process, on a hand-made model: no tmux, no pty, no home read. Every key that could run something goes to a stub
runner, never `fleet`. The sibling modules (lib/fleet_signin_view.py #858, lib/fleet_lane_decisions.py #854) are
stood in through sys.modules, and blocked (None) where the test needs the kit's own fallback.

Run: python3 -m unittest test/test_info_one_glance.py
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

SAVED = ("HOME", "FLEET_STATE", "FLEET_CONFIG_DIR", "CODEX_HOME", "FLEET_INFO_PIECES_OFF", "FLEET_ROLES_FILE",
         "NO_COLOR", "FLEET_INFO_COST_CMD", "FLEET_ROLE")
SIBLINGS = ("fleet_signin_view", "fleet_lane_decisions")


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def lane(name, now, so_far, h1=0, state="work", rest=1000, phases=None, ago=60, task=None, burn=None):
    return {"name": name, "cli": "claude", "state": state, "burnState": burn or {"work": "working", "park": "parked"}.get(
        state, "idle"), "h1Out": h1, "h24Out": so_far, "h24CacheRead": 0, "soFarOut": so_far,
            "lastAt": iso(now - ago), "rest": {"out": rest, "low": None, "high": None}, "closing": False,
            "basis": "phases", "basisLabel": "phases", "phases": phases, "doing": "doing " + name, "wait": False,
            "tabled": None, "readable": True, "credits": None, "backend": None, "task": task or "task " + name,
            "kinds": {}, "basisSentence": None, "band": None, "calls": [], "outByHour": None}


def model(pieces, now, working=4, done=2):
    lanes = [lane("search-fix-q201", now, 182000, h1=12000, rest=60000),
             lane("release-notes-q210", now, 141000, h1=8000, rest=30000),
             lane("cache-warm-q207", now, 96000, h1=5000, rest=40000),
             lane("pr-loop-acme-12", now, 9000, h1=1000, rest=0)][:working]
    lanes += [lane("extra-%02d-q3%02d" % (i, i), now, 1000 * i, h1=100 * i) for i in range(max(0, working - 4))]
    parked = [lane("docs-tidy-q190", now, 410000, state="park", phases={"done": 3, "total": 3}, ago=600),
              lane("release-docs", now, 38000, state="park", phases={"done": 2, "total": 2}, ago=900,
                   task="docs for the 2.4 release (Q210)")][:done]
    parked += [lane("done-%02d" % i, now, 5000, state="park", phases={"done": 1, "total": 1}, ago=1200 + i)
               for i in range(max(0, done - 2))]
    parked.append(lane("old-half", now, 7000, state="park", phases={"done": 1, "total": 3}, ago=300))
    return {"at": iso(now), "scale": 160000, "cells": 20, "extra": {"available": True, "why": None},
            "pinned": [{"name": "theme-tokens-q205", "parked": False, "reason": "Q214 pick a color set",
                        "ageSecs": 7200, "calls": [{"id": "Q214", "question": "pick a color set for dark mode",
                                                    "on": "DECIDE", "human": True}]},
                       {"name": "export-csv-q203", "parked": True, "reason": "Q216", "ageSecs": 2400,
                        "calls": [{"id": "Q216", "question": "ok to drop the old export flag?", "on": "DECIDE",
                                   "human": True}]}],
            "lanes": lanes,
            "parked": {"count": 6, "shown": 1, "hidden": 5, "stopped": 0, "h24Out": 0, "h24CacheRead": 0,
                       "lanes": parked, "waits": []},
            "desks": [dict(lane("ROUTE", now, 240000, h1=1000), doing="routing")],
            "fleet": {"h1": {"out": 77000, "cacheRead": 0}, "h24": {"out": 3300000, "cacheRead": 0}, "soFarOut": 3300000, "soFarLowerBound": False,
                      "restOut": 410000, "restLowerBound": False,
                      "weekly": {"claude": {"leftPercent": 58, "resetsAt": iso(now + 3 * 86400), "stale": False,
                                 "lasts": True, "atReset": None, "why": None},
                                 "codex": {"leftPercent": 92, "resetsAt": iso(now + 5 * 86400), "stale": False,
                                 "lasts": True, "atReset": None, "why": None}},
                      "fitsBeforeReset": True, "outByHour": None},
            "callsView": {"groups": [{"id": "decide", "n": 1, "title": "dark mode and export", "askers": ["DECIDE"],
                                      "calls": [dict(id=q, age=a, question="call " + q, rec="a", options=[],
                                                     unchecked=[], stale=False, urgent=False)
                                                for q, a in (("Q217", "26h"), ("Q214", "2h"), ("Q216", "40m"))]}]},
            # rows as outbox_rows gives them: the ledger state, and the status entry's state and number (#950)
            "outbox": [{"id": "d1", "state": "verified", "status": "waiting", "number": 3},
                       {"id": "d3", "state": "verified", "status": "expired", "number": 2},
                       {"id": "d2", "state": "sent", "status": "sent", "number": 1}],
            "on": list(pieces.ALL)}


class OneGlance(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-info-one-glance-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        old = {k: os.environ.get(k) for k in SAVED}
        oldmods = {k: sys.modules.get(k, "unset") for k in SIBLINGS}

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            for k, v in oldmods.items():
                if v == "unset":
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.addCleanup(restore)
        for k in SAVED:
            os.environ.pop(k, None)
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.state)
        os.environ.update({"HOME": self.dir, "FLEET_STATE": self.state,
                           "FLEET_CONFIG_DIR": os.path.join(self.dir, "config"),
                           "CODEX_HOME": os.path.join(self.dir, "codex"), "FLEET_INFO_COST_CMD": ""})
        for k in SIBLINGS:  # the kit's own fallbacks unless a test stands a sibling in
            sys.modules[k] = None
        import fleet_burn_pane as bp
        import fleet_info_pieces as pieces
        import fleet_info_views as V
        self.bp, self.pieces, self.V, self.g = bp, pieces, V, bp.ASCII
        # #939: a fixed local noon, so a lane parked minutes ago is parked today at any hour the suite runs
        self.now = time.mktime(time.localtime()[:3] + (12, 0, 0, 0, 0, -1))
        self.ran = []
        self.ui = V.UI(self.g)
        self.ui.run = lambda args: self.ran.append(list(args)) or "ran " + " ".join(args)
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for q, text in (("Q201", "fix the search ranking?"), ("Q210", "cut the 2.4 release?")):
                f.write(json.dumps({"id": q, "question": text, "status": "answered"}) + "\n")
        with open(os.path.join(self.state, "decisions-log.jsonl"), "w") as f:
            for q in ("Q201", "Q210", "Q207"):
                f.write(json.dumps({"id": q, "at": iso(self.now - 86400), "verbatim": "a: yes: start a lane"}) + "\n")

    def build(self, **kw):
        m = model(self.pieces, self.now, **kw)
        self.V.info_glance = None
        import fleet_info_glance as gl
        gl.collect(m, self.now)
        return m

    def draw(self, m, st, width, rows=34):
        lines = self.ui.screen(m, width, rows, self.g, st)
        self.assertEqual(len(lines), rows, "the frame is exactly the pane's height")
        for ln in lines:
            self.assertLessEqual(self.V._width(re.sub(r"\x1b\[[0-9;]*m", "", ln)), width, "a line wider than the pane: %r" % ln)
        return "\n".join(lines)

    # ---- the default

    def test_opens_on_one_glance(self):
        st = self.ui.new_state()
        self.assertEqual(st.get("mode"), "simple", "the pane opens on the simple mode")
        m = self.build()
        for width in (100, 48):
            text = self.draw(m, st, width)
            self.assertIn("FLEET", text)
            self.assertIn("NEEDS YOU", text)
            self.assertIn("3 calls", text)
            self.assertNotIn("[1 lanes]", text, "no view bar on the one-glance view")
            for name in ("search-fix-q201", "pr-loop-acme-12", "theme-tokens-q205", "docs-tidy-q190"):
                self.assertIn(name, text, "%s at %d columns" % (name, width))
            self.assertIn("Q214", text)
            self.assertIn("12k/h", text)
            self.assertIn("claude", text)
            self.assertIn("58%", text)
            self.assertIn("yes", text)  # fits before the reset
            self.assertIn("DONE TODAY", text)
            self.assertNotIn("old-half", text, "a parked lane with phases left is not done")
            self.assertIn("77k out", text)
            self.assertIn("3.3M out", text)
        wide = self.draw(m, st, 100)
        self.assertIn("1 draft to send", wide)
        self.assertIn("oldest 26h (Q217)", wide)
        self.assertIn("pick a color set for dark mode", wide)
        self.assertIn("doing search-fix-q201", wide, "doing text on wide panes")
        self.assertNotIn("doing search-fix-q201", self.draw(m, st, 48), "no doing text at phone width")

    def test_oneglance_off_opens_dev_mode(self):
        os.environ["FLEET_INFO_PIECES_OFF"] = "oneglance"
        st = self.V.UI(self.g).new_state()
        self.assertEqual(st.get("mode"), "dev")

    def test_overflow_folds_lists_and_keeps_the_totals(self):
        st = self.ui.new_state()
        m = self.build(working=14, done=12)
        for width in (100, 48):
            text = self.draw(m, st, width)
            self.assertIn("more done today", text)
            self.assertIn("77k out", text, "the out totals stay on screen at %d" % width)
            self.assertIn("codex", text, "the week gauge stays on screen at %d" % width)

    # ---- keys

    def test_d_toggles_dev_mode(self):
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("d", st, m)
        self.assertEqual(st["mode"], "dev")
        self.assertIn("[1 lanes]", self.draw(m, st, 100), "dev mode is today's pane with its view bar")
        self.assertIn("d simple", self.draw(m, st, 100))
        self.ui.apply("d", st, m)
        self.assertEqual(st["mode"], "simple")
        self.assertIn("NEEDS YOU", self.draw(m, st, 100))

    def test_d_in_the_calls_view_still_answers_and_D_goes_back(self):
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("c", st, m)
        self.assertEqual((st["mode"], st["view"]), ("dev", "calls"))
        text = self.draw(m, st, 100)
        self.assertIn("D simple", text, "the calls view names D, since a letter there answers the call")
        self.assertNotIn("d simple", text)
        self.ui.apply("d", st, m)
        self.assertEqual(st["mode"], "dev", "letters answer calls in the calls view")
        self.ui.apply("D", st, m)
        self.assertEqual(st["mode"], "simple")

    def test_d_never_eats_an_outbox_prompt(self):
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("3", st, m)
        self.assertEqual((st["mode"], st["view"]), ("dev", "outbox"))
        self.ui.views[2].sub(st)["prompt"] = ""
        self.ui.apply("d", st, m)
        self.assertEqual(st["mode"], "dev", "a d typed into the outbox prompt stays in it")
        self.assertEqual(self.ran, [])

    def test_enter_attaches_the_selected_lane(self):
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("j", st, m)
        self.assertEqual(st["gsel"], "lane:search-fix-q201")
        self.ui.apply("enter", st, m)
        self.assertEqual(self.ran, [["attach", "search-fix-q201"]])

    def test_quit_asks(self):
        st = self.ui.new_state()
        m = self.build()
        self.assertIsNone(self.ui.apply("q", st, m))
        self.assertIn("quit? y/n", self.draw(m, st, 48))
        self.assertEqual(self.ui.apply("y", st, m), "exit")

    def test_mode_and_tokens_cross_a_reexec(self):
        import fleet_info_pane_reexec as rx
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("d", st, m)
        self.ui.apply("5", st, m)
        carried = json.loads(json.dumps(rx.carry_of(st)))
        fresh = rx.apply_carry(self.ui.new_state(), carried)
        self.assertEqual((fresh["mode"], fresh["view"]), ("dev", "usage"), "a kit update keeps dev mode's view")
        st = self.ui.new_state()
        self.ui.apply("t", st, m)
        fresh = rx.apply_carry(self.ui.new_state(), json.loads(json.dumps(rx.carry_of(st))))
        self.assertEqual((fresh["mode"], fresh["tokens"]), ("simple", "7d"))
        fresh = rx.apply_carry(self.ui.new_state(), {"view": "usage", "mode": "bogus"})
        self.assertEqual(fresh["mode"], "simple", "an old or odd carry keeps the default")

    # ---- tokens by your yes

    def test_t_shows_tokens_by_your_yes_from_the_fallback(self):
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("t", st, m)
        for width in (100, 48):
            text = self.draw(m, st, width)
            self.assertIn("TOKENS BY YOUR YES", text)
            self.assertIn("last 7 days", text)
            for q in ("Q201", "Q210", "Q190"):
                self.assertIn(q, text)
            self.assertIn("182k+~60k", text)
            self.assertIn("fix the search ranking", text, "the call's own question titles it")
            self.assertIn("guessed", text, "the screen says the link is a guess before the launcher records it")
            self.assertIn("yes total", text)
            self.assertNotIn("$", text)
        wide = self.draw(m, st, 100)
        self.assertIn("release-docs", wide, "a lane whose goal text names the Qn joins it")
        self.assertIn("desks and ROUTE 240k", wide)
        self.ui.apply("t", st, m)
        self.assertIn("last 24h", self.draw(m, st, 100))
        self.ui.apply("t", st, m)
        self.assertIn("NEEDS YOU", self.draw(m, st, 100))

    def test_tokens_use_the_launchers_link_when_present(self):
        ld = types.ModuleType("fleet_lane_decisions")
        ld.lanes_by_decision = lambda roster=None: {"Q900": ["cache-warm-q207", "pr-loop-acme-12"]}
        sys.modules["fleet_lane_decisions"] = ld
        st = self.ui.new_state()
        m = self.build()
        self.ui.apply("t", st, m)
        text = self.draw(m, st, 100)
        self.assertIn("Q900", text)
        self.assertNotIn("Q207 ", text.split("LAST 24H")[0], "the launcher's id wins over the name's")
        self.assertNotIn("guessed", text)

    # ---- the sign-in takeover

    def test_signin_takes_over_through_the_view_api(self):
        sv = types.ModuleType("fleet_signin_view")
        calls = []
        nows = []

        def takeover(now=None):  # #858 takes an aware datetime; epoch seconds read as an endless age there
            nows.append(now)
            return {"id": "A42", "site": "tracker.example.com", "for": "export-csv-q203", "match": "47"}

        def lines(state, width, rows, color=False, frame=None, gfx="text", picture=True, now=None, note=""):
            calls.append((width, rows, frame, gfx, picture))
            return ["LADDER from the view for %s" % state["for"]]
        sv.takeover, sv.lines = takeover, lines
        sv.keys = lambda token, state: "keys %s" % token
        sys.modules["fleet_signin_view"] = sv
        st = self.ui.new_state()
        m = self.build()
        for width in (100, 48):
            text = self.draw(m, st, width)
            self.assertIn("sign-in in progress", text)
            self.assertIn("LADDER from the view for export-csv-q203", text)
            self.assertNotIn("NEEDS YOU", text)
        self.assertEqual(calls[0], (100, 30, None, "text", False), "text only: the picture is signin-view's")
        self.assertIsNotNone(nows[0].tzinfo, "now goes over as an aware datetime")
        self.assertLess(abs(nows[0].timestamp() - self.now), 5)
        self.ui.apply("l", st, m)
        self.assertEqual(st["status"], "keys l")
        sv.takeover = lambda now=None: None
        self.ui.m = m
        self.assertTrue(self.ui.idle(st, lambda: False), "the sign-in ending redraws")
        self.assertIn("NEEDS YOU", self.draw(m, st, 100), "the pane is handed back")

    def test_signin_stand_in_from_the_slot(self):
        auth = os.path.join(self.state, "auth")
        os.makedirs(auth)
        with open(os.path.join(auth, "slot.json"), "w") as f:
            json.dump({"id": "A42", "at": iso(self.now - 30), "by": "AUTH", "for": "export-csv-q203",
                       "what": "tracker sign-in", "flow": "totp"}, f)
        with open(os.path.join(auth, "auth-log.jsonl"), "w") as f:
            f.write(json.dumps({"id": "A42", "at": iso(self.now - 30), "event": "started", "for": "export-csv-q203",
                                "what": "tracker sign-in", "flow": "totp"}) + "\n")
            f.write(json.dumps({"id": "A42", "at": iso(self.now - 20), "event": "number-shown", "match": "47"}) + "\n")
        st = self.ui.new_state()
        m = self.build()
        text = self.draw(m, st, 48)
        self.assertIn("SIGN-IN", text)
        self.assertIn("NUMBER TO MATCH", text)
        self.assertIn("########", text, "the number in big digits")
        self.assertIn("export-csv-q203", text)
        self.assertIn("stand-in", text)
        with open(os.path.join(auth, "auth-log.jsonl"), "a") as f:
            f.write(json.dumps({"id": "A42", "at": iso(self.now - 5), "event": "ended"}) + "\n")
        self.ui.m = m
        self.assertTrue(self.ui.idle(st, lambda: False), "the sign-in ending redraws")
        self.assertIn("NEEDS YOU", self.draw(m, st, 48), "an ended sign-in hands the pane back")

    def test_a_failing_view_never_holds_the_pane(self):
        sv = types.ModuleType("fleet_signin_view")

        def boom(now=None):
            raise RuntimeError("broken")
        sv.takeover, sv.lines = boom, lambda *a, **k: []
        sys.modules["fleet_signin_view"] = sv
        self.assertIn("NEEDS YOU", self.draw(self.build(), self.ui.new_state(), 100))

    def test_a_stale_slot_takes_nothing_over(self):
        auth = os.path.join(self.state, "auth")
        os.makedirs(auth)
        with open(os.path.join(auth, "slot.json"), "w") as f:
            json.dump({"id": "A1", "at": iso(self.now - 7200), "by": "AUTH", "what": "old"}, f)
        st = self.ui.new_state()
        self.assertIn("NEEDS YOU", self.draw(self.build(), st, 100))

    # ---- THIS WEEK: a credit plan (Kiro) beside the weekly accounts (issue #911)

    def week_block(self, text):
        lines = text.split("\n")
        start = next(i for i, ln in enumerate(lines) if "THIS WEEK" in ln or ln.startswith("WEEK "))
        block = []
        for ln in lines[start:]:
            if not ln.strip():
                break
            block.append(ln)
        return block

    def kiro_model(self, reading=True, extra=()):
        """The model with view 5's subscription rows, the kiro one from the kit's own kiro_row on a saved reading
        (4321.5 of 5000 used, 14% left, the reset 13 days out)."""
        import fleet_usage_subs as subs
        if reading:
            with open(os.path.join(self.state, "kiro-usage.json"), "w") as f:
                json.dump({"at": iso(self.now - 420), "checkedAt": iso(self.now - 420), "percent": 86.4,
                           "plan": 5000.0, "resetsAt": iso(self.now + 13 * 86400), "state": "ok",
                           "used": 4321.5}, f)
        m = self.build()
        m["subs"] = [{"id": "sub:claude", "name": "claude", "limit": "7d plan", "left": None, "reset": None,
                      "users": ["c1"], "reader": True, "stale": False, "why": None, "used": None, "age": None},
                     subs.kiro_row(self.now, ["k1"], None)] + list(extra)
        return m

    def test_kiro_credits_show_in_this_week(self):
        st = self.ui.new_state()
        m = self.kiro_model()
        for width in (100, 48):
            block = self.week_block(self.draw(m, st, width))
            kiro = [ln for ln in block if "kiro" in ln]
            self.assertEqual(len(kiro), 1, "one kiro line in THIS WEEK at %d columns: %r" % (width, block))
            self.assertIn("14%", kiro[0], "what is left of the plan")
            self.assertEqual(sum("claude" in ln for ln in block), 1, "claude is not drawn twice: %r" % block)
            self.assertTrue(any("codex" in ln for ln in block))
        wide = [ln for ln in self.week_block(self.draw(m, st, 100)) if "kiro" in ln][0]
        self.assertIn("14% left", wide)
        self.assertIn("resets " + time.strftime("%b %d", time.localtime(self.now + 13 * 86400)), wide,
                      "a monthly plan names its reset day")
        self.assertIn("all goals fit before the reset: yes", "\n".join(self.week_block(self.draw(m, st, 100))))

    def test_kiro_without_a_reading_is_still_named(self):
        st = self.ui.new_state()
        block = self.week_block(self.draw(self.kiro_model(reading=False), st, 100))
        kiro = [ln for ln in block if "kiro" in ln]
        self.assertEqual(len(kiro), 1, "a kiro lane with no reading still shows: %r" % block)
        self.assertIn("no reading", kiro[0])

    def test_only_the_credit_plan_joins_the_weekly_accounts(self):
        st = self.ui.new_state()

        def row(rid, name, left):
            return {"id": rid, "name": name, "limit": "?", "left": left, "reset": None, "users": ["x1"],
                    "reader": left != "no reader", "stale": False, "why": None, "used": None, "age": None}
        extra = [row("sub:opencode:openrouter", "opencode openrouter", "no reader"),
                 row("sub:claude:proxied", "claude proxied", "-"), row("sub:claude:acct2", "account 2", "40%"),
                 row("sub:agy:agy", "agy", "no reader")]
        block = self.week_block(self.draw(self.kiro_model(extra=extra), st, 100))
        for name in ("openrouter", "claude proxied", "account 2", "agy"):
            self.assertFalse(any(name in ln for ln in block), "%s stays in view 5: %r" % (name, block))
        self.assertEqual([ln.split()[0 if i else 2] for i, ln in enumerate(block[:-1])], ["claude", "codex", "kiro"])

    def test_kiro_alone_draws_this_week_without_a_fit_line(self):
        st = self.ui.new_state()
        m = self.kiro_model()
        m["fleet"]["weekly"] = {}
        m["fleet"]["fitsBeforeReset"] = None
        block = self.week_block(self.draw(m, st, 100))
        self.assertTrue(any("kiro" in ln and "14% left" in ln for ln in block), block)
        self.assertFalse(any("all goals fit" in ln for ln in block), "the fit line is about the weekly reset")

    # ---- the cost line

    def write_cost(self, d):
        path = os.path.join(self.state, "info-pane")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "cost-doctor.json"), "w") as f:
            json.dump(d, f)

    def test_cost_line_from_the_doctor_json(self):
        doc = {"seats": [{"seat": "ROUTE", "tokens": {"in": 0, "cacheWrite": 100000, "cacheRead": 900000, "out": 0},
                          "cacheWaste": {"tokens": 50000, "cacheWrite": 100000}},
                         {"seat": "lane-a", "tokens": {"in": 0, "cacheWrite": 0, "cacheRead": 0, "out": 200000},
                          "cacheWaste": {"tokens": 0, "cacheWrite": 0}}],
               "findings": [{"check": "C1"}, {"check": "C4"}]}
        self.write_cost({"ranAt": self.now, "ok": doc, "why": None})
        st = self.ui.new_state()
        text = self.draw(self.build(), st, 100)
        self.assertIn("cost 24h 1.2M tokens", text)
        self.assertIn("rebuild 50%", text)
        self.assertIn("top ROUTE 1M, lane-a 200k", text)
        self.assertIn("2 findings", text)
        self.assertIn("2 findings", self.draw(self.build(), st, 48))

    def test_no_cost_line_when_the_verb_is_absent(self):
        self.write_cost({"ranAt": self.now, "ok": None, "why": "absent"})
        self.assertNotIn("cost", self.draw(self.build(), self.ui.new_state(), 100))

    def test_cost_run_reads_exit_1_and_marks_exit_2_absent(self):
        import fleet_info_glance as gl
        script = os.path.join(self.dir, "doctor.sh")
        with open(script, "w") as f:
            f.write('#!/bin/sh\necho \'{"seats": [], "findings": [{"check": "C1"}]}\'\nexit 1\n')
        os.chmod(script, 0o755)
        os.environ["FLEET_INFO_COST_CMD"] = script
        self.assertEqual(gl.run_cost(self.now)["ok"]["findings"], [{"check": "C1"}])
        self.assertEqual(gl.read_cost()["ok"]["findings"][0]["check"], "C1")
        with open(script, "w") as f:
            f.write("#!/bin/sh\necho 'unknown verb: cost' >&2\nexit 2\n")
        self.assertEqual(gl.run_cost(self.now)["why"], "absent")
        self.assertFalse(gl.refresh_cost(self.now + 10, spawn=False), "a fresh run is not repeated")
        self.assertTrue(gl.refresh_cost(self.now + gl.COST_EVERY + 1, spawn=False))
        self.assertFalse(gl.refresh_cost(self.now + gl.COST_EVERY + 2, spawn=False), "the lock holds a running one")


if __name__ == "__main__":
    unittest.main()
