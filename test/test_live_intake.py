"""Exercise live intake through fleet, using two scratch fleets and the real sealed relay protocol."""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mesh import FAKE_TMUX, keys  # noqa: E402
from test_relay import calls  # noqa: E402
from test_relay_file import FileBase, ROOT  # noqa: E402

COMMAND = [str(Path(ROOT) / "bin" / "fleet"), "watch", "live-nudge"]
STARTED = 1767225600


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
        self.switch = None

    def cli_env(self, fleet):
        with self.at(fleet):
            source = self.source if fleet is self.a else Path(fleet.root, "no-local-call.jsonl")
            fleet_bin = str(self.switch) if self.switch else COMMAND[0]
            return dict(os.environ, FLEET_BIN=fleet_bin, FLEET_LIVE_GLOB=str(source), FLEET_LIVE_RENUDGE_SECS="600")

    def cli(self, *args, fleet=None, want=0):
        result = subprocess.run(COMMAND + list(args), env=self.cli_env(fleet or self.a),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, want, result.stderr + result.stdout)
        return result.stdout

    def write_source(self, *turns, ended=False):
        tmp = self.source.with_suffix(".tmp")
        records = [{"meta": {"started": STARTED, "updated": STARTED + 120, "ended": ended}}, *turns]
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
                                 "time": "2026-01-01T00:00:00.000000Z"})

        self.write_source(turn(0, 8, "First line"))
        self.cli("intake", "--once")
        line, = self.following(cid, "--after", "0")
        self.assertEqual((line["seq"], line["text"], line["speaker"], line["time"]),
                         (1, "First line", "Speaker A", "2026-01-01T00:00:08.000000Z"))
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
        os.utime(self.source, (before + 1, before + 1))
        status.write_text("2", encoding="utf-8")
        self.cli("intake", "--once", want=1)
        self.cli("follow", cid, "--once", want=1)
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


if __name__ == "__main__":
    unittest.main()
