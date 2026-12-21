"""Issue #596: the INBOX calendar kind, the whosaid cache adapter, busy.json and the relay block.

Every test drives the real `bin/fleet` in a subprocess with a clean environment: a temp HOME, FLEET_STATE and
FLEET_CONFIG_DIR, a tmux socket that does not exist, a fixed clock (FLEET_NOW) and a fake whosaid that prints a
made-up calendar. Each fixture event carries SENTINEL strings in its title, attendees, organizer, body, room and link;
no file the kit writes and no line it prints may hold one.

  KindTest      kind = "calendar", the name rule, the switch, source-enabled
  AdapterTest   id EVENTID@LASTMODIFIED, a digest when whosaid has no stamp, the coverage line, whosaid's own argv
  CacheTest     --cache DIR or FLEET_WHOSAID_TEAMS_CACHE reaches whosaid as WHOSAID_TEAMS_CACHE (#632), no env wrapper
  PollTest      a change within 24 hours goes to DECIDE, the rest to the backlog; a move or cancel is a new item
  BusyTest      busy.json is 0600, times and covered windows only; `now` says unknown outside the window
  ScheduleTest  `fleet schedule job calendar` writes busy.json and prints counts only
  RelayTest     busy.json and a calendar source's INBOX files never go to a peer fleet, nor a calendar line as text
Run: python3 -m unittest test/test_inbox_calendar.py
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

WHOSAID = """#!/bin/sh
d=$(dirname "$0")
echo "$@" >> "$d/whosaid.argv"
echo "${WHOSAID_TEAMS_CACHE-<unset>}" >> "$d/whosaid.cache"
[ ! -e "$d/whosaid.fail" ] || { echo "cannot read SENTINEL-TITLE-STDERR" >&2; exit 3; }
cat "$d/calendar.json"
"""
PLAIN = """#!/bin/sh
cat "$1"
"""
SECRET = {"subject": "SENTINEL-TITLE", "attendees": [{"name": "SENTINEL-PERSON", "email": "sentinel@example.com"}],
          "organizer": "SENTINEL-ORGANIZER", "body": "SENTINEL-BODY", "location": "SENTINEL-ROOM",
          "join_url": "https://example.com/SENTINEL-LINK", "uid": "SENTINEL-UID", "series_id": "SENTINEL-SERIES"}


def event(i, start, end, last_modified="2030-01-09T10:00:00Z", **kw):
    ev = dict(SECRET, id="ev-%s" % i, source="outlook", start=start, end=end, show_as="busy", cancelled=False,
              response="accepted", kind="meeting", last_modified=last_modified)
    ev["subject"] = "SENTINEL-TITLE %s" % i
    ev.update(kw)
    return ev


def doc(*events, synced="2030-01-10T11:00:00Z"):
    starts = sorted(e["start"] for e in events) or [None]
    return {"events": list(events), "covers": {"first_start": starts[0], "last_start": starts[-1],
                                               "events": len(events)},
            "window": {"from": "2030-01-10T00:00:00Z", "to": "2030-01-24T00:00:00Z"}, "synced_at": synced,
            "sources": ["outlook"], "hint": "SENTINEL-HINT"}


SOON = event("soon", "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z")
FAR = event("far", "2030-01-15T10:00:00Z", "2030-01-15T11:00:00Z")
GONE = event("gone", "2030-01-10T18:00:00Z", "2030-01-10T19:00:00Z", cancelled=True)
FREE = event("free", "2030-01-11T09:00:00Z", "2030-01-11T09:30:00Z", show_as="free")
MAYBE = event("maybe", "2030-01-12T09:00:00Z", "2030-01-12T10:00:00Z", last_modified=None,
              response="tentativelyAccepted")


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="inbox-calendar-")
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("home", "state", "config", "src"):
            os.makedirs(os.path.join(self.t, d))
        self.state = os.path.join(self.t, "state")
        self.env = {"PATH": os.environ["PATH"], "HOME": os.path.join(self.t, "home"), "FLEET_STATE": self.state,
                    "FLEET_CONFIG_DIR": os.path.join(self.t, "config"), "USER": "tester", "LANG": "en_US.UTF-8",
                    "FLEET_TMUX_SOCKET": "inboxcalendar-none-%d" % os.getpid(), "FLEET_COST_MODE": "off",
                    "FLEET_NOW": str(NOW), "FLEET_WHOSAID_BIN": self.src("whosaid"), "FLEET_ROLE": "",
                    "FLEET_SCHEDULE_SPAWN": "0"}
        for name, text in (("whosaid", WHOSAID), ("plain", PLAIN)):
            with open(self.src(name), "w") as f:
                f.write(text)
            os.chmod(self.src(name), 0o755)
        self.calendar(SOON, FAR, GONE, FREE, MAYBE)
        self.config()

    def src(self, n):
        return os.path.join(self.t, "src", n)

    def calendar(self, *events):
        with open(self.src("calendar.json"), "w") as f:
            json.dump(doc(*events), f, indent=2)

    def config(self, text=None, name="teams-calendar"):
        if text is None:
            text = '[sources.%s]\ncmd = ["%s", "inbox", "calendar", "whosaid"]\n' % (name, FLEET)
        with open(os.path.join(self.env["FLEET_CONFIG_DIR"], "inbox.toml"), "w") as f:
            f.write(text)

    def fleet(self, *args, **env):
        return subprocess.run([FLEET] + list(args), env=dict(self.env, **env), capture_output=True, text=True,
                              timeout=90)

    def ok(self, *args, **env):
        r = self.fleet(*args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def poll(self, *args, **env):
        return self.ok("inbox", "poll", *args, **env)

    def rows(self, r):
        return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]

    def leaks(self, *texts):
        """Every place a SENTINEL string shows up: the given texts, then every file under FLEET_STATE."""
        out = ["output %d" % i for i, t in enumerate(texts) if "SENTINEL" in t or "sentinel@" in t]
        for root, _, files in os.walk(self.state):
            for fn in files:
                p = os.path.join(root, fn)
                with open(p, "rb") as f:
                    data = f.read()
                if b"SENTINEL" in data or b"sentinel@" in data:
                    out.append(os.path.relpath(p, self.state))
        return out

    def busy(self):
        with open(os.path.join(self.state, "calendar", "busy.json")) as f:
            return json.load(f)


class KindTest(Base):
    def test_calendar_kind_and_name_rule(self):
        self.config('[sources.work]\ncmd = ["true"]\nkind = "calendar"\n'
                    '[sources.teams-calendar]\ncmd = ["true"]\n'
                    '[sources.mail-calendar]\ncmd = ["true"]\n')
        r = subprocess.run([sys.executable, "-c", "import sys, json; sys.path.insert(0, %r); import fleet_inbox as I\n"
                            "cfg, _ = I.load_config(I.config_path()); print(json.dumps({n: s['kind'] for n, s in "
                            "cfg.items()}))" % LIB], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout),
                         {"work": "calendar", "teams-calendar": "calendar", "mail-calendar": "calendar"})

    def test_bad_kind_names_calendar(self):
        self.config('[sources.x]\ncmd = ["true"]\nkind = "agenda"\n')
        r = self.fleet("inbox", "poll")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("live, mail, chat or calendar", r.stderr)

    def test_switch(self):
        self.assertEqual(self.fleet("inbox", "source-enabled", "calendar").returncode, 0)
        self.config('[switches]\ncalendar = false\n[sources.teams-calendar]\ncmd = ["%s", "inbox", "calendar", '
                    '"whosaid"]\n' % FLEET)
        self.assertEqual(self.fleet("inbox", "source-enabled", "calendar").returncode, 1)
        r = self.poll("--json")
        self.assertEqual([x for x in self.rows(r) if "id" in x], [])
        self.assertFalse(os.path.exists(self.src("whosaid.argv")), "a source switched off ran")


class AdapterTest(Base):
    def adapter(self, **env):
        return self.rows(self.ok("inbox", "calendar", "whosaid", **env))

    def test_ids_fields_and_coverage(self):
        lines = self.adapter()
        self.assertEqual(self.leaks(json.dumps(lines)), [])
        items = {o["id"].split("@")[0]: o for o in lines if "coverage" not in o}
        self.assertEqual(items["ev-soon"]["id"], "ev-soon@2030-01-09T10:00:00Z")
        self.assertRegex(items["ev-maybe"]["id"], r"^ev-maybe@v[0-9a-f]{12}$")
        self.assertEqual(items["ev-gone"]["status"], "cancelled")
        self.assertEqual(items["ev-maybe"]["status"], "tentative")
        self.assertEqual(items["ev-free"]["showAs"], "free")
        self.assertEqual(set(items["ev-soon"]), {"id", "time", "start", "end", "allDay", "status", "showAs"})
        cov = [o for o in lines if "coverage" in o]
        self.assertEqual(cov, [{"id": "coverage@whosaid", "coverage": {
            "from": "2030-01-10T15:00:00Z", "to": "2030-01-15T10:00:00Z", "syncedAt": "2030-01-10T11:00:00Z",
            "changesOnly": False}}])
        with open(self.src("whosaid.argv")) as f:
            self.assertEqual(f.read().split(), ["teams", "calendar", "events", "--json", "--cancelled", "--free",
                                                "--from", "today", "--days", "14", "--limit", "0"])

    def test_a_move_without_a_stamp_is_a_new_id(self):
        a = {o["id"] for o in self.adapter() if o["id"].startswith("ev-maybe@")}
        self.calendar(dict(MAYBE, start="2030-01-12T11:00:00Z", end="2030-01-12T12:00:00Z"))
        b = {o["id"] for o in self.adapter() if o["id"].startswith("ev-maybe@")}
        self.assertEqual((len(a), len(b)), (1, 1))
        self.assertNotEqual(a, b)

    def test_whosaid_failure_prints_no_meeting_text(self):
        open(self.src("whosaid.fail"), "w").close()
        r = self.fleet("inbox", "calendar", "whosaid")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])
        self.assertIn("whosaid exit 3", r.stderr)


class CacheTest(Base):
    """Issue #632: a Linux box points whosaid at Chrome's Teams web store, with no env wrapper around the source."""

    def setUp(self):
        super().setUp()
        self.dir = os.path.join(self.t, "chrome", "Default", "IndexedDB",
                                "https_teams.cloud.microsoft_0.indexeddb.leveldb")
        os.makedirs(self.dir)
        self.env.pop("WHOSAID_TEAMS_CACHE", None)
        self.env.pop("FLEET_WHOSAID_TEAMS_CACHE", None)

    def seen(self):
        with open(self.src("whosaid.cache")) as f:
            return f.read().splitlines()

    def argv(self):
        with open(self.src("whosaid.argv")) as f:
            return f.read().splitlines()

    def test_flag_reaches_whosaid(self):
        self.ok("inbox", "calendar", "whosaid", "--cache", self.dir)
        self.assertEqual(self.seen(), [self.dir])

    def test_flag_after_days_and_tilde(self):
        rel = os.path.relpath(self.dir, self.env["HOME"])
        self.ok("inbox", "calendar", "whosaid", "--days", "7", "--cache", "~/" + rel)
        self.ok("inbox", "calendar", "whosaid", "--cache", self.dir, "--days", "7")
        self.assertEqual(self.seen(), [os.path.join(self.env["HOME"], rel), self.dir])
        self.assertEqual([a.split()[a.split().index("--days") + 1] for a in self.argv()], ["7", "7"])

    def test_env_var_reaches_whosaid(self):
        self.ok("inbox", "calendar", "whosaid", FLEET_WHOSAID_TEAMS_CACHE=self.dir)
        self.assertEqual(self.seen(), [self.dir])

    def test_flag_wins_over_env_var_and_whosaid_own_var(self):
        other = os.path.join(self.t, "other")
        os.makedirs(other)
        self.ok("inbox", "calendar", "whosaid", "--cache", self.dir, FLEET_WHOSAID_TEAMS_CACHE=other,
                WHOSAID_TEAMS_CACHE=other)
        self.ok("inbox", "calendar", "whosaid", FLEET_WHOSAID_TEAMS_CACHE=self.dir, WHOSAID_TEAMS_CACHE=other)
        self.assertEqual(self.seen(), [self.dir, self.dir])

    def test_control_nothing_set_and_old_wrapper_still_work(self):
        self.ok("inbox", "calendar", "whosaid")
        self.ok("inbox", "calendar", "whosaid", FLEET_WHOSAID_TEAMS_CACHE="")
        self.ok("inbox", "calendar", "whosaid", WHOSAID_TEAMS_CACHE=self.dir)
        self.assertEqual(self.seen(), ["<unset>", "<unset>", self.dir])
        self.assertEqual(self.argv()[0].split(), ["teams", "calendar", "events", "--json", "--cancelled", "--free",
                                                  "--from", "today", "--days", "14", "--limit", "0"])

    def test_bad_cache_values(self):
        for args, code in ((["--cache"], 2), (["--cache", ""], 2), (["--cache", os.path.join(self.t, "nope")], 1)):
            r = self.fleet("inbox", "calendar", "whosaid", *args)
            self.assertEqual(r.returncode, code, (args, r.stdout, r.stderr))
            self.assertEqual(r.stdout, "")
        r = self.fleet("inbox", "calendar", "whosaid", FLEET_WHOSAID_TEAMS_CACHE=os.path.join(self.t, "nope"))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("not a directory", r.stderr)
        self.assertFalse(os.path.exists(self.src("whosaid.cache")), "whosaid ran on a bad cache")

    def test_configured_source_needs_no_wrapper(self):
        self.config('[sources.teams-calendar]\ncmd = ["%s", "inbox", "calendar", "whosaid", "--cache", "%s"]\n'
                    % (FLEET, self.dir))
        r = self.ok("inbox", "calendar", "busy")
        self.assertRegex(r.stdout, r"^calendar busy: 1 source\(s\), 3 busy block\(s\), 0 failed\n$")
        self.assertEqual(self.seen(), [self.dir])
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])

    def test_configured_source_with_a_missing_dir_is_unknown_not_free(self):
        self.config('[sources.teams-calendar]\ncmd = ["%s", "inbox", "calendar", "whosaid", "--cache", "%s"]\n'
                    % (FLEET, os.path.join(self.t, "nope")))
        r = self.fleet("inbox", "calendar", "busy")
        self.assertIn("1 failed", r.stdout)
        self.assertFalse(self.busy()["sources"]["teams-calendar"]["ok"])
        a = json.loads(self.ok("inbox", "calendar", "now", "--json").stdout)
        self.assertFalse(a["covered"])
        self.assertIn("unknown", self.ok("inbox", "calendar", "now").stdout)
        self.assertFalse(os.path.exists(self.src("whosaid.cache")), "whosaid ran on a missing cache")


class PollTest(Base):
    def test_24h_rule_backlog_and_no_leak(self):
        r = self.poll("--json")
        got = {x["id"].split("@")[0]: x for x in self.rows(r) if "id" in x}
        self.assertEqual(sorted(got), ["ev-free", "ev-gone", "ev-soon"])  # under way or within 24 h
        self.assertEqual({x["category"] for x in got.values()}, {"attention"})
        self.assertEqual(got["ev-soon"]["start"], "2030-01-10T15:00:00Z")
        self.assertEqual(got["ev-soon"]["subject"], "calendar 2030-01-10 15:00-16:00 UTC")
        self.assertEqual(got["ev-gone"]["status"], "cancelled")
        with open(os.path.join(self.state, "inbox-poll", "deferred-teams-calendar.json")) as f:
            backlog = json.dumps(json.load(f))
        self.assertIn("ev-far@", backlog)
        self.assertIn("ev-maybe@", backlog)
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])
        self.assertEqual([x for x in self.rows(self.poll("--json")) if "id" in x], [])  # seen once

    def test_adapter_category_is_never_read(self):
        self.config('[sources.cal]\ncmd = ["%s", "%s"]\nkind = "calendar"\n' % (self.src("plain"), self.src("c.jsonl")))
        with open(self.src("c.jsonl"), "w") as f:
            f.write(json.dumps({"id": "x@1", "start": "2030-02-01T10:00:00Z", "end": "2030-02-01T11:00:00Z",
                                "category": "question", "priority": 9, "subject": "SENTINEL-TITLE",
                                "from": "SENTINEL-PERSON", "body": "SENTINEL-BODY", "method": "REQUEST"}) + "\n")
        r = self.poll("--json")
        self.assertEqual([x for x in self.rows(r) if "id" in x], [])
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])

    def test_a_move_and_a_cancel_are_new_items(self):
        self.poll()
        self.calendar(dict(SOON, start="2030-01-10T17:00:00Z", end="2030-01-10T18:00:00Z",
                           last_modified="2030-01-10T11:30:00Z"), FAR, GONE, FREE, MAYBE)
        got = [x["id"] for x in self.rows(self.poll("--json")) if "id" in x]
        self.assertEqual(got, ["ev-soon@2030-01-10T11:30:00Z"])
        self.calendar(dict(SOON, start="2030-01-10T17:00:00Z", end="2030-01-10T18:00:00Z", cancelled=True,
                           last_modified="2030-01-10T11:45:00Z"), FAR, GONE, FREE, MAYBE)
        rows = [x for x in self.rows(self.poll("--json")) if "id" in x]
        self.assertEqual([(x["id"], x["status"]) for x in rows], [("ev-soon@2030-01-10T11:45:00Z", "cancelled")])

    def test_a_move_out_of_the_next_24h_goes_to_the_backlog(self):
        self.poll()
        self.calendar(dict(SOON, start="2030-01-20T15:00:00Z", end="2030-01-20T16:00:00Z",
                           last_modified="2030-01-10T11:30:00Z"), FAR, GONE, FREE, MAYBE)
        self.assertEqual([x for x in self.rows(self.poll("--json")) if "id" in x], [])
        with open(os.path.join(self.state, "inbox-poll", "deferred-teams-calendar.json")) as f:
            self.assertIn("ev-soon@2030-01-10T11:30:00Z", f.read())


class BusyTest(Base):
    def test_busy_json_times_only(self):
        r = self.ok("inbox", "calendar", "busy")
        self.assertRegex(r.stdout, r"^calendar busy: 1 source\(s\), 3 busy block\(s\), 0 failed\n$")
        path = os.path.join(self.state, "calendar", "busy.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        b = self.busy()
        self.assertEqual(b["busy"], [{"start": "2030-01-10T15:00:00Z", "end": "2030-01-10T16:00:00Z"},
                                     {"start": "2030-01-12T09:00:00Z", "end": "2030-01-12T10:00:00Z", "tentative": True},
                                     {"start": "2030-01-15T10:00:00Z", "end": "2030-01-15T11:00:00Z"}])
        self.assertEqual(b["sources"]["teams-calendar"]["covers"],
                         {"from": "2030-01-10T15:00:00Z", "to": "2030-01-15T10:00:00Z"})
        self.assertNotIn("ev-", json.dumps(b))
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "inbox-poll", "seen-teams-calendar.jsonl")),
                         "busy marked items seen")

    def test_now_answers(self):
        self.ok("inbox", "calendar", "busy")
        at = lambda t: json.loads(self.ok("inbox", "calendar", "now", "--json", FLEET_NOW=str(t)).stdout)
        a = at(calendar.timegm((2030, 1, 10, 15, 30, 0)))
        self.assertEqual((a["busy"], a["until"], a["covered"]), (True, "2030-01-10T16:00:00Z", True))
        a = at(calendar.timegm((2030, 1, 11, 8, 0, 0)))
        self.assertEqual((a["busy"], a["next"]["start"], a["covered"]), (False, "2030-01-12T09:00:00Z", True))
        a = at(calendar.timegm((2030, 3, 1, 8, 0, 0)))
        self.assertFalse(a["covered"])
        self.assertIn("unknown", self.ok("inbox", "calendar", "now", FLEET_NOW=str(calendar.timegm(
            (2030, 3, 1, 8, 0, 0)))).stdout)

    def test_no_source_and_a_source_that_went_away(self):
        self.ok("inbox", "calendar", "busy")
        self.config("")
        r = self.ok("inbox", "calendar", "busy")
        self.assertIn("no calendar source is on", r.stdout)
        self.assertEqual(self.busy()["busy"], [])

    def test_failed_source_keeps_its_stderr_out(self):
        open(self.src("whosaid.fail"), "w").close()
        r = self.fleet("inbox", "calendar", "busy")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.busy()["sources"]["teams-calendar"]["ok"], False)
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])

    def test_a_raw_exporter_stderr_stays_out_everywhere(self):
        loud = self.src("loud")
        with open(loud, "w") as f:
            f.write("#!/bin/sh\necho 'SENTINEL board review' >&2\nexit 3\n")
        os.chmod(loud, 0o755)
        self.config('[sources.work]\ncmd = ["%s"]\nkind = "calendar"\n' % loud)
        outs = [self.fleet("inbox", "poll"), self.fleet("inbox", "poll", "--json")]
        self.assertIn("INBOX-ERR work exit 3", outs[0].stdout + outs[0].stderr)
        outs.append(self.fleet("inbox", "calendar", "busy"))
        self.assertEqual(outs[-1].returncode, 1)
        outs.append(self.fleet("schedule", "job", "calendar", FLEET_BIN=FLEET))
        self.assertEqual(self.leaks(*[r.stdout + r.stderr for r in outs]), [])
        # the control: a mail source keeps its stderr line, so the cut above is the calendar rule
        self.config('[sources.work]\ncmd = ["%s"]\n' % loud)
        r = self.fleet("inbox", "poll")
        self.assertIn("SENTINEL board review", r.stdout + r.stderr)

    def test_no_inbox_config_and_a_malformed_one(self):
        os.unlink(os.path.join(self.env["FLEET_CONFIG_DIR"], "inbox.toml"))
        r = self.ok("inbox", "calendar", "busy")
        self.assertEqual(r.stdout, "calendar busy: no calendar source is on\n")
        self.ok("schedule", "job", "calendar", FLEET_BIN=FLEET)
        self.config("[sources\n")
        r = self.fleet("inbox", "calendar", "busy")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)


class InviteShapeTest(Base):
    """Items the way an invite-mail source prints them: a changes-only coverage line, a floating time with a tz,
    one changed occurrence of a series as UID@SEQ#RECURRENCE-ID, an all-day event with its exclusive end."""

    def test_invite_items(self):
        rows = [{"id": "coverage@invites", "coverage": {"changesOnly": True, "syncedAt": "2030-01-10T11:00:00Z"}},
                {"id": "u1@0", "kind": "calendar", "method": "REQUEST", "start": "2030-01-10T09:00:00",
                 "end": "2030-01-10T10:00:00", "tz": "America/New_York", "mail": "SENTINEL-MAIL",
                 "rrule": "FREQ=WEEKLY", "subject": "calendar 2030-01-10"},
                {"id": "u1@1#20300117T140000Z", "kind": "calendar", "method": "REQUEST",
                 "start": "2030-01-17T15:00:00Z", "end": "2030-01-17T16:00:00Z", "occurrence": "20300117T140000Z"},
                {"id": "u2@0", "kind": "calendar", "method": "REQUEST", "start": "2030-01-24", "end": "2030-01-25"},
                {"id": "u3@1", "kind": "calendar", "method": "CANCEL", "start": "2030-01-11T09:00:00Z",
                 "end": "2030-01-11T10:00:00Z"}]
        with open(self.src("inv.jsonl"), "w") as f:
            f.writelines(json.dumps(o) + "\n" for o in rows)
        self.config('[sources.invites]\ncmd = ["%s", "%s"]\nkind = "calendar"\n' % (self.src("plain"),
                                                                                      self.src("inv.jsonl")))
        r = self.ok("inbox", "calendar", "busy")
        b = self.busy()
        self.assertEqual(b["busy"], [{"start": "2030-01-10T14:00:00Z", "end": "2030-01-10T15:00:00Z"},
                                     {"start": "2030-01-17T15:00:00Z", "end": "2030-01-17T16:00:00Z"},
                                     {"start": "2030-01-24T00:00:00Z", "end": "2030-01-25T00:00:00Z"}])
        self.assertEqual((b["sources"]["invites"]["covers"], b["sources"]["invites"]["changesOnly"]), (None, True))
        a = json.loads(self.ok("inbox", "calendar", "now", "--json").stdout)
        self.assertFalse(a["covered"])  # an inbox of invites never says free
        got = {x["id"]: x for x in self.rows(self.poll("--json")) if "id" in x}
        self.assertEqual(sorted(got), ["u1@0", "u3@1"])
        self.assertEqual((got["u1@0"]["start"], got["u3@1"]["status"]), ("2030-01-10T14:00:00Z", "cancelled"))
        self.assertEqual(self.leaks(r.stdout, r.stderr, json.dumps(got)), [])


class InviteTwiceTest(Base):
    """One invite comes as a plain mail and as a calendar item that names it (`mail`): only the calendar one shows."""

    def write(self, name, rows):
        with open(self.src(name), "w") as f:
            f.writelines(json.dumps(o) + "\n" for o in rows)

    def test_the_calendar_copy_wins(self):
        self.config('[sources.mail]\ncmd = ["%s", "%s"]\n[sources.calendar-mail]\ncmd = ["%s", "%s"]\n'
                    'kind = "calendar"\n' % (self.src("plain"), self.src("m.jsonl"), self.src("plain"),
                                              self.src("c.jsonl")))
        mail = lambda i: {"id": i, "from": "x", "subject": "Invitation", "body": "join", "category": "task"}
        cal = lambda i, m: {"id": i, "kind": "calendar", "mail": m, "method": "REQUEST",
                            "start": "2030-01-10T15:00:00Z", "end": "2030-01-10T16:00:00Z"}
        self.write("m.jsonl", [mail("g1"), mail("g2")])
        self.write("c.jsonl", [{"id": "coverage@x", "coverage": {"changesOnly": True}}, cal("u1@0", "g1"),
                               cal("u9@0", "g9")])
        got = sorted(x["id"] for x in self.rows(self.poll("--json")) if "id" in x)
        self.assertEqual(got, ["g2", "u1@0", "u9@0"])
        refs = os.path.join(self.state, "inbox-poll", "calendar-mail-refs.json")
        self.assertEqual(stat.S_IMODE(os.stat(refs).st_mode), 0o600)
        # the mail of an invite read in an earlier poll comes in late: still not shown; an unrelated mail is
        self.write("m.jsonl", [mail("g1"), mail("g2"), mail("g9"), mail("g10")])
        self.write("c.jsonl", [])
        self.assertEqual([x["id"] for x in self.rows(self.poll("--json")) if "id" in x], ["g10"])
        # --no-mark writes no refs
        os.unlink(refs)
        self.write("c.jsonl", [cal("u2@0", "g11")])
        self.poll("--json", "--no-mark")
        self.assertFalse(os.path.exists(refs))


class KeptErrorTest(Base):
    """#1036: a source's last failure stays, with its time, after later clean runs."""

    def run_busy(self, minutes):
        return self.fleet("inbox", "calendar", "busy", FLEET_NOW=str(NOW + 60 * minutes))

    def set_fail(self, on=True):
        if on:
            open(self.src("whosaid.fail"), "w").close()
        else:
            os.unlink(self.src("whosaid.fail"))

    def kept(self):
        return self.busy().get("lastErrors", {}).get("teams-calendar")

    def py_eval(self, code, at):
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n" % LIB + code],
                           env=dict(self.env, FLEET_NOW=str(at)), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_kept_across_clean_runs_until_a_newer_failure(self):
        self.set_fail()
        self.run_busy(0)
        self.set_fail(False)
        self.run_busy(5)
        self.assertEqual(self.kept(), {"error": "exit 1", "at": "2030-01-10T12:00:00Z"})
        now = self.busy()["sources"]["teams-calendar"]
        self.assertTrue(now["ok"])
        self.assertNotIn("error", now)
        self.set_fail()
        self.run_busy(10)
        self.set_fail(False)
        self.run_busy(15)
        self.assertEqual(self.kept()["at"], "2030-01-10T12:10:00Z")
        self.assertEqual(self.leaks(), [])

    def test_kept_while_the_source_is_off_gone_or_not_accepted(self):
        self.set_fail()
        self.run_busy(0)
        self.set_fail(False)
        first = {"error": "exit 1", "at": "2030-01-10T12:00:00Z"}
        self.config("")  # no calendar source at all
        self.run_busy(5)
        self.assertEqual((self.kept(), self.busy()["sources"]), (first, {}))
        self.config('[sources.other]\ncmd = ["%s", "%s"]\nkind = "calendar"\n'
                    % (self.src("plain"), self.src("calendar.json")))
        self.run_busy(10)
        self.assertEqual(self.kept(), first)
        self.config()
        self.py_eval("import fleet_inbox_sources as S\nS.is_read = lambda *a: False\n"
                     "import fleet_calendar as C\nC.cmd_busy([])", NOW + 900)
        self.assertEqual(self.busy()["sources"]["teams-calendar"]["error"], "not accepted")
        self.assertEqual(self.kept(), first)

    def test_a_command_that_cannot_run_keeps_no_path_or_argument(self):
        self.config('[sources.teams-calendar]\ncmd = ["%s", "--token=SENTINEL-ARG"]\nkind = "calendar"\n'
                    % self.src("SENTINEL-CMD-missing"))
        self.run_busy(0)
        self.assertEqual(self.busy()["lastErrors"]["teams-calendar"]["error"], "cannot run")

    def test_a_timeout_is_kept(self):
        self.config('[sources.teams-calendar]\ncmd = ["sleep", "30"]\nkind = "calendar"\ntimeout = 1\n')
        self.run_busy(0)
        self.config()
        self.run_busy(5)
        self.assertEqual(self.kept(), {"error": "timed out after 1s", "at": "2030-01-10T12:00:00Z"})
        r = self.fleet("schedule", "status", FLEET_NOW=str(NOW + 600))  # exit 1: no schedule running
        self.assertIn("calendar source teams-calendar: last failed 10m ago (2030-01-10T12:00:00Z): "
                      "timed out after 1s", r.stdout)

    def test_an_old_or_broken_busy_json_still_works(self):
        os.makedirs(os.path.join(self.state, "calendar"))
        for text in ('{"version": 1, "sources": {}, "busy": []}', "not json", "[]",
                     '{"lastErrors": {"teams-calendar": "x", "b": {"error": 3, "at": "nope"}}}',
                     '{"lastErrors": {"a": {"error": "x", "at": 1}, "b": {"error": "x", "at": [1]}, "c": {"error": "x"}}}',
                     '{"lastErrors": []}'):
            with open(os.path.join(self.state, "calendar", "busy.json"), "w") as f:
                f.write(text)
            self.assertEqual(self.run_busy(0).returncode, 0, text)
            self.assertNotIn("lastErrors", self.busy(), text)
            self.ok("inbox", "calendar", "now")
            self.assertIn("calendar", self.fleet("schedule", "status").stdout, text)

    def test_schedule_status_shows_the_age_and_no_peer_gets_it(self):
        self.set_fail()
        self.run_busy(0)
        self.set_fail(False)
        self.run_busy(5)
        r = self.fleet("schedule", "status", FLEET_NOW=str(NOW + 7200))
        line = "calendar source teams-calendar: last failed 2h ago (2030-01-10T12:00:00Z): exit 1"
        self.assertIn(line, r.stdout, r.stdout + r.stderr)
        got = json.loads(self.fleet("schedule", "status", "--json").stdout)["jobs"]["calendar"]
        self.assertEqual((got["lastErrors"]["teams-calendar"]["error"], got["fails"]), ("exit 1", 0))
        refused = self.py_eval("import json, fleet_calendar as C\n"
                               "print(bool(C.refuses_text(%r)), bool(C.refuses_text(%r)), "
                               "bool(C.refuses_file(C.busy_path())))" % (line, json.dumps(got, indent=2)), NOW)
        self.assertEqual(refused.split(), ["True", "True", "True"])
        self.ok("inbox", "calendar", "now")


class InboxKeptErrorTest(Base):
    """#1039: `fleet inbox poll` keeps each source's last failure, with its time, after later clean polls."""

    AT = "2030-01-10T12:00:00Z"

    def setUp(self):
        super().setUp()
        for n in ("mail", "chat"):
            with open(self.src(n), "w") as f:
                f.write('#!/bin/sh\nif [ -e "$0.fail" ]; then echo "SENTINEL-SUBJECT from sentinel@x.test: '
                        'SENTINEL-TOKEN" >&2; exit 1; fi\n'
                        'echo \'{"id": "%s-1", "from": "A", "subject": "can you review the plan"}\'\n' % n)
            os.chmod(self.src(n), 0o755)
        self.both()

    def both(self, extra=""):
        self.config("".join('[sources.%s]\ncmd = ["%s"]\n' % (n, self.src(n)) for n in ("mail", "chat")) + extra)

    def set_fail(self, n, on=True):
        if on:
            open(self.src(n + ".fail"), "w").close()
        else:
            os.unlink(self.src(n + ".fail"))

    def run_poll(self, minutes, *args):
        return self.poll(*args, FLEET_NOW=str(NOW + 60 * minutes))

    def record(self):
        return os.path.join(self.state, "inbox-poll", "last-errors.json")

    def kept(self):
        if not os.path.exists(self.record()):
            return {}
        with open(self.record()) as f:
            return json.load(f)["lastErrors"]

    def shown(self, minutes, *args):
        return self.ok("inbox", "sources", "accepted", *args, FLEET_NOW=str(NOW + 60 * minutes)).stdout

    def test_kept_across_clean_polls_shown_with_its_age_and_nothing_private(self):
        self.set_fail("mail")
        self.run_poll(0)
        self.set_fail("mail", False)
        self.run_poll(5)
        self.assertEqual(self.kept(), {"mail": {"error": "exit 1", "at": self.AT}})
        self.assertEqual(os.stat(self.record()).st_mode & 0o777, 0o600)
        line = "inbox source mail: last failed 2h ago (%s): exit 1" % self.AT
        out, as_json = self.shown(120), self.shown(120, "--json")
        self.assertIn(line, out.splitlines())
        self.assertEqual(json.loads(as_json)["lastErrors"], self.kept())
        self.assertEqual(self.leaks(out, as_json), [])

    def test_a_newer_failure_replaces_and_another_source_keeps_its_own(self):
        self.set_fail("mail")
        self.set_fail("chat")
        self.run_poll(0)
        self.run_poll(10, "--source", "mail")
        self.assertEqual({n: e["at"] for n, e in self.kept().items()},
                         {"mail": "2030-01-10T12:10:00Z", "chat": self.AT})

    def test_kept_while_the_source_is_off_gone_or_not_accepted(self):
        self.set_fail("mail")
        self.run_poll(0)
        first = {"mail": {"error": "exit 1", "at": self.AT}}
        self.assertEqual(self.kept(), first)
        self.both("[switches]\nmail = false\n")
        self.run_poll(5)
        self.config("")
        self.run_poll(10)
        self.both()
        self.ok("inbox", "sources", "drop", "mail")
        self.run_poll(15)
        self.assertEqual(self.kept(), first)
        self.assertIn("inbox source mail: last failed 15m ago", self.shown(15))

    def test_a_preview_writes_nothing(self):
        self.set_fail("mail")
        self.run_poll(0, "--no-mark")
        self.assertFalse(os.path.exists(self.record()))

    def test_a_record_that_cannot_be_written_never_fails_a_poll(self):
        os.makedirs(os.path.join(self.record(), "in-the-way"))
        self.set_fail("chat")
        r = self.run_poll(0)
        self.assertIn("INBOX mail mail-1 ", r.stdout)
        self.assertIn("INBOX-ERR chat exit 1", r.stdout)
        self.assertEqual([x for x in os.listdir(os.path.dirname(self.record())) if ".tmp." in x], [])
        self.assertNotIn("last failed", self.shown(0))

    def test_a_timeout_is_kept_with_its_text(self):
        self.config('[sources.mail]\ncmd = ["sleep", "30"]\ntimeout = 1\n')
        self.run_poll(0)
        self.assertIn("inbox source mail: last failed 1m ago (%s): timed out after 1s" % self.AT, self.shown(1))

    def test_no_peer_gets_it(self):
        self.fail_mail()
        line = "inbox source mail: last failed 2h ago (%s): exit 1" % self.AT
        self.assertTrue(os.path.exists(self.record()))
        r = subprocess.run([sys.executable, "-c",
                            "import sys; sys.path.insert(0, %r)\n"
                            "import fleet_calendar as C, fleet_relay_file as F\n"
                            "print(C.refuses_text(%r))\n"
                            "for p in %r:\n"
                            "    try:\n        F.collect([p]); print('sent')\n"
                            "    except ValueError as e: print(e)\n" % (LIB, line, [self.record(), self.src("plain")])],
                           env=self.env, capture_output=True, text=True, timeout=60)
        text, record, control = r.stdout.splitlines()
        self.assertIn("never leave this fleet", text)
        self.assertIn("calendar data never leaves this fleet", record)
        self.assertEqual(control, "sent", r.stderr)

    def fail_mail(self):
        self.set_fail("mail")
        self.run_poll(0)


class ScheduleTest(Base):
    def test_job_writes_busy_and_prints_counts_only(self):
        r = self.ok("schedule", "job", "calendar", FLEET_BIN=FLEET)
        self.assertEqual(len(self.busy()["busy"]), 3)
        with open(os.path.join(self.state, "schedule", "calendar.out")) as f:
            out = f.read()
        self.assertIn("3 busy block(s)", out)
        with open(os.path.join(self.state, "schedule", "calendar.json")) as f:
            self.assertEqual(json.load(f).get("result"), "ok")
        self.assertEqual(self.leaks(r.stdout, r.stderr), [])
        self.assertRegex(self.fleet("schedule", "status").stdout, r"(?m)^calendar +every 300 s, .*last result ok$")


class RelayTest(Base):
    def py(self, code, **env):
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n" % LIB + code],
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_files_are_refused(self):
        self.ok("inbox", "calendar", "busy")
        self.poll()
        busy = os.path.join(self.state, "calendar", "busy.json")
        seen = os.path.join(self.state, "inbox-poll", "seen-teams-calendar.jsonl")
        other = self.src("plain")
        out = self.py("import fleet_relay_file as F\n"
                      "for p in sys.argv[1:] if False else %r:\n"
                      "    try:\n        F.collect([p]); print('sent', p)\n"
                      "    except ValueError as e: print('refused', p, '|', e)\n"
                      % ([busy, seen, os.path.dirname(busy), other],))
        lines = out.splitlines()
        self.assertEqual([x.split()[0] for x in lines], ["refused", "refused", "refused", "sent"], out)
        self.assertIn("calendar data never leaves this fleet", lines[0])

    def test_calendar_text_is_refused_and_other_text_is_not(self):
        out = self.py("import fleet_calendar as C\n"
                      "for t in ('INBOX teams-calendar ev-1@2 attention calendar 2030-01-10 15:00-16:00 UTC',\n"
                      "          'calendar busy until 2030-01-10T16:00:00Z',\n"
                      "          '{\"kind\": \"calendar\", \"start\": \"2030-01-10T15:00:00Z\"}',\n"
                      "          'the PR is green, merge when you like'):\n"
                      "    print(bool(C.refuses_text(t)))\n")
        self.assertEqual(out.split(), ["True", "True", "True", "False"])

    def test_relay_send_refuses_before_reading_config(self):
        out = self.py("import fleet_relay as R\n"
                      "try:\n    R.send('ROUTE', 'ROUTE@peer', 'calendar busy until 2030-01-10T16:00:00Z')\n"
                      "except ValueError as e: print(e)\n")
        self.assertIn("calendar data never leaves this fleet", out)
        self.assertFalse(os.path.exists(os.path.join(self.state, "relay")), "something was written")


if __name__ == "__main__":
    unittest.main()
