#!/usr/bin/env python3
# own-tmux: the ui harness's stub tmux, no real server (kill-server appears only as rejected input)
"""fleet ui /api/v1 screen, input, keys and tell (lib/fleet_ui_input.py, docs/ui/api-v1.md, refs #124), on the fixture
harness (test/ui_harness.py): temp FLEET_STATE, the stub tmux, never the live fleet.
Run: python3 -m unittest test.test_ui_input -v"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

WRITES = ("send-keys", "set-buffer", "paste-buffer")


class Base(UiCase):
    def writes(self):
        return [a for a in self.tmux_calls() if a and a[0] in WRITES]

    def row(self, pane, i=None):
        p = self.panes()[pane]
        return p["lines"][p["cursor"][1] if i is None else i]

    def set_panes(self, d):
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)

    def inbox(self, name):
        path = os.path.join(self.state, "inbox", name + ".jsonl")
        with open(path, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]


class TestInput(Base):
    def test_route_typed_by_bracketed_paste_then_enter_after_readback(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/ROUTE/input", {"text": "status please", "submit": True})
        self.assertEqual((code, body), (200, {"ok": True, "detail": "typed"}))
        lines = self.panes()["%2"]["lines"]
        self.assertIn("> status please", lines)  # the stub moved the submitted box up
        self.assertEqual(self.row("%2"), " ❯ ")  # and the box is empty again
        w = self.writes()
        self.assertEqual([a[0] for a in w], ["set-buffer", "paste-buffer", "send-keys"])
        self.assertEqual(w[0][-1], "status please")
        self.assertIn("-p", w[1])  # bracketed
        self.assertEqual(w[2], ["send-keys", "-t", "%2", "Enter"])
        # Enter came only after a read of the box that already held the text
        calls = self.tmux_calls()
        paste_i = calls.index(w[1])
        enter_i = calls.index(w[2])
        self.assertTrue(any(a[0] == "capture-pane" for a in calls[paste_i + 1:enter_i]))

    def test_submit_false_types_without_enter(self):
        code, body = __import__("fleet_ui_input").type_input(self.ctx(), "ROUTE", "draft", False)
        self.assertEqual((code, body["ok"]), (200, True))
        self.assertEqual(self.row("%2"), " ❯ draft")
        self.assertNotIn(["send-keys", "-t", "%2", "Enter"], self.writes())

    def test_box_with_the_humans_text_is_409_and_nothing_is_sent(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-docs/input", {"text": "hello", "submit": True})
        self.assertEqual((code, body["error"]), (409, "busy"))
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.row("%8"), " ❯ half typed by the human")

    def test_gone_parked_unknown_and_empty(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-gone/input", {"text": "x"})
            self.assertEqual((code, body["error"]), (404, "no_pane"))
            code, body, _ = h.post("/api/v1/lanes/demo-parked/input", {"text": "x"})
            self.assertEqual((code, body["error"]), (422, "not_live"))
            code, body, _ = h.post("/api/v1/lanes/nobody/input", {"text": "x"})
            self.assertEqual((code, body["error"]), (404, "no_lane"))
            code, body, _ = h.post("/api/v1/lanes/ROUTE/input", {"text": "   "})
            self.assertEqual((code, body["error"]), (400, "empty"))
        self.assertEqual(self.writes(), [])

    def test_decide_is_typed_when_that_is_on_with_the_default_no_type_roles(self):
        self.assertNotIn("FLEET_NO_TYPE_ROLES", self.env)
        import fleet_mesh
        self.assertTrue(fleet_mesh.no_type({"role": "decide"}))  # the default would refuse a wake
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/DECIDE/input", {"text": "901a", "submit": True})
            self.assertEqual((code, body["error"]), (403, "decide_typing_off"))  # test_ui_decide_typing.py has the rest
            with open(os.path.join(self.state, "ui-decide-typing.json"), "w") as f:
                f.write('{"on": true}')
            code, body, _ = h.post("/api/v1/lanes/DECIDE/input", {"text": "901a", "submit": True})
        self.assertEqual(code, 200, body)
        self.assertIn("> 901a", self.panes()["%3"]["lines"])

    def test_codex_pane_gets_a_bracketed_paste(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-codex/input", {"text": "-run tests", "submit": True})
        self.assertEqual(code, 200, body)
        w = self.writes()
        # #1001: Codex takes typed keys for a paste still going on, and an Enter right behind them for a new line
        self.assertEqual([a[0] for a in w], ["set-buffer", "paste-buffer", "send-keys"])
        self.assertEqual((w[0][-2:], "-p" in w[1]), (["--", "-run tests"], True))
        self.assertIn("> -run tests", self.panes()["%9"]["lines"])

    def test_held_pane_lock_is_409(self):
        import fleet_mesh
        import fleet_ui_input
        fleet_ui_input.LOCK_WAIT = 0.2
        try:
            with fleet_mesh._PaneLock("%2") as got:
                self.assertTrue(got)
                with self.assertRaises(fleet_ui_input.ApiError) as cm:
                    fleet_ui_input.type_input(self.ctx(), "ROUTE", "hi", True)
        finally:
            fleet_ui_input.LOCK_WAIT = 2.0
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "busy"))
        self.assertEqual(self.writes(), [])

    def test_box_reading_other_text_after_typing_gets_no_enter(self):
        import fleet_claude_box
        import fleet_ui_input
        for k in ("ECHO_SEC", "CLEAR_SEC"):
            self.addCleanup(setattr, fleet_claude_box, k, getattr(fleet_claude_box, k))
            setattr(fleet_claude_box, k, 0.6)
        real = fleet_ui_input._send_text

        def human_too(ctx, pane, text, paste):  # the human's key lands in the same moment as ours
            ok = real(ctx, pane, text, paste)
            real(ctx, pane, "Z", False)
            return ok
        fleet_ui_input._send_text = human_too
        try:
            with self.assertRaises(fleet_ui_input.ApiError) as cm:
                fleet_ui_input.type_input(self.ctx(), "ROUTE", "hi", True)
        finally:
            fleet_ui_input._send_text = real
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "busy"))
        self.assertNotIn(["send-keys", "-t", "%2", "Enter"], self.writes())
        self.assertIn("Z", self.row("%2"))  # the person's key is never deleted


# Made-up text in the shape of a real long message: over 1,000 characters, curly quotes, blank lines.
GARDEN = ("Water the \u201cnorth\u201d bed twice a day while it\u2019s hot; the tomatoes by the wall dry out first and the "
          "beans cope. " * 5).strip() + "\n\n" + (
          "Order more twine before Friday, the shop\u2019s closed at weekends (ask for the green one).  Two blanks, a "
          "C:\\path and a $HOME stay as typed. " * 4).strip() + "\n\n\n- hose\n- rake\n  - the small one\n\nSee you \u201csoon\u201d"


class TestLongTextIntoClaude(Base):
    """Issue #998, on the stub's Claude Code box: a big paste becomes a placeholder, long text wraps and scrolls."""

    def setUp(self):
        super().setUp()
        import fleet_claude_box
        for k, v in (("ECHO_SEC", 1.0), ("STILL_SEC", 0.15)):
            self.addCleanup(setattr, fleet_claude_box, k, getattr(fleet_claude_box, k))
            setattr(fleet_claude_box, k, v)

    def box(self, cols=100, rows=40, pane="%2", **knobs):
        d = self.panes()
        d[pane] = {"lines": ["idle", "", "\u2500" * cols, "\u276f\u00a0", "\u2500" * cols], "cols": cols, "rows": rows,
                   "cursor": [2, 3], "box": dict({"items": [], "at": 0, "sent": [], "pastes": 0}, **knobs)}
        self.set_panes(d)

    def now(self, pane="%2"):
        b = self.panes()[pane]["box"]
        return b["sent"], "".join(b["items"])

    def post(self, text, lane="ROUTE"):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/%s/input" % lane, {"text": text, "submit": True})
        return code, body

    def test_a_long_many_line_text_arrives_once_word_for_word(self):
        self.assertGreater(len(GARDEN), 1000)
        for cols, rows in ((120, 50), (60, 40), (40, 30), (80, 12)):
            self.box(cols, rows)
            self.assertEqual(self.post(GARDEN), (200, {"ok": True, "detail": "typed"}), (cols, rows))
            self.assertEqual(self.now(), ([GARDEN], ""), (cols, rows))

    def test_a_blank_line_and_a_narrow_pane_were_refused_too(self):
        for cols, text in ((120, "one\n\ntwo"), (60, ("plain words that wrap " * 30).strip()[:700].strip())):
            self.box(cols)
            self.assertEqual(self.post(text)[0], 200, text[:20])
            self.assertEqual(self.now(), ([text], ""))

    def test_a_text_many_times_the_panes_height_arrives(self):
        import fleet_ui_input
        self.box(120, 50)
        text = "".join("%d, " % i + ("\n\n" if i % 50 == 0 else "") for i in range(1, 2000))[:6000]
        text = text.strip()
        self.assertEqual(fleet_ui_input.type_input(self.ctx(), "ROUTE", text, True)[0], 200)
        self.assertEqual(self.now(), ([text], ""))

    def test_a_long_answer_to_a_call_arrives_once(self):
        import fleet_ui_calls
        self.box(pane="%3")
        answer = " ".join(GARDEN.split())
        code, body = fleet_ui_calls.answer(self.ctx(), "Q901", None, GARDEN)
        self.assertEqual((code, body["typed"]), (200, "Q901: " + answer))
        self.assertEqual(self.now("%3"), (["Q901: " + answer], ""))

    def test_line_ends_control_characters_and_a_last_backslash(self):
        self.box()
        self.assertEqual(self.post("a\r\nb\x1b[201~c \\")[0], 200)
        self.assertEqual(self.now(), (["a\nb[201~c \\"], ""))

    def test_a_persons_key_at_the_same_moment_stops_the_send_and_stays(self):
        for cols, rows, ks in ((120, 50, (0, 2)), (80, 12, (1, 3))):
            for k in ks:
                for keys in ("Z", "hey"):
                    self.box(cols, rows, human=[k, keys])
                    code, body = self.post(GARDEN)
                    self.assertEqual((code, body.get("error")), (409, "busy"), (cols, k, keys))
                    self.assertIn("Something else was typed", body["detail"])
                    self.assertEqual(self.now(), ([], keys), (cols, k))  # nothing sent, ours gone, theirs kept
        self.assertNotIn("Enter", [a[-1] for a in self.writes()])

    def test_a_persons_key_inside_text_that_repeats_itself_is_still_found(self):
        import fleet_claude_box as fcb
        unit = "twenty letters here."
        cells = [(ch, 0, i) for i, ch in enumerate(unit * 2 + "a" + unit)]  # the rows on screen of unit * 3, "a", unit
        box = fcb.Box(cells, cells, True, (0, 0))
        hit = fcb.foreign(box, unit * 3, unit, lambda t: t)
        self.assertEqual(hit, ("a", "between"))

    def test_shell_mode_reads_the_exclamation_mark_as_text(self):
        import fleet_claude_box as fcb
        import fleet_mesh
        rule = "\u2500" * 40
        box = fcb.parse(fleet_mesh, "\n".join(["idle", rule, "!\u00a0echo one", "  echo two", rule]), 10, 3)
        self.assertTrue(fcb.holds(box, "", "!echo one\necho two", fleet_mesh._squash))
        self.assertFalse(fcb.holds(box, "", "echo one\necho two", fleet_mesh._squash))  # a person's own "!" stops the send

    def test_a_persons_words_that_wrap_over_rows_stay_and_ours_go(self):
        for k, keys in ((1, "wait"), (2, "a whole sentence that runs over more than one row"), (9, "no wait")):
            for cols, rows in ((80, 12), (40, 30)):
                self.box(cols, rows, human=[k, keys])
                code, body = self.post(GARDEN)
                self.assertEqual(code, 409)
                self.assertNotIn("may still", body["detail"])
                self.assertEqual(self.now(), ([], keys), (cols, k))

    def test_cursor_steps_count_drawn_characters(self):
        import fleet_claude_box as fcb
        for text, n in (("ab\ncd", 5), ("\U0001f44d\U0001f3fd!", 2), ("\U0001f468\u200d\U0001f469\u200d\U0001f467", 1),
                        ("\U0001f1fa\U0001f1f8\U0001f1fa\U0001f1f8", 2), ("e\u0301\u732b", 2), ("\u2764\ufe0f", 1),
                        ("\u0928\u093f", None)):
            self.assertEqual(fcb.steps(text), n, ascii(text))

    def test_a_persons_key_after_the_last_piece_stops_the_send(self):
        import fleet_claude_box
        n = len(fleet_claude_box.pieces(GARDEN, 120, 50))
        self.box(120, 50, human=[n, "x"])
        self.assertEqual(self.post(GARDEN)[0], 409)
        self.assertEqual(self.now(), ([], "x"))

    def test_keys_that_cannot_be_told_apart_are_left_and_the_reply_says_so(self):
        text = "\u0928\u093f " + GARDEN  # marks whose cursor steps are not known: no delete on a guess
        self.box(120, 50, human=[0, "mine"])
        code, body = self.post(text)
        self.assertEqual(code, 409)
        self.assertIn("may still be in its input box", body["detail"])
        sent, left = self.now()
        self.assertEqual(sent, [])
        self.assertIn("mine", left)

    def test_a_lost_piece_is_taken_back_and_typed_again_once(self):
        self.box(eat=[2])
        self.assertEqual(self.post(GARDEN)[0], 200)
        self.assertEqual(self.now(), ([GARDEN], ""))

    def test_a_box_that_keeps_losing_text_is_left_empty(self):
        self.box(eat=list(range(2, 60)))
        code, body = self.post(GARDEN)
        self.assertEqual((code, body["error"]), (409, "busy"))
        self.assertEqual(self.now(), ([], ""))

    def test_a_placeholder_is_never_sent_and_is_taken_back(self):
        import fleet_claude_box
        import fleet_ui_input
        self.addCleanup(setattr, fleet_claude_box, "PIECE_NEWLINES", fleet_claude_box.PIECE_NEWLINES)
        fleet_claude_box.PIECE_NEWLINES = 9  # as if a newer Claude Code used a lower limit
        self.box()
        with self.assertRaises(fleet_ui_input.ApiError) as cm:
            fleet_ui_input.type_input(self.ctx(), "ROUTE", "a\nb\nc\nd\ne", True)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(self.now(), ([], ""))

    def test_an_enter_that_does_not_send_leaves_nothing_behind(self):
        import fleet_claude_box
        import fleet_ui_input
        self.addCleanup(setattr, fleet_claude_box, "SUBMIT_SEC", fleet_claude_box.SUBMIT_SEC)
        fleet_claude_box.SUBMIT_SEC = 0.3
        self.box(deaf=True)
        with self.assertRaises(fleet_ui_input.ApiError) as cm:
            fleet_ui_input.type_input(self.ctx(), "ROUTE", GARDEN, True)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "unsure"))  # Enter may still land
        self.assertIn("did not react to Enter", cm.exception.detail)
        self.assertEqual(self.now(), ([], ""))

    def test_text_already_in_the_box_stays_and_nothing_is_typed(self):
        self.box(items=list("half a line"), at=11)
        d = self.panes()
        d["%2"]["lines"][3] = "\u276f\u00a0half a line"
        d["%2"]["cursor"] = [13, 3]
        self.set_panes(d)
        code, body = self.post(GARDEN)
        self.assertEqual((code, self.now()), (409, ([], "half a line")))
        self.assertEqual(self.writes(), [])


class TestKeys(Base):
    def test_allowlist_is_sent_in_order(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-codex/keys",
                                   {"keys": ["C-u", {"literal": "y"}, "Enter", "C-c"]})
        self.assertEqual((code, body), (200, {"ok": True}))
        self.assertEqual(self.writes(), [["send-keys", "-t", "%9", "C-u"],
                                         ["send-keys", "-t", "%9", "-l", "--", "y"],
                                         ["send-keys", "-t", "%9", "Enter", "C-c"]])

    def test_every_allowed_name_passes(self):
        import fleet_ui_input
        names = "Enter Escape Tab BSpace Up Down Left Right PageUp PageDown Home End C-c C-d C-l C-u C-r Space"
        self.assertEqual(fleet_ui_input.keys(self.ctx(), "WATCH", names.split()), (200, {"ok": True}))

    def test_anything_else_is_bad_key_and_nothing_is_sent(self):
        bad = [["Enter", "C-x"], ["kill-server"], [{"literal": "x" * 513}], [{"literal": ""}],
               [{"literal": "y", "extra": 1}], [5], [], "Enter", None, [["Enter"]]]
        with self.hub() as h:
            for k in bad:
                code, body, _ = h.post("/api/v1/lanes/ROUTE/keys", {"keys": k})
                self.assertEqual((code, body.get("error")), (400, "bad_key"), k)
            code, body, _ = h.post("/api/v1/lanes/ROUTE/keys", {"keys": [{"literal": "x" * 512}]})
            self.assertEqual(code, 200)
        self.assertEqual(len(self.writes()), 1)

    def test_gone_and_parked(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-gone/keys", {"keys": ["Enter"]})
            self.assertEqual((code, body["error"]), (404, "no_pane"))
            code, body, _ = h.post("/api/v1/lanes/demo-parked/keys", {"keys": ["Enter"]})
            self.assertEqual((code, body["error"]), (422, "not_live"))
        self.assertEqual(self.writes(), [])


class TestScreen(Base):
    def test_screen_shape_and_values(self):
        with self.hub() as h:
            code, body, headers = h.get("/api/v1/lanes/demo-codex/screen?lines=50")
            self.assertEqual(code, 200, body)
            assert_shape(self, body, example("screen"), NULLABLE["screen"])
            self.assertEqual((body["lane"], body["pane"], body["cols"], body["rows"]), ("demo-codex", "%9", 100, 40))
            self.assertEqual(body["cursor"], {"x": 3, "y": 2})
            self.assertEqual(body["text"], "codex ready\n\n › ")
            self.assertEqual(headers.get("ETag"), '"%s"' % body["rev"])
            cap = [a for a in self.tmux_calls() if a[0] == "capture-pane"][-1]
            self.assertEqual(cap, ["capture-pane", "-p", "-e", "-J", "-t", "%9", "-S", "-50"])
            # same screen: 304; a changed screen: a new rev
            code, _, _ = h.get("/api/v1/lanes/demo-codex/screen?lines=50", headers={"If-None-Match": headers["ETag"]})
            self.assertEqual(code, 304)
            h.post("/api/v1/lanes/demo-codex/keys", {"keys": [{"literal": "x"}]})
            code, body2, _ = h.get("/api/v1/lanes/demo-codex/screen?lines=50", headers={"If-None-Match": headers["ETag"]})
            self.assertEqual(code, 200)
            self.assertNotEqual(body2["rev"], body["rev"])
            self.assertTrue(body2["text"].endswith(" › x"))

    def test_screen_gone_parked_unknown(self):
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/lanes/demo-gone/screen")
            self.assertEqual((code, body["error"]), (404, "no_pane"))
            code, body, _ = h.get("/api/v1/lanes/demo-parked/screen")
            self.assertEqual((code, body["error"]), (422, "not_live"))
            code, body, _ = h.get("/api/v1/lanes/nobody/screen")
            self.assertEqual((code, body["error"]), (404, "no_lane"))


class TestTell(Base):
    def test_tell_appends_one_line_from_human_to_route(self):
        before = self.inbox("ROUTE")
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/tell", {"lane": "demo-api", "text": "please look at the api lane"})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertIn("delivered human -> ROUTE", body["detail"])
        after = self.inbox("ROUTE")
        self.assertEqual(len(after), len(before) + 1)
        rec = after[-1]
        self.assertEqual((rec["from"], rec["to"], rec["text"]),
                         ("human", "ROUTE", "[ui, about demo-api] please look at the api lane"))

    def test_tell_without_a_lane_and_through_fleet_mesh_deliver(self):
        import fleet_mesh
        import fleet_ui_input
        seen = []
        real = fleet_mesh.deliver
        fleet_mesh.deliver = lambda frm, to, text, native_ok=False: seen.append((frm, to, text)) or "delivered x"
        try:
            code, body = fleet_ui_input.tell(self.ctx(), None, "general note")
        finally:
            fleet_mesh.deliver = real
        self.assertEqual((code, body), (200, {"ok": True, "detail": "delivered x"}))
        self.assertEqual(seen, [("human", "ROUTE", "[ui] general note")])

    def test_tell_refuses_empty_and_a_bad_lane(self):
        before = self.inbox("ROUTE")
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/tell", {"lane": "x", "text": " "})
            self.assertEqual((code, body["error"]), (400, "empty"))
            code, body, _ = h.post("/api/v1/tell", {"lane": "a] [b", "text": "hi"})
            self.assertEqual((code, body["error"]), (400, "bad_body"))
        self.assertEqual(self.inbox("ROUTE"), before)

    def test_tell_never_writes_another_state_dir(self):
        import fleet_ui_api
        import fleet_ui_input
        other = fleet_ui_api.Ctx(os.path.join(self.tmp, "elsewhere"), self.projects)
        with self.assertRaises(fleet_ui_api.ApiError) as cm:
            fleet_ui_input.tell(other, None, "hi")
        self.assertEqual(cm.exception.code, "state_mismatch")


class TestFeatures(Base):
    def test_health_lists_the_four_features(self):
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/health")
        for f in ("screen", "input", "keys", "tell"):
            self.assertIn(f, body["features"])


if __name__ == "__main__":
    unittest.main()
