"""Issue #811: one failed or timed-out tmux read must not raise the info pane's red 'hooks' alert.

The outbox view samples its key mark (lib/fleet_info_pane_send.py mark_now) about once a second. A tmux read that
fails or times out (pane_tmux gives None) used to look the same as a missing or foreign hook, so the pane raised its
red 'hooks' alert while every kit hook was on the server. Now a failed read still drops the mark (':' can't open a
prompt on that tick), is re-read on the next sample, and only a second failure in a row raises an alert, coded
'read'. A real missing, hidden or foreign hook, or the tamper mark, still alerts on the same tick. The alert row keeps
a fixed cause token (`why`).

The tmux here is a scripted fake (no server), the real mark_now runs against it, and FLEET_STATE is a mktemp dir set
before the outbox module is imported. Nothing reaches the mesh.

Run: python3 -m unittest test/test_info_hooks_read_fail.py
"""
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

T = os.path.realpath(tempfile.mkdtemp(prefix="fleet-info-hooks-read-"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_env import LANE_ENV  # noqa: E402  issue #720
for k in LANE_ENV + ("FLEET_INFO_PIECES_OFF", "FLEET_ROLES_FILE"):
    os.environ.pop(k, None)
os.environ.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home",
                  FLEET_CLAUDE_HOME=T + "/claude")
for d in ("state/outbox", "config", "home", "claude"):
    os.makedirs(os.path.join(T, d), exist_ok=True)

import fleet_info_pane_send as ips  # noqa: E402
import fleet_outbox as ob  # noqa: E402
import fleet_info_views as views  # noqa: E402


def tearDownModule():
    shutil.rmtree(T, ignore_errors=True)


class FakeTm:
    """A tmux server's answers to the reads mark_now makes. `fail` names the reads that fail this tick (pane_tmux
    gives None for a non-zero exit and for its 5 s timeout alike): 'counter', 'tamper', 'hooks' (show-hooks -g)."""

    def __init__(self):
        self.counter, self.tamper, self.kit, self.foreign, self.fail = "4", "", True, "", set()

    def __call__(self, *args):
        if args[0] == "show-hooks":
            if args[1:] == ("-g",):
                if "hooks" in self.fail:
                    return None
                out = ""
                if self.kit:
                    out = "".join("%s[683] set-option -p -F @fleet-keys-in x\n" % h for h in ips.HOOKS)
                    out += "after-set-option[683] if-shell @fleet-keys-tamper\n"
                    out += "after-set-hook[683] set-option -ga @fleet-keys-tamper h\n"
                return out + self.foreign
            return ""
        if args[:2] == ("show-options", "-g"):
            if args[-1] == ips.TAMPER:
                return None if "tamper" in self.fail else self.tamper
            return {"prefix": "C-b", "prefix2": "None"}.get(args[-1], "")
        if args[0] == "show-options":
            return None if "counter" in self.fail else self.counter
        return ""


class ReadFail(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.tm = FakeTm()
        self.view = views.OutboxView(runner=lambda a: (1, "", ""), tmux=self.tm, notify=self.notify)
        self.st = {"view": "outbox", "sel": {}, "top": {}, "page": 10}
        self.path = ips.alerts_path(ob.ODIR)
        if os.path.exists(self.path):
            os.remove(self.path)

    def notify(self, text, key):
        self.sent.append(text)
        return True

    def tick(self):
        self.view.sub(self.st)["sampledAt"] = None
        self.view.idle(self.st, lambda: False)
        return self.view.sub(self.st)["keysIdle"]

    def rows(self):
        return [(r["code"], r.get("why")) for r in ips.read_alerts(self.path)]

    def test_one_failed_read_then_a_good_one_raises_nothing(self):
        for read in ("counter", "tamper", "hooks"):
            self.setUp()
            self.assertIsNotNone(self.tick())
            self.tm.fail = {read}
            self.assertIsNone(self.tick(), read)  # the mark is dropped: ':' can't open a prompt on this tick
            self.tm.fail = set()
            self.assertIsNotNone(self.tick(), read)
            print("rows after good, fail(%s), good: %s" % (read, self.rows()))
            self.assertEqual(self.rows(), [], read)
        print("PASS one failed read of the counter, the tamper mark or show-hooks -g drops the mark for that tick "
              "and raises no alert when the next read is good")

    def test_two_failed_reads_in_a_row_raise_one_read_alert(self):
        for read in ("counter", "tamper", "hooks"):
            self.setUp()
            self.tick()
            self.tm.fail = {read}
            self.tick()
            self.assertEqual(self.rows(), [], read)
            self.tick()
            self.tick()
            self.assertEqual(self.rows(), [("read", "read-" + read)], read)
            self.assertNotIn("hook that can type", self.sent[-1])
        print("PASS two failed reads in a row raise one 'read' alert (not 'hooks'), its cause stored in the row")

    def test_a_moved_counter_across_a_failed_read_still_alerts_keys(self):
        self.tick()
        self.tm.fail = {"counter"}
        self.tick()
        self.tm.fail, self.tm.counter = set(), "5"
        self.tick()
        self.assertEqual([c for c, _ in self.rows()], ["keys"])
        print("PASS keys put in while a read failed still raise 'keys' on the good re-read")

    def test_a_real_problem_alerts_on_the_same_tick(self):
        def bad_missing():
            self.tm.kit = False

        def bad_foreign():
            self.tm.foreign = "after-select-pane[9] send-keys -t %1 x Enter\n"

        def bad_tamper():
            self.tm.tamper = "o"
        for name, bad, code, why in (("missing", bad_missing, "hooks", "hook-missing"),
                                     ("foreign", bad_foreign, "hooks", "hook-foreign"),
                                     ("tamper", bad_tamper, "tamper", "tamper-set")):
            self.setUp()
            self.tick()
            bad()
            self.assertIsNone(self.tick(), name)
            self.assertEqual(self.rows(), [(code, why)], name)
            self.assertNotIn("send-keys", open(self.path).read())
        print("PASS a missing kit hook, a foreign hook that can type and the tamper mark alert on the same tick")

    def test_a_failed_read_then_a_foreign_hook_alerts_hooks(self):
        self.tick()
        self.tm.fail = {"tamper"}
        self.tick()
        self.tm.fail, self.tm.foreign = set(), "after-select-pane[9] send-keys -t %1 x Enter\n"
        self.tick()
        self.assertEqual(self.rows(), [("hooks", "hook-foreign")])
        print("PASS a foreign hook found on the re-read raises 'hooks'")

    def test_a_real_problem_after_a_read_alert_still_alerts(self):
        for name, code in (("foreign", "hooks"), ("tamper", "tamper")):
            self.setUp()
            self.tick()
            self.tm.fail = {"counter"}
            self.tick()
            self.tick()
            self.tm.fail = set()
            if name == "foreign":
                self.tm.foreign = "after-select-pane[9] send-keys -t %1 x Enter\n"
            else:
                self.tm.tamper = "o"
            self.tick()
            self.tick()
            self.assertEqual([c for c, _ in self.rows()], ["read", code], name)
        print("PASS a foreign hook or the tamper mark found after a 'read' alert raises its own alert, once")

    def test_a_real_problem_wins_over_a_failed_read_in_the_same_sample(self):
        for name, code, why in (("tamper", "tamper", "tamper-set"), ("foreign", "hooks", "hook-foreign"),
                                ("missing", "hooks", "hook-missing")):
            self.setUp()
            self.tick()
            self.tm.fail = {"counter"}
            if name == "tamper":
                self.tm.tamper = "o"
            elif name == "foreign":
                self.tm.foreign = "after-select-pane[9] send-keys -t %1 x Enter\n"
            else:
                self.tm.kit = False
            self.assertIsNone(self.tick())
            self.assertEqual(self.rows(), [(code, why)], name)
        print("PASS the tamper mark, a foreign hook or a missing kit hook alerts at once even when the counter read "
              "fails in the same sample")

    def test_require_keys_codes_failed_counter_and_tamper_reads_as_read(self):
        mark = ips.mark_now(self.tm, "%1")
        for read in ("counter", "tamper"):
            self.tm.fail = {read}
            with self.assertRaises(ips.Refused) as e:
                ips.require_keys(self.tm, "%1", mark, time.time())
            self.assertEqual(e.exception.code, "read", read)
        print("PASS a send whose counter or tamper read fails is refused, coded 'read'")

    def test_the_first_read_failing(self):
        self.tm.fail = {"hooks"}
        self.assertIsNone(self.tick())
        self.assertEqual(self.rows(), [])
        self.tick()
        self.assertEqual(self.rows(), [("read", "read-hooks")])
        print("PASS the pane's first read failing waits for one re-read, then raises 'read'")

    def test_require_keys_codes_a_failed_read_as_read(self):
        mark = ips.mark_now(self.tm, "%1")
        self.tm.fail = {"hooks"}
        with self.assertRaises(ips.Refused) as e:
            ips.require_keys(self.tm, "%1", mark, time.time())
        self.assertEqual(e.exception.code, "read")
        print("PASS a send whose show-hooks read fails is still refused, coded 'read'")

    def test_the_row_keeps_only_a_fixed_why(self):
        ips.alert(self.path, "read", None, "pane", self.notify, why="read-hooks")
        ips.alert(self.path, "hooks", None, "pane", self.notify, why="after-x[9] send-keys -t %1 y")
        self.assertEqual(self.rows(), [("read", "read-hooks"), ("hooks", None)])
        print("PASS the alert row keeps a fixed cause token and drops anything else")


class ServerModel:
    """A tmux server's global hooks and the tamper option, changed by the commands install_hooks sends. One call is
    one tmux client command (its ';'-joined list runs on the server with no other client's command in between), so a
    live pane can read only between calls."""

    def __init__(self):
        self.hooks = {}
        self.tamper = ""

    def run(self, *args):
        cmd = []
        for a in list(args) + [";"]:
            if a != ";":
                cmd.append(a)
                continue
            if cmd[:2] == ["set-hook", "-gu"]:
                self.hooks.pop(cmd[2], None)
            elif cmd[:2] == ["set-hook", "-g"]:
                self.hooks[cmd[2]] = cmd[3]
            elif cmd[:2] == ["set-option", "-gu"] and cmd[2] == ips.TAMPER:
                self.tamper = ""
            cmd = []
        return ""

    def read(self, *args):
        if args[:2] == ("show-hooks", "-g"):
            return "".join("%s %s\n" % (k, v) for k, v in sorted(self.hooks.items()))
        if args[0] == "show-hooks":
            return ""
        if args[:2] == ("show-options", "-g"):
            return self.tamper if args[-1] == ips.TAMPER else {"prefix": "C-b", "prefix2": "None"}.get(args[-1], "")
        if args[0] == "show-options":
            return "4"
        return ""


class Reinstall(unittest.TestCase):
    def test_a_tmux_that_refuses_the_list_still_gets_the_hooks(self):
        server = ServerModel()

        def tm(*args):
            return None if ";" in args else server.run(*args)
        self.assertTrue(ips.install_hooks(tm))
        self.assertEqual(ips.hooks_ok(server.read, "%1"), (True, ""))
        print("PASS a tmux that refuses the one command list gets the hooks from separate calls")

    def test_a_live_pane_never_sees_a_kit_hook_missing_while_another_pane_installs(self):
        server = ServerModel()
        ips.install_hooks(server.run)
        self.assertEqual(ips.hooks_ok(server.read, "%1"), (True, ""))
        seen = []

        def tm(*args):  # the new pane's install_hooks; the live pane reads after each of its tmux calls
            out = server.run(*args)
            seen.append(ips.hooks_ok(server.read, "%1"))
            return out
        ips.install_hooks(tm)
        bad = [why for ok, why in seen if not ok]
        print("live pane reads between the new pane's %d tmux calls: %d saw a problem %s" % (len(seen), len(bad),
                                                                                             bad[:1]))
        self.assertEqual(bad, [])
        self.assertEqual(server.tamper, "")
        self.assertEqual(sorted(server.hooks), sorted("%s[683]" % h for h in ips.HOOKS + ("after-set-option",
                                                                                          "after-set-hook")))
        print("PASS a new pane's install_hooks never shows a live pane a missing kit hook; the tamper mark is "
              "cleared and every kit hook is back")


if __name__ == "__main__":
    unittest.main()
