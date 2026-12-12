#!/usr/bin/env python3
"""The save file of the 1.0 migration: every refusal next to a control that passes, the kept copy, fleet saved-work."""

import contextlib
import datetime
import fcntl
import io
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
import fleet_migration_save as save  # noqa: E402
import fleet_update_migration as core  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402

SECRET = "SENTINEL-private-text"


def stamp(**ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Case(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-save-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.state = self.tmp / "state"
        self.env = {"HOME": str(self.tmp), "PATH": os.environ["PATH"], "FLEET_STATE": str(self.state),
                    "FLEET_CONFIG_DIR": str(self.tmp / "config"), "TMUX_TMPDIR": str(self.tmp),
                    "FLEET_TMUX_SOCKET": "save-" + uuid.uuid4().hex[:10]}
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        modules = mock.patch.object(core, "UNIT_MODULES", ("fleet_migration_save",))
        modules.start()
        self.addCleanup(modules.stop)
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

    def rows(self, name, *rows):
        return self.put(name, b"".join((row if isinstance(row, bytes) else json.dumps(row).encode()) + b"\n" for row in rows))

    def message(self, ident, **more):
        return {"id": ident, "from": "lane", "text": SECRET, **more}

    def item(self, ident, source, kind="message", to="ROUTE", **more):
        return {"id": ident, "kind": kind, "source": source, "what": SECRET, "next": SECRET, "to": to, **more}

    def document(self, *items, desk="WATCH", at=None):
        desks = {name: {"items": []} for name in save.DESKS}
        desks[desk]["items"] = list(items)
        return {"schema": 1, "savedAt": at or stamp(), "desks": desks, "settings": []}

    def saved(self, *items, **more):
        return self.write(self.document(*items, **more))

    def write(self, doc, mode=0o600):
        (self.state / "migration-1.0").mkdir(mode=0o700, exist_ok=True)
        path = self.put(save.SAVE, doc)
        path.chmod(mode)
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

    def unit(self, mode="apply"):
        return save.units(self.ctx(mode))[0]

    def accepted(self):
        core.preflight_all([self.unit("preview")])

    def refused(self, *parts, call=None):
        with self.assertRaises(core.Refusal) as caught:
            (call or self.accepted)()
        text = str(caught.exception)
        for part in parts:
            self.assertIn(part, text)
        self.assertNotIn(SECRET, text)
        return text

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = save.main(list(args))
        return code, out.getvalue(), err.getvalue()


class Sources(Case):
    def covered(self, desk, key, kind, **more):
        """Refused with the key and without an item, accepted with one under the right desk."""
        self.saved()
        self.refused(f"{desk}: 1 not saved", "\n  " + key)
        other = next(name for name in save.DESKS if name != desk)
        self.saved(self.item("a", key, kind, **more), desk=other)
        self.refused(f"{desk}: 1 not saved")
        self.saved(self.item("a", key, kind, **more), desk=desk)
        self.accepted()

    def test_nothing_open_needs_no_file(self):
        self.accepted()
        self.assertFalse((self.state / "migration-1.0").exists())

    def test_unread_message(self):
        self.rows("inbox/LEARN.jsonl", self.message("m1"), self.message("m2"))
        self.put("inbox/LEARN.cursor", b"1")
        self.covered("LEARN", "inbox/LEARN.jsonl#m2", "message")
        self.put("inbox/LEARN.cursor", b"2\n")
        self.saved()
        self.accepted()

    def test_messages_that_already_reached_the_desk(self):
        self.rows("inbox/WATCH.jsonl", self.message("m1", via="native"), self.message("m2", native="pending"),
                  self.message("m3"), self.message("m4", native="pending"), self.message("m5"))
        self.put("inbox/WATCH.native", b"m2\nread:m3\nm5\n")
        self.assertEqual(list(save.unread(self.state, "WATCH")), ["inbox/WATCH.jsonl#m4", "inbox/WATCH.jsonl#m5"])

    def test_damaged_and_repeated_lines_have_keys(self):
        self.rows("inbox/WATCH.jsonl", self.message("m1"), b'{"id": "m2\xff', b"  ", self.message("m1"), b"[]", {"text": "x"},
                  self.message("line:1"), self.message("a\nb"), self.message(["m1"], native="pending"))
        keys = list(save.unread(self.state, "WATCH"))
        self.assertEqual(keys[0], "inbox/WATCH.jsonl#m1")
        self.assertEqual([key.rpartition(":")[0] for key in keys[1:]],
                         [f"inbox/WATCH.jsonl#line:{n}" for n in (2, 3, 4, 5, 6, 7, 8)])
        self.assertEqual(keys[1], "inbox/WATCH.jsonl#" + save.line_key(2, b'{"id": "m2\xff'))
        self.saved(self.item("a", list(save.unread(self.state, "WATCH"))))
        self.accepted()

    def test_count_matches_the_mesh(self):
        import fleet_mesh as mesh
        self.rows("inbox/WATCH.jsonl", self.message("m1"), b"{broken", b" ", self.message("m2", via="native"),
                  self.message("m3", native="pending"), self.message("m4"))
        self.put("inbox/WATCH.native", b"m3\n")
        for cursor in range(6):
            self.put("inbox/WATCH.cursor", str(cursor).encode())
            self.assertEqual(len(list(save.unread(self.state, "WATCH"))), mesh.unread_count("WATCH"), cursor)

    def test_held_questions(self):
        for name in ("watch/held.jsonl", "watch/held.jsonl.releasing"):
            with self.subTest(name):
                path = self.rows(name, b"{broken")
                key = f"{name}#{save.line_key(1, b'{broken')}"
                self.covered("WATCH", key, "message")
                # The questions were released and the next one is held: the file starts again at line 1.
                self.rows(name, {"question": SECRET})
                self.refused("WATCH: 1 not saved", name + "#line:1:")
                self.refused("WATCH: 1 not saved", call=lambda: save.check_desk(self.ctx(), "WATCH"))
                path.unlink()

    def test_names_cannot_break_a_line_or_the_command(self):
        ok = "ok: the update would accept the saved work"
        names = ["a\n" + ok, "a\\n" + ok, "b\ud800", "c\x1b[2J"]
        self.put("watch.json", {"sources": [{"name": name, "kind": "command"} for name in names]})
        self.put("pr-loops.json", {"loops": {"d\n\udfff": {"lane": "WATCH"}}})
        code, out, err = self.cli("check")
        self.assertEqual((code, len(out.splitlines())), (1, 5))
        self.assertNotIn(ok, (out + err).splitlines())
        (out + err).encode("utf-8")
        self.assertTrue((out + err).replace("\n", "").isprintable())
        keys = [line.split(" ", 2)[2] for line in out.splitlines()]
        self.assertEqual(len(set(keys)), 5)
        self.saved(self.item("a", keys[0], "pr"), self.item("b", keys[1:], "feed", script=None, lastEvent=None))
        self.accepted()

    def test_saved_wait(self):
        self.put("table/T2.json", {"state": "returned", "owner": "BROWSE"})
        self.put("table/T3.json", {"state": "tabled", "owner": "worker"})
        self.accepted()
        self.put("table/T1.json", {"state": "tabled", "owner": "BROWSE", "title": SECRET})
        self.covered("BROWSE", "table/T1.json", "wait")

    def test_pr_loop(self):
        self.put("pr-loops.json", {"loops": {"a/b#1": {"lane": "WATCH", "state": "done"}, "a/b#2": {"lane": "worker"}}})
        self.accepted()
        self.put("pr-loops.json", {"loops": {"a/b#3": {"lane": "WATCH", "state": "waiting"}}})
        self.covered("WATCH", "pr-loops.json#a/b#3", "pr")

    def test_sources_in_both_files_and_a_cursor_of_neither(self):
        self.put("watch.json", b'// a comment\n{"sources": [{"name": "one", "kind": "command"}]}')
        self.covered("WATCH", "watch.json#one", "feed", script="/bin/one", lastEvent="3")
        self.put("sources.json", {"sources": [{"name": "two", "kind": "github"}]})
        self.put("watch/cursors.json", {"one": "3", "two": "4", "three": "5"})
        self.refused("2 not saved", "sources.json#two", "watch/cursors.json#three")

    def test_call_feed(self):
        self.put("feeds/call/config.json", {})
        self.put("feeds/call/status", b"stopped\n")
        self.accepted()
        self.put("feeds/call/status", b"running\n")
        self.covered("LISTEN", "feeds/call", "feed", script=None, lastEvent=None)

    def test_probe(self):
        self.rows("decide/probes.jsonl", {"id": "P1", "kind": "problem", "status": "done"},
                  {"id": "P2", "kind": "verify", "status": "running"})
        self.accepted()
        self.rows("decide/probes.jsonl", {"id": "P3", "kind": "problem", "status": "queued"})
        self.covered("LISTEN", "decide/probes.jsonl#P3", "probe")

    def test_assigned_ticket_entries(self):
        self.put("watch.json", {"prSweep": {"hosts": [{"kind": "github"}]}})
        self.accepted()
        self.put("watch.json", {"prSweep": {"tickets": []}})
        self.accepted()
        self.put("watch.json", b'// sweep\n{"prSweep": {"tickets": [{"kind": "jira", "name": "work"}]}}')
        self.covered("WATCH", "watch.json#prSweep.tickets/work@0", "feed", to="INBOX", script=None, lastEvent=None)
        self.put("watch.json", {"prSweep": {"tickets": [{"kind": "github"}, {"kind": "ado"}]}})
        self.refused("2 not saved", "watch.json#prSweep.tickets/github@0", "watch.json#prSweep.tickets/ado@1")
        self.put("watch.json", {"prSweep": {"tickets": {"kind": "github"}}})
        self.refused("invalid prSweep.tickets")

    def test_built_in_source_that_reports_through_a_filter(self):
        item = self.item("a", "watch.json#hub", "feed", script=None, lastEvent=None)
        self.saved(item)
        source = {"name": "hub", "kind": "github"}
        for filters in ([], [{"drop": True}], [{"when": {"source": "other"}, "kind": "fyi"}]):
            self.put("watch.json", {"sources": [source], "filters": filters})
            self.accepted()
        for when in ({}, {"source": "hub"}, {"source": ["x", "hub"]}, {"type": "pr"}):
            self.put("watch.json", {"sources": [source], "filters": [{"when": when, "kind": "ask"}]})
            self.refused("watch.json#hub reports through a filter")
        path = self.put("watch.json", {"sources": [source], "filters": [{"when": {"source": 5}, "kind": "ask"}]})
        self.refused(f"{path}: when.source of a filter")
        for kind in ("command", "call"):
            self.put("watch.json", {"sources": [{"name": "hub", "kind": kind}], "filters": [{"kind": "ask"}]})
            self.accepted()

    def test_every_missing_key_is_listed(self):
        self.rows("inbox/WATCH.jsonl", *(self.message(f"m{n}") for n in range(60)))
        text = self.refused("WATCH: 60 not saved")
        self.assertEqual(text.count("\n  inbox/WATCH.jsonl#m"), 60)

    def test_unreadable_old_files_refuse_with_their_path(self):
        for name, data in (("inbox/WATCH.cursor", b"x"), ("inbox/WATCH.cursor", b"-1"), ("table/T1.json", b"{"),
                           ("pr-loops.json", b"[]"), ("pr-loops.json", b'{"loops": []}'), ("watch.json", b"{"),
                           ("watch.json", b'{"sources": [1]}'), ("watch/cursors.json", b"\xff"),
                           ("decide/probes.jsonl", b"{" + SECRET.encode())):
            with self.subTest(name=name, data=data):
                path = self.put(name, data)
                self.refused(str(path))
                path.unlink()
                self.accepted()

    def test_link_and_locked_file(self):
        path = self.rows("inbox/WATCH.jsonl")
        with path.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            self.refused(f"{path} is being written")
        self.accepted()
        path.rename(self.tmp / "elsewhere")
        path.symlink_to(self.tmp / "elsewhere")
        self.refused(str(path))


class SaveFile(Case):
    def test_a_live_desk_needs_the_file(self):
        self.live("BROWSE")
        self.refused("BROWSE still running", "saved-work.json does not exist")
        self.saved()
        self.accepted()
        (self.state / save.SAVE).unlink()
        self.panes = self.panes.splitlines()[0]  # only ROUTE's: the row still names a pane that is gone
        self.accepted()

    def test_age_counts_only_with_a_live_desk(self):
        self.saved(at=stamp(hours=3))
        self.accepted()
        self.live("WATCH")
        self.refused("more than 2 hours old")
        self.saved(at=stamp(minutes=110))
        self.accepted()
        self.saved(at=stamp(minutes=-10))
        self.refused("in the future")
        self.saved(at=stamp(minutes=-3))
        self.accepted()

    def test_time_formats(self):
        for text in ("2030-01-05T17:00:00Z", "2030-01-05T17:00:00.123456Z", "2030-01-05T17:00:00+02:00"):
            self.assertIsNotNone(save.parse_time(text).tzinfo)
        for text in ("2030-01-05T17:00:00", "2030-13-05T17:00:00Z", "", None, 5):
            self.write(dict(self.document(), savedAt=text))
            self.refused("savedAt must be a time with a zone")

    def test_file_itself(self):
        path = self.saved()
        self.accepted()
        path.chmod(0o644)
        self.refused("must be private", str(path))
        path.unlink()
        path.symlink_to("/dev/null")
        self.refused("must be a regular file")
        path.unlink()
        for data, reason in ((b"\xff", "not valid UTF-8 JSON"), (b"[]", "schema"), (b" " * (save.MAX_BYTES + 1), "4 MiB")):
            self.write(data)
            self.refused(reason, str(path))

    def test_document_faults(self):
        good = self.document()
        for change, reason in (({"schema": 2}, "schema"), ({"schema": True}, "schema"), ({"settings": {}}, "settings"),
                               ({"desks": {"WATCH": {"items": []}}}, "desks must have exactly"),
                               ({"desks": dict(good["desks"], LEARN={})}, "LEARN needs a list")):
            self.write({**good, **change})
            self.refused(reason)
        self.write({**good, "extra": 1})
        self.accepted()

    def test_item_faults_name_the_item_and_not_its_text(self):
        good = self.item("a", "session", "task")
        feed = self.item("f", "session", "feed", script=SECRET, lastEvent=None)
        self.saved(good, feed)
        self.accepted()
        for change, reason in (({"id": "a b"}, "id"), ({"id": None}, "id"), ({"kind": SECRET}, "kind"), ({"to": "WATCH"}, "to"),
                               ({"source": []}, "source"), ({"source": [1]}, "source"), ({"what": " "}, "what"),
                               ({"next": "x" * 1001}, "next"), ({"id": "f"}, "repeats an id")):
            with self.subTest(change):
                self.saved(feed, {**good, **change})
                self.refused("WATCH item 2 ", reason)
        for field in ("script", "lastEvent"):
            self.saved({key: value for key, value in feed.items() if key != field})
            self.refused(f"WATCH item 1 needs {field}")

    def test_all_reasons_come_together(self):
        self.rows("inbox/WATCH.jsonl", self.message("m1"))
        self.rows("inbox/LEARN.jsonl", self.message("m2"))
        self.live("WATCH")
        self.saved(at=stamp(hours=3))
        self.refused("inbox/WATCH.jsonl#m1", "inbox/LEARN.jsonl#m2", "more than 2 hours old")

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
        self.assertEqual(list(save.live_desks(ctx)), ["WATCH", "BROWSE"])
        (self.tmp / "ps").symlink_to(shutil.which("ps"))
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp)}):
            code, out, err = self.cli("check")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("still running: tmux is not on PATH", err)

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
                (self.state / save.SAVE).unlink(missing_ok=True)
                code, _, err = self.cli("check")
                self.assertEqual(code, 1)
                self.assertIn("WATCH may be running (its launch script runs, but", err)
                self.assertIn("FLEET_TMUX_SOCKET", err)
                self.saved(at=stamp(hours=5))
                code, _, err = self.cli("check")
                self.assertEqual(code, 1)
                self.assertIn("more than 2 hours old and WATCH may be running", err)
                self.saved()
                self.assertEqual(self.cli("check")[0], 0)
        # Controls on the fleet's own server: WATCH runs, then its pane is closed.
        self.saved(at=stamp(hours=5))
        code, _, err = self.cli("check")
        self.assertEqual(code, 1)
        self.assertIn("more than 2 hours old and WATCH still running", err)
        self.close_pane(own, rows["WATCH"]["pane"])
        with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
            self.assertEqual(self.cli("check")[0], 0)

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
        self.addCleanup(end)
        self.wait_for(path)
        return end

    def test_a_lane_on_the_wrong_server_proves_nothing(self):
        """ROUTE and WATCH run on the fleet's server, one lane of the same fleet on another one."""
        own, other = self.env["FLEET_TMUX_SOCKET"], "other-" + uuid.uuid4().hex[:10]
        rows = {**self.server(own, "ROUTE", "WATCH"), **self.server(other, "stray")}
        pane = rows["WATCH"]["pane"]
        self.saved(at=stamp(hours=5))
        damaged = "text", None, {"status": "live"}, {"pane": 1}, {"pane": [pane]}, {"pane": {}}, {"pane": f" {pane} "}
        for row in (rows["WATCH"], {"pane": pane, "status": "parked"}, {"pane": pane, "parked": True}, *damaged):
            self.put("roster.json", {"first": {"pane": []}, **rows, "WATCH": row})
            for socket, text in ((other, "WATCH may be running"), (own, "WATCH still running")):
                with self.subTest(row=row, socket=socket), mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": socket}):
                    code, _, err = self.cli("check")
                    self.assertEqual(code, 1, err)
                    self.assertIn(text, err)
        self.put("roster.json", rows)
        self.close_pane(own, pane)
        with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
            for socket in (own, other):  # really stopped
                with mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": socket}):
                    self.assertEqual(self.cli("check")[0], 0)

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
                self.refused("WATCH may be running", "FLEET_TMUX_SOCKET")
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
            with self.subTest(path=path.name), mock.patch.dict(os.environ, {"FLEET_STATE": str(path)}):
                code, _, err = self.cli("check")
                self.assertEqual(code, 1)
                self.assertIn("WATCH still running", err)
                self.assertNotIn("FLEET_TMUX_SOCKET", err)
                with mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": "none-" + uuid.uuid4().hex[:10]}):
                    code, _, err = self.cli("check")
                self.assertEqual(code, 1)
                self.assertIn("WATCH may be running", err)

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
                    self.assertEqual(panes.desk_states(core.Ctx(core.Roots(), ROOT, "preview"), save.DESKS), {
                        **dict.fromkeys(save.DESKS, panes.STOPPED), "WATCH": panes.CANT_TELL})
                    code, _, err = self.cli("check")
                    self.assertEqual(code, 1)
                    self.assertIn("if the state directory was moved while the desk ran, move it back", err)
            # tmux alone is enough: the pane's script is WATCH's, from a directory that is gone
            with mock.patch.object(panes, "running_scripts", return_value=set()):
                ctx = core.Ctx(core.Roots(), ROOT, "preview")
                self.assertEqual(panes.desk_states(ctx, ["WATCH", "LEARN"]), {
                    "WATCH": panes.CANT_TELL, "LEARN": panes.STOPPED})
            self.close_pane(own, rows["WATCH"]["pane"])
            with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
                self.assertEqual(self.cli("check")[0], 0)  # control: closed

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
                    code, _, err = self.cli("check")
                    self.assertEqual(code, 1)
                    self.assertIn("WATCH may be running", err)
            self.close_pane(own, rows["WATCH"]["pane"])
            with mock.patch.object(panes, "WAITS", (0.5, 1, 2, 4, 0)):
                self.assertEqual(panes.desk_states(core.Ctx(core.Roots(), ROOT, "preview"), ["WATCH"]),
                                 {"WATCH": panes.STOPPED})  # control: closed

    def test_process_list_that_cannot_be_read(self):
        self.live("WATCH")
        self.saved()
        for broken, why in ((mock.Mock(return_value={}), "(ps listed no process)"),
                            (mock.Mock(return_value={1: 0}), "(ps did not list this process)"),
                            (mock.Mock(side_effect=FileNotFoundError("ps")), "(ps failed: FileNotFoundError: ps)")):
            with mock.patch.object(panes.procs, "ppid_table", broken):
                self.refused("the process list can't be read " + why)
                self.assertEqual(panes.desk_states(self.ctx(), ["WATCH"]), {"WATCH": panes.RUNNING})  # tmux is enough
        with mock.patch.object(panes.procs, "procargs", return_value=None):
            self.refused("the process list can't be read (the arguments of this process can't be read)")
        self.accepted()

    def test_a_desk_without_a_pane_answers_from_its_own_records(self):
        import fleet_acp_host
        for row in ({"transport": "acp", "pane": None}, {"transport": "acp", "status": "parked"}):
            self.put("roster.json", {"WATCH": row})
            self.accepted()  # no host
            for answer in ((0, ""), (1, "handed off")):
                with mock.patch.object(fleet_acp_host, "end", return_value=answer) as end:
                    text = self.refused("WATCH still running")
                end.assert_called_once_with("WATCH", check=True)
                self.assertNotIn("tmux", text)

    def test_tmux_shows_no_server(self):
        self.live("WATCH")
        self.panes = None
        self.accepted()  # the whole fleet is down, and the row still says that WATCH runs
        end = self.script("WATCH")
        self.refused("saved-work.json does not exist", "FLEET_TMUX_SOCKET", "end the process that runs its script")
        self.saved(at=stamp(hours=3))
        self.refused("more than 2 hours old")
        self.saved()
        self.accepted()
        (self.state / save.SAVE).unlink()
        end()
        self.accepted()


class Keeping(Case):
    def again(self, unit, started=True):
        """The unit in a new process, with what core saved."""
        new = core.unit_from_row(self.ctx(), json.loads(json.dumps(core.unit_row(unit))))
        new.record, new.started = json.loads(json.dumps(unit.record)), started
        return new

    def kept(self):
        self.rows("inbox/WATCH.jsonl", self.message("m1"))
        path = self.saved(self.item("a", "inbox/WATCH.jsonl#m1"))
        unit = self.unit()
        self.assertFalse(unit.done())
        core.unit_call(unit, "preflight")
        core.unit_call(unit, "apply")
        self.assertTrue(unit.done())
        return path, unit

    def test_preview_writes_nothing(self):
        self.rows("inbox/WATCH.jsonl", self.message("m1"))
        self.saved(self.item("a", "inbox/WATCH.jsonl#m1"))

        def tree():
            return {str(path): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                    for root in (self.state, self.tmp / "config") for path in [root, *root.rglob("*")]}
        before = tree()
        self.accepted()
        self.assertEqual(self.cli("check")[0], 0)
        self.assertEqual(tree(), before)

    def test_done_looks_only_at_the_kept_copy(self):
        path, unit = self.kept()
        copy = save.kept_path(self.ctx())
        self.assertEqual((copy.read_bytes(), copy.stat().st_mode & 0o777), (path.read_bytes(), 0o600))
        self.saved(self.item("a", "inbox/WATCH.jsonl#m1"), self.item("b", "session", "task"), at=stamp(hours=5))
        self.live("WATCH")
        unit = self.again(unit)
        self.assertTrue(unit.done())
        unit.preflight()  # the age is not asked twice
        self.refused("more than 2 hours old")  # a fresh migration does ask
        copy.write_bytes(b"{}")
        self.assertFalse(unit.done())
        unit.apply()
        self.assertTrue(unit.done())

    def test_killed_before_the_digest_was_saved(self):
        _, unit = self.kept()
        unit.record = {}
        unit = self.again(unit)
        self.assertFalse(unit.done())
        unit.preflight()
        unit.apply()
        self.assertTrue(unit.done())

    def test_no_file_needed(self):
        unit = self.unit()
        unit.apply()
        self.assertTrue(self.again(unit).done())
        self.assertFalse(save.kept_path(self.ctx()).exists())

    def test_undo_keeps_the_files_and_asks_again(self):
        path, unit = self.kept()
        unit.undo()
        unit = self.again(unit)
        self.assertTrue(unit.undone())
        self.assertFalse(unit.done())
        self.assertTrue(path.exists() and save.kept_path(self.ctx()).exists())
        self.live("WATCH")
        self.saved(self.item("a", "inbox/WATCH.jsonl#m1"), at=stamp(hours=3))
        self.refused("more than 2 hours old", call=unit.preflight)
        self.saved(self.item("a", "inbox/WATCH.jsonl#m1"))
        unit.preflight()
        unit.apply()
        self.assertTrue(unit.done() and not unit.undone())

    def test_a_message_read_after_the_snapshot_still_needs_an_item(self):
        old, new = self.message("m1"), self.message("m2", native="pending")
        cases = {"cursor moved": ((old, new), b"2", b"", ["m2"]),
                 "native mark": ((old, new), b"1", b"m2\n", ["m2"]),
                 "new native row": ((old, new, self.message("m3", via="native")), b"1", b"m2\n", ["m2", "m3"])}
        for name, (rows, cursor, native, wanted) in cases.items():
            with self.subTest(name):
                self.rows("inbox/WATCH.jsonl", old, new)
                self.put("inbox/WATCH.cursor", b"1")
                self.put("inbox/WATCH.native", b"")
                since = json.loads(json.dumps(save.snapshot(self.state, "WATCH")))
                self.assertEqual(since, {"rows": 2, "unread": ["inbox/WATCH.jsonl#m2"]})
                self.rows("inbox/WATCH.jsonl", *rows)
                self.put("inbox/WATCH.cursor", cursor)
                self.put("inbox/WATCH.native", native)
                self.saved()
                save.check_desk(self.ctx(), "WATCH")  # the control: without it they count as read
                keys = [f"inbox/WATCH.jsonl#{ident}" for ident in wanted]
                text = self.refused(f"WATCH: {len(keys)} not saved", *keys,
                                    call=lambda: save.check_desk(self.ctx(), "WATCH", since))
                self.assertNotIn("#m1", text)
                self.saved(self.item("w1", keys))
                save.check_desk(self.ctx(), "WATCH", since)

    def test_check_desk_before_closing(self):
        self.kept()
        one, two = self.item("a", "inbox/WATCH.jsonl#m1"), self.item("b", "inbox/WATCH.jsonl#m2")
        save.check_desk(self.ctx(), "WATCH")
        self.rows("inbox/WATCH.jsonl", self.message("m1"), self.message("m2"))
        self.refused("WATCH: 1 not saved", "inbox/WATCH.jsonl#m2", call=lambda: save.check_desk(self.ctx(), "WATCH"))
        save.check_desk(self.ctx(), "LEARN")
        self.saved(one, two, at=stamp(hours=9))
        save.check_desk(self.ctx(), "WATCH")
        for items in ([two], [dict(one, next="other"), two]):
            self.saved(*items)
            self.refused("lost or changed 1 saved items", call=lambda: save.check_desk(self.ctx(), "LEARN"))
        (self.state / save.SAVE).unlink()
        self.refused("lost or changed", call=lambda: save.check_desk(self.ctx(), "LEARN"))


class Command(Case):
    def test_check(self):
        line = b'{"broken \xff\x1b[31m'
        damaged = "inbox/WATCH.jsonl#" + save.line_key(2, line)
        self.rows("inbox/WATCH.jsonl", self.message("m1"), line)
        self.put("table/T1.json", {"state": "tabled", "owner": "LEARN"})
        code, out, err = self.cli("check")
        self.assertEqual((code, out), (1, f"WATCH message inbox/WATCH.jsonl#m1\nWATCH message {damaged}\n"
                                          "LEARN wait table/T1.json\n"))
        self.assertNotIn(SECRET, out + err)
        code, out, _ = self.cli("check", "--raw", "--desk", "WATCH")
        self.assertIn(SECRET, out)
        self.assertIn('{"broken \\xff [31m', out)
        self.assertNotIn("LEARN", out)
        self.assertIn(f"see {self.state / 'table/T1.json'}", self.cli("check", "--raw")[1])
        doc = self.document(self.item("a", ["inbox/WATCH.jsonl#m1", damaged]))
        doc["desks"]["LEARN"]["items"] = [self.item("b", "table/T1.json", "wait")]
        self.write(doc)
        self.assertEqual(self.cli("check"), (0, "ok: the update would accept the saved work\n", ""))

    def test_list_done_receipt(self):
        path = self.saved(self.item("a", "session", "task"), self.item("b", "session", "task", to="DECIDE", what="x\x1b[2Jy"))
        before = path.read_bytes()
        code, out, _ = self.cli("list")
        self.assertEqual(code, 0)
        self.assertIn("x [2Jy", out)
        self.assertEqual([row["id"] for row in json.loads(self.cli("list", "--to", "DECIDE", "--json")[1])], ["b"])
        code, _, err = self.cli("done", "a", "nope")
        self.assertEqual((code, (self.state / save.DONE).exists()), (1, False))
        self.assertIn("nothing was marked", err)
        for _ in range(2):
            self.assertEqual(self.cli("done", "a")[0], 0)
        self.assertEqual([row["id"] for row in json.loads(self.cli("list", "--open", "--json")[1])], ["b"])
        counts = json.loads(self.cli("receipt", "--json")[1])
        self.assertEqual((counts["saved"], counts["done"], counts["open"]), (2, 1, 1))
        self.assertEqual(counts["kinds"], {"task": {"saved": 2, "done": 1, "open": 1}})
        self.assertNotIn(SECRET, "".join(self.cli("receipt")[1:]) + json.dumps(counts))
        self.assertEqual(path.read_bytes(), before)

    def test_a_mark_counts_only_for_the_item_it_was_made_for(self):
        old, new = self.item("w1", "inbox/WATCH.jsonl#m1"), self.item("w1", "inbox/WATCH.jsonl#m2")
        for item, marks in ((old, 0), (new, 0), (old, 1), (new, 1)):
            self.saved(item)
            self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["done"], marks)
            self.assertEqual(len(json.loads(self.cli("list", "--open", "--json")[1])), 1 - marks)
            self.assertEqual(self.cli("done", "w1")[0], 0)
            self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 0)

    def test_a_feed_is_done_only_after_inbox_read_it(self):
        self.saved(self.item("f", "session", "feed", "INBOX", script="/x", lastEvent="1"),
                   self.item("g", "session", "feed", "INBOX", script=None, lastEvent=None))
        self.assertEqual(self.cli("done", "g")[0], 0)
        self.assertIn("--polled", self.cli("done", "f")[2])
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 1)
        self.assertEqual(self.cli("done", "f", "--polled")[0], 0)
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 0)

    def test_assigned_tickets_are_done_only_after_inbox_read_them(self):
        """No script of their own, but nothing reports them once WATCH is closed until INBOX polls a tickets source."""
        self.saved(self.item("t", ["watch.json#prSweep.tickets/work@0"], "feed", "INBOX", script=None, lastEvent=None))
        code, _, err = self.cli("done", "t")
        self.assertEqual((code != 0, "--polled" in err, "tickets source" in err), (True, True, True))
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 1)
        self.assertEqual(self.cli("done", "t", "--polled")[0], 0)
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 0)

    def test_without_a_file_and_with_damaged_marks(self):
        self.assertIn("no saved work", self.cli("list")[2])
        self.saved(self.item("a", "session", "task"))
        self.put(save.DONE, b"{")
        self.assertEqual(self.cli("done", "a")[0], 1)
        self.assertEqual((self.state / save.DONE).read_bytes(), b"{")


if __name__ == "__main__":
    unittest.main()
