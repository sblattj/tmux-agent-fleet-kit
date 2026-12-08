"""Exercise live intake through fleet, using two scratch fleets and the real sealed relay protocol."""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import datetime as dt
import json
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mesh import FAKE_TMUX, keys  # noqa: E402
from test_relay import Fleet, calls  # noqa: E402
from test_relay_file import FileBase, ROOT, rfile  # noqa: E402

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

    def cli_env(self, fleet):
        with self.at(fleet):
            source = self.source if fleet is self.a else Path(fleet.root, "no-local-call.jsonl")
            fleet_bin = str(self.switch) if self.switch else COMMAND[0]
            return dict(os.environ, FLEET_BIN=fleet_bin, FLEET_LIVE_GLOB=str(source), FLEET_LIVE_RENUDGE_SECS="600")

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
        records = [{"meta": {"started": started, "updated": time.time(), "ended": ended, "stale": stale}}, *turns]
        tmp.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        tmp.replace(self.source)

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
        self.assertIn("--after SEQ", rearm[0])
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
        self.assertEqual(self.new_id(self.b), cid)
        self.assertEqual(len(self.starts(self.b)), 1)
        self.assertIn("Run this poller", self.starts(self.b)[0])
        wakes = calls(self.b.codex)
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0][:4], ["queue", "--thread", "test-inbox", "--message"])
        self.assertIn(cid, wakes[0][4])
        start, = self.following(cid, fleet=self.b)

        # Accumulate changes while the relay is down. The next sealed snapshot
        # includes the full prefix plus the missed lines and explicit end.
        self.write_source(turn(0, 10, "Synthetic line one"))
        self.cli("ingest", str(self.source), "--to", "bravo")
        self.write_source(turn(0, 10, "Synthetic line one"), turn(1, 11, "Synthetic line two"), ended=True)
        self.cli("ingest", str(self.source), "--to", "bravo")
        self.assertEqual(self.following(cid, "--after", "0", fleet=self.b), [])
        self.round_trip()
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
            ([original[0], dict(original[1], seq=2)], "LIVE-INTAKE", 1),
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
        malformed = Path(self.src, "live-transcript.jsonl")
        malformed.write_text("[" * 200000, encoding="utf-8")
        bad = self.send_file([str(malformed)], to="LIVE-INTAKE@bravo")["xfer"]
        self.write_source()
        cid = self.cli("ingest", str(self.source), "--to", "bravo").strip()
        self.round_trip()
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

    def test_reserved_mailboxes_reject_text_delivery(self):
        for lane in ("LIVE-INTAKE", "live-intake"):
            with self.subTest(lane=lane):
                with self.assertRaisesRegex(ValueError, "reserved"):
                    self.send(self.b, "alice", lane, "Synthetic text message")
                self.assertEqual(self.texts(self.b, lane), [])


if __name__ == "__main__":
    unittest.main()
