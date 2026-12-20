"""fleet desk-view against a made-up fleet: its own state dir, tmux server and no roles.toml (issue #995).

Each state a desk can be in (live, parked, stopped, stuck, off, unknown), the JSON contract, the order, the unread mail,
and the same desks named down as in `fleet tick`. test_lane_view.py checks that lane-view lists none of them.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import tempfile
from threading import Thread
import unittest

if __package__:
    from . import test_lane_view as lane_view
    from .no_host_tick import no_host_tick
    from .own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners
else:
    import test_lane_view as lane_view
    from no_host_tick import no_host_tick
    from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners

FLEET = lane_view.FLEET
KEYS = {"name", "state", "activity", "healthy", "reason", "task", "nextAction", "live", "unread", "unreadAge", "cli",
        "model", "done", "openCalls"}
DESKS = ["ROUTE", "DECIDE", "AUTH", "OUTBOX", "INBOX"]  # the 1.x set, in desks status order
DIALOG = """ Install this LSP plugin?

 ❯ 1. Yes, install
   2. Disable all LSP recommendations
"""


class DeskViewTest(unittest.TestCase):
    tmux = lane_view.LaneViewTest.tmux
    pane = lane_view.LaneViewTest.pane
    write = lane_view.LaneViewTest.write

    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "deskview.*"))
        temp = tempfile.TemporaryDirectory(prefix="deskview.")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "state"
        self.socket = "desk-view-" + lane_view.uuid4().hex
        self.env = no_host_tick(dict(os.environ, FLEET_TMUX_SOCKET=self.socket, FLEET_TICK_NO_MESH_SCAN="1",
                                     FLEET_SIDE_WATCH_SPAWN="0"), temp.name)
        self.env["FLEET_STATE"] = str(self.root)
        guard_own_tmux(self.socket, None, [temp.name])
        for key in ("TMUX", "TMUX_PANE", "FLEET_LIFECYCLE_LOCK", "COLUMNS", "FLEET_ROLE", "FLEET_NAME"):
            self.env.pop(key, None)
        self.addCleanup(kill_own_tmux, self.socket)
        for part in ("launch", "goal-wait", "inbox", "acp"):
            (self.root / part).mkdir(parents=True)

    def fleet(self, *args, check=True):
        return subprocess.run([FLEET, *args], env=self.env, check=check, capture_output=True, text=True, timeout=90)

    def desks(self):
        rows = json.loads(self.fleet("desk-view", "--json").stdout)
        for row in rows:
            self.assertEqual(set(row), KEYS)
            self.assertIn(row["state"], ("live", "parked", "stopped", "stuck", "off", "unknown"))
            self.assertEqual(row["activity"] is not None, row["state"] == "live", row)
            self.assertTrue(row["reason"] or row["healthy"] is not False, row)
        return {row["name"]: row for row in rows}

    def up(self, *names, **over):
        """A roster with each desk live in its own pane, changed by NAME=dict."""
        rows = {name: {"role": name.lower(), "status": "live", "pane": self.pane(name)} for name in names}
        for name, row in over.items():
            rows.setdefault(name, {"role": name.lower()}).update(row)
        self.write("roster.json", rows)
        return rows

    def test_every_state_in_one_fleet_and_lane_view_shows_none_of_it(self):
        rows = self.up("ROUTE", "DECIDE", "AUTH", "worker", OUTBOX={"status": "parked", "idleParked": True},
                       DECIDE={"stalled": {"why": "3 compactions in a row"}})
        self.tmux("kill-pane", "-t", rows["ROUTE"]["pane"])
        self.fleet("desks", "off", "INBOX")
        got = self.desks()
        self.assertEqual({name: (row["state"], row["healthy"], row["live"]) for name, row in got.items()}, {
            "ROUTE": ("stopped", False, False), "DECIDE": ("stuck", False, True), "AUTH": ("live", True, True),
            "OUTBOX": ("parked", True, False), "INBOX": ("off", True, False)})
        self.assertEqual(list(got), ["ROUTE", "DECIDE", "AUTH", "OUTBOX", "INBOX"], "the broken ones first")
        self.assertEqual(got["ROUTE"]["reason"], "pane exited or missing; fleet desks up starts it")
        self.assertEqual(got["DECIDE"]["reason"], "3 compactions in a row")
        self.assertIn("a message reopens it", got["OUTBOX"]["reason"])
        self.assertIn("fleet desks on INBOX", got["INBOX"]["reason"])
        for args in (["--full"], ["--width", "100"]):
            text = self.fleet("desk-view", *args).stdout
            self.assertIn("ROUTE !stopped", text)
            self.assertIn("DECIDE !stuck", text)
            for calm in ("AUTH live", "OUTBOX parked", "INBOX off"):
                self.assertIn(calm, text)
            self.assertNotIn("worker", text, "desks only")
        lanes = json.loads(self.fleet("lane-view", "--json").stdout)
        self.assertEqual([row["name"] for row in lanes], ["worker"])

    def test_a_broken_desk_is_named_first_wherever_it_sits(self):
        rows = self.up(*DESKS)
        self.assertEqual(list(self.desks()), DESKS)
        self.tmux("kill-pane", "-t", rows["INBOX"]["pane"])
        self.assertEqual(list(self.desks()), ["INBOX", "ROUTE", "DECIDE", "AUTH", "OUTBOX"])

    def test_never_launched_desks_are_stopped_and_nothing_is_written(self):
        before = sorted(self.root.rglob("*"))
        got = self.desks()
        self.assertEqual(list(got), DESKS)
        for row in got.values():
            self.assertEqual((row["state"], row["healthy"]), ("stopped", False))
            self.assertEqual(row["reason"], "not launched; fleet desks up starts it")
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_parked_by_hand_is_stopped_not_parked(self):
        self.up("ROUTE", "DECIDE", AUTH={"status": "parked", "idleParked": False},
                OUTBOX={"status": "parked", "idleParked": True}, INBOX={"status": "parked", "idleParked": True})
        got = self.desks()
        self.assertEqual((got["AUTH"]["state"], got["AUTH"]["healthy"]), ("stopped", False))
        self.assertIn("parked, but not by idle_park", got["AUTH"]["reason"])
        self.assertEqual((got["OUTBOX"]["state"], got["OUTBOX"]["healthy"]), ("parked", True))

    def test_a_desk_at_a_dialog_is_stuck(self):
        rows = self.up("DECIDE")
        rows["ROUTE"] = {"status": "live", "pane": self.pane("ROUTE", DIALOG), "cli": "claude"}
        self.write("roster.json", rows)
        deadline = lane_view.time.monotonic() + 5
        while "Disable all LSP" not in self.tmux("capture-pane", "-p", "-t", rows["ROUTE"]["pane"]):
            self.assertLess(lane_view.time.monotonic(), deadline, "the dialog never reached the pane")
        got = self.desks()
        self.assertEqual((got["ROUTE"]["state"], got["ROUTE"]["healthy"], got["ROUTE"]["live"]), ("stuck", False, True))
        self.assertIn("its pane sits at", got["ROUTE"]["reason"])
        self.assertEqual((got["DECIDE"]["state"], got["DECIDE"]["healthy"]), ("live", True))

    def test_a_live_desk_shows_what_it_does(self):
        rows = self.up("ROUTE", "DECIDE")
        goal = self.root / "route.json"
        self.write("route.json", {"goal": "Route the release", "nextAction": "Wait for the tag", "done": [1, 2],
                                  "openCalls": [{"id": "Q1", "status": "open", "question": "Publish?"}]})
        rows["ROUTE"]["goalFile"] = str(goal)
        self.write("roster.json", rows)
        self.write("goal-wait/ROUTE.json", {"lane": "ROUTE", "goal": str(goal), "calls": ["Q1"],
                                           "goalMtime": goal.stat().st_mtime})
        row = self.desks()["ROUTE"]
        self.assertEqual((row["state"], row["activity"], row["healthy"]), ("live", "waiting", True))
        self.assertEqual((row["task"], row["nextAction"], row["reason"]),
                         ("Route the release", "Wait for the tag", "Q1 Publish?"))
        self.assertEqual((row["done"], row["openCalls"]), (2, 1))
        self.assertRegex(self.fleet("desk-view", "--width", "100").stdout, r"ROUTE waiting +Route the release")

    def test_acp_desk_failed_agent_is_stuck_and_a_dead_host_is_stopped(self):
        self.write("roster.json", {"OUTBOX": {"status": "live", "transport": "acp"}})
        with tempfile.TemporaryDirectory(dir="/tmp") as sockdir, socket.socket(socket.AF_UNIX) as server:
            address = Path(sockdir) / "status.sock"
            server.bind(str(address))
            server.listen()
            server.settimeout(30)
            (self.root / "acp/OUTBOX.sock").symlink_to(address)

            def reply():
                with server.accept()[0] as client, client.makefile("rb") as stream:
                    stream.readline()
                    client.sendall(b'{"ok":true,"state":"failed"}\n')

            responder = Thread(target=reply, daemon=True)
            responder.start()
            row = self.desks()["OUTBOX"]
            responder.join(timeout=5)
        self.assertEqual((row["state"], row["healthy"], row["reason"]), ("stuck", False, "ACP agent failed"))
        row = self.desks()["OUTBOX"]
        self.assertEqual((row["state"], row["healthy"]), ("stopped", False))
        self.assertEqual(row["reason"], "ACP host unavailable; fleet desks up starts it")

    def test_acp_handoff_is_starting_until_its_process_is_gone(self):
        self.write("roster.json", {"ROUTE": {"transport": "acp"}, "OUTBOX": {"transport": "acp"}})
        for name, at in (("ROUTE", None), ("OUTBOX", "2000-01-01T00:00:00Z")):  # OUTBOX's pid is reused since
            self.write(f"acp/{name}.handoff.json", {"state": "reopening", "pid": os.getpid(), "at": at})
        got = self.desks()
        self.assertEqual((got["ROUTE"]["state"], got["ROUTE"]["activity"]), ("live", "starting"))
        self.assertEqual(got["OUTBOX"]["state"], "stopped")

    def test_unreadable_records_never_read_as_healthy(self):
        goal = self.root / "broken.json"
        goal.write_text("{")
        rows = self.up("ROUTE", "DECIDE", ROUTE={"goalFile": str(goal)}, DECIDE={"goalFile": str(goal)},
                       AUTH={"pane": []})
        self.tmux("kill-pane", "-t", rows["ROUTE"]["pane"])
        got = self.desks()
        self.assertEqual((got["ROUTE"]["state"], got["ROUTE"]["healthy"]), ("stopped", False))
        self.assertEqual((got["DECIDE"]["state"], got["DECIDE"]["reason"]), ("live", "goal details unreadable"))
        self.assertIsNot(got["AUTH"]["healthy"], True)

    def test_damaged_off_list_means_unknown_for_the_desks_it_may_name(self):
        self.up("ROUTE")
        (self.root / "desks-off.json").write_text("{")
        got = self.desks()
        self.assertEqual((got["AUTH"]["state"], got["AUTH"]["healthy"], got["AUTH"]["live"]), ("unknown", None, None))
        self.assertIn("off", got["AUTH"]["reason"])
        self.assertEqual((got["DECIDE"]["state"], got["DECIDE"]["healthy"]), ("stopped", False), "never off by itself")
        self.assertEqual(list(got)[0], "DECIDE")

    def test_a_desk_roles_toml_leaves_out_shows_only_when_it_runs(self):
        roles = self.root.parent / "roles.toml"
        roles.write_text('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        self.env["FLEET_ROLES_FILE"] = str(roles)
        rows = self.up("ROUTE", "AUTH")
        self.assertEqual(set(self.desks()), {"ROUTE", "DECIDE", "AUTH", "INBOX"})
        self.tmux("kill-pane", "-t", rows["AUTH"]["pane"])
        self.assertEqual(set(self.desks()), {"ROUTE", "DECIDE", "INBOX"})

    def test_a_retired_desk_is_never_listed(self):
        old = ["WATCH", "LEARN", "LISTEN", "BROWSE"]
        self.up(*DESKS, "WATCH", LEARN={"pane": "%9999"}, LISTEN={"status": "parked", "idleParked": True})
        mark = {"since": "2026-01-01T00:00:00Z", "by": "fleet update", "why": None, "retired": True, "prior": None}
        self.write("desks-off.json", {name: mark for name in old})
        self.assertIn("WATCH", self.fleet("desks", "status").stdout, "its old session still runs")
        self.assertEqual(list(self.desks()), DESKS)
        self.write("desks-off.json", {"WATCH": dict(mark, retired=False)})  # off, with no roster row: never ran here
        rows = json.loads((self.root / "roster.json").read_text())
        self.write("roster.json", {name: rows[name] for name in DESKS})
        self.assertEqual(list(self.desks()), DESKS)

    def test_unread_mail_and_its_age_and_reading_delivers_nothing(self):
        self.up("ROUTE", "DECIDE")
        now = datetime.now(timezone.utc)
        lines = [{"at": (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"), "from": "worker", "to": "ROUTE",
                  "text": f"message {h}"} for h in (5, 3)]
        inbox = self.root / "inbox/ROUTE.jsonl"
        inbox.write_text("".join(json.dumps(line) + "\n" for line in lines))
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        got = self.desks()
        self.assertEqual(got["ROUTE"]["unread"], 2)
        self.assertAlmostEqual(got["ROUTE"]["unreadAge"], 5 * 3600, delta=120)
        self.assertEqual((got["DECIDE"]["unread"], got["DECIDE"]["unreadAge"]), (0, None))
        self.assertIn("2 unread, oldest 5h", self.fleet("desk-view", "--full").stdout)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def test_names_the_same_desks_down_as_fleet_tick(self):
        """One rule set: desk-view calls a desk stopped when, and only when, tick warns it is missing or dead."""
        def same():
            stopped = {name for name, row in self.desks().items() if row["state"] == "stopped"}
            warned = [line for line in self.fleet("tick", check=False).stdout.splitlines()
                      if line.startswith("WARN desks down")]
            return stopped, {name for name in DESKS if any(name in line.replace("(", " ").replace(",", " ").split()
                                                           for line in warned)}

        self.assertEqual(*same())
        rows = self.up(*DESKS)
        self.assertEqual(same(), (set(), set()))
        self.tmux("kill-pane", "-t", rows["DECIDE"]["pane"])
        for name in ("AUTH", "OUTBOX"):
            self.tmux("kill-pane", "-t", rows[name]["pane"])
            rows[name] = {"role": name.lower(), "status": "parked", "idleParked": name == "OUTBOX"}
        self.write("roster.json", rows)
        self.assertEqual(same(), ({"DECIDE", "AUTH"}, {"DECIDE", "AUTH"}))
        self.fleet("desks", "off", "AUTH")
        self.assertEqual(same(), ({"DECIDE"}, {"DECIDE"}))

    def test_the_info_pane_says_which_desks_are_down(self):
        """lane-view lists no desk, so the pane a person looks at has to: simple mode and dev view 1, one line each."""
        code = """import json, sys, time
sys.path.insert(0, sys.argv[1])
import fleet_burn_pane as bp, fleet_info_views as V
ui = V.UI(bp.ASCII)
m = ui.build(time.time())
st = ui.new_state()
out = {"simple": ui.screen(m, 100, 40, bp.ASCII, st)}
ui.apply("d", st, m)
out["dev"] = ui.screen(m, 100, 40, bp.ASCII, st)
print(json.dumps({k: [str(x) for x in v] for k, v in out.items()}))"""
        env = dict(self.env, FLEET_INFO_PIECES_OFF="", FLEET_INFO_ACH="", FLEET_INFO_COST_CMD="", NO_COLOR="1")

        def shown(**extra):
            p = subprocess.run(["python3", "-c", code, str(Path(FLEET).parent.parent / "lib")], env=dict(env, **extra),
                               capture_output=True, text=True, timeout=90)
            self.assertEqual(p.returncode, 0, p.stderr)
            return {k: [x.strip() for x in v if x.startswith("DESK")] for k, v in json.loads(p.stdout).items()}
        rows = {name: {"role": name.lower(), "status": "live", "pane": self.pane(name)} for name in DESKS}
        self.write("roster.json", rows)
        self.assertEqual(shown(), {"simple": [], "dev": []}, "every desk healthy: no line")
        rows["ROUTE"]["pane"] = "%9999"
        self.write("roster.json", rows)
        for mode, got in shown().items():
            self.assertEqual(len(got), 1, mode)
            self.assertRegex(got[0], r"^DESK DOWN  ROUTE stopped: .", mode)
        rows["AUTH"]["pane"] = "%9998"
        self.write("roster.json", rows)
        for mode, got in shown().items():
            self.assertEqual(len(got), 1, mode)
            self.assertIn("DESKS DOWN  ROUTE stopped, AUTH stopped", got[0], mode)
        self.assertEqual(shown(FLEET_INFO_PIECES_OFF="deskdown"), {"simple": [], "dev": []})
        (self.root / "roster.json").write_text("{")
        self.assertTrue(all("DESKS ?" in got[0] for got in shown().values()), "unreadable is said, never all clear")

    def test_a_read_that_fails_is_an_error_never_an_empty_list(self):
        stub = self.root.parent / "bin"
        stub.mkdir()
        (stub / "bash").write_text('#!/bin/sh\ncase "$*" in *"status --keys"*) echo broken >&2; exit 3;; esac\n'
                                   f'exec {shlex.quote(shutil.which("bash"))} "$@"\n')
        (stub / "bash").chmod(0o755)
        path = self.env["PATH"]
        self.env["PATH"] = f"{stub}:{path}"
        got = self.fleet("desk-view", "--json", check=False)
        self.assertEqual((got.returncode, got.stdout), (1, ""))
        self.assertIn("FAIL cannot read fleet desks status: broken", got.stderr)
        self.env["PATH"] = path
        (self.root / "roster.json").write_text("{")
        got = self.fleet("desk-view", "--json", check=False)
        self.assertEqual(got.returncode, 1)
        self.assertIn("FAIL cannot read roster", got.stderr)

    def test_help_says_how_it_differs_from_desks_status(self):
        self.assertIn("How it differs from `fleet desks status`", self.fleet("desk-view", "--help").stdout)


if __name__ == "__main__":
    unittest.main()
