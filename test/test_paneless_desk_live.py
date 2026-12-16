#!/usr/bin/env python3
"""A desk adopted by pid (a background job with no pane, `fleet desks adopt DECIDE --pid N`) counts as live (#836).

The job is the stub CLI of test_adopt_background_job.py (detached to init/launchd, no tmux above it), adopted by pid.
No tmux server is started and nothing is typed or killed outside the test's own stub processes.

Red before #836 (at the adopt --pid commit): every liveness reader read the row's empty pane as gone, so
  - fleet_pane_owner state printed "gone" for the live job,
  - fleet desks up --dry-run planned a second DECIDE and fleet desks --status called it gone,
  - fleet tick warned "DECIDE missing" and fleet cleanup listed it as a dead lane (--apply would park it),
  - fleet park and fleet stop took no account of it,
  - a peer_send to it reported a failed wake ("roster entry lacks pane") and offered no SendMessage route.
Green: all of those treat it as live while its pid runs, the same process (start time) and with no tmux above it, and
as gone once it dies or another process holds the pid. Park, stop and restart refuse it: the kit has no pane to close.

The --kill-orphans leg kills processes, so it runs only with TAFK_PANELESS_KILL_LEG=1 (the isolated VM).
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import FLEET, HERE  # noqa: E402
import test_adopt_background_job as abj  # noqa: E402
from test_adopt_background_job import MESH  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

PO = str(HERE.parent / "lib" / "fleet_pane_owner.py")
LIB = str(HERE.parent / "lib")


class PanelessDeskLive(abj.AdoptBackgroundJob):
    # the adopt flow itself is test_adopt_background_job.py's; here every test starts adopted
    test_background_job_is_adopted_by_pid_and_then_previews = None
    test_a_paneless_record_needs_the_marker = None

    def setUp(self):
        super().setUp()
        no_host_tick(self.env, str(self.root))  # the base did it too; these tests run fleet tick themselves (#383)
        rc, out = self.adopt("--pid", str(self.job))
        self.assertEqual(rc, 0, out)
        # ROUTE stays a plain parked desk so the desk checks have something else to report on
        self.roster({"ROUTE": dict(self.row("ROUTE"), status="parked")})

    def run_fleet(self, *args, who="human", **env):
        return self.as_who(who, *args, **env)

    def po_state(self):
        p = subprocess.run([sys.executable, PO, "state", "DECIDE", ""], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=60)
        return p.stdout.strip()

    def in_lib(self, code):
        p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n%s" % (LIB, code)],
                           env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        return p.stdout.strip()

    def alive(self):
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(self.job)], stdout=subprocess.PIPE, text=True).stdout
        return bool(st.strip()) and not st.strip().startswith("Z")

    def die(self):
        """End the job; its daemon never reaps it, so a zombie (ps stat Z) counts as ended."""
        self.kill(self.job)
        due = time.monotonic() + 20
        while self.alive():
            if time.monotonic() > due:
                self.fail("job %d did not exit" % self.job)
            time.sleep(0.05)

    # ---- liveness itself

    def test_pane_owner_state(self):
        out = self.po_state()
        print("verdict state of the live adopted job: %r" % out)
        self.assertEqual(out, "paneless")
        out = self.in_lib("import fleet_pane_owner as p, json; "
                          "print(sorted(p.alive_names(json.load(open(%r)), p.snapshot())))"
                          % str(self.state / "roster.json"))
        print("verdict alive_names: %s" % out)
        self.assertIn("DECIDE", out)
        # a start time that is not the adopted one: another process holds the pid now
        row = self.row()
        self.roster({"DECIDE": dict(row, adopted=dict(row["adopted"], start="Thu Jan  1 00:00:00 1970"))})
        out = self.po_state()
        print("verdict state after a start-time mismatch: %r" % out)
        self.assertEqual(out, "gone")
        # no paneless marker: not an adoption by pid
        self.roster({"DECIDE": dict(row, adopted=dict(row["adopted"], paneless=False))})
        out = self.po_state()
        print("verdict state with no paneless marker: %r" % out)
        self.assertEqual(out, "gone")
        self.roster({"DECIDE": row})
        self.die()
        out = self.po_state()
        print("verdict state after the job died: %r" % out)
        self.assertEqual(out, "gone")

    def test_tmux_above_is_gone(self):
        import fleet_pane_owner as po  # noqa: E402
        import fleet_desk_adopt as da  # noqa: E402
        row = self.row()
        table = {self.job: (4100, "claude"), 4100: (4000, "zsh"), 4000: (1, "tmux"), 1: (0, "init")}
        orig = da.proc_start
        try:
            da.proc_start = lambda pid: row["adopted"]["start"]
            got = po.paneless_state(row, table)
            print("verdict paneless_state with tmux above: %r" % got)
            self.assertEqual(got, po.GONE)
            got = po.paneless_state(row, {self.job: (1, "claude"), 1: (0, "init")})
            print("verdict paneless_state without tmux above (control): %r" % got)
            self.assertEqual(got, po.PANELESS)
        finally:
            da.proc_start = orig

    # ---- desks up, status, tick, cleanup

    def test_desks_up_starts_no_second_decide(self):
        rc, out = self.run_fleet("desks", "up", "--only", "DECIDE", "--dry-run")
        print("verdict desks up --only DECIDE --dry-run: rc=%d %r" % (rc, out))
        self.assertNotIn("would launch DECIDE", out)
        self.assertIn("no pane: pid %d" % self.job, out)
        rc, out = self.run_fleet("desks", "status")
        print("verdict desks status: rc=%d %r" % (rc, out))
        line = [ln for ln in out.splitlines() if "DECIDE" in ln]
        self.assertTrue(line and not any("gone" in ln or "missing" in ln for ln in line), out)

    def test_tick_keeps_it(self):
        rc, out = self.run_fleet("tick")
        print("verdict tick: rc=%d %r" % (rc, out))
        self.assertNotIn("DECIDE missing", out)
        self.assertNotRegex(out, r"park\S*\s+DECIDE")
        # control: once the job is gone the same desk is reported missing
        self.die()
        rc, out = self.run_fleet("tick")
        print("verdict tick after the job died (control): rc=%d %r" % (rc, out))
        self.assertIn("DECIDE missing", out)

    def test_cleanup_keeps_it(self):
        rc, dry = self.run_fleet("cleanup")
        print("verdict cleanup (dry run): rc=%d %r" % (rc, dry))
        rc, out = self.run_fleet("cleanup", "--apply")
        print("verdict cleanup --apply: rc=%d %r" % (rc, out))
        print("verdict DECIDE status after cleanup --apply: %s" % self.row()["status"])
        self.assertEqual(self.row()["status"], "live")
        self.assertNotIn("DEAD-LANE DECIDE", dry)
        self.assertNotIn("pid=%d " % self.job, dry + " ")

    @unittest.skipUnless(os.environ.get("TAFK_PANELESS_KILL_LEG") == "1", "kills processes: the isolated VM only")
    def test_kill_orphans_spares_it(self):
        rc, out = self.run_fleet("cleanup", "--apply", "--kill-orphans")
        print("verdict cleanup --apply --kill-orphans: rc=%d %r" % (rc, out))
        print("verdict job alive after kill-orphans: %s" % self.alive())
        self.assertTrue(self.alive())
        self.assertEqual(self.row()["status"], "live")

    # ---- park, stop, restart refuse

    def test_park_stop_restart_refuse(self):
        # park refuses every standing desk already; stop and restart refuse this one for having no pane
        for args, why in ((("park", "DECIDE"), "never parked"), (("stop", "DECIDE"), "runs with no pane"),
                          (("desks", "restart", "DECIDE"), "runs with no pane")):
            rc, out = self.run_fleet(*args)
            print("verdict %s: rc=%d %r" % (" ".join(args), rc, out))
            self.assertNotEqual(rc, 0, out)
            self.assertIn(why, out)
            self.assertEqual(self.row()["status"], "live")
        self.assertTrue(self.alive())

    # ---- the mesh

    def send_to_decide(self, sender="ROUTE", cli="claude"):
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "peer_send", "arguments": {"to": "DECIDE", "text": "paneless check"}}}]
        env = dict(self.env, FLEET_NAME=sender, FLEET_ROLE="route", FLEET_WAKE_SPAWN="0", FLEET_CLI=cli)
        if cli == "claude":
            env["CLAUDECODE"] = "1"
        else:
            env.pop("CLAUDECODE", None)
        p = subprocess.run([sys.executable, MESH, "serve"], input="".join(json.dumps(r) + "\n" for r in reqs),
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        res = [json.loads(ln) for ln in p.stdout.splitlines() if ln.startswith("{")][-1]["result"]
        return res["isError"], res["content"][0]["text"]

    def test_send_wakes_or_routes(self):
        err, text = self.send_to_decide()
        print("verdict peer_send to the adopted desk: isError=%s %r" % (err, text))
        self.assertFalse(err, text)
        self.assertNotIn("lacks pane", text)
        self.assertNotIn("FAILED", text)
        self.assertIn('SendMessage with to="DECIDE"', text)
        # a sender with no SendMessage (another CLI): no route, and the wake says the line waits in the inbox
        err, text2 = self.send_to_decide(cli="codex")
        print("verdict peer_send from a non-Claude sender: isError=%s %r" % (err, text2))
        self.assertFalse(err, text2)
        self.assertNotIn("lacks pane", text2)
        self.assertNotIn("FAILED", text2)
        rows = [json.loads(x) for x in (self.state / "inbox" / "DECIDE.jsonl").read_text().splitlines()]
        self.assertEqual(rows[-1]["text"], "paneless check")
        out = self.in_lib("import fleet_mesh as m, json; e = json.load(open(%r))['DECIDE']; "
                          "print(m.paneless_live(e), m.stopped(e))" % str(self.state / "roster.json"))
        print("verdict (live, stopped) while it runs: %r" % out)
        self.assertEqual(out, "True False")
        self.die()
        out = self.in_lib("import fleet_mesh as m, json; e = json.load(open(%r))['DECIDE']; "
                          "print(m.paneless_live(e), m.stopped(e))" % str(self.state / "roster.json"))
        print("verdict (live, stopped) after it died: %r" % out)
        self.assertEqual(out, "False True")


if __name__ == "__main__":
    unittest.main()
