"""`fleet ui tmux`: the Fleet UI layout A (three columns) as a tmux layout on its own server (issue #959).

Never starts a live tmux: the layout is checked through --dry-run and a stub `tmux` on PATH that records its argv,
and the panels through their renderers over synthetic fixtures and a stub fleet binary.
Run: python3 -m unittest test/test_ui_tmux.py
"""
# own-tmux: tmux is a stub on PATH that records its argv; no server is started or killed.
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, os.path.join(ROOT, "lib"))

PANELS = {"calls": "fleet decisions lr", "lanes": "fleet lane-view", "chat": "fleet decisions chat --follow",
          "burn": "fleet burn", "outbox": "fleet outbox ll", "recent": "fleet decisions recent",
          "relay": "fleet relay messages"}

STUB_TMUX = r"""#!/bin/sh
# records each call, one argv per line; a -P call prints a fresh pane id
printf '%s\n' "$*" >> "$TMUX_LOG"
n=$(wc -l < "$TMUX_LOG" | tr -d ' ')
case " $* " in *" -P "*) echo "%$n" ;; esac
case "$1 $2 $3" in *has-session*) exit "${STUB_HAS:-1}" ;; esac
exit 0
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ui-tmux-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp, "tmux.log")
        p = os.path.join(self.bin, "tmux")
        with open(p, "w") as f:
            f.write(STUB_TMUX)
        os.chmod(p, 0o755)
        self.env = dict(os.environ, FLEET_STATE=self.state, TMUX_LOG=self.log,
                        PATH=self.bin + os.pathsep + os.environ["PATH"])
        for k in ("TMUX", "FLEET_ROLE"):
            self.env.pop(k, None)
        self.env["FLEET_TMUX_SOCKET"] = "fleet"  # bin/fleet takes it as settled and probes no server

    def fleet(self, *args, env=None):
        return subprocess.run([FLEET, "ui", "tmux"] + list(args), capture_output=True, text=True,
                              env=env or self.env, timeout=60)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [x.rstrip("\n") for x in f if x.strip()]


class TestPlan(Base):
    def test_dry_run_prints_layout_a_and_runs_no_tmux(self):
        p = self.fleet("--dry-run")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.calls(), [], "a dry run starts no tmux")
        lines = [x for x in p.stdout.splitlines() if x.startswith("tmux ")]
        self.assertTrue(lines, p.stdout)
        for x in lines:
            self.assertTrue(x.startswith("tmux -L fleet-ui-try "), x)
        self.assertIn("new-session -d", lines[0])
        self.assertEqual(sum(" split-window " in x for x in lines), 6, "7 panes: left 2, centre 1, right 4")
        titles = [x for x in lines if " select-pane " in x and " -T " in x]
        self.assertEqual(len(titles), 7)
        out = p.stdout
        for name, label in PANELS.items():
            self.assertIn("panel %s" % name, out)
            self.assertIn(label, out, "pane %s carries its real command" % name)
        self.assertIn("answer in the DECIDE pane", out)
        self.assertIn(os.path.join(ROOT, "bin", "fleet"), out, "panes run this checkout's own fleet")
        self.assertNotIn("$", "".join(t for t in titles))

    def test_open_runs_every_call_on_its_own_socket(self):
        p = self.fleet("--no-attach")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        calls = self.calls()
        self.assertTrue(calls)
        for c in calls:
            self.assertTrue(c.startswith("-L fleet-ui-try "), c)
            self.assertNotIn("send-keys", c)
            self.assertNotIn("kill", c)
        news = [c for c in calls if " new-session " in c]
        self.assertEqual(len(news), 1)
        self.assertIn(" -d ", news[0] + " ")
        self.assertEqual(sum(" split-window " in c for c in calls), 6)
        self.assertTrue(any("pane-border-status top" in c for c in calls))

    def test_open_refuses_when_the_session_is_already_up(self):
        env = dict(self.env, STUB_HAS="0")
        p = self.fleet("--no-attach", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("already", p.stdout + p.stderr)
        self.assertFalse(any(" new-session " in c for c in self.calls()))

    def test_refuses_the_fleets_socket_and_an_empty_one(self):
        for sock in ("fleet", "", "a/b"):
            p = self.fleet("--socket", sock, "--dry-run")
            self.assertNotEqual(p.returncode, 0, sock)
            self.assertEqual(self.calls(), [])
        env = dict(self.env, FLEET_TMUX_SOCKET="mine")
        p = self.fleet("--socket", "mine", "--dry-run", env=env)
        self.assertNotEqual(p.returncode, 0, "the fleet's configured socket is refused too")

    def test_stop_kills_only_its_own_server(self):
        p = self.fleet("--stop")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.calls(), ["-L fleet-ui-try kill-server"])
        open(self.log, "w").close()
        p = self.fleet("--stop", "--socket", "other-try")
        self.assertEqual(self.calls(), ["-L other-try kill-server"])

    def test_help_and_unknown_flag(self):
        p = self.fleet("--help")
        self.assertEqual(p.returncode, 0)
        self.assertIn("fleet ui tmux", p.stdout)
        p = self.fleet("--bogus")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.calls(), [])


class TestRender(unittest.TestCase):
    def setUp(self):
        import fleet_ui_tmux
        self.m = fleet_ui_tmux

    def test_burn_tiles_tokens_only(self):
        t = {"h1": {"in": 1000, "cacheWrite": 2000, "cacheRead": 180000, "out": 1000},
             "h24": {"in": 1, "cacheWrite": 0, "cacheRead": 2899999, "out": 0},
             "d3": {"in": 0, "cacheWrite": 0, "cacheRead": 7600000, "out": 0},
             "d7": {"in": 0, "cacheWrite": 0, "cacheRead": 15120000, "out": 50000}}
        out = "\n".join(self.m.render_burn({"totals": t}, 40))
        for want in ("1h", "24h", "3d", "7d", "184k", "2.9M", "7.6M", "15.2M"):
            self.assertIn(want, out)
        self.assertNotIn("$", out)
        self.assertIn("out", out)

    def test_burn_billions(self):
        out = "\n".join(self.m.render_burn({"totals": {"h24": {"cacheRead": 1443700000}}}, 40))
        self.assertIn("1.44B", out)

    def test_outbox_rec_survives_a_long_chat_name(self):
        rows = [{"id": "d1", "chat": "email: " + "x" * 80, "topic": "T", "rec": "copy: waits on DECIDE's card"}]
        out = "\n".join(self.m.render_outbox(rows, 30))
        self.assertIn("copy", out)

    def test_burn_before_3d_and_7d_exist(self):
        out = "\n".join(self.m.render_burn({"totals": {"h1": {"in": 5}, "h24": {"in": 9}}}, 40))
        self.assertIn("3d", out)
        self.assertIn("-", out)

    def test_outbox_counts_snoozed_before_grouping(self):
        away = {"id": "later", "chat": "hidden chat", "topic": "hidden topic", "snoozedUntil": "2099-01-01T00:00:00Z"}
        for visible in ([], [{"id": "now", "chat": "visible chat", "rec": "send"}]):
            with self.subTest(mixed=bool(visible)):
                lines = self.m.render_outbox(visible + [away], 44)
                self.assertIn("1 snoozed", lines[0])
                self.assertNotIn("hidden", str(lines))
                self.assertEqual("visible chat" in str(lines), bool(visible))

    def test_outbox_by_topic_with_rec_and_typed_send(self):
        rows = [{"id": "d1", "chat": "email: one", "topic": "Billing", "rec": "ready: the human's send 3 in DECIDE",
                 "line": "cutover Monday"},
                {"id": "d2", "chat": "Teams: two", "topic": "Billing", "rec": "hold: not verified yet", "line": "x"},
                {"id": "d3", "chat": "chat three", "topic": "", "rec": "", "line": "y"}]
        lines = self.m.render_outbox(rows, 44)
        out = "\n".join(lines)
        self.assertEqual(out.count("Billing"), 1, "grouped by topic")
        self.assertIn("ready", out)
        self.assertIn("hold", out)
        self.assertIn("type send N in DECIDE", out)
        for x in lines:
            self.assertLessEqual(len(x), 44, x)

    def test_lanes_grouped_by_state(self):
        rows = [{"name": "a", "state": "working", "task": "t1"}, {"name": "b", "state": "waiting", "task": "t2"},
                {"name": "c", "state": "idle", "task": ""}, {"name": "d", "state": "parked", "task": ""}]
        out = "\n".join(self.m.render_lanes(rows, 40))
        for s in ("working", "waiting", "idle", "parked"):
            self.assertIn(s, out)
        self.assertLess(out.index("working"), out.index("idle"))

    def lanes_panel(self, desks, lanes=(json.dumps([{"name": "lane-a", "state": "working", "task": "t1"}]), None)):
        """The lanes pane's rows, with desk-view and lane-view answering DESKS and LANES as (text, error)."""
        with mock.patch.object(self.m, "run_fleet", lambda args: desks if args[0] == "desk-view" else lanes):
            return self.m.panel_lines("lanes", 60, 30)

    def test_the_lanes_pane_shows_the_desks_on_top_and_why_one_is_down(self):
        desks = [{"name": "AUTH", "state": "stopped", "activity": None, "healthy": False, "reason": "its pane is gone",
                  "task": "Handle sign-ins"},
                 {"name": "ROUTE", "state": "live", "activity": "working", "healthy": True, "reason": None,
                  "task": "Route work"},
                 {"name": "INBOX", "state": "off", "activity": None, "healthy": True, "reason": "off since 09:00",
                  "task": None}]
        out = self.lanes_panel((json.dumps(desks), None))
        self.assertEqual([x.split()[:3] for x in out[:5]],
                         [["DESKS"], ["!", "AUTH", "stopped"], ["ROUTE", "working", "Route"],
                          ["INBOX", "off", "off"], ["LANES"]])
        self.assertIn("its pane is gone", out[1])
        self.assertIn("lane-a", out[5])
        for x in out:
            self.assertLessEqual(len(x), 60, x)

    def test_a_desk_view_that_fails_says_so_and_keeps_the_lanes(self):
        for desks in ((None, "ERROR: exit 1: FAIL cannot read roster.json"), ("not json", None)):
            out = self.lanes_panel(desks)
            self.assertEqual(out[0], "DESKS")
            self.assertTrue(out[1].startswith("ERROR"), out)
            self.assertIn("lane-a", out[-1])
        out = self.lanes_panel(("[]", None), (None, "ERROR: exit 1: no roster"))
        self.assertEqual(out, ["DESKS", "no desks", "LANES", "ERROR: exit 1: no roster"])

    def test_relay_in_and_out_arrows(self):
        rows = [{"at": "2026-01-02T03:04:05Z", "dir": "in", "peer": "p1", "line": "ci passed", "status": "delivered"},
                {"at": "2026-01-02T03:05:05Z", "dir": "out", "peer": "p2", "line": "start batch", "status": "pending"}]
        out = "\n".join(self.m.render_relay({"messages": rows}, 40))
        self.assertIn("\u2193 p1", out)
        self.assertIn("\u2191 p2", out)

    def test_chat_stream_upserts_calls_and_skips_cursors(self):
        call = {"id": "Q7", "type": "call", "at": "2026-01-02T03:04:05Z", "from": "lane-x", "question": "Ship it?",
                "status": "open", "live": True, "answer": None, "options": [
                    {"letter": "a", "text": "yes", "rec": True}, {"letter": "b", "text": "no", "rec": False}]}
        lines = [json.dumps({"id": "t1", "type": "text", "at": "2026-01-02T03:04:00Z", "role": "user",
                             "text": "hello " * 30}),
                 json.dumps(call),
                 json.dumps({"type": "cursor", "cursor": "s:1:t", "reset": False}),
                 json.dumps(dict(call, status="answered", live=False, answer="a", patch=True))]
        view = self.m.ChatView("DECIDE")
        for x in lines:
            view.feed(x)
        out = view.render(40)
        self.assertNotIn("cursor", "\n".join(out))
        self.assertEqual(" ".join(x.strip() for x in out).count("Ship it?"), 1, "the patch replaced the card")
        self.assertIn("answered", "\n".join(out))
        for x in out:
            self.assertLessEqual(len(x), 40, x)

    def test_usage_banner_is_shown_as_an_error(self):
        out = self.m.check_output_text("fleet: launch and manage a fleet of coding-agent CLIs\n  fleet launch")
        self.assertTrue(out.startswith("ERROR"), out)


class TestPanelCommand(Base):
    def test_panel_once_runs_the_fleet_bin_and_labels_it(self):
        stub = os.path.join(self.bin, "fleet-stub")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$TMUX_LOG.fleet\"\n"
                    "echo 'Q9  2026-01-02 03:04Z  a    a synthetic question'\n")
        os.chmod(stub, 0o755)
        env = dict(self.env, FLEET_UI_TMUX_BIN=stub, COLUMNS="50", LINES="10")
        p = subprocess.run([FLEET, "ui", "tmux", "panel", "recent", "--once"], capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("fleet decisions recent", p.stdout)
        self.assertIn("Q9", p.stdout)
        with open(self.log + ".fleet") as f:
            self.assertIn("decisions recent", f.read())


if __name__ == "__main__":
    unittest.main()
