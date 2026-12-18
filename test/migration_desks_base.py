"""Part of #505: the desks in the move to 1.0, on a real scratch fleet (private tmux server, stub claude, a copy of the kit
at 1.0.0) and through core's own journal, each run in its own process so it can be killed.

The shared part of test_migration_desks_queued.py and test_migration_v1.py (end_all); it has no tests of its own. The
other test_migration_desks*.py files covered only the move from 0.x and went with #645."""
import json
import os
from contextlib import suppress
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

OLD = ("WATCH", "LEARN", "LISTEN", "BROWSE")

CLAUDE = r'''#!/usr/bin/env bash
n=; s=; prev=
for a in "$@"; do case $prev in -n) n=$a ;; --session-id|--resume) s=$a ;; esac; prev=$a; done
echo "$n $*" >> "@TMP@/starts"
printf '{"pid":%s,"sessionId":"%s"}' $$ "$s" > "@TMP@/claude/sessions/$$.json"
sleep 601 &
printf '> '
# It ends without its directory, its test or its terminal, where read fails at once: after a killed run nobody else ends it.
fast=0
while [ -d "@TMP@" ] && kill -0 @TEST@ 2>/dev/null && [ $fast -lt 20 ]; do
  f="@TMP@/cmd/$n"
  if [ -f "$f" ]; then mv "$f" "$f.run"; bash "$f.run"; fi
  now=$SECONDS
  if read -t 1 -r _; then printf '> '; fast=0  # a typed message is taken, like the real CLI does
  elif [ "$now" = "$last" ]; then fast=$((fast + 1)); else fast=0; fi
  last=$now
done
kill $!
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
core.FIRST_MOVE = True  # this release refuses a first plan (#645); these tests reach the journal through one
core.way_back = lambda *a, **k: []
def at(word, act, after=False):
    real = core.Ctx.run
    def run(self, argv, timeout, **more):
        hit = word in " ".join(map(str, argv))
        if hit and not after: act()
        result = real(self, argv, timeout, **more)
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


def processes():
    out = subprocess.run(["ps", "-axwwo", "pid=,ppid=,command="], stdout=subprocess.PIPE, text=True, errors="replace",
                         check=True).stdout
    rows = [ln.split(None, 2) for ln in out.splitlines()]
    return {int(row[0]): (int(row[1]), row[2]) for row in rows if len(row) == 3}


def end_all(tmp, rounds=3):
    """End every process that names TMP, a test's own directory, and their children. A stub outlives its tmux server.

    A process ended mid-step can start one more child between the snapshot and the signal (a park left running starts
    `fleet_side.py stop-parent` on a loaded runner), so a round that finds new ones runs again, up to ROUNDS times; what
    still runs after the last round, or will not end, fails the test."""
    for _ in range(rounds):
        table = processes()
        ours = {pid for pid, (_, command) in table.items() if f"{tmp}/" in command}
        more = ours
        while more:
            more = {pid for pid, (up, _) in table.items() if up in ours} - ours
            ours = ours | more

        def left():
            now = processes()
            return [pid for pid in ours if pid in now and now[pid][1] == table[pid][1]]

        for number in (signal.SIGTERM, signal.SIGKILL):
            for pid in left():
                with suppress(ProcessLookupError):
                    os.kill(pid, number)
            end = time.time() + 5
            while left() and time.time() < end:
                time.sleep(0.2)
        if left():
            raise AssertionError(f"still running from {tmp}: {left()}")
        late = [command for _, command in processes().values() if f"{tmp}/" in command]
        if not late:
            return
    raise AssertionError(f"still running from {tmp} after {rounds} rounds: {late}")


class Case(unittest.TestCase):
    modules = "fleet_migration_desks:late_units"
    desks = "route,decide,watch,learn,listen,browse"
    claude = CLAUDE

    def setUp(self):
        reap_dead_owners("/tmp/fleet-mdesks-*", None)  # #913: what an earlier run killed with KILL left behind
        self.tmp = Path(tempfile.mkdtemp(prefix="fleet-mdesks-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(end_all, self.tmp)
        self.kit, self.state = self.tmp / "kit", self.tmp / "state"
        shutil.copytree(ROOT, self.kit, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "test", "docs", "__pycache__", "node_modules"))
        (self.kit / "VERSION").write_text("0.74.1\n")  # 1.0 starts none of the old desks
        for name in ("state", "config", "work", "bin", "cmd", "claude/projects/slug", "claude/sessions"):
            (self.tmp / name).mkdir(parents=True)
        stub = self.tmp / "bin/claude"
        stub.write_text(self.claude.replace("@TMP@", str(self.tmp)).replace("@TEST@", str(os.getpid())))
        stub.chmod(0o755)
        self.sock = "mdesks-" + uuid.uuid4().hex[:8]
        self.env = no_host_tick({"PATH": os.environ["PATH"], "TMPDIR": str(self.tmp), "LC_ALL": "en_US.UTF-8"}, str(self.tmp))
        if os.environ.get("TMPDIR"):
            # #640: the dir is under /tmp (short socket paths) and TMPDIR above is the test's own, so nothing the fleet
            # starts names the runner's TMPDIR. run_all.py's reap_tmp finds a killed run's server and stubs by this.
            self.env["FLEET_TEST_RUNNER_TMPDIR"] = os.environ["TMPDIR"]
        if "TMUX_TMPDIR" in os.environ:
            self.env["TMUX_TMPDIR"] = os.environ["TMUX_TMPDIR"]  # else kill_own_tmux looks for the server somewhere else
        self.env.update(FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.tmp / "config"), FLEET_TMUX_SOCKET=self.sock,
                        FLEET_TMUX_SESSION="md", FLEET_BG_SESSION="md-restarts", FLEET_CLAUDE_HOME=str(self.tmp / "claude"),
                        FLEET_CLAUDE_BIN=str(stub), FLEET_SIDE_WATCH_SPAWN="0", FLEET_STOP_WAIT="0", FLEET_RESTART_SETTLE="1",
                        FLEET_MIGRATION_IDLE_WAIT="30", FLEET_MIGRATION_NO_PROOF="1",
                        # issue #611: shorter idle-read gaps; IDLE_WAIT stays the busy limit
                        FLEET_DESKS_RESTART_POLL="0.3",
                        FLEET_LIVE_GLOB=str(self.tmp / "live/*.jsonl"))
        guard_own_tmux(self.sock, None, [str(self.tmp)])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        self.addCleanup(kill_own_tmux, self.sock)
        self.addCleanup(self.fleet, "schedule", "stop")
        if self.desks:
            code, out = self.fleet("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", self.desks)
            self.assertEqual(code, 0, out)
            self.assertEqual(sorted(self.roster()), sorted(self.desks.upper().split(",")))
        (self.kit / "VERSION").write_text("1.0.0\n")
        self.transcripts()
        self.save()

    def transcripts(self):
        for row in self.roster().values():
            (self.tmp / "claude/projects/slug" / (row["session_id"] + ".jsonl")).write_text(
                '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n')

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

    def files(self):
        """What the update could change. Not the locks, and not what the running desks and the schedule write themselves."""
        names = ("roster.json", "desks-off.json", "roles.toml", "watch.json")
        found = [p for p in self.state.rglob("*") if p.is_file() and (p.name in names or {"migration-1.0", "inbox", "launch"}
                                                                      & set(p.relative_to(self.state).parts))]
        return {str(p): p.read_bytes() for p in [*found, *(self.tmp / "config").rglob("*")] if p.is_file() and p.name != "lock"}

    def other(self):
        other = "mdesks-" + uuid.uuid4().hex[:8]
        guard_own_tmux(other, None, ())  # #913: a second server; tmp is guarded in setUp
        self.addCleanup(kill_own_tmux, other)
        return other

    def fake_tabs(self):
        """Open tabs as files: tabs/<DESK> has what fleet_desk_tabs.refusal says. The real one has its own test."""
        (self.tmp / "tabs").mkdir()
        (self.kit / "lib/fleet_desk_tabs.py").write_text(f"""
from pathlib import Path
def refusal(desk, pane_pid):
    int(pane_pid)
    path = Path({str(self.tmp / "tabs")!r}) / desk
    text = path.read_text() if path.exists() else None
    if text == "broken":
        raise RuntimeError
    return text
""")

    def tab(self, desk, text=None):
        """A hook's action: DESK opens a tab."""
        return f"lambda: Path({str(self.tmp / 'tabs' / desk)!r}).write_text({text or desk + ' has 1 open tab'!r})"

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

    def session_file(self, desk):
        """The file that DESK's stub wrote at its start."""
        session = self.roster()[desk]["session_id"]
        return [path for path in (self.tmp / "claude/sessions").glob("[0-9]*.json") if session in path.read_text()][-1]

    def sessions(self):
        """Without INBOX, which the update starts and the rollback removes: class Inbox."""
        return {desk: row["session_id"] for desk, row in self.roster().items() if desk != "INBOX"}

    def schedule_runs(self):
        return json.loads(self.fleet("schedule", "status", "--json")[1])["running"]

    def damaged_off_file_refuses(self, *mode):
        """A desks-off.json that can't be read: nothing is changed, and the file stays as it is. The schedule doesn't count: it
        ends by itself when it can't see which desks are retired."""
        path = self.state / "desks-off.json"
        good = path.read_bytes() if path.exists() else None
        path.write_text('{"WATCH": {"ret')
        now = lambda: (self.roster(), [d for d in self.roster() if self.live(d)], self.phase())
        before = now()
        self.refused("desks-off.json", *mode)
        self.assertEqual((path.read_text(), now()), ('{"WATCH": {"ret', before))
        path.unlink() if good is None else path.write_bytes(good)

    def phase(self):
        return self.get("migration-1.0/journal.json").get("phase")


class RestartCase(Case):
    modules = "fleet_migration_desks:late_units"
    desks = "route,decide,auth,outbox"

    def panes_of(self):
        return {desk: row["pane"] for desk, row in self.roster().items()}

    def in_route(self, hook=""):
        """Run the update in ROUTE's pane as a background command. Like bin/fleet-update it has a step of its own after it
        (relink, rules, plugin check). The queued restart waits for this script's process to end, not for a length of time."""
        self.status("ROUTE", "shell")
        (self.tmp / "drive.py").write_text(DRIVE)
        script = self.tmp / "fleet-update"
        script.write_text(f"""export HOOK={shlex.quote(hook)} MODULES={shlex.quote(self.modules)}
{shlex.quote(sys.executable)} -B {self.tmp}/drive.py {self.kit} > {self.tmp}/out 2>&1; rc=$?
sleep 1; echo $rc > {self.tmp}/rc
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
