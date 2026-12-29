"""Issue #743 (follow-up to #686): Kiro's plan limit in the info pane's view 5. `fleet burn kiro record` runs
`kiro-cli chat --v2 --no-interactive /usage`, saves numbers only to $FLEET_STATE/kiro-usage.json, and the kiro row reads
that file for limit, used, left and reset. The pane never runs kiro-cli.

Made-up numbers, plan names and a stand-in kiro-cli in a mktemp home (test/test_burn_pane.py's fixtures). Nothing
reads the host's home, kiro-cli, tmux server or fleet state, and nothing spends Kiro credits.

Run: python3 -m unittest test/test_kiro_usage.py
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
for p in (LIB, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import test_burn_pane as tbp  # noqa: E402
import test_info_usage_subs as tis  # noqa: E402

NOW = tbp.NOW
DAY = 86400
USAGE = ("\x1b[1mEstimated Usage\x1b[0m | resets on %s | MADE-UP PLAN\n"
         "\x1b[32mCredits (7,000.5 of 10,000 covered in plan)\x1b[0m, 70.0%%\n"
         "Overages: Disabled\n"
         "Your plan is managed by your organization's administrator.\n")
# The stand-in: logs argv, cwd and whether KIRO_API_KEY reached it, leaves a session pair like kiro-cli's one-shot chat
# (an <id>.json naming the cwd and an empty <id>.jsonl), then prints OUT and exits CODE.
STUB = r"""#!/bin/sh
echo "$@" >> '%(log)s'
pwd -P >> '%(cwd)s'
echo "key=${KIRO_API_KEY:-unset}" >> '%(env)s'
d="${KIRO_HOME:-$HOME/.kiro}/sessions/cli"; mkdir -p "$d"
id="s$$"; printf '{"session_id":"%%s","cwd":"%%s","session_created_reason":"subagent"}' "$id" "$(pwd -P)" > "$d/$id.json"
: > "$d/$id.jsonl"
cat <<'EOF'
%(out)s
EOF
exit %(code)d
"""


def day(t):
    import time
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def ku():
    import fleet_kiro_usage
    return fleet_kiro_usage


class Parse(unittest.TestCase):
    def test_ansi_commas_and_reset(self):
        r = ku().parse(USAGE % "2031-02-01", NOW)
        self.assertEqual((r["used"], r["plan"], r["percent"]), (7000.5, 10000.0, 70.0))
        self.assertEqual(r["resetsAt"], "2031-02-01T00:00:00Z")
        self.assertEqual(sorted(r), ["at", "percent", "plan", "resetsAt", "used"])  # numbers only, no plan name

    def test_percent_and_reset_optional(self):
        r = ku().parse("Credits (50 of 200 covered in plan)", NOW)
        self.assertEqual((r["used"], r["plan"], r["percent"], r["resetsAt"]), (50.0, 200.0, 25.0, None))

    def test_no_credits_line_is_none(self):
        for text in ("", "Sure! Here is your usage: plenty left.", "Credits (5 of 0 covered in plan)"):
            self.assertIsNone(ku().parse(text, NOW), text)


class Record(unittest.TestCase):
    """The recorder over a stand-in kiro-cli, run as `fleet burn kiro record` through lib/fleet_burn.py."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kiro-usage-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.state)
        self.log, self.cwd, self.envlog = (os.path.join(self.dir, n) for n in ("argv.log", "cwd.log", "env.log"))
        self.bin = os.path.join(self.dir, "bin", "kiro-cli")
        os.makedirs(os.path.dirname(self.bin))
        self.sessions = os.path.join(self.dir, ".kiro", "sessions", "cli")
        self.roster({"k1": {"name": "k1", "cli": "kiro", "status": "parked", "session_id": "s1"}})

    def roster(self, r):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(r, f)

    def stub(self, out, code=0):
        with open(self.bin, "w") as f:
            f.write(STUB % {"log": self.log, "cwd": self.cwd, "env": self.envlog, "out": out, "code": code})
        os.chmod(self.bin, os.stat(self.bin).st_mode | stat.S_IXUSR)

    def env(self, now=NOW, kiro_bin=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "KIRO_", "XDG_", "TMUX"))}
        env.update(HOME=self.dir, FLEET_STATE=self.state, FLEET_KIRO_BIN=kiro_bin or self.bin,
                   FLEET_TMUX_SOCKET="kiro-usage-%d" % os.getpid(),  # never the live server's name (#1140)
                   FLEET_BURN_NOW=tbp.iso(now), FLEET_AUTO_NOW=tbp.iso(now), KIRO_API_KEY="made-up-key",
                   FLEET_ROLES_FILE=os.path.join(self.dir, "roles.toml"), FLEET_CONFIG_DIR=os.path.join(self.dir, "c"),
                   PYTHONDONTWRITEBYTECODE="1")
        return env

    def run_cli(self, *args, stdin=None, now=NOW, kiro_bin=None, cmd=("burn", "kiro", "record")):
        script = {"burn": "fleet_burn.py", "auto": "fleet_auto.py"}[cmd[0]]
        return subprocess.run([sys.executable, os.path.join(LIB, script)] + list(cmd[1:]) + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env(now, kiro_bin), timeout=60)

    def test_through_bin_fleet(self):
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "burn", "kiro", "record", "--stdin"],
                           input="Credits (12 of 50 covered in plan), 24%", capture_output=True, text=True,
                           env=self.env(), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual((self.saved()["used"], self.saved()["plan"]), (12.0, 50.0))

    def test_the_schedule_job_runs_the_recorder_into_the_file_view5_reads(self):
        self.stub(USAGE % "2031-02-01")
        env = self.env()
        env.pop("FLEET_BURN_NOW")  # the schedule's clock: a real run
        p = subprocess.run([sys.executable, os.path.join(LIB, "fleet_schedule.py"), "job", "kiro-usage"],
                           capture_output=True, text=True, env=env, timeout=150)
        with open(os.path.join(self.state, "schedule", "kiro-usage.json")) as f:
            rec = json.load(f)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr + json.dumps(rec))
        self.assertEqual(self.calls(), ["chat --v2 --no-interactive /usage"])
        self.assertEqual(self.saved()["state"], "ok")

    def test_kiro_usage_off_outlives_desk_flips(self):
        self.stub(USAGE % "2031-02-01")
        self.run_cli("off", "kiro-usage", cmd=("auto",))
        for args in (("off", "all"), ("on", "all"), ("off", "watch"), ("on", "learn")):
            self.assertEqual(self.run_cli(*args, cmd=("auto",)).returncode, 0, args)
        p = self.run_cli("status", "kiro-usage", cmd=("auto",))
        self.assertIn("KIRO-USAGE auto: off", p.stdout)
        self.run_cli()
        self.assertEqual(self.calls(), [])

    def test_schedule_passes_the_kiro_env_on(self):
        import fleet_schedule as s
        self.assertIn("KIRO_HOME", s.PASS_ENV)  # kiro-cli writes its sessions there; the prune must look there too
        self.assertIn("FLEET_KIRO_BIN", s.PASS_ENV)

    def saved(self):
        with open(os.path.join(self.state, "kiro-usage.json")) as f:
            return json.load(f)

    def lines(self, path):
        try:
            with open(path) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def calls(self):
        return self.lines(self.log)

    def test_runs_v2_usage_from_its_own_dir_without_the_api_key_and_saves_numbers_only(self):
        self.stub(USAGE % "2031-02-01")
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.calls(), ["chat --v2 --no-interactive /usage"])  # never the V3 engine, never a prompt
        self.assertEqual(self.lines(self.envlog), ["key=unset"])  # dropped like the kit's other kiro-cli children
        run_dir = os.path.realpath(os.path.join(self.state, "kiro-usage-run"))
        self.assertEqual(self.lines(self.cwd), [run_dir])  # a neutral cwd: no repo's AGENTS.md or .kiro
        got = self.saved()
        self.assertEqual((got["used"], got["plan"], got["percent"], got["state"]), (7000.5, 10000.0, 70.0, "ok"))
        text = json.dumps(got)
        for word in ("MADE-UP PLAN", "organization", "made-up-key"):
            self.assertNotIn(word, text)
        self.assertEqual(sorted(got), ["at", "checkedAt", "percent", "plan", "resetsAt", "state", "used"])

    def test_prunes_only_the_session_pair_its_own_run_left(self):
        os.makedirs(self.sessions)
        keep = {"old.json": json.dumps({"cwd": os.path.join(self.state, "kiro-usage-run")}), "old.jsonl": "",
                "mine.json": json.dumps({"cwd": "/somewhere/else"}), "mine.jsonl": ""}
        for n, body in keep.items():
            with open(os.path.join(self.sessions, n), "w") as f:
                f.write(body)
        self.stub(USAGE % "2031-02-01")
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(sorted(os.listdir(self.sessions)), sorted(keep))  # its own new pair gone, nothing else

    def test_a_session_with_turns_is_never_pruned(self):
        self.stub(USAGE % "2031-02-01")
        with open(self.bin) as f:
            body = f.read().replace(': > "$d/$id.jsonl"', 'echo turn > "$d/$id.jsonl"')
        with open(self.bin, "w") as f:
            f.write(body)
        self.run_cli()
        self.assertEqual(len(os.listdir(self.sessions)), 2)

    def test_unparsable_or_failed_keeps_the_old_reading_and_never_retries(self):
        self.stub(USAGE % "2031-02-01")
        self.run_cli()
        for out, code in (("Sure! Here is your usage.", 0), ("service error", 3)):
            self.stub(out, code)
            p = self.run_cli()
            self.assertEqual(p.returncode, 1, p.stdout)
            self.assertIn("no reading", p.stderr)
            self.assertEqual(self.saved()["used"], 7000.5)
        self.assertEqual(len(self.calls()), 3)  # one run each: no fallback to another engine

    def test_a_failed_check_is_recorded_with_a_fixed_reason_and_the_old_reading(self):  # issue #911
        self.stub(USAGE % "2031-02-01")
        self.run_cli()
        first = self.saved()
        cases = (("Sure! Here is your usage.", 0, "no credits line", ()),
                 ("service error at made-up-host", 3, "exit", ("exitCode", 3)))
        for i, (out, code, why, extra) in enumerate(cases, 1):
            self.stub(out, code)
            p = self.run_cli(now=NOW + 900 * i)
            self.assertEqual(p.returncode, 1, p.stdout)  # still a failure: the schedule tells ROUTE after three
            got = self.saved()
            self.assertEqual((got["state"], got["why"], got["used"], got["at"]), ("failed", why, 7000.5, first["at"]))
            self.assertEqual(ku()._epoch(got["checkedAt"]), NOW + 900 * i)
            if extra:
                self.assertEqual(got[extra[0]], extra[1])
            for word in ("Sure", "service error", "made-up-host"):
                self.assertNotIn(word, json.dumps(got))  # fixed words only, never kiro-cli's text

    def test_a_check_that_times_out_is_recorded(self):  # issue #911
        self.stub(USAGE % "2031-02-01")
        with open(self.bin) as f:
            body = f.read().replace("cat <<'EOF'", "sleep 5\ncat <<'EOF'")
        with open(self.bin, "w") as f:
            f.write(body)
        p = self.run_cli("--timeout", "1")
        self.assertEqual(p.returncode, 1, p.stdout)
        got = self.saved()
        self.assertEqual((got["state"], got["why"]), ("failed", "timeout"))
        self.assertNotIn("used", got)

    def test_auto_off_is_recorded_so_view5_can_say_so(self):  # issue #911
        self.run_cli("off", "kiro-usage", cmd=("auto",))
        self.stub(USAGE % "2031-02-01")
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.saved()["state"], "off")

    def test_no_login_is_a_recorded_state_not_a_failure(self):
        self.stub(USAGE % "2031-02-01")
        self.run_cli()
        first = self.saved()
        self.stub("Not logged in. Set the KIRO_API_KEY environment variable or run `kiro-cli login` first.", 1)
        p = self.run_cli(now=NOW + 900)
        self.assertEqual(p.returncode, 0, p.stderr)  # the schedule's three-failures rule never pages ROUTE for it
        self.assertIn("no login", p.stdout)
        got = self.saved()
        self.assertEqual((got["state"], got["used"], got["at"]), ("no login", 7000.5, first["at"]))
        self.assertNotEqual(got["checkedAt"], first["checkedAt"])

    def test_no_kiro_cli_is_a_recorded_state_not_a_failure(self):
        p = self.run_cli(kiro_bin=os.path.join(self.dir, "bin", "missing-kiro-cli"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.saved()["state"], "no kiro")
        self.assertNotIn("used", self.saved())

    def test_if_older_skips_a_fresh_reading(self):
        self.stub(USAGE % "2031-02-01")
        self.run_cli()
        p = self.run_cli("--if-older", "840", now=NOW + 60)
        self.assertIn("skipped", p.stdout)
        self.assertEqual(len(self.calls()), 1)
        self.run_cli("--if-older", "840", now=NOW + 900)
        self.assertEqual(len(self.calls()), 2)

    def test_no_kiro_user_runs_nothing(self):
        self.roster({"c1": {"name": "c1", "cli": "claude", "status": "live", "session_id": "s2"}})
        self.stub(USAGE % "2031-02-01")
        p = self.run_cli()
        self.assertEqual(p.returncode, 0)
        self.assertIn("skipped: no Kiro lane or role", p.stdout)
        self.assertEqual(self.calls(), [])

    def test_a_kiro_role_alone_is_a_user(self):
        self.roster({})
        with open(os.path.join(self.dir, "roles.toml"), "w") as f:
            f.write('[cli]\nworker = "kiro"\n')
        self.stub(USAGE % "2031-02-01")
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(len(self.calls()), 1)

    def test_fleet_auto_off_kiro_usage_runs_nothing_and_force_runs_it(self):
        self.stub(USAGE % "2031-02-01")
        p = self.run_cli("off", "kiro-usage", cmd=("auto",))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("KIRO-USAGE auto: off", p.stdout)
        p = self.run_cli()
        self.assertEqual(p.returncode, 0)
        self.assertIn("skipped", p.stdout)
        self.assertIn("fleet auto on kiro-usage", p.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.run_cli("--force").returncode, 0)
        self.assertEqual(len(self.calls()), 1)
        self.run_cli("on", "kiro-usage", cmd=("auto",))
        self.run_cli()
        self.assertEqual(len(self.calls()), 2)

    def test_fleet_auto_all_still_means_the_desks(self):
        p = self.run_cli("off", "all", cmd=("auto",))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("KIRO-USAGE", p.stdout)
        self.stub(USAGE % "2031-02-01")
        self.run_cli()
        self.assertEqual(len(self.calls()), 1)

    def test_stdin(self):
        p = self.run_cli("--stdin", stdin="Credits (12 of 50 covered in plan), 24%")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.saved()["plan"], 50.0)
        self.assertEqual(self.calls(), [])


class KiroRow(tis.EveryCli):
    """View 5's kiro row with a saved reading, over test_info_usage_subs's every-CLI box."""

    def reading(self, resets, at=NOW - 300, state="ok"):
        r = ku().parse(USAGE % day(resets), at)
        r.update(state=state, checkedAt=tbp.iso(NOW - 60))
        self.save(r)

    def save(self, r):
        with open(os.path.join(self.state, "kiro-usage.json"), "w") as f:
            json.dump(r, f)

    def test_limit_left_and_reset_from_the_reading(self):
        self.reading(NOW + 10 * DAY)
        lines, _ = self.view5(width=160)
        row = self.sub(lines, "kiro")
        self.assertIn("10000 credits/month  used 7000.5 (70%), lanes 1.5 24h, 5.5 so far  left 2999.5 (30%)", row)
        self.assertIn("resets in ", row)
        self.assertIn("read 5m ago", row)
        self.assertNotIn("no reader", row)
        d = self.detail("sub:kiro")
        self.assertIn("kiro-cli /usage", d)
        self.assertIn("kiro-old-686", d)

    def test_kiro_reading_from_before_its_reset_is_stale_never_left(self):
        self.reading(NOW - DAY, at=NOW - 3 * DAY)
        lines, _ = self.view5(width=160)
        row = self.sub(lines, "kiro")
        self.assertIn("stale: 7000.5 (70%)", row)
        self.assertNotIn("left", row)

    def test_no_login_shows_in_the_row(self):
        self.save({"state": "no login", "checkedAt": tbp.iso(NOW - 60)})
        lines, _ = self.view5(width=160)
        row = self.sub(lines, "kiro")
        self.assertIn("no login", row)
        self.assertIn("used 1.5 credits 24h, 5.5 so far", row)
        self.assertIn("kiro-cli is not logged in", self.detail("sub:kiro"))

    def test_last_reading_stays_after_a_no_login_check(self):
        self.reading(NOW + 10 * DAY, state="no login")
        lines, _ = self.view5(width=160)
        self.assertIn("left 2999.5 (30%)", self.sub(lines, "kiro"))
        self.assertIn("last check: no login", self.detail("sub:kiro"))

    def test_no_reading_file_says_no_reading(self):  # issue #813: there is a reader now, so not #686's no reader
        lines, _ = self.view5()
        self.assertIn("no reading  used 1.5 credits 24h, 5.5 so far  left no reading", self.sub(lines, "kiro"))

    def test_a_reading_over_an_hour_old_is_marked_old(self):  # issue #813
        self.reading(NOW + 10 * DAY, at=NOW - 2 * 3600)
        lines, _ = self.view5(width=160)
        row = self.sub(lines, "kiro")
        self.assertIn("left 2999.5 (30%)", row)
        self.assertIn("read 2h00m ago (old)", row)
        self.reading(NOW + 10 * DAY, at=NOW - 1800)
        lines, _ = self.view5(width=160)
        self.assertNotIn("(old)", self.sub(lines, "kiro"))

    def test_a_reading_that_does_not_parse_says_no_reading_never_0(self):  # issue #813
        with open(os.path.join(self.state, "kiro-usage.json"), "w") as f:
            f.write("{not json")
        lines, _ = self.view5(width=160)
        row = self.sub(lines, "kiro")
        self.assertIn("no reading  used 1.5 credits 24h, 5.5 so far  left no reading", row)
        self.assertNotRegex(row, r"left 0\b|\b0 credits")
        self.save({"state": "no login", "checkedAt": tbp.iso(NOW - 60)})
        lines, _ = self.view5(width=160)
        self.assertIn("no login  used 1.5 credits 24h, 5.5 so far  left no login", self.sub(lines, "kiro"))

    def test_a_failed_check_is_named_in_the_row_and_detail(self):  # issue #911: was a bare "no reading"
        self.save({"state": "failed", "why": "exit", "exitCode": 3, "checkedAt": tbp.iso(NOW - 60)})
        lines, _ = self.view5(width=160)
        self.assertIn("check failed  used 1.5 credits 24h, 5.5 so far  left check failed", self.sub(lines, "kiro"))
        d = self.detail("sub:kiro")
        self.assertIn("last check: failed, kiro-cli /usage exited 3", d)
        self.assertIn("fleet burn kiro record --force", d)
        for why, text in (("timeout", "took longer than its time limit"),
                          ("no credits line", "printed no 'Credits (USED of PLAN covered in plan)' line")):
            self.save({"state": "failed", "why": why, "checkedAt": tbp.iso(NOW - 60)})
            self.view5(width=160)
            self.assertIn(text, self.detail("sub:kiro"))

    def test_a_failed_check_keeps_the_last_reading_and_says_so(self):  # issue #911
        self.reading(NOW + 10 * DAY, state="failed")
        lines, _ = self.view5(width=160)
        self.assertIn("left 2999.5 (30%)", self.sub(lines, "kiro"))
        self.assertIn("last check: failed", self.detail("sub:kiro"))

    def test_auto_off_is_named_in_the_row(self):  # issue #911
        self.save({"state": "off", "checkedAt": tbp.iso(NOW - 60)})
        lines, _ = self.view5(width=160)
        self.assertIn("job off", self.sub(lines, "kiro"))
        self.assertIn("fleet auto on kiro-usage", self.detail("sub:kiro"))

    def test_no_file_names_the_job_that_never_ran(self):  # issue #911
        self.view5(width=160)
        self.assertIn("the schedule's kiro-usage job has not run on this box (fleet schedule status)",
                      self.detail("sub:kiro"))
        os.makedirs(os.path.join(self.state, "schedule"), exist_ok=True)
        with open(os.path.join(self.state, "schedule", "kiro-usage.json"), "w") as f:
            json.dump({"result": "ok", "endedAt": NOW - 60, "fails": 0}, f)
        self.view5(width=160)
        self.assertIn("nothing saved yet", self.detail("sub:kiro"))

    # the inherited EveryCli tests already run in test_info_usage_subs.py
    test_one_row_per_cli_the_box_depends_on = test_no_reader_rows = None
    test_kiro_credits_also_from_a_parked_lane = test_no_color_and_no_money = None
    test_a_reading_from_before_the_reset_is_stale_never_left = None


class Schedule(unittest.TestCase):
    def test_kiro_usage_job(self):
        import fleet_schedule as s
        self.assertEqual(s.JOBS["kiro-usage"], ("burn", "kiro", "record", "--if-older", "840"))
        old = os.environ.pop("FLEET_SCHEDULE_SCALE", None)
        try:
            self.assertEqual(s.interval("kiro-usage"), 900)
            self.assertEqual(s.limit("kiro-usage"), 120)
        finally:
            if old is not None:
                os.environ["FLEET_SCHEDULE_SCALE"] = old


if __name__ == "__main__":
    unittest.main()
