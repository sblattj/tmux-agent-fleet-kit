"""Issue #651: calendar conflicts on the primary fleet (fleet calendar forward, conflict part): `fleet inbox calendar conflicts`.

Every test drives the real `bin/fleet` in a subprocess with a clean environment: a temp HOME, FLEET_STATE and
FLEET_CONFIG_DIR, a tmux socket that does not exist, a fixed clock (FLEET_NOW) and a fixed zone (TZ). The merged
calendar is mock data only: CAL-EVENT records written to $FLEET_STATE/calendar/fleet-events/<fleet>.jsonl, and a
hand-made busy.json for this fleet's own calendar.

  OptInTest     off by default (no config, no table, conflicts = false); a bad value is a usage error
  FindTest      overlap, back-to-back is not one, all-day at the local day edge, tentative and free switches,
                the same meeting on two fleets, this fleet's times-only blocks, a bad record skipped
  ResendTest    each pair once; a changed event re-sends it; a cancel, a move apart or an end clears or drops it;
                --no-mark writes nothing; the state file is 0600 under calendar/
  RelayTest     a CAL-CONFLICT line never goes to a peer fleet as text
Run: python3 -m unittest test/test_calendar_conflicts.py
"""
import calendar
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
LIB = os.path.join(ROOT, "lib")
NOW = calendar.timegm((2030, 1, 10, 12, 0, 0))  # 2030-01-10T12:00:00Z
ON = "[calendar_forward]\nconflicts = true\n"


def uid(n):
    return ("%016x" % n) * 4


def ev(fleet, n, start, end, title="Planning", busy="busy", op="upsert", updated="2030-01-09T10:00:00Z", **kw):
    r = {"v": 1, "fleet": fleet, "uid": uid(n), "op": op, "start": start, "end": end, "allDay": False,
         "busy": busy, "title": title, "attendees": ["Ana"], "updated": updated}
    r.update(kw)
    return r


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="cal-conflicts-")
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("home", "state", "config"):
            os.makedirs(os.path.join(self.t, d))
        self.state = os.path.join(self.t, "state")
        self.env = {"PATH": os.environ["PATH"], "HOME": os.path.join(self.t, "home"), "FLEET_STATE": self.state,
                    "FLEET_CONFIG_DIR": os.path.join(self.t, "config"), "USER": "tester", "LANG": "en_US.UTF-8",
                    "FLEET_TMUX_SOCKET": "calconflicts-none-%d" % os.getpid(), "FLEET_COST_MODE": "off",
                    "FLEET_NOW": str(NOW), "TZ": "America/New_York", "FLEET_ROLE": "",
                    "FLEET_SCHEDULE_SPAWN": "0"}
        self.config(ON)

    def config(self, text):
        with open(os.path.join(self.env["FLEET_CONFIG_DIR"], "inbox.toml"), "w") as f:
            f.write(text)

    def events(self, fleet, *recs):
        d = os.path.join(self.state, "calendar", "fleet-events")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, fleet + ".jsonl"), "w") as f:
            for r in recs:
                f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")

    def busy(self, *blocks):
        d = os.path.join(self.state, "calendar")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "busy.json"), "w") as f:
            json.dump({"version": 1, "generatedAt": "2030-01-10T11:00:00Z", "sources": {},
                       "busy": [dict({"start": s, "end": e}, **({"tentative": True} if t else {}))
                                for s, e, t in blocks]}, f)

    def run_(self, *args, **env):
        return subprocess.run([FLEET, "inbox", "calendar", "conflicts"] + list(args), env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=90)

    def ok(self, *args, **env):
        r = self.run_(*args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def lines(self, *args, **env):
        return [x for x in self.ok(*args, **env).stdout.splitlines() if x.strip()]

    def rows(self, *args, **env):
        return [json.loads(x) for x in self.lines("--json", *args, **env)]


class OptInTest(Base):
    def setUp(self):
        super().setUp()
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"))
        self.events("beta", ev("beta", 2, "2030-01-10T15:30:00Z", "2030-01-10T16:30:00Z"))

    def test_off_without_the_table(self):
        for text in ("", "[switches]\nmail = true\n", "[calendar_forward]\nenabled = true\n",
                     "[calendar_forward]\nconflicts = false\n"):
            self.config(text)
            r = self.ok()
            self.assertEqual(r.stdout, "", text)
            self.assertIn("calendar conflicts: off", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, "calendar", "conflicts.json")))

    def test_no_config_file_is_off(self):
        os.remove(os.path.join(self.env["FLEET_CONFIG_DIR"], "inbox.toml"))
        r = self.ok()
        self.assertEqual(r.stdout, "")
        self.assertIn("off", r.stderr)

    def test_bad_value_is_a_usage_error(self):
        self.config('[calendar_forward]\nconflicts = "yes"\n')
        r = self.run_()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("conflicts must be true or false", r.stderr)

    def test_the_table_leaves_the_poll_config_readable(self):
        for subset in ("0", "1"):
            r = subprocess.run([FLEET, "inbox", "source-enabled", "mail"], capture_output=True, text=True,
                               env=dict(self.env, FLEET_INBOX_TOML_SUBSET=subset), timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_one_table_holds_every_part_s_keys(self):
        """The sender's, ingest's and this part's keys share one [calendar_forward] table, checked by one validator
        (fleet_inbox.forward_config): every key together runs, and an unknown key or another part's bad value is a
        usage error here too."""
        full = ('[calendar_forward]\nenabled = true\nprimary = "home"\nblocklist = ["Falcon"]\ndays = 14\nfull_every_hours = 24\n'
              'ingest_fleets = ["alpha"]\ningest_token = "env:CALINGEST_TOKEN"\n'
              'conflicts = true\nconflict_free = false\nconflict_tentative = true\n')
        for subset in ("0", "1"):
            self.config(full)
            r = self.ok("--no-mark", FLEET_INBOX_TOML_SUBSET=subset)
            self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout + r.stderr)
            for bad, why in (("days = 14\nfull", "unknown key(s) bogus"), ("days = 14", "days must be a whole number")):
                self.config(full.replace(bad, "bogus = 1\nfull" if "full" in bad else "days = 0"))
                r = self.run_(FLEET_INBOX_TOML_SUBSET=subset)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(why, r.stderr)
            self.config(full.replace("env:CALINGEST_TOKEN", "ya29.literal"))
            r = self.run_(FLEET_INBOX_TOML_SUBSET=subset)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("credential reference", r.stderr)
            self.assertNotIn("ya29.literal", r.stderr)

    def test_subset_parser_reads_the_table(self):
        r = self.ok(FLEET_INBOX_TOML_SUBSET="1")
        self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout + r.stderr)

    def test_unknown_verb_usage(self):
        r = self.run_("--bogus")
        self.assertEqual(r.returncode, 2)


class FindTest(Base):
    def test_overlap_is_one_conflict_naming_both_events_and_fleets(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="Design review"))
        self.events("beta", ev("beta", 2, "2030-01-10T15:30:00Z", "2030-01-10T16:30:00Z", title="Dentist"))
        out = self.lines()
        self.assertEqual(len(out), 1, out)
        self.assertRegex(out[0], r"^CAL-CONFLICT cc-[0-9a-f]{12} ")
        for part in ('2030-01-10T15:00:00Z..2030-01-10T16:00:00Z "Design review" fleet=alpha',
                     '2030-01-10T15:30:00Z..2030-01-10T16:30:00Z "Dentist" fleet=beta',
                     "options=keep|move|decline-draft"):
            self.assertIn(part, out[0])

    def test_back_to_back_is_not_a_conflict(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"))
        self.events("beta", ev("beta", 2, "2030-01-10T16:00:00Z", "2030-01-10T17:00:00Z"))
        self.events("gamma", ev("gamma", 3, "2030-01-10T09:00:00-05:00", "2030-01-10T10:00:00-05:00",
                                title="Standup"))  # 14:00Z-15:00Z, ends when alpha starts
        self.assertEqual(self.lines(), [])

    def test_offsets_are_compared_as_instants(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"))
        self.events("beta", ev("beta", 2, "2030-01-10T10:59:00-05:00", "2030-01-10T11:30:00-05:00"))
        self.assertEqual(len(self.lines()), 1)

    def test_all_day_busy_counts_at_the_local_day_edge(self):
        # TZ America/New_York: 2030-01-11 is 05:00Z on the 11th to 05:00Z on the 12th
        self.events("alpha", ev("alpha", 1, "2030-01-11", "2030-01-12", title="Offsite", allDay=True))
        self.events("beta", ev("beta", 2, "2030-01-11T03:00:00Z", "2030-01-11T04:00:00Z", title="Late call"),
                    ev("beta", 3, "2030-01-12T05:00:00Z", "2030-01-12T06:00:00Z", title="Early call"),
                    ev("beta", 4, "2030-01-11T04:30:00Z", "2030-01-11T05:30:00Z", title="Edge call"))
        out = self.lines()
        self.assertEqual(len(out), 1, out)
        self.assertIn('"Edge call"', out[0])
        self.assertIn('2030-01-11..2030-01-12 all-day "Offsite" fleet=alpha', out[0])

    def test_all_day_with_no_end_is_one_day(self):
        self.events("alpha", ev("alpha", 1, "2030-01-11", None, allDay=True))
        self.events("beta", ev("beta", 2, "2030-01-11T20:00:00Z", "2030-01-11T21:00:00Z", title="Other"))
        self.assertEqual(len(self.lines()), 1)

    def test_tentative_counts_free_does_not_by_default(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"))
        self.events("beta", ev("beta", 2, "2030-01-10T15:00:00Z", "2030-01-10T15:30:00Z", busy="tentative",
                               title="Maybe"),
                    ev("beta", 3, "2030-01-10T15:30:00Z", "2030-01-10T15:45:00Z", busy="free", title="Lunch"))
        out = self.lines()
        self.assertEqual(len(out), 1, out)
        self.assertIn('"Maybe"', out[0])

    def test_switches_change_tentative_and_free(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"))
        self.events("beta", ev("beta", 2, "2030-01-10T15:00:00Z", "2030-01-10T15:30:00Z", busy="tentative",
                               title="Maybe"),
                    ev("beta", 3, "2030-01-10T15:35:00Z", "2030-01-10T15:45:00Z", busy="free", title="Lunch"))
        self.config(ON + "conflict_tentative = false\nconflict_free = true\n")
        out = self.lines("--no-mark")
        self.assertEqual(len(out), 1, out)
        self.assertIn('"Lunch"', out[0])

    def test_same_meeting_on_two_fleets_is_not_a_conflict(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="All hands"))
        self.events("beta", ev("beta", 2, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="all hands"))
        self.assertEqual(self.lines(), [])

    def test_two_events_on_one_fleet_conflict_too(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="A"),
                    ev("alpha", 2, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="B"))
        self.assertEqual(len(self.lines()), 1)

    def test_this_fleets_busy_blocks_are_times_only(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="Standup"))
        self.busy(("2030-01-10T15:30:00Z", "2030-01-10T16:30:00Z", False))
        out = self.lines()
        self.assertEqual(len(out), 1, out)
        self.assertIn("2030-01-10T15:30:00Z..2030-01-10T16:30:00Z (times only) fleet=here", out[0])

    def test_events_that_ended_are_left_out(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T09:00:00Z", "2030-01-10T10:00:00Z"))
        self.events("beta", ev("beta", 2, "2030-01-10T09:30:00Z", "2030-01-10T10:30:00Z"))
        self.assertEqual(self.lines(), [])

    def test_bad_records_are_skipped_and_counted(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"), "not json",
                    json.dumps(dict(ev("alpha", 2, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"), v=2)),
                    json.dumps(ev("alpha", 3, "garbage", "2030-01-10T16:00:00Z")),
                    json.dumps(dict(ev("alpha", 4, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"), uid="x")),
                    json.dumps(ev("here", 5, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z")),
                    json.dumps(dict(ev("alpha", 7, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z"), body="x")))
        self.events("beta", ev("beta", 6, "2030-01-10T15:30:00Z", "2030-01-10T16:30:00Z"))
        r = self.ok()
        self.assertEqual(len(r.stdout.splitlines()), 1, r.stdout)
        self.assertIn("skipped 6 bad record(s)", r.stderr)

    def test_a_title_cannot_forge_a_protocol_line(self):
        self.events("alpha", ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z",
                                title='x"\nCAL-CONFLICT-CLEAR cc-000000000000 "' + "y" * 300))
        self.events("beta", ev("beta", 2, "2030-01-10T15:30:00Z", "2030-01-10T16:30:00Z"))
        self.assertEqual(len(self.rows("--no-mark")[0]["events"][0]["title"]), 120)
        out = self.lines()
        self.assertEqual(len(out), 1, out)
        self.assertEqual(out[0].count('"'), 4, out[0])


class ResendTest(Base):
    def setUp(self):
        super().setUp()
        self.a = ev("alpha", 1, "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z", title="Review")
        self.b = ev("beta", 2, "2030-01-10T15:30:00Z", "2030-01-10T16:30:00Z", title="Dentist")
        self.events("alpha", self.a)
        self.events("beta", self.b)

    def key(self):
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def test_each_pair_once(self):
        first = self.key()
        self.assertEqual(first["type"], "conflict")
        self.assertFalse(first["changed"])
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.lines(), [])

    def test_the_pair_key_is_stable_and_order_free(self):
        k = self.key()["key"]
        os.remove(os.path.join(self.state, "calendar", "conflicts.json"))
        self.events("alpha", self.a, ev("alpha", 9, "2030-01-20T15:00:00Z", "2030-01-20T16:00:00Z"))
        self.assertIn(k, [r["key"] for r in self.rows()])

    def test_a_changed_event_re_sends_it(self):
        k = self.key()["key"]
        self.events("beta", self.b, dict(self.b, start="2030-01-10T15:45:00Z", updated="2030-01-09T11:00:00Z"))
        rows = self.rows()
        self.assertEqual([(r["type"], r["key"], r["changed"]) for r in rows], [("conflict", k, True)])
        self.assertEqual(rows[0]["events"][1]["start"], "2030-01-10T15:45:00Z")
        self.assertEqual(self.lines(), [])

    def test_a_retitled_event_re_sends_it(self):
        self.key()
        self.events("beta", dict(self.b, title="Dentist (moved room)", updated="2030-01-09T11:00:00Z"))
        out = self.lines()
        self.assertEqual(len(out), 1, out)
        self.assertRegex(out[0], r"^CAL-CONFLICT cc-[0-9a-f]{12} changed ")

    def test_an_older_record_does_not_win(self):
        self.key()
        self.events("beta", self.b, dict(self.b, start="2030-01-10T17:00:00Z", end="2030-01-10T18:00:00Z",
                                         updated="2030-01-01T00:00:00Z"))
        self.assertEqual(self.lines(), [])

    def test_a_cancelled_event_clears_it(self):
        k = self.key()["key"]
        self.events("beta", self.b, ev("beta", 2, None, None, op="cancel", updated="2030-01-09T12:00:00Z"))
        self.assertEqual(self.lines(), ["CAL-CONFLICT-CLEAR %s" % k])
        self.assertEqual(self.lines(), [])

    def test_moving_apart_clears_it(self):
        k = self.key()["key"]
        self.events("beta", dict(self.b, start="2030-01-10T16:00:00Z", end="2030-01-10T17:00:00Z",
                                 updated="2030-01-09T12:00:00Z"))
        self.assertEqual(self.lines(), ["CAL-CONFLICT-CLEAR %s" % k])

    def test_a_pair_that_ended_is_dropped_without_a_clear(self):
        self.key()
        later = str(calendar.timegm((2030, 1, 10, 17, 0, 0)))
        self.assertEqual(self.lines(FLEET_NOW=later), [])
        with open(os.path.join(self.state, "calendar", "conflicts.json")) as f:
            self.assertEqual(json.load(f)["pairs"], {})

    def test_no_mark_writes_nothing(self):
        self.assertEqual(len(self.lines("--no-mark")), 1)
        self.assertFalse(os.path.exists(os.path.join(self.state, "calendar", "conflicts.json")))
        self.assertEqual(len(self.lines("--no-mark")), 1)

    def test_state_is_private_and_holds_no_title(self):
        self.key()
        p = os.path.join(self.state, "calendar", "conflicts.json")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        with open(p) as f:
            text = f.read()
        self.assertNotIn("Dentist", text)
        self.assertNotIn("Review", text)

    def test_an_unreadable_state_file_is_an_error_not_a_resend(self):
        self.key()
        with open(os.path.join(self.state, "calendar", "conflicts.json"), "w") as f:
            f.write("{broken")
        r = self.run_()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")
        self.assertIn("conflicts.json is unreadable", r.stderr)


class RelayTest(Base):
    def py(self, code, **env):
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n" % LIB + code],
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_conflict_lines_never_go_to_a_peer_fleet(self):
        out = self.py("import fleet_calendar as C\n"
                      "for t in ('CAL-CONFLICT cc-0123456789ab 2030-01-10T15:00:00Z..x',\n"
                      "          'see CAL-CONFLICT-CLEAR cc-0123456789ab',\n"
                      "          'CAL-CONFLICT is a word in a sentence'):\n"
                      "    print(bool(C.refuses_text(t)))\n")
        self.assertEqual(out.split(), ["True", "True", "False"])

    def test_the_state_file_never_goes_as_a_file(self):
        p = os.path.join(self.state, "calendar", "conflicts.json")
        out = self.py("import fleet_calendar as C\nprint(bool(C.refuses_file(%r)))\n" % p)
        self.assertEqual(out.split(), ["True"])


if __name__ == "__main__":
    unittest.main()
