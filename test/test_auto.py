"""Issue #142: `fleet auto on|off|status [watch|learn|listen|all] [--for D]`, the switch for WATCH's, LEARN's and
LISTEN's (#208) automated ticks. On by default (no flag file; LEARN follows the lessons switch, off by default, #977), persisted in $FLEET_STATE/auto.json so it survives a
desk restart, `--for` turns it back on by itself, every flip writes a decisions-log row, and `fleet desks status` shows
each desk's state.
The gates themselves are in test_auto_watch.py, test_auto_learn.py and test_ui_auto.py.

Runs on a temp FLEET_STATE (no live fleet). Run: python3 -m unittest test/test_auto.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
T0 = "2026-12-01T14:02:00Z"


class TestAuto(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="fleet-auto-")
        self.addCleanup(shutil.rmtree, self.state, True)
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)

    def fleet(self, *args, now=T0, env=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        e.update({"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": "fleet-auto-test-none", "TZ": "UTC"})
        if now:
            e["FLEET_AUTO_NOW"] = now
        e.update(env or {})
        return subprocess.run([FLEET, *args], capture_output=True, text=True, env=e, timeout=60)

    def lessons(self, on):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": on}, f)

    def status(self, now=T0):
        p = self.fleet("auto", "status", "--json", now=now)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return {d["desk"]: d for d in json.loads(p.stdout)["desks"]}

    def log_rows(self):
        p = os.path.join(self.state, "decisions-log.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def test_no_flag_file_means_on_and_learn_follows_the_lessons_switch(self):
        self.assertFalse(os.path.exists(os.path.join(self.state, "auto.json")))
        st = self.status()
        self.assertEqual(set(st), {"watch", "learn", "listen"})
        self.assertTrue(st["watch"]["on"])
        self.assertFalse(st["learn"]["on"])
        self.assertTrue(st["listen"]["on"])
        p = self.fleet("auto", "status")
        self.assertIn("WATCH auto: on", p.stdout)
        self.assertIn("LEARN auto: off (lessons are off)", p.stdout)
        self.lessons(True)
        self.assertIn("LEARN auto: on", self.fleet("auto", "status").stdout)
        self.lessons(False)
        self.assertFalse(self.status()["learn"]["on"])
        self.assertFalse(os.path.exists(os.path.join(self.state, "auto.json")), "reading never writes a flag")

    def test_learn_on_is_kept_and_all_never_turns_learn_on(self):
        self.fleet("auto", "on")
        self.assertFalse(self.status()["learn"]["on"], "`on` (all) undoes an off, it doesn't turn lessons work on")
        self.fleet("auto", "on", "learn")
        self.assertTrue(self.status()["learn"]["on"], "an explicit on stands without lessons")
        self.fleet("auto", "on")
        self.assertTrue(self.status()["learn"]["on"], "`on` (all) keeps it")
        self.fleet("auto", "off", "all", "--for", "2h")
        self.assertFalse(self.status()["learn"]["on"])
        later = "2026-12-01T17:00:00Z"
        self.assertTrue(self.status(now=later)["learn"]["on"], "the explicit on comes back when --for ends")
        self.fleet("auto", "off", "watch", now=later)  # any write drops what expired, not the explicit on
        self.assertTrue(self.status(now=later)["learn"]["on"])
        self.fleet("auto", "off", "learn")
        self.lessons(True)
        self.assertFalse(self.status()["learn"]["on"], "an explicit off beats lessons on")

    def test_off_for_without_lessons_does_not_promise_learn_back(self):
        self.fleet("auto", "off", "learn", "--for", "2h")
        self.assertEqual(self.status()["learn"]["text"], "auto: off (since 14:02, lessons are off)")
        self.assertEqual(self.status(now="2026-12-01T17:00:00Z")["learn"]["text"], "auto: off (lessons are off)")

    def test_an_unreadable_lessons_switch_counts_as_off(self):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            f.write("not json")
        st = self.status()
        self.assertFalse(st["learn"]["on"])
        self.assertTrue(st["watch"]["on"])

    def test_listen_has_its_own_entry_and_a_pre_230_watch_off_migrates_once(self):
        """Issue #230 (was #208's follow-WATCH rule): a file from before #230 (only a WATCH entry, off) migrates that
        off into LISTEN once; after that an explicit LISTEN flip (on or off) stands on its own. A fresh `fleet auto off
        watch` never moves LISTEN. Control: learn is untouched throughout."""
        self.lessons(True)
        with open(os.path.join(self.state, "auto.json"), "w") as f:
            json.dump({"watch": {"on": False, "since": T0, "until": None, "by": "human", "why": None}}, f)
        st = self.status()
        self.assertFalse(st["listen"]["on"], "pre-#230 file: LISTEN takes WATCH's off once")
        self.assertTrue(st["learn"]["on"])
        p = self.fleet("auto", "on", "listen")
        self.assertEqual(p.returncode, 0, p.stderr)
        st = self.status()
        self.assertTrue(st["listen"]["on"], "an explicit on beats WATCH's off")
        self.assertFalse(st["watch"]["on"])
        self.fleet("auto", "on", "watch")
        self.fleet("auto", "off", "listen")
        st = self.status()
        self.assertFalse(st["listen"]["on"])
        self.assertTrue(st["watch"]["on"], "LISTEN off never turns WATCH off")
        self.fleet("auto", "on", "listen")
        self.fleet("auto", "off", "watch")
        st = self.status()
        self.assertTrue(st["listen"]["on"], "a WATCH off never moves LISTEN after #230")

    def test_off_one_desk_with_for_shows_since_and_back_on(self):
        self.lessons(True)
        p = self.fleet("auto", "off", "watch", "--for", "2h")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("auto: off (since 14:02, back on at 16:02)", p.stdout)
        st = self.status()
        self.assertFalse(st["watch"]["on"])
        self.assertTrue(st["learn"]["on"])
        self.assertEqual(st["watch"]["text"], "auto: off (since 14:02, back on at 16:02)")

    def test_for_expires_on_the_injected_clock(self):
        self.lessons(True)
        self.fleet("auto", "off", "all", "--for", "2h")
        self.assertFalse(self.status(now="2026-12-01T16:01:00Z")["watch"]["on"])
        late = self.status(now="2026-12-01T16:02:00Z")
        self.assertTrue(late["watch"]["on"])
        self.assertTrue(late["learn"]["on"])

    def test_off_without_for_stays_off_and_on_turns_it_back(self):
        self.fleet("auto", "off")
        st = self.status(now="2027-01-01T00:00:00Z")
        self.assertFalse(st["watch"]["on"])
        self.assertEqual(st["learn"]["text"], "auto: off (since 12-01 14:02)")
        self.fleet("auto", "on", "learn")
        st = self.status()
        self.assertFalse(st["watch"]["on"])
        self.assertTrue(st["learn"]["on"])

    def test_flag_survives_a_restart(self):
        """A desk restart is a new process reading $FLEET_STATE: the flag is on disk, not in memory."""
        self.fleet("auto", "off", "learn")
        with open(os.path.join(self.state, "auto.json")) as f:
            self.assertIs(json.load(f)["learn"]["on"], False)
        for _ in range(2):
            self.assertFalse(self.status()["learn"]["on"])

    def test_every_flip_writes_a_decisions_log_row_learn_sync_skips(self):
        self.fleet("auto", "off", "watch", "--for", "30m", "--why", "quiet afternoon")
        self.fleet("auto", "on", "watch")
        rows = self.log_rows()
        self.assertEqual([(r["kind"], r["desk"], r["on"]) for r in rows], [("auto", "watch", False), ("auto", "watch", True)])
        self.assertIn("quiet afternoon", rows[0]["text"])
        self.assertEqual(rows[0]["until"], "2026-12-01T14:32:00Z")
        for r in rows:  # LEARN sync ingests rows with an id and a verbatim answer; an auto row has neither
            self.assertNotIn("id", r)
            self.assertNotIn("verbatim", r)

    def test_bad_input_is_refused(self):
        for args in (["off", "route"], ["off", "--for", "soon"], ["on", "--for", "2h"], ["toggle"], ["off", "--bogus"]):
            p = self.fleet("auto", *args)
            self.assertEqual(p.returncode, 2, (args, p.stdout, p.stderr))
        self.assertFalse(os.path.exists(os.path.join(self.state, "auto.json")))

    def test_a_bad_file_or_clock_fails_open(self):
        for doc in ('{"watch": false, "learn": "off"}', "[1, 2]", "not json"):
            with open(os.path.join(self.state, "auto.json"), "w") as f:
                f.write(doc)
            st = self.status()
            self.assertTrue(st["watch"]["on"], doc)
            self.assertFalse(st["learn"]["on"], doc)  # LEARN: as the lessons switch, off here
            self.lessons(True)
            self.assertTrue(self.status()["learn"]["on"], doc)
            self.lessons(False)
        self.assertTrue(self.status(now="garbage")["watch"]["on"])
        p = self.fleet("auto", "off", "learn")  # a write over a bad file still works
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(self.status()["learn"]["on"])

    def test_desks_status_shows_auto_and_a_lane_may_read_it(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # 1.x lists an old desk while it has a row
            json.dump({d: {"name": d, "role": d.lower()} for d in ("WATCH", "LEARN", "BROWSE", "LISTEN")}, f)
        self.fleet("auto", "off", "watch", "--for", "2h")
        p = self.fleet("desks", "status", env={"FLEET_ROLE": "worker", "FLEET_NAME": "lane-a"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = {ln.split()[0]: ln for ln in p.stdout.splitlines() if ln.strip()}
        self.assertEqual(set(lines), {"ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN", "OUTBOX", "INBOX"})  # #230: OUTBOX by default; #345: INBOX gets an opt-in line
        self.assertIn("auto: off (since 14:02, back on at 16:02)", lines["WATCH"])
        self.assertIn("auto: off (lessons are off)", lines["LEARN"])


if __name__ == "__main__":
    unittest.main()
