"""Exercise live intake through fleet, using two scratch fleets and the real sealed relay protocol."""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import datetime as dt
import json
import os
from pathlib import Path
import select
import shutil
import stat
import subprocess
import sys
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mesh import FAKE_TMUX, keys  # noqa: E402
from test_relay import Fleet, calls, relay  # noqa: E402
from test_relay_file import FileBase, ROOT, rfile  # noqa: E402
from listen_sources.live_intake import Intake  # noqa: E402
from fleet_live_nudge import fresh_files  # noqa: E402

COMMAND = [str(Path(ROOT) / "bin" / "fleet"), "watch", "live-nudge"]
STARTED = int(time.time()) - 30


def stamp(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def turn(n, at, text, name="Speaker A"):
    return {"n": n, "t": at, "who": "them", "name": name, "text": text}


class TestLiveIntake(FileBase):
    def setUp(self):
        super().setUp()
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": ["LIVE-INTAKE", "DECIDE"]}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["LIVE-INTAKE", "DECIDE"]}})
        for fleet in (self.a, self.b):
            fleet.roster["INBOX"] = dict(name="INBOX", cli="claude", mode="desk", pane="%5", status="live")
            fleet.roster["LISTEN"] = dict(name="LISTEN", cli="claude", mode="desk", pane="%6", status="live")
            fleet.write_roster()
            Path(fleet.bin, "tmux").write_text(FAKE_TMUX, encoding="utf-8")
            Path(fleet.bin, "tmux").chmod(0o755)
            Path(fleet.bin, "tmux.panes").write_text("%5\n%6\n", encoding="utf-8")
        self.source = Path(self.src) / "sample-call.jsonl"
        self.switch = Path(self.a.bin, "inbox-switch")
        self.switch.write_text(
            '#!/bin/sh\n[ "$*" = "inbox source-enabled live" ] || exit 99\n'
            'test ! -f "$FLEET_STATE/test-switch" || exit "$(cat "$FLEET_STATE/test-switch")"\n',
            encoding="utf-8")
        self.switch.chmod(0o755)
        self.clock = None
        self.source_changed = None
        self.clock_path = Path(self.src, "sitecustomize.py")
        self.clock_path.write_text(
            'import functools, os, time\nif "LIVE_TEST_CLOCK" in os.environ:\n'
            '    time.time = lambda: float(os.environ["LIVE_TEST_CLOCK"])\n'
            'if "LIVE_TEST_SOURCE_CTIME" in os.environ:\n'
            '    real_stat = os.stat\n'
            '    class SourceStat:\n'
            '        def __init__(self, original):\n'
            '            self.original = original\n'
            '            self.st_ctime = float(os.environ["LIVE_TEST_SOURCE_CTIME"])\n'
            '            self.st_ctime_ns = int(self.st_ctime * 1e9)\n'
            '        def __getattr__(self, name):\n'
            '            return getattr(self.original, name)\n'
            '    def stat(path, *args, **kwargs):\n'
            '        original = real_stat(path, *args, **kwargs)\n'
            '        if not isinstance(path, int) and os.fspath(path) == os.environ["FLEET_LIVE_GLOB"]:\n'
            '            return SourceStat(original)\n'
            '        return original\n'
            '    os.stat = functools.partial(stat)\n',
            encoding="utf-8")

    def set_clock(self, offset=0):
        self.clock = STARTED + 30 + offset

    def pump(self, fleet, token=None):
        extra = {"fleet_bin": str(self.switch)}
        with patch.multiple(fleet, **extra):
            if self.clock is None:
                return super().pump(fleet, token)
            with patch.object(time, "time", return_value=self.clock):
                return super().pump(fleet, token)

    def cli_env(self, fleet):
        with self.at(fleet):
            source = self.source if fleet is self.a else Path(fleet.root, "no-local-call.jsonl")
            fleet_bin = str(self.switch) if self.switch else COMMAND[0]
            env = dict(os.environ, FLEET_BIN=fleet_bin, FLEET_LIVE_GLOB=str(source), FLEET_LIVE_RENUDGE_SECS="600")
            if self.clock is not None:
                env.update(PYTHONPATH=self.src, LIVE_TEST_CLOCK=str(self.clock))
                if self.source_changed is not None and fleet is self.a:
                    env["LIVE_TEST_SOURCE_CTIME"] = str(self.source_changed)
            return env

    def run_cli(self, *args, fleet=None, want=0):
        result = subprocess.run(COMMAND + list(args), env=self.cli_env(fleet or self.a),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, want, result.stderr + result.stdout)
        return result

    def cli(self, *args, fleet=None, want=0):
        return self.run_cli(*args, fleet=fleet, want=want).stdout

    def meta_file(self, call_id, fleet=None):
        return Path((fleet or self.a).state, "live-intake", "meta", call_id + ".json")

    def edit_meta(self, call_id, **changes):
        path = self.meta_file(call_id)
        doc = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(dict(doc, **changes)), encoding="utf-8")

    def send_snapshot(self, rows, target="LIVE-INTAKE"):
        path = Path(self.src, "live-transcript.jsonl")
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return self.send_file([str(path)], to=target + "@bravo")["xfer"]

    def sending(self):
        return sorted(p.name for p in Path(self.a.state, "relay", "sending").glob("*")
                      if len(p.name) == 32)

    def live_drop(self, xfer):
        root = Path(self.drop_root())
        private = root / ".live-intake" / "alpha" / xfer
        return private if private.exists() else root / "alpha" / xfer

    def write_source(self, *turns, ended=False, started=STARTED, stale=False):
        tmp = self.source.with_suffix(".tmp")
        updated = time.time() if self.clock is None else self.clock
        records = [{"meta": {"started": started, "updated": updated, "ended": ended, "stale": stale}}, *turns]
        tmp.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        tmp.replace(self.source)
        if self.clock is not None:
            os.utime(self.source, (self.clock, self.clock))
            self.source_changed = self.clock

    def calls_dir(self, fleet=None):
        return Path((fleet or self.a).state, "live-intake", "calls")

    def new_id(self, fleet=None):
        paths = list(self.calls_dir(fleet).glob("*.jsonl"))
        self.assertEqual(len(paths), 1)
        return paths[0].stem

    def following(self, call_id, *args, fleet=None):
        return [json.loads(line) for line in self.cli("follow", call_id, "--once", *args, fleet=fleet).splitlines()]

    def starts(self, fleet=None):
        return [t for t in self.texts(fleet or self.a, "INBOX") if t.startswith("LIVE-CALL start")]

    def test_local_wake_cutover_and_restart_with_reordered_turns(self):
        config = Path(self.a.state, "live-nudge.json")
        self.write_source()
        self.cli("run", "--once")
        self.assertEqual(self.starts(), [])
        self.assertEqual(len(self.texts(self.a, "LISTEN")), 1)
        config.write_text('{"inbox": true}', encoding="utf-8")
        self.cli("run", "--once")
        cid = self.new_id()
        self.assertIn("Run this in Monitor", self.starts()[0])
        self.assertIn(cid, self.starts()[0])
        self.assertTrue(any("%5" in cmd for cmd in keys(str(Path(self.a.bin, "tmux")))))
        self.assertEqual(len(self.texts(self.a, "LISTEN")), 1)
        start, = self.following(cid)
        self.assertEqual(start, {"version": 1, "call_id": cid, "seq": 0, "event": "start",
                                 "time": stamp(STARTED)})

        self.write_source(turn(0, 8, "First line"))
        self.cli("intake", "--once")
        line, = self.following(cid, "--after", "0")
        self.assertEqual((line["seq"], line["text"], line["speaker"], line["time"]),
                         (1, "First line", "Speaker A", stamp(STARTED + 8)))
        self.write_source(turn(1, 2, "An earlier sound arrived later", "Speaker B"),
                          turn(0, 8, "First line", "Backfilled label"), ended=True)
        self.cli("intake", "--once")
        new_line, end = self.following(cid, "--after", "1")
        self.assertEqual((new_line["seq"], new_line["speaker"]), (2, "Speaker B"))
        self.assertEqual((end["event"], end["seq"]), ("end", 3))
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid), [start, line, new_line, end])
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.cli("follow", cid, "--after", "3"), "")

    def test_watcher_reconnect_catches_end_after_freshness_window(self):
        self.write_source(turn(0, 3, "Before the watcher stopped"))
        self.cli("intake", "--once")
        cid = self.new_id()
        cursor = Path(self.a.state, "live-intake", "local-scan.json")
        self.assertTrue(cursor.is_file(), "local watch saved no scan position")
        before = time.time() - 1800
        cursor.write_text(json.dumps(before), encoding="utf-8")
        self.edit_meta(cid, source_mtime=before)
        self.write_source(turn(0, 3, "Before the watcher stopped"),
                          turn(1, 9, "While the watcher was stopped"), ended=True)
        os.utime(self.source, (before + 1, before + 1))
        self.cli("intake", "--once")
        line, end = self.following(cid, "--after", "1")
        self.assertEqual((line["seq"], line["event"], end["seq"], end["event"]), (2, "line", 3, "end"))
        self.assertEqual(len(self.starts()), 1)

    def seed_replay_call(self, *, old=False):
        self.set_clock()
        started = STARTED - 7200 if old else STARTED
        self.write_source(turn(0, 3, "First synthetic line"), started=started)
        if old:
            os.utime(self.source, (started + 4, started + 4))
        self.cli("intake", "--once")
        return started

    def test_first_scan_does_not_replay_old_transcript(self):
        self.seed_replay_call(old=True)
        self.assertEqual(self.starts(), [])
        self.assertEqual(list(self.calls_dir().glob("*.jsonl")), [])

    def test_long_restart_publishes_only_new_line_and_end(self):
        started = self.seed_replay_call()
        cid = self.new_id()
        original = self.following(cid)
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid), original)
        self.assertEqual(len(self.starts()), 1)
        self.set_clock(60)
        self.write_source(turn(0, 3, "First synthetic line"), turn(1, 63, "Arrived offline"),
                          started=started, ended=True)
        self.set_clock(7200)
        self.cli("intake", "--once")
        delta = self.following(cid, "--after", "1")
        self.assertEqual([(r["event"], r.get("text")) for r in delta],
                         [("line", "Arrived offline"), ("end", None)])
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid, "--after", "1"), delta)
        self.assertEqual(len(self.starts()), 1)

    def test_source_file_operations_do_not_replay_known_turns(self):
        started = self.seed_replay_call()
        cid = self.new_id()
        original = self.following(cid)
        source = self.source
        for operation in ("touch", "rewrite", "resync", "copy", "rename"):
            with self.subTest(operation=operation):
                self.clock += 4
                at = self.clock
                if operation == "touch":
                    os.utime(self.source, (at, at))
                elif operation == "rewrite":
                    self.write_source(turn(0, 3, "First synthetic line"), started=started)
                elif operation == "resync":
                    tmp = self.source.with_suffix(".sync")
                    shutil.copyfile(self.source, tmp)
                    tmp.replace(self.source)
                    os.utime(self.source, (at, at))
                else:
                    new = self.source.with_name(operation + ".jsonl")
                    if operation == "copy":
                        shutil.copyfile(self.source, new)
                    else:
                        self.source.rename(new)
                    self.source = new
                    os.utime(new, (at, at))
                self.cli("intake", "--once")
                self.assertEqual(self.following(cid), original)
                self.assertEqual(len(self.starts()), 1)
                self.assertEqual(self.new_id(), cid)
                if operation == "copy":
                    self.source.unlink()
                    self.source = source
        self.clock += 4
        self.write_source(turn(0, 3, "First synthetic line"), turn(1, 51, "After the rename"),
                          started=started)
        self.cli("intake", "--once")
        line, = self.following(cid, "--after", "1")
        self.assertEqual((line["event"], line["text"]), ("line", "After the rename"))
        self.assertEqual(len(self.starts()), 1)

    def test_missing_and_corrupt_scan_state_do_not_replay_known_turns(self):
        started = self.seed_replay_call()
        cid = self.new_id()
        original = self.following(cid)
        cursor = Path(self.a.state, "live-intake", "local-scan.json")
        for invalid in (None, "{bad"):
            with self.subTest(cursor=invalid):
                if invalid is None:
                    cursor.unlink()
                else:
                    cursor.write_text(invalid)
                self.clock += 10
                self.write_source(turn(0, 3, "First synthetic line"), started=started)
                result = self.run_cli("intake", "--once", want=0 if invalid is None else 1)
                if invalid is not None:
                    self.assertIn("local-scan.json: damaged scan state reset", result.stderr)
                self.assertEqual(self.following(cid), original)
                self.assertEqual(len(self.starts()), 1)

    def test_long_restart_recovers_new_line_without_scan_state(self):
        self.seed_replay_call()
        cid = self.new_id()
        Path(self.a.state, "live-intake", "local-scan.json").unlink()
        self.set_clock(60)
        self.write_source(turn(0, 3, "First synthetic line"), turn(1, 63, "Arrived offline"), ended=True)
        self.set_clock(7200)
        self.cli("intake", "--once")
        delta = self.following(cid, "--after", "1")
        self.assertIn("Arrived offline", [r.get("text") for r in delta])

    def test_future_local_and_paused_cursors_recover_offline_line(self):
        for filename in ("local-scan.json", "paused.json"):
            with self.subTest(filename=filename):
                self.tearDown()
                self.setUp()
                self.seed_replay_call()
                cid = self.new_id()
                self.set_clock(60)
                self.write_source(turn(0, 3, "First synthetic line"),
                                  turn(1, 63, "Arrived offline"), ended=True)
                cursor = Path(self.a.state, "live-intake", filename)
                cursor.write_text(json.dumps(self.clock + 86400), encoding="utf-8")
                if filename == "paused.json":
                    # Emulate an older version recording a scan past the offline line.
                    cursor.with_name("local-scan.json").write_text(json.dumps(self.clock + 5), encoding="utf-8")
                self.set_clock(7200)
                result = self.run_cli("intake", "--once", want=1)
                self.assertIn(filename + ": damaged scan state reset", result.stderr)
                self.cli("intake", "--once")
                delta = self.following(cid, "--after", "1")
                self.assertEqual([row["event"] for row in delta], ["line", "end"])
                self.assertEqual(delta[0]["text"], "Arrived offline")
                self.assertEqual(len(self.starts()), 1)

    def test_paused_switch_preserves_calls_and_cursor_across_restart(self):
        self.switch = Path(self.a.bin, "inbox-switch")
        self.switch.write_text(
            '#!/bin/sh\n[ "$*" = "inbox source-enabled live" ] || exit 99\n'
            'exit "$(cat "$FLEET_STATE/test-switch")"\n', encoding="utf-8")
        self.switch.chmod(0o755)
        status = Path(self.a.state, "test-switch")
        status.write_text("0", encoding="utf-8")
        self.write_source()
        self.cli("intake", "--once")
        cid = self.new_id()
        self.assertEqual(self.following(cid)[0]["event"], "start")

        status.write_text("1", encoding="utf-8")
        self.write_source(turn(0, 3, "A paused line"), ended=True)
        self.cli("intake", "--once")
        self.cli("ingest", str(self.source), want=1)
        self.assertEqual(self.following(cid, "--after", "0"), [])
        paused = Path(self.a.state, "live-intake", "paused.json")
        before = time.time() - 1800
        paused.write_text(json.dumps(before), encoding="utf-8")
        self.edit_meta(cid, source_mtime=before)
        os.utime(self.source, (before + 1, before + 1))
        status.write_text("2", encoding="utf-8")
        self.cli("intake", "--once")
        self.assertEqual(self.cli("follow", cid, "--once"), "")
        status.write_text("0", encoding="utf-8")
        self.assertEqual(self.following(cid, "--after", "0"), [])
        self.cli("intake", "--once")
        self.assertEqual([r["event"] for r in self.following(cid, "--after", "0")], ["line", "end"])
        self.assertFalse(paused.exists())
        self.assertEqual(len(self.starts()), 1)

    def test_running_poller_exits_after_end(self):
        self.write_source()
        self.cli("intake", "--once")
        cid = self.new_id()
        with subprocess.Popen(COMMAND + ["follow", cid, "--poll", "0.05"], env=self.cli_env(self.a),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as follower:
            try:
                ready, _, _ = select.select([follower.stdout], [], [], 5)
                self.assertTrue(ready, "follower never emitted the start")
                self.assertEqual(json.loads(follower.stdout.readline())["event"], "start")
                self.assertIsNone(follower.poll(), "live follower exited before the end")
                self.write_source(turn(0, 4, "Live poller line"), ended=True)
                self.cli("intake", "--once")
                out, err = follower.communicate(timeout=5)
                self.assertEqual(follower.returncode, 0, err)
                records = [json.loads(line) for line in out.splitlines()]
                self.assertEqual([(r["seq"], r["event"]) for r in records], [(1, "line"), (2, "end")])
            finally:
                if follower.poll() is None:
                    follower.kill()

    def test_pending_inbox_wakes_after_desk_returns_and_claude_rearms(self):
        self.a.roster["INBOX"]["status"] = "parked"
        self.a.write_roster()
        self.write_source(turn(0, 3, "Some words"))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.assertEqual(self.starts(), [])
        self.a.roster["INBOX"]["status"] = "live"
        self.a.write_roster()
        self.cli("intake", "--once")
        self.assertEqual(len(self.starts()), 1)
        meta = Path(self.a.state, "live-intake", "meta", cid + ".json")
        doc = json.loads(meta.read_text(encoding="utf-8"))
        doc["announced"] = time.time() - 601
        meta.write_text(json.dumps(doc), encoding="utf-8")
        heartbeat = meta.parent.parent / "heartbeats" / cid
        heartbeat.parent.mkdir()
        heartbeat.touch()
        self.cli("intake", "--once")
        self.assertFalse(any("re-arm" in t for t in self.texts(self.a, "INBOX")))
        heartbeat.unlink()
        self.cli("intake", "--once")
        self.cli("intake", "--once")
        rearm = [t for t in self.texts(self.a, "INBOX") if "re-arm" in t]
        self.assertEqual(len(rearm), 1)
        # a follower that never printed is a stall (#605): the re-arm replays the call and DECIDE hears once
        self.assertTrue(rearm[0].endswith("follow %s" % cid), rearm[0])
        self.assertEqual(len(self.stalls()), 1)
        doc = json.loads(meta.read_text(encoding="utf-8"))
        doc["rearmed"] = doc["announced"]
        meta.write_text(json.dumps(doc), encoding="utf-8")
        self.write_source(turn(0, 3, "Some words"), ended=True)
        self.cli("intake", "--once")
        self.assertEqual([t for t in self.texts(self.a, "INBOX") if "re-arm" in t], rearm)

    def test_forward_replays_and_resumes_over_authenticated_relay(self):
        self.b.roster["INBOX"].update(cli="codex", session_id="test-inbox")
        self.b.write_roster()
        self.write_source()
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.cli("intake", "--relay-only", "--once", fleet=self.b)
        self.assertEqual(self.starts(self.b), [])
        self.assertFalse(self.calls_dir(self.b).exists())
        self.round_trip()
        self.cli("intake", "--relay-only", "--once", fleet=self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.assertEqual(self.new_id(self.b), cid)
        self.assertEqual(len(self.starts(self.b)), 1)
        self.assertIn("Run this poller", self.starts(self.b)[0])
        wakes = calls(self.b.codex)
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0][:4], ["queue", "--thread", "test-inbox", "--message"])
        self.assertIn("run peer_inbox to read it", wakes[0][4])  # #698: the pointer; the notice is in the inbox
        self.assertIn(cid, self.starts(self.b)[0])
        start, = self.following(cid, fleet=self.b)

        # Accumulate changes while the relay is down. The next sealed snapshot
        # includes the full prefix plus the missed lines and explicit end.
        self.write_source(turn(0, 10, "Synthetic line one"))
        self.cli("ingest", str(self.source), "--to", "bravo")
        self.write_source(turn(0, 10, "Synthetic line one"), turn(1, 11, "Synthetic line two"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        self.assertEqual(self.following(cid, "--after", "0", fleet=self.b), [])
        self.round_trip()
        self.cli("intake", "--relay-only", "--once", fleet=self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once")
        self.round_trip()
        self.cli("intake", "--relay-only", "--once", fleet=self.b)
        resumed = self.following(cid, "--after", "0", fleet=self.b)
        self.assertEqual([row["seq"] for row in resumed], [1, 2, 3])
        self.assertEqual([row["event"] for row in resumed], ["line", "line", "end"])
        self.assertEqual(resumed[1]["text"], "Synthetic line two")
        self.assertEqual(self.following(cid, fleet=self.b), [start, *resumed])
        self.assertEqual(self.starts(self.a), [])

        # Re-deliver a longer prefix plus the end, then a short old snapshot.
        payload = Path(self.src, "live-transcript.jsonl")
        for rows in ([start, *resumed], [start]):
            payload.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            self.send_file([str(payload)], to="LIVE-INTAKE@bravo")
            self.round_trip()
            self.cli("intake", "--relay-only", "--once", fleet=self.b)
        self.assertEqual(self.following(cid, "--after", "3", fleet=self.b), [])
        self.assertEqual(len(self.starts(self.b)), 1)
        self.assertEqual(calls(self.b.codex), wakes)
        self.assertEqual(self.texts(self.b, "INBOX"), self.starts(self.b))

    def test_invalid_relay_gap_conflict_and_wrong_addressee(self):
        self.write_source(turn(0, 8, "Synthetic example"))
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        original = self.following(cid, fleet=self.b)
        payload = Path(self.src, "live-transcript.jsonl")

        for bad, target, rc in (
            ([original[0], dict(original[1], seq=2)], "LIVE-INTAKE", 0),
            ([original[0], dict(original[1], text="Conflicting text")], "LIVE-INTAKE", 1),
            ([original[0], original[1], dict(original[1], seq=2)], "DECIDE", 0),
        ):
            with self.subTest(target=target, rc=rc, bad=bad):
                payload.write_text("".join(json.dumps(r) + "\n" for r in bad), encoding="utf-8")
                self.send_file([str(payload)], to=target + "@bravo")
                self.round_trip()
                self.cli("intake", "--once", fleet=self.b, want=rc)
                self.assertEqual(self.following(cid, fleet=self.b), original)
        self.assertEqual(len(self.starts(self.b)), 1)


    def test_delayed_ack_and_refusal_do_not_requeue_ended_snapshot(self):
        self.write_source(ended=True)
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        first, = self.sending()
        self.pump(self.a)
        self.assertEqual(self.state(first)["state"], "sent")
        for _ in range(3):
            self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [first])
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.assertEqual(self.state(first)["state"], "delivered")
        self.cli("intake", "--relay-only", "--once")
        self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [first])
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(self.following(cid, fleet=self.b)[-1]["event"], "end")
        self.assertEqual(self.starts(self.b), [])

        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE"]}})
        self.write_source(ended=True, started=STARTED - 1)
        self.cli("ingest", str(self.source), "--to", "bravo")
        refused, = set(self.sending()) - {first}
        self.round_trip()
        self.assertEqual(self.state(refused)["state"], "failed")
        error = self.run_cli("intake", "--relay-only", "--once", want=1).stderr
        self.assertEqual(error.count("forwarding stopped"), 1)
        self.assertEqual(self.run_cli("intake", "--relay-only", "--once").stderr, "")
        self.assertEqual(set(self.sending()), {first, refused})

    def test_bad_relay_and_damaged_state_leave_shared_watcher_alive(self):
        other = str(uuid.uuid4())
        bad = self.send_snapshot([dict(version=1, call_id=other, event="start", seq=0, time=stamp(STARTED))])
        self.write_source()
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        (self.live_drop(bad) / "live-transcript.jsonl").write_text("[" * 200000, encoding="utf-8")
        cfg = Path(self.b.state, "live-nudge.json")
        cfg.write_text('{"inbox": true}', encoding="utf-8")
        paused = Path(self.b.state, "live-intake", "paused.json")
        paused.parent.mkdir()
        paused.write_text("{}", encoding="utf-8")
        result = self.run_cli("run", "--once", fleet=self.b)
        self.assertIn("relay %s rejected" % bad, result.stderr)
        self.assertIn("damaged scan state reset", result.stderr)
        self.assertEqual(self.new_id(self.b), cid)
        self.assertEqual(len(self.starts(self.b)), 1)
        self.meta_file(cid, self.b).write_text('[]', encoding="utf-8")
        self.assertIn("call %s" % cid, self.run_cli("run", "--once", fleet=self.b).stderr)
        self.assertNotIn(cid, self.run_cli("run", "--once", fleet=self.b).stderr)
        self.assertFalse(self.live_drop(bad).exists())

    def test_restarted_source_appends_one_revision_and_recovers_after_end(self):
        self.write_source(turn(0, 2, "Uncorrected words"))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.write_source(turn(0, 2, "Corrected words"), turn(1, 3, "The next line"), ended=True)
        self.cli("intake", "--once")
        revision, line, end = self.following(cid, "--after", "1")
        self.assertEqual((revision["event"], revision["revises"], revision["text"]),
                         ("revision", 1, "Corrected words"))
        self.assertEqual((line["event"], line["text"], end["event"]), ("line", "The next line", "end"))
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid, "--after", "4"), [])
        self.write_source(turn(0, 2, "Corrected words"), turn(1, 3, "The next line"),
                          turn(2, 7, "Late words"))
        self.cli("intake", "--once")
        resume, late = self.following(cid, "--after", "4")
        self.assertEqual((resume["event"], late["event"], late["text"]), ("resume", "line", "Late words"))
        notice = next(t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL resume"))
        self.assertIn(cid + " --after SEQ", notice)
        self.assertEqual(len(self.starts()), 1)

    def test_idle_source_gets_lost_end_and_returns_to_same_call(self):
        self.write_source(turn(0, 2, "First part"))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.edit_meta(cid, source_mtime=time.time() - 850)
        self.source.unlink()
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid, "--after", "1"), [])
        self.edit_meta(cid, source_mtime=time.time() - 901)
        self.cli("intake", "--once")
        end, = self.following(cid, "--after", "1")
        self.assertEqual((end["event"], end["reason"]), ("end", "lost"))
        self.write_source(turn(0, 2, "First part"), turn(1, 8, "After the reconnect"))
        self.cli("intake", "--once")
        self.assertEqual(self.new_id(), cid)
        self.assertEqual([r["event"] for r in self.following(cid, "--after", "2")], ["resume", "line"])
        self.write_source(turn(0, 2, "First part"), turn(1, 8, "After the reconnect"), ended=True, stale=True)
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid, "--after", "4")[0]["reason"], "lost")
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid, "--after", "5"), [])

    def test_old_and_ended_transcripts_are_readable_without_a_wake_and_expire(self):
        self.write_source(started=STARTED - 1800)
        old = self.cli("ingest", str(self.source)).strip()
        self.assertEqual(self.following(old)[0]["event"], "start")
        self.write_source(ended=True)
        ended = self.cli("ingest", str(self.source)).strip()
        self.assertEqual(self.following(ended)[-1]["event"], "end")
        self.assertEqual(self.starts(), [])

        cfg = Path(self.a.state, "live-nudge.json")
        cfg.write_text('{"inboxRetentionDays": 1}', encoding="utf-8")
        snapshot = self.calls_dir() / (ended + ".jsonl")
        old_at = time.time() - 2 * 86400
        os.utime(snapshot, (old_at, old_at))
        self.cli("intake", "--relay-only", "--once")
        self.assertFalse(snapshot.exists())
        self.assertFalse(self.meta_file(ended).exists())
        self.assertTrue(self.meta_file(old).exists())

    def test_relay_transcript_is_private_bounded_and_removed_after_application(self):
        self.write_source()
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        xfer, = self.sending()
        prior_umask = os.umask(0o022)
        try:
            self.round_trip()
        finally:
            os.umask(prior_umask)
        folder = self.live_drop(xfer)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((folder / "live-transcript.jsonl").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((folder / ".relay-manifest.json").stat().st_mode) & 0o077, 0)
        self.assertEqual(self.texts(self.b, "LIVE-INTAKE"), [])
        self.assertEqual(self.texts(self.a, "live-intake"), [])
        self.cli("intake", "--once", fleet=self.b)
        self.assertFalse(folder.exists())
        self.assertEqual(self.new_id(self.b), cid)
        self.assertEqual(len(self.starts(self.b)), 1)

        oversized = Path(self.src, "live-transcript.jsonl")
        with oversized.open("wb") as out:
            out.truncate(16 * 1024 * 1024 + 1)
        oversized_xfer = self.send_file([str(oversized)], to="LIVE-INTAKE@bravo")["xfer"]
        budget = rfile.PUSH_PER_ROUND
        try:
            rfile.PUSH_PER_ROUND = 1
            self.assertEqual(self.run_rounds(oversized_xfer, limit=4)["state"], "failed")
        finally:
            rfile.PUSH_PER_ROUND = budget
        self.assertFalse(self.live_drop(oversized_xfer).exists())

    def test_missing_switch_defaults_off_and_invalid_local_reports_once(self):
        switch = self.switch
        self.switch = Path(self.a.bin, "command-missing")
        self.write_source()
        config = Path(self.a.state, "live-nudge.json")
        config.write_text('{"inbox": true}', encoding="utf-8")
        self.cli("run", "--once")
        self.assertFalse(self.calls_dir().exists())
        self.assertEqual(len(self.texts(self.a, "LISTEN")), 1)
        self.switch = Path(self.a.bin, "ambiguous-switch")
        self.switch.write_text('#!/bin/sh\nprintf "no\\n"\n', encoding="utf-8")
        self.switch.chmod(0o755)
        self.cli("intake", "--once")
        self.assertFalse(self.calls_dir().exists())

        self.switch = switch
        self.source.write_bytes(b"\xff")
        self.assertIn("local transcript rejected", self.run_cli("intake", "--once", want=1).stderr)
        self.assertEqual(self.run_cli("intake", "--once").stderr, "")
        self.assertTrue((self.calls_dir().parent / "local-scan.json").exists())
        self.write_source()
        self.cli("intake", "--once")
        self.assertEqual(len(self.starts()), 1)


    def test_parallel_collectors_and_recovered_start_write_one_notice(self):
        self.write_source(turn(0, 5, "Concurrent call"))
        env = self.cli_env(self.a)
        children = [subprocess.Popen(COMMAND + ["intake", "--once"], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
        try:
            for process in children:
                out, err = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, out + err)
        finally:
            for process in children:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        cid = self.new_id()
        self.assertEqual(len(self.starts()), 1)
        original = self.following(cid)
        self.edit_meta(cid, announced=None)
        (self.calls_dir() / (cid + ".jsonl")).unlink()
        # Simulate an interrupted collector after its metadata and notice survived.
        self.cli("ingest", str(self.source))
        self.assertEqual(self.following(cid), original)
        self.assertEqual(len(self.starts()), 1)

    def test_crash_after_saving_transfer_choice_uses_the_same_spool_id(self):
        self.write_source()
        cid = self.cli("ingest", str(self.source)).strip()
        xfer = uuid.uuid4().hex
        self.edit_meta(cid, destination="bravo", transfer=xfer, transfer_at=time.time(), transfer_seq=0)
        self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [xfer])
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [xfer])
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(self.new_id(self.b), cid)

    def test_peer_cannot_extend_a_local_call_or_a_different_peers_call(self):
        self.write_source(turn(0, 5, "Owned by alpha"))
        local = self.cli("ingest", str(self.source)).strip()
        rows = self.following(local)
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["LIVE-INTAKE"]}})
        self.send_snapshot(rows)
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        other = Fleet(self.tmp, "charlie", b"c" * 32, "synthetic-token-charlie")
        self.relay.admit(other.name, other.token)
        other.configure({"bravo": {"pub": self.b.pub(), "allow": ["LIVE-INTAKE"]}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["LIVE-INTAKE"]},
                          "charlie": {"pub": other.pub(), "allow": ["LIVE-INTAKE"]}})
        path = Path(self.src, "live-transcript.jsonl")
        extension = [*rows, dict(rows[1], seq=2, text="A different peer supplied this line")]
        path.write_text("".join(json.dumps(r) + "\n" for r in extension), encoding="utf-8")
        with self.at(other):
            rfile.send_file("alice", "LIVE-INTAKE@bravo", [str(path)])
        self.pump(other)
        self.pump(self.b)
        self.pump(other)
        self.cli("intake", "--once", fleet=self.b, want=1)
        self.assertEqual(self.following(local, fleet=self.b), rows)

        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["LIVE-INTAKE"]}})
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": ["LIVE-INTAKE"]}})
        with self.at(self.b):
            rfile.send_file("alice", "LIVE-INTAKE@alpha", [str(path)])
        self.round_trip()
        self.cli("intake", "--once", want=1)
        self.assertEqual(self.following(local), rows)

    def assert_forwarded(self, cid):
        self.round_trip()
        self.cli("intake", "--relay-only", "--once", fleet=self.b)
        source = self.following(cid)
        self.assertEqual(source[-1]["event"], "end")
        self.assertEqual(self.following(cid, fleet=self.b), source)

    def test_two_hour_outage_retries_current_transcript_and_end(self):
        self.set_clock()
        self.write_source(turn(0, 10, "First"))
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        xfer, = self.sending()
        self.pump(self.a)
        self.set_clock(1)
        self.write_source(turn(0, 10, "First"), turn(1, 20, "Last"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        for offset in range(301, 7200, 301):
            self.set_clock(offset)
            self.pump(self.a)
        self.assertEqual(self.state(xfer)["state"], "failed")
        self.set_clock(7200)
        self.cli("intake", "--relay-only", "--once")
        self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [xfer])
        self.set_clock(7231)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(cid)

    def test_relay_switch_off_rejects_bytes_until_source_is_enabled(self):
        self.set_clock()
        (Path(self.b.state) / "test-switch").write_text("1")
        self.write_source(turn(0, 10, "First"), ended=True)
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        xfer, = self.sending()
        self.round_trip()
        receipt = self.state(xfer)
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("paused", receipt["detail"])
        self.assertFalse(self.live_drop(xfer).exists())
        part = Path(self.b.state, "relay", "incoming", "alpha", xfer)
        self.assertFalse(part.exists())
        self.cli("intake", "--relay-only", "--once")
        self.set_clock(31)
        (Path(self.b.state) / "test-switch").unlink()
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(cid)

    def test_receiver_refuses_live_bytes_without_a_clear_affirmative_switch(self):
        now = STARTED + 2
        cid = str(uuid.uuid4())
        start = dict(version=1, call_id=cid, seq=0, event="start", time=stamp(STARTED))
        rows = [start, dict(start, seq=1, event="line", time=stamp(now),
                            speaker="Speaker A", text="Only synthetic text")]
        normal = self.switch.read_text()
        for response in ('exit 127', 'printf "yes"; exit 0', 'printf "\\377" >&2; exit 0',
                         'exit 2', 'printf " "; exit 0'):
            with self.subTest(response=response):
                self.switch.write_text(normal + 'case "$FLEET_STATE" in */bravo/state) '
                                       + response + ';; esac\n')
                xfer = self.send_snapshot(rows)
                self.round_trip()
                self.assertEqual(self.state(xfer)["state"], "failed")
                self.assertFalse(self.live_drop(xfer).exists())
                self.assertFalse(Path(self.b.state, "relay", "incoming", "alpha", xfer).exists())
        self.switch.write_text(normal)
        accepted = self.send_snapshot(rows)
        self.round_trip()
        self.assertEqual(self.state(accepted)["state"], "sent")
        self.assertTrue(self.live_drop(accepted).exists())

    def test_relay_busy_and_full_backlog_retry_current_snapshot(self):
        self.set_clock()
        self.write_source(turn(0, 10, "First"), ended=True)
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        with patch.object(rfile, "MAX_PARTIALS", 0):
            self.round_trip()
        first, = self.sending()
        self.assertIn("in flight", self.state(first)["detail"])
        self.cli("intake", "--relay-only", "--once")
        self.set_clock(31)
        self.cli("intake", "--relay-only", "--once")
        with patch.object(rfile, "LIVE_MAX_DROPS", 0):
            self.round_trip()
        second, = set(self.sending()) - {first}
        self.assertIn("backlog is full", self.state(second)["detail"])
        self.cli("intake", "--relay-only", "--once")
        self.set_clock(92)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(cid)

    def test_sender_asleep_for_day_recovers_after_relay_tidies_receipt(self):
        self.set_clock()
        self.write_source(turn(0, 2, "First"))
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        first, = self.sending()
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.assertEqual(self.state(first)["state"], "delivered")
        self.set_clock(86400)
        self.pump(self.a)
        # Simulate a sender from before delivery receipts outlived the standard relay expiry.
        receipt = Path(self.a.state, "relay", "sending", first, "meta.json")
        receipt.unlink(missing_ok=True)
        self.assertIsNone(self.state(first))
        self.write_source(turn(0, 2, "First"), turn(1, 5, "End after sleep"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        self.set_clock(86431)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(cid)

    def test_delivered_end_receipt_survives_sleep_without_retransmission(self):
        self.set_clock()
        self.write_source(turn(0, 2, "Complete"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        first, = self.sending()
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.assertEqual(self.state(first)["state"], "delivered")
        self.set_clock(86400)
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once")
        self.set_clock(86431)
        self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [first])
        self.assertFalse(Path(self.a.state, "relay", "sending", first, "payload").exists())

    def test_old_relay_protocol_refusal_only_reopens_on_advertised_upgrade(self):
        self.set_clock()
        self.write_source(turn(0, 3, "Across the upgrade"), ended=True)
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        first, = self.sending()
        self.pump(self.a)
        # Before the file relay, an authenticated manifest was refused as
        # a malformed message. Run that path through the fake relay.
        with patch.object(rfile, "KINDS", ()), patch.object(rfile, "advertise_live_intake", create=True):
            self.pump(self.b)
        self.pump(self.a)
        self.assertEqual(self.state(first)["state"], "failed")
        self.assertIn("malformed message", self.state(first)["detail"])
        self.cli("intake", "--relay-only", "--once", want=1)
        self.set_clock(86400)
        self.cli("intake", "--relay-only", "--once")
        self.assertEqual(self.sending(), [first])
        self.pump(self.b)
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(cid)

    def test_changed_allowlist_reenables_permanently_refused_call(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE"]}})
        self.write_source(turn(0, 3, "Now authorized"), ended=True)
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.cli("intake", "--relay-only", "--once", want=1)
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE", "LIVE-INTAKE"]}})
        self.pump(self.b)
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(cid)

    def test_newer_unread_snapshot_replaces_one_backlog_slot(self):
        self.write_source(turn(0, 2, "First"))
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.write_source(turn(0, 2, "First"), turn(1, 5, "Second"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        first, = self.sending()
        second = self.send_snapshot(self.following(cid))
        with patch.object(rfile, "LIVE_MAX_DROPS", 1):
            self.round_trip()
        self.assertEqual(self.state(second)["state"], "sent")
        self.assertFalse(self.live_drop(first).exists())
        self.assertTrue(self.live_drop(second).exists())
        self.assert_forwarded(cid)

    def test_receiver_lost_end_exits_and_new_snapshot_resumes_same_checkpoint(self):
        self.set_clock()
        self.write_source(turn(0, 8, "Initial text"))
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.set_clock(6 * 3600 - 1)
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(self.following(cid, "--after", "1", fleet=self.b), [])
        self.set_clock(6 * 3600)
        self.cli("intake", "--once", fleet=self.b)
        records = self.following(cid, "--after", "1", fleet=self.b)
        self.assertEqual(len(records), 1)
        lost, = records
        result = self.cli("follow", cid, "--after", "1", fleet=self.b)
        self.assertEqual(json.loads(result), lost)
        self.assertEqual((lost["seq"], lost["reason"]), (2, "lost"))
        self.set_clock(6 * 3600 + 1)
        self.write_source(turn(0, 8, "Revised text"), turn(1, 9, "Through the end"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        rows = self.following(cid, "--after", "2", fleet=self.b)
        self.assertEqual([r["event"] for r in rows], ["resume", "revision", "line", "end"])
        self.assertEqual([r["seq"] for r in rows], [3, 4, 5, 6])
        self.assertEqual(rows[1]["revises"], 1)
        self.assertEqual(rows[-1]["time"], self.following(cid)[-1]["time"])

    def test_restarted_whosaid_withdraws_trailing_line_and_ends_normally(self):
        self.write_source(turn(0, 1, "A"), turn(1, 2, "B"), turn(2, 3, "C"))
        cid = self.cli("ingest", str(self.source)).strip()
        # On restart the live follower can briefly rebuild a short prefix.
        self.write_source(turn(0, 1, "A"))
        self.cli("intake", "--once")
        self.assertEqual(self.following(cid, "--after", "3"), [])
        self.write_source(turn(0, 1, "A B"), turn(1, 3, "C"), ended=True)
        self.cli("intake", "--once")
        tail = self.following(cid, "--after", "3")
        self.assertEqual([r["event"] for r in tail], ["revision", "revision", "withdraw", "end"])
        self.assertEqual([r["revises"] for r in tail[:-1]], [1, 2, 3])
        self.assertEqual([r["text"] for r in tail[:2]], ["A B", "C"])
        self.assertNotIn("reason", tail[-1])

    def test_ended_call_correction_and_late_line_yield_one_update_notice(self):
        self.write_source(turn(0, 1, "Before"))
        cid = self.cli("ingest", str(self.source)).strip()
        self.write_source(turn(0, 1, "Before"), ended=True)
        self.cli("intake", "--once")
        self.write_source(turn(0, 1, "Corrected"), turn(1, 2, "Late"), ended=True)
        self.cli("intake", "--once")
        self.cli("intake", "--once")
        updates = [t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL update")]
        self.assertEqual(len(updates), 1)
        self.assertIn(cid + " --after SEQ", updates[0])
        tail = self.following(cid, "--after", "2")
        self.assertEqual([r["event"] for r in tail], ["resume", "revision", "line", "end"])

    def test_damaged_calls_expire_by_file_age(self):
        self.write_source(ended=True)
        cid = self.cli("ingest", str(self.source)).strip()
        snapshot = self.calls_dir() / (cid + ".jsonl")
        snapshot.write_text("invalid")
        self.meta_file(cid).write_text("invalid")
        self.cli("intake", "--relay-only", "--once", want=1)
        aged = time.time() - 15 * 86400
        for path in (snapshot, self.meta_file(cid)):
            os.utime(path, (aged, aged))
        self.cli("intake", "--relay-only", "--once", want=1)
        self.assertFalse(snapshot.exists())
        self.assertFalse(self.meta_file(cid).exists())

    def test_namespace_damage_preserves_known_call_and_allows_new_calls(self):
        self.write_source(turn(0, 1, "Known"))
        known = self.cli("ingest", str(self.source)).strip()
        namespace = self.calls_dir().parent / "namespace"
        namespace.write_text("invalid")
        self.write_source(turn(0, 1, "Known"), turn(1, 2, "Known after recovery"))
        self.assertEqual(self.cli("ingest", str(self.source)).strip(), known)
        self.write_source(turn(0, 1, "New"), started=STARTED + 1)
        new = self.cli("ingest", str(self.source)).strip()
        self.assertNotEqual(new, known)
        self.assertEqual(self.following(known)[-1]["text"], "Known after recovery")
        self.assertEqual(len(list(namespace.parent.glob("namespace-damaged-*"))), 1)

    def test_same_filename_and_start_in_two_directories_are_distinct(self):
        self.write_source(turn(0, 1, "First source"))
        first = self.cli("ingest", str(self.source)).strip()
        self.source = Path(self.src, "second", self.source.name)
        self.source.parent.mkdir()
        self.write_source(turn(0, 1, "Second source"))
        second = self.cli("ingest", str(self.source)).strip()
        self.assertNotEqual(first, second)
        self.assertEqual(self.following(first)[-1]["text"], "First source")
        self.assertEqual(self.following(second)[-1]["text"], "Second source")

    def test_fractional_relay_timestamp_and_old_end_get_full_retention(self):
        self.set_clock()
        cid = str(uuid.uuid4())
        old = dt.datetime.fromtimestamp(self.clock - 20 * 86400, dt.timezone.utc)
        at = old.strftime("%Y-%m-%dT%H:%M:%S.1Z")
        rows = [dict(version=1, call_id=cid, event=event, seq=seq, time=at)
                for seq, event in enumerate(("start", "end"))]
        self.send_snapshot(rows)
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(self.following(cid, fleet=self.b), rows)
        self.assertEqual(self.starts(self.b), [])
        from listen_sources.live_intake import timestamp
        self.assertAlmostEqual(timestamp(rows[0]), old.timestamp() + 0.1, places=5)

    def test_quiet_source_rewrites_keep_call_alive_until_writes_stop(self):
        self.set_clock()
        spoken = turn(0, 4, "First and only turn")
        self.write_source(spoken)
        call_id = self.cli("ingest", str(self.source)).strip()
        for minute in (10, 20, 30, 40, 50, 60):
            self.set_clock(minute * 60)
            self.write_source(spoken)
            self.cli("intake", "--once")
            self.assertEqual([r["event"] for r in self.following(call_id)], ["start", "line"])
        self.set_clock(76 * 60)
        self.cli("intake", "--once")
        self.assertEqual(self.following(call_id)[-1]["reason"], "lost")
        self.assertEqual(len(self.starts()), 1)

    def test_future_source_mtime_keeps_new_turns_and_call_alive(self):
        self.set_clock()
        turns = [turn(0, 3, "First line")]
        future = self.clock + 3600
        for step in range(1, 5):
            self.write_source(*turns)
            os.utime(self.source, (future, future))
            self.cli("intake", "--once")
            cid = self.new_id()
            rows = self.following(cid)
            self.assertEqual([r["text"] for r in rows[1:]], [t["text"] for t in turns])
            self.set_clock(step * 720)
            turns.append(turn(step, step * 720 + 3, "Line %d" % step))

    def test_future_source_mtime_does_not_reimport_retained_end(self):
        self.set_clock()
        self.write_source(turn(0, 3, "A finished call"), ended=True)
        future = self.clock + 300 * 86400
        os.utime(self.source, (future, future))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.assertEqual(self.following(cid)[-1]["event"], "end")
        for day in (15, 40, 300, 301):
            self.set_clock(day * 86400)
            self.cli("intake", "--once")
            self.assertEqual(list(self.calls_dir().glob("*.jsonl")), [])
        self.assertEqual(self.starts(), [])

    def test_forwarded_call_is_kept_until_its_fleet_has_all_of_it(self):
        self.set_clock(-16 * 86400)  # the relay also checks real file times, so delivery has to happen today
        started = self.clock - 30
        self.write_source(turn(0, 1, "for the other fleet"), ended=True, started=started)
        sent = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        local = Path(self.src, "local-call.jsonl")
        local.write_text(self.source.read_text(encoding="utf-8").replace("other fleet", "local desk"), encoding="utf-8")
        os.utime(local, (self.clock, self.clock))
        stays = self.cli("ingest", str(local)).strip()
        self.source.unlink()
        self.set_clock()
        self.cli("intake", "--once")
        # Control: a local call of the same age expires.
        self.assertEqual([p.stem for p in self.calls_dir().glob("*.jsonl")], [sent])
        self.assertNotEqual(sent, stays)
        for _ in range(2):
            self.cli("intake", "--once")
            self.pump(self.a)
            self.pump(self.b)
            self.cli("intake", "--once", "--relay-only", fleet=self.b)
            self.pump(self.b)
            self.pump(self.a)
        self.assertIn("for the other fleet", json.dumps(self.following(sent, fleet=self.b)))
        self.cli("intake", "--once")
        self.assertEqual(list(self.calls_dir().glob("*.jsonl")), [])

    def test_old_open_local_ingest_has_full_retention_from_arrival(self):
        self.set_clock()
        self.write_source(turn(0, 4, "An old open transcript"))
        old = self.clock - 20 * 86400
        os.utime(self.source, (old, old))
        call_id = self.cli("ingest", str(self.source)).strip()
        snapshot = self.calls_dir() / (call_id + ".jsonl")
        self.assertTrue(snapshot.exists(), "arrival returns a readable call")
        self.assertEqual(self.following(call_id)[1]["text"], "An old open transcript")
        self.assertEqual(self.starts(), [])
        Path(self.a.state, "test-switch").write_text("1")
        self.set_clock(13 * 86400)
        self.cli("intake", "--once")
        self.assertTrue(snapshot.exists())
        self.set_clock(15 * 86400)
        self.cli("intake", "--once")
        self.assertFalse(snapshot.exists())

    def test_future_dated_stored_snapshot_expires_from_arrival(self):
        self.set_clock()
        self.write_source(turn(0, 4, "Finished transcript"), ended=True)
        call_id = self.cli("ingest", str(self.source)).strip()
        snapshot = self.calls_dir() / (call_id + ".jsonl")
        future = self.clock + 300 * 86400
        os.utime(snapshot, (future, future))
        self.set_clock(15 * 86400)
        self.cli("intake", "--once")
        self.assertFalse(snapshot.exists())

    def test_lost_live_permission_advertisement_retries_a_bounded_number(self):
        self.set_clock()
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE"]}})
        self.write_source(turn(0, 4, "Send after policy repair"), ended=True)
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.cli("intake", "--relay-only", "--once", want=1)
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE", "LIVE-INTAKE"]}})
        with self.at(self.a), patch.object(rfile, "on_item", return_value=("dropped", "synthetic loss")):
            self.pump(self.b)
            self.pump(self.a)
        self.assertEqual(len(self.sending()), 1)
        self.set_clock(61)
        self.pump(self.b)
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(call_id)
        for epoch in (662, 1323, 24 * 3600):
            self.set_clock(epoch)
            self.pump(self.b)
            self.pump(self.a)
        with self.at(self.b):
            import fleet_relay
            ads = [item for _, item in fleet_relay.read_items()
                   if item["kind"] == "live-intake-capability"]
        self.assertEqual(len(ads), 3)
        self.assertEqual(len({ad["generation"] for ad in ads}), 1)

    def test_open_calls_expire_even_with_the_source_paused(self):
        self.set_clock()
        self.write_source(turn(0, 4, "Still open"))
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.round_trip()  # the receipt arrives; the paused sender never scans it in
        for fleet in (self.a, self.b):
            Path(fleet.state, "test-switch").write_text("1")
        for days, expected in ((13, True), (15, False)):
            self.set_clock(days * 86400)
            for fleet in (self.a, self.b):
                self.cli("intake", "--once", fleet=fleet)
                path = self.calls_dir(fleet) / (call_id + ".jsonl")
                self.assertEqual(path.exists(), expected, fleet.state)

    def test_local_storage_error_retries_final_snapshot_after_freshness_window(self):
        self.set_clock()
        self.write_source(turn(0, 3, "Before"))
        call_id = self.cli("ingest", str(self.source)).strip()
        self.cli("intake", "--once")
        self.set_clock(1)
        self.write_source(turn(0, 3, "Before"), turn(1, 4, "After"), ended=True)
        write = Intake._write

        def write_snapshot(intake, path, content):
            if path == intake._call_path(call_id):
                raise PermissionError("synthetic snapshot write failure")
            return write(intake, path, content)

        with self.at(self.a), patch.dict(os.environ, FLEET_LIVE_GLOB=str(self.source)):
            with patch.object(time, "time", return_value=self.clock), patch.object(Intake, "_write", write_snapshot):
                self.assertTrue(Intake(lambda _: False).scan(fresh_files, True))
        self.assertEqual(self.following(call_id)[-1]["text"], "Before")
        self.set_clock(1800)
        self.cli("intake", "--once")
        final = self.following(call_id)[-2:]
        self.assertEqual([r["event"] for r in final], ["line", "end"])
        self.assertEqual(final[0]["text"], "After")
        self.assertNotIn("reason", final[1])

    def test_dispatch_storage_error_retries_without_a_new_line(self):
        self.set_clock()
        self.write_source(turn(0, 3, "Start immediately"))
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        with self.at(self.b), patch.object(time, "time", return_value=self.clock):
            with patch("fleet_mesh.deliver", side_effect=PermissionError("synthetic mailbox failure")):
                self.assertTrue(Intake(lambda _: True).scan(None, True))
        self.assertEqual(self.starts(self.b), [])
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(len(self.starts(self.b)), 1)
        self.assertEqual(self.new_id(self.b), call_id)

    def test_relay_storage_error_keeps_drop_and_delays_delivery_receipt(self):
        self.set_clock()
        self.write_source(turn(0, 3, "Final"), ended=True)
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        xfer, = self.sending()
        self.round_trip()
        write = Intake._write

        def write_snapshot(intake, path, content):
            if path == intake._call_path(call_id):
                raise PermissionError("synthetic receiver write failure")
            return write(intake, path, content)

        with self.at(self.b), patch.object(time, "time", return_value=self.clock):
            with patch.object(Intake, "_write", write_snapshot):
                self.assertTrue(Intake(lambda _: False).scan(None, True))
        self.round_trip()
        self.assertTrue(self.live_drop(xfer).exists())
        self.assertEqual(self.state(xfer)["state"], "sent")
        self.assertFalse(self.calls_dir(self.b).exists())
        self.cli("intake", "--once", fleet=self.b)
        self.round_trip()
        self.assertEqual(self.state(xfer)["state"], "delivered")
        self.assertFalse(self.live_drop(xfer).exists())
        self.assertEqual(self.following(call_id, fleet=self.b), self.following(call_id))

    def test_relay_staging_error_retries_same_snapshot_without_a_receipt(self):
        self.set_clock()
        self.write_source(turn(0, 3, "Final"), ended=True)
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        xfer, = self.sending()
        write = rfile._write_bytes

        def write_manifest(path, content):
            if path.endswith("/.relay-manifest.json"):
                raise PermissionError("synthetic relay staging failure")
            return write(path, content)

        self.pump(self.a)
        with patch.object(rfile, "_write_bytes", write_manifest):
            self.pump(self.b)
        self.assertEqual(self.state(xfer)["state"], "sent")
        self.assertFalse(self.live_drop(xfer).exists())
        self.set_clock(3)
        self.assert_forwarded(call_id)
        self.round_trip()
        self.assertEqual(self.state(xfer)["state"], "delivered")

    def test_allowlist_repair_arriving_before_refusal_is_observed(self):
        self.set_clock()
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE"]}})
        self.write_source(turn(0, 3, "Across policy repair"), ended=True)
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE", "LIVE-INTAKE"]}})
        self.pump(self.b)
        self.pump(self.a)
        self.cli("intake", "--relay-only", "--once", want=1)
        self.cli("intake", "--relay-only", "--once")
        self.assert_forwarded(call_id)

    def test_future_peer_end_after_local_lost_end_expires_from_arrival(self):
        self.set_clock()
        call_id = str(uuid.uuid4())
        start = dict(version=1, call_id=call_id, seq=0, event="start", time="2099-01-01T00:00:00Z")
        self.send_snapshot([start])
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.set_clock(6 * 3600)
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(self.following(call_id, fleet=self.b)[-1]["reason"], "lost")
        end = dict(start, seq=1, event="end", time="2099-01-01T00:00:01Z")
        self.send_snapshot([start, end])
        self.round_trip()
        self.cli("intake", "--once", fleet=self.b)
        self.assertEqual(self.following(call_id, fleet=self.b)[-1]["time"], end["time"])
        self.set_clock(16 * 86400)
        self.cli("intake", "--once", fleet=self.b)
        self.assertFalse(self.meta_file(call_id, self.b).exists())

    def test_paused_receiver_requests_one_lost_manifest_from_an_older_sender(self):
        self.set_clock()
        self.round_trip()  # Exchange capabilities before choosing which wire to drop.
        Path(self.b.state, "test-switch").write_text("1")
        payload = Path(self.src, "ordinary.bin")
        data = b"ordinary file" * (12 * rfile.CHUNK // len(b"ordinary file"))
        payload.write_bytes(data)
        xfer = self.send_file([str(payload)], to="DECIDE@bravo")["xfer"]
        self.relay.drop = {self.relay.sends + 1}
        chunk_inner = rfile._chunk_inner

        def unlabelled_chunk(meta, index, stream):
            body = chunk_inner(meta, index, stream)
            body.pop("live", None)
            return body

        with patch.object(rfile, "_chunk_inner", unlabelled_chunk):
            with patch.dict(os.environ, FLEET_RELAY_FILE_NACK_S="0"):
                state = self.run_rounds(xfer)
        self.assertEqual(state["state"], "delivered", state)
        self.assertEqual(self.dropped(xfer), {payload.name: data})
        self.assertEqual(len(self.relay.dropped), 1)

    def test_pausing_sender_cancels_a_queued_live_transfer(self):
        self.set_clock()
        self.write_source(turn(0, 3, "Before pause"), ended=True)
        call_id = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        xfer, = self.sending()
        switch = Path(self.a.state, "test-switch")
        switch.write_text("1")
        self.round_trip()
        self.assertFalse(self.live_drop(xfer).exists())
        self.assertEqual(self.state(xfer)["state"], "failed")
        self.assertIn("paused", self.state(xfer)["detail"])
        self.assertFalse(Path(self.a.state, "relay", "sending", xfer, "payload").exists())
        switch.unlink()
        self.cli("intake", "--once")
        self.set_clock(31)
        self.cli("intake", "--once")
        self.assert_forwarded(call_id)

    def test_reserved_mailboxes_reject_text_delivery(self):
        for lane in ("LIVE-INTAKE", "live-intake"):
            with self.subTest(lane=lane):
                with self.assertRaisesRegex(ValueError, "reserved"):
                    self.send(self.b, "alice", lane, "Synthetic text message")
                self.assertEqual(self.texts(self.b, lane), [])

    # issue #605: a stream that stops while the call goes on is caught, and DECIDE hears of it once
    def stalls(self):
        return [t for t in self.texts(self.a, "DECIDE") if t.startswith("LIVE-CALL stalled")]

    def behind_follower(self, catch_up):
        self.set_clock()
        self.write_source(turn(0, 3, "First words"))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.assertEqual(len(self.starts()), 1)
        last = self.following(cid)[-1]["seq"]
        self.set_clock(10)
        self.write_source(turn(0, 3, "First words"), turn(1, 12, "Second words"), turn(2, 14, "Third words"))
        self.cli("intake", "--once")
        if catch_up:
            last = self.following(cid, "--after", str(last))[-1]["seq"]
        self.assertEqual(self.stalls(), [])
        self.set_clock(10 + 181)
        self.cli("intake", "--once")
        return cid, last

    def test_stalled_stream_rearms_inbox_and_tells_decide_once(self):
        cid, last = self.behind_follower(catch_up=False)
        decide = self.stalls()
        self.assertEqual(len(decide), 1, self.texts(self.a, "DECIDE"))
        self.assertIn("seq %d" % last, decide[0])
        rearm = [t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL re-arm")]
        self.assertEqual(len(rearm), 1)
        self.assertIn("follow %s --after %d" % (cid, last), rearm[0])
        self.set_clock(10 + 240)
        self.cli("intake", "--once")
        self.assertEqual(len(self.stalls()), 1)
        self.assertEqual(len([t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL re-arm")]), 1)
        # one wake can wait behind unsent text in INBOX's box: the re-arm repeats each renudge interval, DECIDE's not
        self.set_clock(10 + 181 + 601)
        self.cli("intake", "--once")
        rearm = [t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL re-arm")]
        self.assertEqual(len(rearm), 2)
        self.assertIn("follow %s --after %d" % (cid, last), rearm[1])
        self.assertEqual(len(self.stalls()), 1)

    def test_follower_that_never_started_is_a_stall_without_after(self):
        self.set_clock()
        self.write_source(turn(0, 3, "First words"))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.set_clock(120)
        self.cli("intake", "--once")
        self.assertEqual(self.stalls(), [])
        self.set_clock(181)
        self.cli("intake", "--once")
        decide = self.stalls()
        self.assertEqual(len(decide), 1, self.texts(self.a, "DECIDE"))
        self.assertIn("has reported nothing", decide[0])
        rearm = [t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL re-arm")]
        self.assertEqual(len(rearm), 1)
        self.assertIn("has shown nothing yet", rearm[0])
        self.assertTrue(rearm[0].endswith("follow %s" % cid), rearm[0])

    def test_caught_up_stream_is_not_a_stall(self):
        self.behind_follower(catch_up=True)
        self.assertEqual(self.stalls(), [])
        self.assertEqual([t for t in self.texts(self.a, "INBOX") if t.startswith("LIVE-CALL re-arm")], [])

    def test_follower_stops_before_the_monitor_cap_with_its_resume_command(self):
        self.write_source(turn(0, 3, "Words"))
        self.cli("intake", "--once")
        cid = self.new_id()
        self.assertIn("timeout_ms 1800000", self.starts()[0])
        lines = [json.loads(line) for line in
                 self.cli("follow", cid, "--poll", "0.05", "--max-secs", "0.3").splitlines()]
        self.assertEqual(lines[-1]["event"], "rearm")
        self.assertNotIn("seq", lines[-1])
        self.assertEqual(lines[-1]["after"], lines[-2]["seq"])
        self.assertIn("follow %s --after %d" % (cid, lines[-2]["seq"]), lines[-1]["command"])


if __name__ == "__main__":
    unittest.main()
