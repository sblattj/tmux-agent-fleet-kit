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

    def test_decide_is_typed_with_the_default_no_type_roles(self):
        self.assertNotIn("FLEET_NO_TYPE_ROLES", self.env)
        import fleet_mesh
        self.assertTrue(fleet_mesh.no_type({"role": "decide"}))  # the default would refuse a wake
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/DECIDE/input", {"text": "901a", "submit": True})
        self.assertEqual(code, 200, body)
        self.assertIn("> 901a", self.panes()["%3"]["lines"])

    def test_codex_pane_gets_send_keys_literal(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-codex/input", {"text": "-run tests", "submit": True})
        self.assertEqual(code, 200, body)
        w = self.writes()
        self.assertEqual(w[0], ["send-keys", "-t", "%9", "-l", "--", "-run tests"])
        self.assertFalse(any(a[0] in ("set-buffer", "paste-buffer") for a in w))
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
        import fleet_ui_input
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
        self.assertEqual(self.row("%2"), " ❯ hiZ")  # left as it is, nothing deleted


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
