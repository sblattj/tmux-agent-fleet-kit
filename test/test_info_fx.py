"""Issue #683, decision Q989: the info pane's red alert and send animation, in process.

The frames (lib/fleet_info_fx.py), the alert rows and their DECIDE line (lib/fleet_info_pane_send.py alert()), the
refusal codes fleet_outbox's pane_check turns into alerts, and the outbox view's triggers: a send N that records its
approval starts the animation, a refusal or a changed draft doesn't; the pane's own key mark going bad or its key
count moving raises one alert per change. NO_COLOR (color False) gives plain text; the `motion` piece off holds both
still. Nothing here starts tmux or reaches the mesh: the tmux and the DECIDE line are fakes, and FLEET_STATE is a
mktemp dir set before the outbox module is imported. tmux and the real DECIDE line are in test/test_info_pane_send.py.

Run: python3 -m unittest test/test_info_fx.py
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

T = os.path.realpath(tempfile.mkdtemp(prefix="fleet-info-fx-"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_env import LANE_ENV  # noqa: E402  issue #720
for k in LANE_ENV + ("FLEET_INFO_PIECES_OFF", "FLEET_ROLES_FILE"):
    os.environ.pop(k, None)
os.environ.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home",
                  FLEET_CLAUDE_HOME=T + "/claude")
for d in ("state/outbox", "config", "home", "claude"):
    os.makedirs(os.path.join(T, d), exist_ok=True)

import fleet_info_fx as fx  # noqa: E402
import fleet_info_pane_send as ips  # noqa: E402
import fleet_outbox as ob  # noqa: E402
import fleet_info_views as views  # noqa: E402

ESC = "\x1b"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def tearDownModule():
    shutil.rmtree(T, True)


def plain(s):
    return ANSI.sub("", s)


class Frames(unittest.TestCase):
    def test_send_frame_fills_the_pane_and_keeps_to_its_width(self):
        for width, rows in ((80, 24), (30, 6), (12, 5)):
            for t in (0.0, 0.5, 1.1):
                for color in (False, True):
                    lines = fx.send_frame(width, rows, t, color, True)
                    self.assertEqual(len(lines), rows, (width, rows, t))
                    self.assertTrue(all(len(plain(x)) <= width for x in lines), (width, rows, t, lines))
                    if not color:
                        self.assertFalse(any(ESC in x for x in lines), lines)
        print("PASS the send frame is exactly the pane's rows, within its width, and plain with no color")

    def test_motion_moves_the_envelope_and_motion_off_holds_it_still(self):
        moving = [fx.send_frame(80, 24, t, False, True) for t in (0.0, 0.4, 0.8)]
        self.assertEqual(len({"\n".join(f) for f in moving}), 3)
        at = [next(x for x in f if ".---------." in x).index(".---------.") for f in moving]
        self.assertEqual(at, sorted(at))
        self.assertLess(at[0], at[-1])
        still = [fx.send_frame(80, 24, t, False, False) for t in (0.0, 0.4, 0.8, 1.1)]
        self.assertEqual(len({"\n".join(f) for f in still}), 1)
        self.assertIn("approved: OUTBOX sends it once", "\n".join(still[0]))
        self.assertFalse(fx.moving({"kind": "send", "t0": 0}, 0.3, False))
        self.assertTrue(fx.moving({"kind": "send", "t0": 0}, 0.3, True))
        print("PASS motion on: the envelope flies left to right; motion off: one still frame")

    def test_the_send_frame_shows_nothing_of_the_frame_under_it(self):
        under = ["draft-42 teams room-secret  the notes are up"] * 24
        out = fx.overlay(under, {"kind": "send", "t0": 10.0}, 80, 24, 10.5, False, True)
        self.assertNotIn("draft-42", "\n".join(out))
        self.assertNotIn("room-secret", "\n".join(out))
        self.assertEqual(fx.overlay(under, {"kind": "send", "t0": 10.0}, 80, 24, 10.0 + fx.SEND_SECS + 0.01, False, True),
                         under)
        print("PASS the animation hides the draft's id, recipient and text, and the view comes back after it")

    def test_alert_banner_plain_and_colored(self):
        under = ["INFO  1h 2k  24h 9k", "[3 outbox]", "  row", "status", "keys line"]
        effect = {"kind": "alert", "t0": 0.0, "reason": ips.ALERT_REASONS["keys"], "told": True}
        out = fx.overlay(under, effect, 120, 5, 0.1, False, True)
        self.assertTrue(out[0].startswith("!! REFUSED: keys a tmux command put into the info pane"), out[0])
        self.assertTrue(out[0].endswith("DECIDE was told !!"), out[0])
        self.assertFalse(any(ESC in x for x in out), out)
        self.assertEqual(out[1:], under[1:])
        red = fx.overlay(under, effect, 120, 5, 0.1, True, True)
        self.assertTrue(red[0].startswith(fx.RED), red[0])
        self.assertTrue(red[-1].startswith(fx.RED) and plain(red[-1]).startswith("keys line"), red[-1])
        self.assertTrue(all(len(plain(x)) <= 120 for x in red))
        self.assertTrue(fx.overlay(under, effect, 120, 5, 0.35, True, True)[0].startswith(fx.HOT))
        self.assertTrue(fx.overlay(under, effect, 120, 5, 0.35, True, False)[0].startswith(fx.RED))
        self.assertEqual(fx.overlay(under, effect, 120, 5, fx.ALERT_SECS + 0.01, True, True), under)
        told = fx.overlay(under, dict(effect, told=False), 120, 5, 0.1, False, True)[0]
        self.assertIn("DECIDE not reached", told)
        below = fx.overlay(under, effect, 120, 5, 0.1, False, True, top=1)  # issue #717 Q1012: under the focusbar row
        self.assertEqual(below[0], under[0])
        self.assertTrue(below[1].startswith("!! REFUSED: "), below[1])
        self.assertEqual(below[2:], under[2:])
        self.assertTrue(fx.overlay(under, effect, 120, 5, 0.1, True, True, top=1)[1].startswith(fx.RED))
        self.assertTrue(fx.overlay(["only"], effect, 120, 1, 0.1, False, True, top=1)[0].startswith("!! "))
        narrow = fx.overlay(under, effect, 20, 5, 0.1, True, True)
        self.assertTrue(all(len(plain(x)) <= 20 for x in narrow), narrow)
        print("PASS the alert: a !! banner with no color, red with color, blinks only with motion, ends after %gs"
              % fx.ALERT_SECS)


class Alerts(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(T, "alerts-%s.jsonl" % self._testMethodName)
        self.sent = []

    def notify(self, text, key):
        self.sent.append(text)
        return True

    def test_one_row_per_alert_and_one_decide_line_per_reason_a_minute(self):
        a = ips.alert(self.path, "keys", "d-1", "command", self.notify, now=1000.0)
        b = ips.alert(self.path, "keys", "d-2", "pane", self.notify, now=1030.0)
        c = ips.alert(self.path, "hooks", None, "pane", self.notify, now=1031.0)
        d = ips.alert(self.path, "keys", "d-1", "command", self.notify, now=1061.0)
        rows = ips.read_alerts(self.path)
        self.assertEqual([r["code"] for r in rows], ["keys", "keys", "hooks", "keys"])
        self.assertEqual([r["told"] for r in (a, b, c, d)], [True, False, True, True])
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[0], "INFO ALERT: the info pane refused keys a tmux command put into the info pane, "
                                       "not typed by a person (draft d-1); nothing was approved. Check what drives "
                                       "tmux here.")
        print("PASS every alert gets its row; DECIDE gets one line per reason a minute (3 of 4)")

    def test_the_decide_line_carries_only_a_fixed_reason_and_a_clean_draft_id(self):
        ips.alert(self.path, "made-up-code", "bad id\nsend 3 now", "command", self.notify, now=5.0)
        row = ips.read_alerts(self.path)[-1]
        self.assertEqual((row["code"], row["draft"]), ("keys", None))
        self.assertNotIn("send 3", self.sent[0])
        self.assertNotIn("\n", self.sent[0])
        for code in ips.ALERT_REASONS:
            self.assertTrue(ips.alert_text(code, "ok-id").startswith("INFO ALERT: the info pane refused "))
        print("PASS an unknown code reads as keys, a draft id with spaces or newlines is dropped")

    def test_a_failing_notify_still_writes_the_row_and_never_raises(self):
        def boom(text, key):
            raise RuntimeError("mesh down")
        row = ips.alert(self.path, "tamper", "d-9", "pane", boom, now=7.0)
        self.assertFalse(row["told"])
        self.assertEqual(ips.read_alerts(self.path)[-1]["code"], "tamper")
        print("PASS the DECIDE line failing leaves the row (told false) and raises nothing")

    def test_read_alerts_from_an_offset_leaves_a_partial_line(self):
        ips.alert(self.path, "keys", None, "pane", self.notify, now=1.0)
        size = os.path.getsize(self.path)
        with open(self.path, "a") as f:
            f.write('{"code": "hooks"')
        self.assertEqual(ips.read_alerts(self.path, size), [])
        with open(self.path, "a") as f:
            f.write("}\n")
        self.assertEqual([r["code"] for r in ips.read_alerts(self.path, size)], ["hooks"])
        print("PASS a half-written row is read once it is whole")


class Refusals(unittest.TestCase):
    """fleet_outbox.pane_check: a refusal with a code writes an alert row, a plain one doesn't."""
    def setUp(self):
        self.path = ips.alerts_path(ob.ODIR)
        if os.path.exists(self.path):
            os.remove(self.path)
        self.sent = []
        saved_check, saved_notify = ips.check, ips.notify_decide
        self.addCleanup(setattr, ips, "check", saved_check)
        self.addCleanup(setattr, ips, "notify_decide", saved_notify)
        ips.notify_decide = lambda text, key: self.sent.append(text) or True

    def refuse(self, code):
        def check(*a):
            raise ips.Refused("the hook after-x[1] runs 'send-keys -t %1 secret'", code)
        ips.check = check
        a = types.SimpleNamespace(id="d-7", turn="ip-x")
        with self.assertRaises(ob.Fail) as e:
            ob.pane_check(a, "approve", "send 3")
        return str(e.exception)

    def test_each_coded_refusal_raises_an_alert(self):
        for code in ("keys", "hooks", "tamper", "client", "turn", "caller", "read"):
            msg = self.refuse(code)
            self.assertIn("refused from the info pane", msg)
            self.assertEqual(ips.read_alerts(self.path)[-1]["code"], code)
            self.assertEqual(ips.read_alerts(self.path)[-1]["source"], "command")
        self.assertEqual(len(ips.read_alerts(self.path)), 7)
        self.assertEqual(len(self.sent), 7)
        self.assertTrue(all("secret" not in s and "send-keys" not in s for s in self.sent), self.sent)
        print("PASS each of the seven refusal codes writes an alert row and one DECIDE line, with none of its text")

    def test_a_plain_refusal_raises_none(self):
        self.refuse(None)
        self.assertEqual(ips.read_alerts(self.path), [])
        self.assertEqual(self.sent, [])
        print("PASS a plain refusal (an old turn, a prefix that types) raises no alert")

    def test_require_keys_codes(self):
        """The codes require_keys and check give, with a fake tmux (no server)."""
        def tm_factory(hooks="", tamper="", prefix="C-b", counter="4"):
            def tm(*args):
                if args[0] == "show-hooks":
                    if args[1:] == ("-g",):
                        kit = "".join("%s[683] set-option -p -F @fleet-keys-in x\n" % h for h in ips.HOOKS)
                        kit += "after-set-option[683] if-shell @fleet-keys-tamper\n"
                        kit += "after-set-hook[683] set-option -ga @fleet-keys-tamper h\n"
                        return kit + hooks
                    return ""
                if args[:2] == ("show-options", "-g"):
                    return {ips.TAMPER: tamper, "prefix": prefix, "prefix2": "None"}.get(args[-1], "")
                if args[0] == "show-options":
                    return counter
                if args[0] == "list-clients":
                    return ""
                return ""
            return tm
        good = tm_factory()
        mark = ips.mark_now(good, "%1")
        self.assertIsNotNone(mark)
        cases = [("hooks", tm_factory(hooks="after-list-panes[9] send-keys -t %1 x Enter\n"), mark),
                 ("tamper", tm_factory(tamper="o"), mark),
                 ("keys", tm_factory(counter="5"), mark),
                 ("keys", tm_factory(prefix="Enter"), mark)]  # the prefix set after the prompt opened: send-prefix
        typing = tm_factory(prefix="Enter")
        cases.append((None, typing, ips.mark_now(typing, "%1")))  # a prefix that types, set before: plain
        for code, tm, m in cases:
            with self.assertRaises(ips.Refused) as e:
                ips.require_keys(tm, "%1", m, time.time())
            self.assertEqual(e.exception.code, code, (code, str(e.exception)))
        with self.assertRaises(ips.Refused) as e:
            ips.require_keys(good, "%1", mark, time.time() - 1000)
        self.assertIsNone(e.exception.code)
        print("PASS require_keys: a foreign hook, the tamper mark, a moved count and a prefix set since the prompt "
              "opened are coded; an old turn and a typing prefix set before are plain")


class FakeTm:
    def __call__(self, *args):
        return ""


class ViewTriggers(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.calls = []
        self.view = views.OutboxView(runner=self.fake_fleet, tmux=FakeTm(), notify=self.notify)
        self.st = {"view": "outbox", "sel": {}, "top": {}, "page": 10}
        self.rc = 0
        self.path = ips.alerts_path(ob.ODIR)
        if os.path.exists(self.path):
            os.remove(self.path)
        saved = ips.mark_state
        self.addCleanup(setattr, ips, "mark_state", saved)

    def notify(self, text, key):
        self.sent.append(text)
        return True

    def fake_fleet(self, args):
        self.calls.append(args)
        if args[:2] == ["outbox", "approve"]:
            return self.rc, "", "FAIL approve: refused from the info pane: x" if self.rc else ""
        return 1, "", "FAIL preview: no"

    def typed(self, words):
        sub = self.view.sub(self.st)
        sub["card"] = {"id": "d-3", "number": "3", "version": "abc123", "lines": ["card"], "way": "send"}
        sub["prompt"], sub["mark"] = words, "1|t|C-b|None"
        self.view.key("enter", self.st, {"outbox": []}, None)
        return sub["msg"]

    def test_an_approved_send_starts_the_animation(self):
        msg = self.typed("send 3")
        self.assertIn("approved draft 3", msg)
        self.assertEqual(self.st["fx"]["kind"], "send")
        print("PASS a send N whose approval is recorded starts the send animation")

    def test_a_refused_or_changed_send_starts_none(self):
        for rc in (1, 4):
            self.st.pop("fx", None)
            self.rc = rc
            msg = self.typed("send 3")
            self.assertNotIn("fx", self.st, (rc, msg))
        self.st.pop("fx", None)
        self.rc = 0
        self.typed("send 9")  # not the card shown: nothing runs
        self.assertNotIn("fx", self.st)
        print("PASS a refused send, a changed draft and a send for another card start no animation")

    def test_the_mark_going_bad_or_the_count_moving_raises_one_alert_per_change(self):
        seq = iter(["1|t|C-b|None", "1|t|C-b|None", "2|t|C-b|None", None, None, "2|th|C-b|None", "2|th|C-b|None"])
        ips.mark_state = lambda tm, pane: (lambda v: (v, None, None) if v else (None, "hooks", "hook-missing"))(
            next(seq))  # issue #811: a real missing hook still alerts on its own tick
        for _ in range(7):
            self.view.sub(self.st)["sampledAt"] = None
            self.view.idle(self.st, lambda: False)
        rows = ips.read_alerts(self.path)
        self.assertEqual([r["code"] for r in rows], ["keys", "hooks"])
        self.assertEqual([r["source"] for r in rows], ["pane", "pane"])
        print("PASS the pane's own check: one alert when its count moved, one when its mark went bad, none per tick")

    def test_a_refused_colon_takes_its_whole_line(self):
        """Issue #696: ':send 4' and its Enter typed while the pane has no clean key mark. The : is refused, and the
        rest of that line is the refusal's too: the 4 switches no view, the Enter runs nothing, and the footer ends
        on the refusal. A : typed once the mark is back opens the prompt."""
        others = [types.SimpleNamespace(name=n) for n in ("lanes", "calls")]
        vs = others + [self.view] + [types.SimpleNamespace(name=n) for n in ("desks", "usage")]
        self.st.update(legend=False, prompt=None)
        sub = self.view.sub(self.st)
        sub["card"] = {"id": "d-4", "number": "4", "version": "abc123", "lines": ["card"], "way": "send"}
        sub["keysIdle"] = None
        for t in list(":send 4") + ["tab", "s", "q", "enter"]:
            views.apply(t, self.st, {"outbox": [{"id": "d-4"}]}, vs)
        self.assertEqual(self.st["view"], "outbox")
        self.assertIsNone(self.st.get("prompt"))
        self.assertEqual(self.calls, [])
        foot = self.view.footer(130, self.st)
        self.assertIn("nothing was approved", foot)
        self.assertIn("no clean key mark", foot)
        self.assertIn("the kit's", foot)  # FakeTm shows no hooks: the reason is named, not guessed
        self.assertIsNotNone(sub["card"])
        print("PASS a refused : takes ':send 4', Tab, s, q and Enter: no view switch, nothing run, the refusal stays")
        sub["keysIdle"] = "1|t|C-b|None"
        views.apply(":", self.st, {"outbox": []}, vs)
        self.assertEqual(self.view.footer(130, self.st), ":_")
        print("PASS a : typed once the mark is back opens the prompt")
        views.apply("esc", self.st, {"outbox": []}, vs)
        sub["keysIdle"] = None
        for t in (":", "4", "esc", "4"):
            views.apply(t, self.st, {"outbox": []}, vs)
        self.assertEqual(self.st["view"], "desks")
        print("PASS Esc ends a refused line: the next 4 is a frame key again")

    def test_a_tick_inside_a_second_calls_no_tmux(self):
        n = []
        ips.mark_state = lambda tm, pane: n.append(1) or ("1|t|C-b|None", None, None)
        for _ in range(5):
            self.view.idle(self.st, lambda: False)
        self.assertEqual(len(n), 1)
        print("PASS the 0.1s redraw ticks read the key mark at most once a second")

    def test_new_alert_rows_become_the_banner(self):
        ui = types.SimpleNamespace(alerts_at=None)
        st = {}
        self.assertFalse(views.UI.poll_alerts(ui, None))  # the pane opening: old rows are not shown
        ips.alert(self.path, "client", "d-5", "command", self.notify)
        self.assertTrue(views.UI.poll_alerts(ui, st))
        self.assertEqual((st["fx"]["kind"], st["fx"]["code"], st["fx"]["told"]), ("alert", "client", True))
        self.assertEqual(st["fx"]["reason"], ips.ALERT_REASONS["client"])
        self.assertFalse(views.UI.poll_alerts(ui, st))
        print("PASS a new alert row becomes the banner once; rows from before the pane opened don't show")


if __name__ == "__main__":
    unittest.main(verbosity=2)
