#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0, on a real scratch fleet (private tmux server, stub claude, a copy of the kit
at 1.0.0) and through core's own journal, each run in its own process so it can be killed."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402

OLD = ("WATCH", "LEARN", "LISTEN", "BROWSE")

CLAUDE = r'''#!/usr/bin/env bash
n=; prev=
for a in "$@"; do [ "$prev" = -n ] && n=$a; prev=$a; done
echo "$n $*" >> "@TMP@/starts"
sleep 601 &
printf '> '
while :; do
  f="@TMP@/cmd/$n"
  if [ -f "$f" ]; then mv "$f" "$f.run"; bash "$f.run"; fi
  if read -t 1 -r _; then printf '> '; fi  # a typed message is taken, like the real CLI does
done
'''

# HOOK is Python run before the migration: it can stop the process or change the fleet at a chosen command.
DRIVE = r'''
import os, sys
from pathlib import Path
from types import SimpleNamespace
kit = sys.argv[1]
sys.path.insert(0, kit + "/lib")
import fleet_update_migration as core
core.UNIT_MODULES = tuple(os.environ["MODULES"].split())
core.way_back = lambda *a, **k: []
def at(word, act, after=False):
    real = core.Ctx.run
    def run(self, argv, timeout):
        hit = word in " ".join(map(str, argv))
        if hit and not after: act()
        result = real(self, argv, timeout)
        if hit and after: act()
        return result
    core.Ctx.run = run
die = lambda: os._exit(9)
exec(os.environ.get("HOOK", ""))
mode = {m: m in sys.argv for m in ("check", "dry_run", "rollback")}
try:
    core.operate(core.Roots(), SimpleNamespace(source="v0.74.1", to="v1.0.0", install_root=Path(kit), **mode))
except core.Refusal as e:
    print("REFUSED", e)
    sys.exit(1)
'''


class Case(unittest.TestCase):
    modules = "fleet_migration_save fleet_migration_desks:late_units"
    desks = "route,decide,watch,learn,listen,browse"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fleet-mdesks-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.kit, self.state = self.tmp / "kit", self.tmp / "state"
        shutil.copytree(ROOT, self.kit, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "test", "docs", "__pycache__", "node_modules"))
        (self.kit / "VERSION").write_text("1.0.0\n")
        for name in ("state", "config", "work", "bin", "cmd", "claude/projects/slug", "claude/sessions"):
            (self.tmp / name).mkdir(parents=True)
        stub = self.tmp / "bin/claude"
        stub.write_text(CLAUDE.replace("@TMP@", str(self.tmp)))
        stub.chmod(0o755)
        self.sock = "mdesks-" + uuid.uuid4().hex[:8]
        self.env = no_host_tick({"PATH": os.environ["PATH"], "TMPDIR": str(self.tmp), "LC_ALL": "en_US.UTF-8"}, str(self.tmp))
        self.env.update(FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.tmp / "config"), FLEET_TMUX_SOCKET=self.sock,
                        FLEET_TMUX_SESSION="md", FLEET_BG_SESSION="md-restarts", FLEET_CLAUDE_HOME=str(self.tmp / "claude"),
                        FLEET_CLAUDE_BIN=str(stub), FLEET_SIDE_WATCH_SPAWN="0", FLEET_STOP_WAIT="0", FLEET_RESTART_SETTLE="1",
                        FLEET_MIGRATION_IDLE_WAIT="30", FLEET_MIGRATION_NO_PROOF="1", FLEET_LIVE_GLOB=str(self.tmp / "live/*.jsonl"))
        self.addCleanup(kill_own_tmux, self.sock)
        self.addCleanup(self.fleet, "schedule", "stop")
        if self.desks:
            code, out = self.fleet("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", self.desks)
            self.assertEqual(code, 0, out)
        for row in self.roster().values():
            (self.tmp / "claude/projects/slug" / (row["session_id"] + ".jsonl")).write_text(
                '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n')
        self.save()

    def sh(self, *argv, timeout=240, **env):
        done = subprocess.run(list(map(str, argv)), env={**self.env, **env}, stdin=subprocess.DEVNULL, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        return done.returncode, done.stdout

    def fleet(self, *argv, **env):
        return self.sh(self.kit / "bin/fleet", *argv, **env)

    def run_it(self, *mode, hook="", **env):
        return self.sh(sys.executable, "-B", "-c", DRIVE, self.kit, *mode, HOOK=hook, MODULES=self.modules, **env)

    def ok(self, *mode, **more):
        code, out = self.run_it(*mode, **more)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, text, *mode, **more):
        code, out = self.run_it(*mode, **more)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, "REFUSED (?s:.)*" + text)

    def get(self, name):
        path = self.state / name
        return json.loads(path.read_text()) if path.exists() else {}

    def roster(self):
        return self.get("roster.json")

    def save(self, *items):
        path = self.state / "migration-1.0/saved-work.json"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        desks = {desk: {"items": [i for i in items if i["desk"] == desk]} for desk in OLD}
        path.write_text(json.dumps({"schema": 1, "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                    "desks": desks, "settings": []}))
        path.chmod(0o600)

    def panes(self):
        out = self.sh("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_id}")[1]
        return out.split()

    def live(self, desk):
        return self.roster().get(desk, {}).get("pane") in self.panes()

    def status(self, desk, value):
        (self.tmp / "claude/sessions" / f"{desk}.json").write_text(
            json.dumps({"pid": 1, "sessionId": self.roster()[desk]["session_id"], "status": value}))

    def sessions(self):
        return {desk: row["session_id"] for desk, row in self.roster().items()}

    def schedule_runs(self):
        return json.loads(self.fleet("schedule", "status", "--json")[1])["running"]

    def phase(self):
        return self.get("migration-1.0/journal.json").get("phase")


class Close(Case):
    def test_close_and_back_with_a_desk_the_human_had_turned_off(self):
        code, out = self.fleet("desks", "off", "LEARN", "--why", "mine", "--no-compact")
        self.assertEqual(code, 0, out)
        before, off = self.sessions(), self.get("desks-off.json")
        self.assertEqual([d for d in OLD if self.live(d)], ["WATCH", "LISTEN", "BROWSE"])
        self.status("WATCH", "shell")  # a standing Monitor: idle, and it ends with the pane
        self.ok("dry_run")
        self.assertEqual((self.get("desks-off.json"), self.live("WATCH")), (off, True))

        self.ok()
        self.assertEqual([d for d in OLD if self.live(d)], [])
        self.assertTrue(self.live("ROUTE") and self.live("DECIDE") and self.schedule_runs())
        self.assertEqual(self.sessions(), before)
        marks = self.get("desks-off.json")
        self.assertEqual({d: (marks[d]["retired"], marks[d]["prior"]) for d in OLD},
                         {"WATCH": (True, None), "LEARN": (True, off["LEARN"]), "LISTEN": (True, None), "BROWSE": (True, None)})
        self.assertEqual(self.phase(), "complete")

        self.ok("rollback")
        self.assertEqual([d for d in OLD if self.live(d)], ["WATCH", "LISTEN", "BROWSE"])
        self.assertEqual((self.get("desks-off.json"), self.sessions(), self.schedule_runs()), (off, before, False))
        starts = [ln for ln in (self.tmp / "starts").read_text().splitlines() if ln.startswith("WATCH ")]
        self.assertIn("--resume " + before["WATCH"], starts[-1])
        self.assertEqual(self.roster()["WATCH"].get("status") or "live", "live")
        self.assertNotEqual(self.roster()["LEARN"].get("status"), "live")

    def test_killed_around_the_park(self):
        before = self.sessions()
        for hook in ('at(" park WATCH", die)', 'at(" park LEARN", die, after=True)'):
            self.assertEqual(self.run_it(hook=hook)[0], 9)
            self.assertEqual(self.phase(), "applying")
        self.ok()
        self.assertEqual(([d for d in OLD if self.live(d)], self.sessions(), self.phase()), ([], before, "complete"))
        self.assertEqual(self.run_it("rollback", hook='at("desks restart BROWSE", die, after=True)')[0], 9)
        self.ok("rollback")
        self.assertEqual(([d for d in OLD if self.live(d)], self.get("desks-off.json"), self.sessions()), (list(OLD), {}, before))

    def test_refusals_leave_the_desk_open(self):
        self.status("WATCH", "busy")
        self.refused("WATCH is still busy .*claude session status busy", FLEET_MIGRATION_IDLE_WAIT="2")
        self.assertEqual((self.live("WATCH"), self.get("desks-off.json")), (True, {}))
        self.status("WATCH", "idle")
        # a message that comes in after the first check, before the desk is closed
        row = {"id": "late-1", "ts": "2026-12-08T10:00:00Z", "from": "w1", "to": "WATCH", "text": "late work"}
        inbox = self.state / "inbox/WATCH.jsonl"
        inbox.parent.mkdir(exist_ok=True)
        late = f'at("_idle WATCH", lambda: Path({str(inbox)!r}).write_text({json.dumps(row) + chr(10)!r}))'
        self.refused("inbox/WATCH.jsonl#late-1", hook=late)
        self.assertEqual((self.live("WATCH"), self.get("desks-off.json")), (True, {}))
        self.save({"desk": "WATCH", "id": "w1", "kind": "message", "source": "inbox/WATCH.jsonl#late-1", "what": "late work",
                   "next": "do it", "to": "ROUTE"})
        (self.state / "browse/fg.lock").mkdir(parents=True)
        (self.state / "browse/fg.lock/owner").write_text(f"w1 pid {os.getpid()} on here\n2026-12-08T00:00:00Z\n")
        (self.tmp / "live").mkdir()
        (self.tmp / "live/one.jsonl").write_text("{}\n")
        self.refused("a foreground browser job is running")
        self.refused("a call is live")
        self.assertTrue(all(map(self.live, OLD)))
        shutil.rmtree(self.tmp / "live")
        shutil.rmtree(self.state / "browse/fg.lock")
        self.refused("started in its pane", TMUX=f"/x/{self.sock},1,0", TMUX_PANE=self.roster()["BROWSE"]["pane"])
        self.ok()  # the control: the same fleet with nothing in the way, and the message saved
        self.assertEqual([d for d in OLD if self.live(d)], [])


class Restart(Case):
    modules = "fleet_migration_save fleet_migration_desks fleet_migration_desks:late_units"
    desks = "route,decide,auth,outbox"

    def panes_of(self):
        return {desk: row["pane"] for desk, row in self.roster().items()}

    def in_route(self, hook=""):
        """Run the update in ROUTE's pane as a background command. Like bin/fleet-update it has a step of its own after it."""
        self.status("ROUTE", "shell")
        (self.tmp / "drive.py").write_text(DRIVE)
        script = self.tmp / "fleet-update"
        script.write_text(f"""export HOOK={shlex.quote(hook)} MODULES={shlex.quote(self.modules)}
{shlex.quote(sys.executable)} -B {self.tmp}/drive.py {self.kit} > {self.tmp}/out 2>&1; rc=$?
sleep 8; echo $rc > {self.tmp}/rc
""")
        (self.tmp / "rc").unlink() if (self.tmp / "rc").exists() else None
        (self.tmp / "cmd/ROUTE").write_text(f"bash {script} &\n")
        self.until(lambda: (self.tmp / "rc").exists(), 200)
        return int((self.tmp / "rc").read_text()), (self.tmp / "out").read_text()

    def until(self, test, seconds):
        end = time.time() + seconds
        while not test():
            self.assertLess(time.time(), end, (self.tmp / "out").read_text() if (self.tmp / "out").exists() else "no output")
            time.sleep(0.3)

    def back(self, before, panes):
        self.until(lambda: self.panes_of()["ROUTE"] != panes["ROUTE"] and self.live("ROUTE"), 60)
        self.assertEqual(self.sessions(), before)
        self.assertEqual([d for d in before if self.panes_of()[d] == panes[d] or not self.live(d)], [])

    def test_from_a_plain_shell_and_a_desk_turned_off_meanwhile(self):
        before, panes = self.sessions(), self.panes_of()
        off = """
off = lambda d: lambda: __import__("subprocess").run([kit + "/bin/fleet", "desks", "off", d, "--no-compact"], check=True)
at("desks restart DECIDE", off("OUTBOX"))
at("desks restart ROUTE", off("AUTH"))"""
        self.ok(hook=off)
        self.assertEqual((self.phase(), self.sessions()), ("complete", before))
        self.assertEqual([self.live(d) for d in ("ROUTE", "DECIDE", "OUTBOX", "AUTH")], [True, True, False, False])
        self.assertTrue(all(self.panes_of()[d] != panes[d] for d in ("ROUTE", "DECIDE")))
        starts = [ln.split()[0] for ln in (self.tmp / "starts").read_text().splitlines()]
        self.assertEqual(sorted(starts[4:]), ["AUTH", "DECIDE", "ROUTE"])  # each once, and OUTBOX not again

    def test_from_routes_own_pane(self):
        before, panes = self.sessions(), self.panes_of()
        code, out = self.in_route()
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        self.back(before, panes)

    def test_killed_in_a_plain_shell_and_run_again_in_route(self):
        before, panes = self.sessions(), self.panes_of()
        stop = """
at("desks restart AUTH", lambda: (__import__("subprocess").run([kit + "/bin/fleet", "stop", "AUTH"], check=True), die()))"""
        self.assertEqual(self.run_it(hook=stop)[0], 9)
        self.assertFalse(self.live("AUTH"))
        code, out = self.in_route()
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        self.back(before, panes)

    def test_killed_in_route_and_run_again_in_a_plain_shell(self):
        before, panes = self.sessions(), self.panes_of()
        self.assertEqual(self.in_route(hook='at("schedule start", die)')[0], 9)
        self.assertEqual(self.panes_of()["ROUTE"], panes["ROUTE"])
        self.ok()
        self.back(before, panes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
