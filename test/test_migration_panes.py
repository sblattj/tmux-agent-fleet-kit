#!/usr/bin/env python3
"""Which desks run, as fleet_migration_panes.desk_states tells it from tmux and the process list, next to a control.

RestartLast uses it, and the 0.x move used it to decide whether the old desks still ran. These tests came from
test_migration_save.py, whose check went with that move (#645); each asserts what desk_states says, which the check's
refusals were made from: RUNNING was "still running", CANT_TELL "may be running" and STOPPED nothing.
"""

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "test"))
sys.dont_write_bytecode = True
import fleet_migration_panes as panes  # noqa: E402
import fleet_update_migration as core  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

OLD = ("WATCH", "LEARN", "LISTEN", "BROWSE")  # the desks the 0.x move looked at


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reap_dead_owners("/tmp/fleet-panes-*")  # #913: what a KILLed run left behind

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-panes-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.state = self.tmp / "state"
        self.env = {"HOME": str(self.tmp), "PATH": os.environ["PATH"], "FLEET_STATE": str(self.state),
                    "FLEET_CONFIG_DIR": str(self.tmp / "config"), "TMUX_TMPDIR": str(self.tmp),
                    "FLEET_TMUX_SOCKET": "panes-" + uuid.uuid4().hex[:10]}
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.tmp / "config").mkdir()
        self.put("roster.json", {})
        self.panes = ""
        waits = mock.patch.object(panes, "WAITS", (0,))
        waits.start()
        self.addCleanup(waits.stop)
        waited = mock.patch.object(panes, "WAITED", set())  # module state: no test sees another's
        waited.start()
        self.addCleanup(waited.stop)

    def close_pane(self, sock, pane, ended=None):
        """Close a desk's pane. Its script ends a moment later, and a look earlier in this test that found it running
        without a pane put it in panes.WAITED, so the next look would not wait for it again. In real use each check is
        a new process with an empty WAITED: start from one."""
        subprocess.run(["tmux", "-L", sock, "kill-pane", "-t", pane], check=True, timeout=20)
        panes.WAITED.clear()
        if ended:  # and wait until its script has ended, for a look that must see it stopped at once
            end = time.monotonic() + 20
            while str(ended) in subprocess.run(["ps", "-axwwo", "command="], capture_output=True, text=True).stdout:
                self.assertLess(time.monotonic(), end, f"{ended} still runs after its pane closed")
                time.sleep(0.05)

    def put(self, name, value):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return path

    def live(self, *desks):
        """ROUTE and these desks run on the fleet's own server."""
        rows = {desk: {"pane": f"%{n}"} for n, desk in enumerate(("ROUTE", *desks))}
        self.put("roster.json", rows)
        self.panes = "\n".join(f"{row['pane']}\t0\t1\t1\tbash {self.state}/launch/{desk}.sh"
                               for desk, row in rows.items())

    def ctx(self, mode="apply"):
        ctx = core.Ctx(core.Roots(), ROOT, mode)
        ctx.tmux = lambda *args, **more: self.panes
        return ctx

    def states(self, names=OLD, **env):
        """desk_states with a fresh ctx, as a new process would see it."""
        with mock.patch.dict(os.environ, env):
            return panes.desk_states(core.Ctx(core.Roots(), ROOT, "preview"), names)


class DeskStates(Case):
    def launch_script(self, name, state=None):
        """A file like the launcher's. bash stays, as in a real one."""
        path = (state or self.state) / "launch" / f"{name}.sh"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"export FLEET_NAME={name} FLEET_STATE={path.parents[1]}\n: > \"$0.up\"\nsleep 60\n:\n")
        return path

    def wait_for(self, path):
        """bash has opened the script, so the directory may be moved."""
        end = time.monotonic() + 20
        while not Path(f"{path}.up").exists():
            self.assertLess(time.monotonic(), end, path)
            time.sleep(0.02)

    def server(self, name, *lanes, state=None):
        """A real tmux server with one pane for each lane, started as the launcher does. Returns their roster rows."""
        guard_own_tmux(name, str(self.tmp), [str(self.tmp)])  # #913: TERM, HUP, INT or an exit past the cleanups
        self.addCleanup(kill_own_tmux, name)
        rows = {}
        for n, lane in enumerate(lanes):
            path = self.launch_script(lane, state)
            start = ["-f", "/dev/null", "new-session", "-s", "fixture"] if n == 0 else ["new-window", "-t", "fixture:"]
            pane = subprocess.run(["tmux", "-L", name, *start, "-d", "-P", "-F", "#{pane_id}",
                                   f"bash {path}"], check=True, capture_output=True, text=True, timeout=20)
            self.wait_for(path)
            rows[lane] = {"pane": pane.stdout.strip(), "status": "live"}
        return rows

    def test_real_tmux_decides_who_is_live(self):
        rows = self.server(self.env["FLEET_TMUX_SOCKET"], "ROUTE", "WATCH", "BROWSE")
        rows.update(LEARN={"pane": "%77"}, LISTEN={"pane": rows["ROUTE"]["pane"]})  # gone, and now another lane's
        rows["BROWSE"]["status"] = "parked"  # its pane is still open
        self.put("roster.json", rows)
        ctx = core.Ctx(core.Roots(), ROOT, "preview")
        self.assertEqual(panes.desk_states(ctx, rows), {
            "ROUTE": panes.RUNNING, "WATCH": panes.RUNNING, "BROWSE": panes.RUNNING,
            "LEARN": panes.STOPPED, "LISTEN": panes.STOPPED})

    def test_another_tmux_server_proves_nothing(self):
        own, other = self.env["FLEET_TMUX_SOCKET"], "other-" + uuid.uuid4().hex[:10]
        rows = self.server(own, "ROUTE", "LEARN", "WATCH")
        # The other fleet's server has the pane ids of ROUTE and LEARN, with the same names, and not WATCH's.
        self.server(other, "ROUTE", "LEARN", state=self.tmp / "other")
        rows["LEARN"]["status"] = "parked"
        self.close_pane(own, rows["LEARN"]["pane"], ended=self.state / "launch/LEARN.sh")  # one look, WAITS (0,)
        self.put("roster.json", rows)
        self.server("default", "shell", state=self.tmp / "third")  # TMUX_TMPDIR is the test's own
        for socket in (other, "", "none-" + other):
            with self.subTest(socket=socket), mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": socket}):
                ctx = core.Ctx(core.Roots(), ROOT, "preview")
                self.assertEqual(panes.desk_states(ctx, rows), {
                    "ROUTE": panes.CANT_TELL, "LEARN": panes.STOPPED, "WATCH": panes.CANT_TELL})
                self.assertIn("FLEET_TMUX_SOCKET", panes.UNCLEAR)  # what a refusal on CANT_TELL tells the human
        # Controls on the fleet's own server: WATCH runs, then its pane is closed.
        self.assertEqual(self.states(rows)["WATCH"], panes.RUNNING)
        self.close_pane(own, rows["WATCH"]["pane"])
        with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
            self.assertEqual(self.states(rows), {"ROUTE": panes.RUNNING, "LEARN": panes.STOPPED, "WATCH": panes.STOPPED})

    def script(self, name, state=None):
        """A launch script that runs without a pane on the server that answers."""
        path = self.launch_script(name, state)
        child = subprocess.Popen(["bash", str(path)], start_new_session=True)

        def end():
            """Safe to call again: once the script is reaped, its group may hold only the zombie of its sleep for a
            moment, and macOS answers a signal to that group with EPERM, not ESRCH."""
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, 9)
                child.wait()
            # #841: bash's child forked for `sleep` reads as `bash SCRIPT` until its exec, and a SIGKILL returns before
            # it is torn down, so on a loaded box the next look could still count it: wait until no process runs it
            line, end_by = f"bash {path}", time.monotonic() + 20
            while line in subprocess.run(["ps", "-axwwo", "command="], capture_output=True, text=True,
                                         timeout=20).stdout:
                self.assertLess(time.monotonic(), end_by, f"{path} still runs after its group was killed")
                time.sleep(0.05)
        self.addCleanup(end)
        self.wait_for(path)
        return end

    def test_a_lane_on_the_wrong_server_proves_nothing(self):
        """ROUTE and WATCH run on the fleet's server, one lane of the same fleet on another one."""
        own, other = self.env["FLEET_TMUX_SOCKET"], "other-" + uuid.uuid4().hex[:10]
        rows = {**self.server(own, "ROUTE", "WATCH"), **self.server(other, "stray")}
        pane = rows["WATCH"]["pane"]
        damaged = "text", None, {"status": "live"}, {"pane": 1}, {"pane": [pane]}, {"pane": {}}, {"pane": f" {pane} "}
        for row in (rows["WATCH"], {"pane": pane, "status": "parked"}, {"pane": pane, "parked": True}, *damaged):
            self.put("roster.json", {"first": {"pane": []}, **rows, "WATCH": row})
            for socket, state in ((other, panes.CANT_TELL), (own, panes.RUNNING)):
                with self.subTest(row=row, socket=socket):
                    self.assertEqual(self.states(FLEET_TMUX_SOCKET=socket)["WATCH"], state)
        self.put("roster.json", rows)
        self.close_pane(own, pane)
        with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
            for socket in (own, other):  # really stopped
                self.assertEqual(self.states(FLEET_TMUX_SOCKET=socket), dict.fromkeys(OLD, panes.STOPPED))

    def test_what_tmux_cannot_tell(self):
        self.put("roster.json", {"HUB": {"pane": "%1"}, "WATCH": {"pane": "%2"}})
        self.panes = f"%1\t0\t1\t1\tbash {self.state}/launch/HUB.sh\n%2"  # WATCH's start command is missing
        ctx, names = self.ctx(), ("HUB", "WATCH")
        self.assertEqual(panes.desk_states(ctx, names), {"HUB": panes.RUNNING, "WATCH": panes.STOPPED})
        for name, state in (("WATCH-2", None), ("desk-restart-WATCH", None), ("WATCH", self.tmp / "other")):
            self.script(name, state)  # not this desk's
        self.assertEqual(panes.desk_states(ctx, names)["WATCH"], panes.STOPPED)
        self.assertEqual(panes.running_scripts(ctx), {"WATCH-2", "desk-restart-WATCH"})
        self.script("WATCH")
        self.assertEqual(panes.desk_states(ctx, names)["WATCH"], panes.CANT_TELL)
        ctx.tmux = mock.Mock(side_effect=core.Refusal("tmux list-panes failed: permission denied"))
        self.assertEqual(panes.desk_states(ctx, names), {"HUB": panes.STOPPED, "WATCH": panes.CANT_TELL})

    def test_a_script_that_ends_after_its_pane(self):
        end = self.script("WATCH")
        # only the module's own sleeps: panes.time is the time module, and subprocess sleeps while it waits for ps
        mine = mock.Mock(wraps=time, sleep=lambda _: end())
        with mock.patch.object(panes, "WAITS", (0, 0)), mock.patch.object(panes, "time", mine):
            self.assertEqual(panes.desk_states(self.ctx(), ["WATCH"]), {"WATCH": panes.STOPPED})

    def test_waits_once_for_a_script_that_stays(self):
        ctx, end = self.ctx(), self.script("WATCH")
        # only the module's own sleeps: subprocess waits for ps with time.sleep too, which a patch of time.sleep would count
        sleep = mock.Mock()
        mine = mock.Mock(wraps=time, sleep=sleep)
        with mock.patch.object(panes, "WAITS", (1, 2)), mock.patch.object(panes, "time", mine):
            for names, waits in ((["WATCH"], 2), (["WATCH", "LEARN"], 0)):
                sleep.reset_mock()
                self.assertEqual(panes.desk_states(ctx, names)["WATCH"], panes.CANT_TELL)
                self.assertEqual(sleep.call_count, waits)
            self.script("LEARN")  # another one gets its own wait
            sleep.reset_mock()
            self.assertEqual(panes.desk_states(ctx, ["WATCH", "LEARN"])["LEARN"], panes.CANT_TELL)
            self.assertEqual(sleep.call_count, 2)
            end()
            self.assertEqual(panes.desk_states(ctx, ["WATCH"]), {"WATCH": panes.STOPPED})

    def test_waits_again_after_the_desk_was_seen(self):
        """Can't tell, then running on the right server, then closed: its script gets its time to end."""
        ctx, end = self.ctx(), self.script("WATCH")
        sleep = mock.Mock()  # only the module's own sleeps, as above
        with mock.patch.object(panes, "WAITS", (0, 0)), \
                mock.patch.object(panes, "time", mock.Mock(wraps=time, sleep=sleep)):
            self.assertEqual(panes.desk_states(ctx, ["WATCH"])["WATCH"], panes.CANT_TELL)
            self.live("WATCH")
            self.assertEqual(panes.desk_states(ctx, ["WATCH"])["WATCH"], panes.RUNNING)
            self.panes = ""
            sleep.side_effect = lambda _: end()
            self.assertEqual(panes.desk_states(ctx, ["WATCH"])["WATCH"], panes.STOPPED)

    def test_a_slow_process_list_shortens_the_wait(self):
        self.script("WATCH")
        table, clock = panes.procs.ppid_table, [0.0]
        for slow, most in ((0, 7.5), (1, 10), (3, 10), (6, 6)):
            def ps(timeout=None):
                self.assertEqual(timeout, panes.LIMIT)
                clock[0] += slow
                return table()

            def sleep(seconds):
                clock[0] += seconds
            panes.WAITED.clear()
            with self.subTest(slow=slow), mock.patch.object(panes.procs, "ppid_table", ps), \
                    mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)), \
                    mock.patch.object(panes, "time", mock.Mock(monotonic=lambda: clock[0], sleep=sleep)):
                began = clock[0]
                self.assertEqual(panes.desk_states(self.ctx(), OLD)["WATCH"], panes.CANT_TELL)
                self.assertLessEqual(clock[0] - began, most)
                self.assertGreaterEqual(clock[0] - began, min(most, 6))

    def test_the_state_directory_under_another_spelling(self):
        self.put("roster.json", self.server(self.env["FLEET_TMUX_SOCKET"], "ROUTE", "WATCH"))
        link = self.tmp / "link"
        link.symlink_to(self.state)
        spellings = [self.state, link]
        if (self.tmp / "STATE").exists():  # a disk that ignores letter case
            spellings.append(self.tmp / "STATE")
        for path in spellings:
            with self.subTest(path=path.name):
                self.assertEqual(self.states(FLEET_STATE=str(path))["WATCH"], panes.RUNNING)
                self.assertEqual(self.states(FLEET_STATE=str(path), FLEET_TMUX_SOCKET="none-" + uuid.uuid4().hex[:10])["WATCH"],
                                 panes.CANT_TELL)

    def test_the_state_directory_was_moved(self):
        own = self.env["FLEET_TMUX_SOCKET"]
        rows = self.server(own, "ROUTE", "WATCH")
        self.put("roster.json", {**rows, "LEARN": {"pane": rows["ROUTE"]["pane"]}})
        moved = self.tmp / "moved"
        for name in ("LISTEN", "BROWSE"):  # left behind by another fleet: this one has no LISTEN, and a BROWSE of its own
            self.script(name, self.tmp / "deleted")
        shutil.rmtree(self.tmp / "deleted")
        self.launch_script("BROWSE")
        self.assertEqual(panes.running_scripts(self.ctx()), {"ROUTE", "WATCH"})  # before the move
        self.state.rename(moved)
        path = moved / "launch/BROWSE.sh"  # started again after the move
        path.write_text(path.read_text().replace(str(self.state), str(moved)))
        with mock.patch.dict(os.environ, {"FLEET_STATE": str(moved)}):
            for socket in (own, "none-" + own):
                with self.subTest(socket=socket), mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": socket}):
                    self.assertEqual(self.states(), {**dict.fromkeys(OLD, panes.STOPPED), "WATCH": panes.CANT_TELL})
                    self.assertIn("if the state directory was moved while the desk ran, move it back", panes.UNCLEAR)
            # tmux alone is enough: the pane's script is WATCH's, from a directory that is gone
            with mock.patch.object(panes, "running_scripts", return_value=set()):
                ctx = core.Ctx(core.Roots(), ROOT, "preview")
                self.assertEqual(panes.desk_states(ctx, ["WATCH", "LEARN"]), {
                    "WATCH": panes.CANT_TELL, "LEARN": panes.STOPPED})
            self.close_pane(own, rows["WATCH"]["pane"])
            with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
                self.assertEqual(self.states(), dict.fromkeys(OLD, panes.STOPPED))  # control: closed

    def test_a_lane_launched_from_the_old_path_after_the_move(self):
        # Desks that run keep the old FLEET_STATE, so their next fleet launch makes the old launch directory again
        own = self.env["FLEET_TMUX_SOCKET"]
        rows = self.server(own, "ROUTE", "WATCH")
        self.put("roster.json", rows)
        moved = self.tmp / "moved"
        self.state.rename(moved)
        (self.state / "launch").mkdir(parents=True)
        (self.state / "launch/worker.sh").write_text("#!/bin/bash\n")
        with mock.patch.dict(os.environ, {"FLEET_STATE": str(moved)}):
            for socket in (own, "none-" + own):
                with self.subTest(socket=socket), mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": socket}):
                    states = panes.desk_states(core.Ctx(core.Roots(), ROOT, "preview"), ["WATCH"])
                    self.assertEqual(states, {"WATCH": panes.CANT_TELL})
            self.close_pane(own, rows["WATCH"]["pane"])
            with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
                self.assertEqual(panes.desk_states(core.Ctx(core.Roots(), ROOT, "preview"), ["WATCH"]),
                                 {"WATCH": panes.STOPPED})  # control: closed

    def refused(self, *parts):
        with self.assertRaises(core.Refusal) as caught:
            panes.desk_states(self.ctx(), OLD)
        for part in parts:
            self.assertIn(part, str(caught.exception))

    def test_process_list_that_cannot_be_read(self):
        self.live("WATCH")
        for broken, why in ((mock.Mock(return_value={}), "(ps listed no process)"),
                            (mock.Mock(return_value={1: 0}), "(ps did not list this process)"),
                            (mock.Mock(side_effect=FileNotFoundError("ps")), "(ps failed: FileNotFoundError: ps)")):
            with mock.patch.object(panes.procs, "ppid_table", broken):
                self.refused("the process list can't be read " + why)
                self.assertEqual(panes.desk_states(self.ctx(), ["WATCH"]), {"WATCH": panes.RUNNING})  # tmux is enough
        with mock.patch.object(panes.procs, "procargs", return_value=None):
            self.refused("the process list can't be read (the arguments of this process can't be read)")
        self.assertEqual(panes.desk_states(self.ctx(), OLD)["WATCH"], panes.RUNNING)

    def test_a_desk_without_a_pane_answers_from_its_own_records(self):
        import fleet_acp_host
        for row in ({"transport": "acp", "pane": None}, {"transport": "acp", "status": "parked"}):
            self.put("roster.json", {"WATCH": row})
            self.assertEqual(panes.desk_states(self.ctx(), OLD), dict.fromkeys(OLD, panes.STOPPED))  # no host
            for answer in ((0, ""), (1, "handed off")):
                with mock.patch.object(fleet_acp_host, "end", return_value=answer) as end:
                    self.assertEqual(panes.desk_states(self.ctx(), OLD)["WATCH"], panes.RUNNING)
                end.assert_called_once_with("WATCH", check=True)

    def test_tmux_shows_no_server(self):
        self.live("WATCH")
        self.panes = None
        stopped = dict.fromkeys(OLD, panes.STOPPED)
        self.assertEqual(panes.desk_states(self.ctx(), OLD), stopped)  # the fleet is down, and the row says WATCH runs
        end = self.script("WATCH")
        self.assertEqual(panes.desk_states(self.ctx(), OLD), {**stopped, "WATCH": panes.CANT_TELL})
        self.assertIn("end the process that runs its script", panes.UNCLEAR)
        end()
        self.assertEqual(panes.desk_states(self.ctx(), OLD), stopped)


if __name__ == "__main__":
    unittest.main()
