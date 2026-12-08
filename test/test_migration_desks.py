#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0, on a real scratch fleet (private tmux server, stub claude, a copy of the kit
at 1.0.0) and through core's own journal, each run in its own process so it can be killed."""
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
from own_tmux import kill_own_tmux  # noqa: E402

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


def end_all(tmp):
    """End every process that names TMP, a test's own directory, and their children. A stub outlives its tmux server."""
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
    late = [command for _, command in processes().values() if f"{tmp}/" in command]
    if left() or late:
        raise AssertionError(f"still running from {tmp}: {left()} {late}")


class Case(unittest.TestCase):
    modules = "fleet_migration_save fleet_migration_desks:late_units"
    desks = "route,decide,watch,learn,listen,browse"
    claude = CLAUDE

    def setUp(self):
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
        if "TMUX_TMPDIR" in os.environ:
            self.env["TMUX_TMPDIR"] = os.environ["TMUX_TMPDIR"]  # else kill_own_tmux looks for the server somewhere else
        self.env.update(FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.tmp / "config"), FLEET_TMUX_SOCKET=self.sock,
                        FLEET_TMUX_SESSION="md", FLEET_BG_SESSION="md-restarts", FLEET_CLAUDE_HOME=str(self.tmp / "claude"),
                        FLEET_CLAUDE_BIN=str(stub), FLEET_SIDE_WATCH_SPAWN="0", FLEET_STOP_WAIT="0", FLEET_RESTART_SETTLE="1",
                        FLEET_MIGRATION_IDLE_WAIT="30", FLEET_MIGRATION_NO_PROOF="1",
                        FLEET_LIVE_GLOB=str(self.tmp / "live/*.jsonl"))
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


class CantComeBack(Case):
    """A desk that could not be resumed is not stopped: nothing has changed yet, and the message names the way out."""
    modules = "fleet_migration_save fleet_migration_desks fleet_migration_desks:late_units"
    desks = "route,watch"

    def test_refused_before_anything_changed(self):
        roster = self.state / "roster.json"
        for desk in ("WATCH", "ROUTE"):
            session, file = self.roster()[desk]["session_id"], self.session_file(desk)
            transcript = self.tmp / f"claude/projects/slug/{session}.jsonl"
            no_id = {**self.roster(), desk: {**self.roster()[desk], "session_id": None}}
            swapped = json.dumps({**json.loads(file.read_text()), "sessionId": "another-one"})
            for path, text, why in (
                    (roster, json.dumps(no_id), f"{desk} has no session id .*fleet stop {desk} and fleet desks up --only {desk}"),
                    (transcript, None, f"{desk}'s transcript {session}.jsonl is gone"),
                    (file, swapped, f"{desk} runs session another-one, .*{session}; .*fleet desks restart {desk}"),
                    (file, None, f"{desk} has no session file .*fleet desks restart {desk}")):
                with self.subTest(desk=desk, why=why):
                    good, panes = path.read_text(), self.panes()
                    path.unlink() if text is None else path.write_text(text)
                    self.refused(why, "dry_run")
                    self.refused(why)
                    self.assertEqual((self.panes(), self.get("desks-off.json")), (panes, {}))
                    path.write_text(good)
        self.ok()  # the control: the same desks with everything in place
        self.assertEqual((self.live("WATCH"), self.live("ROUTE")), (False, True))
        self.ok("rollback")
        self.assertTrue(self.live("WATCH"))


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
        code, out = self.fleet("reopen", "WATCH")
        self.assertEqual((code != 0, "WATCH was retired by the move to 1.0" in out, "desks on" in out), (True, True, False), out)

        self.damaged_off_file_refuses("rollback")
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

    def test_open_tabs_are_not_closed(self):
        self.fake_tabs()
        for desk in ("WATCH", "BROWSE"):
            (self.tmp / "tabs" / desk).write_text(f"{desk} has 2 open tabs")
        for mode in (("dry_run",), ()):
            self.refused("WATCH has 2 open tabs(?s:.)*BROWSE has 2 open tabs", *mode)
        self.assertEqual((self.get("desks-off.json"), [d for d in OLD if self.live(d)]), ({}, list(OLD)))
        for desk in ("WATCH", "BROWSE"):
            (self.tmp / "tabs" / desk).unlink()
        self.refused("WATCH has 1 open tab", hook=f'at("_idle WATCH", {self.tab("WATCH")})')  # after the first check
        self.assertEqual((self.get("desks-off.json"), self.live("WATCH")), ({}, True))
        (self.tmp / "tabs/WATCH").unlink()
        self.ok()
        self.assertEqual([d for d in OLD if self.live(d)], [])

    def test_turned_off_after_a_rollback_that_could_not_bring_it_back(self):
        before = self.sessions()
        self.ok()
        transcript = self.tmp / f"claude/projects/slug/{before['WATCH']}.jsonl"
        text = transcript.read_text()
        transcript.unlink()
        self.refused("WATCH did not come back", "rollback")
        transcript.write_text(text)
        code, out = self.fleet("desks", "off", "WATCH", "--why", "mine", "--no-compact")
        self.assertEqual(code, 0, out)
        self.ok("rollback")
        self.assertEqual(([d for d in OLD if self.live(d)], self.phase()), (["LEARN", "LISTEN", "BROWSE"], "rolled-back"))
        self.assertEqual({d: e["why"] for d, e in self.get("desks-off.json").items()}, {"WATCH": "mine"})

    def test_refusals_leave_the_desk_open(self):
        self.damaged_off_file_refuses("dry_run")
        self.damaged_off_file_refuses()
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
        late = {"desk": "WATCH", "id": "w1", "kind": "message", "source": "inbox/WATCH.jsonl#late-1", "what": "late work",
                "next": "do it", "to": "ROUTE"}
        self.save(late)
        (self.state / "browse/fg.lock").mkdir(parents=True)
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", self.tmp / "fleet_browse.py", "fg"])
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        (self.state / "browse/fg.lock/owner").write_text(f"w1 pid {job.pid} on here\n2026-12-08T00:00:00Z\n")
        (self.tmp / "live").mkdir()
        (self.tmp / "live/one.jsonl").write_text("{}\n")
        self.refused("a foreground browser job is running")
        self.refused("a call is live")
        self.assertTrue(all(map(self.live, OLD)))
        shutil.rmtree(self.tmp / "live")
        told = self.state / "inbox/LISTEN.jsonl"  # the call watcher may have announced that call by now
        self.save(late, *({"desk": "LISTEN", "id": f"l{n}", "kind": "message", "what": "a call", "next": "nothing", "to": "ROUTE",
                           "source": "inbox/LISTEN.jsonl#" + json.loads(ln)["id"]}
                          for n, ln in enumerate(told.read_text().splitlines() if told.exists() else ())))
        (self.state / "browse/fg.lock/owner").write_text(f"w1 pid {os.getpid()} on here\n2026-12-01T00:00:00Z\n")  # reused
        roster = self.state / "roster.json"
        good = roster.read_text()
        for damage, says in (("gone", "WATCH's row in .* is damaged"), ({"session_id": "x"}, "can't tell whether WATCH")):
            roster.write_text(json.dumps({**json.loads(good), "WATCH": damage}))
            self.refused(says)
            self.assertEqual((self.get("desks-off.json"), len(self.panes()) > 5), ({}, True))
        roster.write_text(good)
        self.refused("started in its pane", TMUX=f"/x/{self.sock},1,0", TMUX_PANE=self.roster()["BROWSE"]["pane"])
        self.ok()  # the control: the same fleet with nothing in the way, and the message saved
        self.assertEqual([d for d in OLD if self.live(d)], [])


class LateTurn(Case):
    """WATCH gets to work after the update has seen it idle."""
    desks = "route,decide,watch"

    def starts_at(self, place):
        job = (f"printf 'esc to interrupt\\n'; touch {self.tmp}/started; sleep 8; cp {self.state}/desks-off.json {self.tmp}/off; "
               f"touch {self.tmp}/finished; printf '\\033[2J\\033[H> '")
        return f"""
import time
seen = []
def turn():
    seen.append(1)
    if len(seen) != {2 if "_idle" in place else 1}: return
    Path({str(self.tmp / "cmd/WATCH")!r}).write_text({job + chr(10)!r})
    while not os.path.exists({str(self.tmp / "started")!r}): time.sleep(0.1)
    time.sleep(0.5)
at({place!r}, turn, after={"_idle" in place})"""

    def test_it_gets_to_its_end(self):
        for place in ("_idle WATCH", " park WATCH"):  # after the second idle read, and when the park command starts
            with self.subTest(place):
                self.ok(hook=self.starts_at(place))
                self.assertTrue((self.tmp / "finished").exists())
                self.assertNotIn("WATCH", json.loads((self.tmp / "off").read_text()))  # its messages were its own again
                self.assertEqual((self.live("WATCH"), self.roster()["WATCH"]["status"]), (False, "parked"))
                self.ok("rollback")
                (self.state / "inbox/WATCH.jsonl").unlink()  # the restart's own message, which the stub never reads
                for name in ("started", "finished", "off"):
                    (self.tmp / name).unlink()

    def test_refused_when_it_takes_too_long(self):
        self.refused("WATCH .*busy", hook=self.starts_at(" park WATCH"), FLEET_MIGRATION_IDLE_WAIT="2")
        self.assertEqual((self.live("WATCH"), self.get("desks-off.json")), (True, {}))
        self.assertFalse((self.state / "parking/WATCH").exists())

    def test_a_message_it_took_just_before_the_end_has_to_be_saved(self):
        row = {"id": "cut-1", "at": "2026-12-08T10:00:00Z", "from": "w1", "to": "WATCH", "text": "cut off", "via": "native"}
        inbox = self.state / "inbox/WATCH.jsonl"
        inbox.parent.mkdir(exist_ok=True)
        inbox.write_text(json.dumps({**row, "id": "before-1"}) + "\n")  # the control: read while the desk still worked
        took = f'at(" park WATCH", lambda: open({str(inbox)!r}, "a").write({json.dumps(row) + chr(10)!r}))'
        self.refused("inbox/WATCH.jsonl#cut-1", hook=took)
        self.assertFalse(self.live("WATCH"))
        self.refused("inbox/WATCH.jsonl#cut-1")  # also on the next try, when the desk is down
        self.save({"desk": "WATCH", "id": "w1", "kind": "message", "source": "inbox/WATCH.jsonl#cut-1", "what": "cut off",
                   "next": "do it", "to": "ROUTE"})
        self.ok()


class KilledInThePark(Case):
    """The update is killed and the park it started goes on. The next command comes at once and must wait for that park."""
    desks = "route,decide,watch"
    claude = CLAUDE.replace("n=; s=; prev=\n", "trap '' INT\nn=; s=; prev=\n")  # so the park takes its whole FLEET_PARK_WAIT

    def killed(self):
        self.before = self.sessions()
        code, out = self.run_it(FLEET_PARK_WAIT="12", hook="""
import threading, time
def kill():
    while not os.path.exists(os.environ["FLEET_STATE"] + "/parking/WATCH"): time.sleep(0.05)
    time.sleep(1)
    os.kill(os.getpid(), 9)
at("WATCH --no-compact", lambda: threading.Thread(target=kill).start())""")
        self.assertEqual(code, -9, out)
        pid = int((self.state / "parking/WATCH").read_text().split()[0])
        self.assertIn("fleet-lifecycle", processes()[pid][1])
        self.assertTrue(self.live("WATCH"))

    def test_run_again_at_once(self):
        self.killed()
        self.ok()
        self.assertEqual((self.live("WATCH"), self.roster()["WATCH"]["status"], self.phase()), (False, "parked", "complete"))
        self.ok("rollback")
        self.assertEqual((self.live("WATCH"), self.sessions(), self.get("desks-off.json")), (True, self.before, {}))

    def test_rolled_back_at_once(self):
        self.killed()
        self.ok("rollback")
        time.sleep(15)  # longer than the park that was left running would need
        self.assertEqual((self.live("WATCH"), self.sessions(), self.get("desks-off.json")), (True, self.before, {}))

    def test_gives_up_after_its_limit(self):
        self.killed()
        self.refused("another fleet command is still closing, starting or moving WATCH", "rollback",
                     FLEET_MIGRATION_LANE_WAIT="1")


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
        self.assertEqual(sorted(starts[4:]), ["AUTH", "DECIDE", "INBOX", "ROUTE"])  # each once, and OUTBOX not again

    def test_open_tabs_are_not_closed(self):
        self.fake_tabs()
        before, panes = self.sessions(), self.panes_of()
        for desk in ("DECIDE", "ROUTE"):
            (self.tmp / "tabs" / desk).write_text(f"{desk} has 2 open tabs")
        self.refused("DECIDE has 2 open tabs(?s:.)*ROUTE has 2 open tabs")
        self.assertEqual(self.panes_of(), panes)
        for desk in ("DECIDE", "ROUTE"):
            (self.tmp / "tabs" / desk).unlink()
        for text, says in (("DECIDE has 1 open tab", "DECIDE has 1 open tab"), ("broken", "can't tell whether DECIDE has open")):
            self.refused("DECIDE was not restarted: .*" + says, hook=f'at("desks restart DECIDE", {self.tab("DECIDE", text)})')
            self.assertEqual(self.panes_of(), panes)
            (self.tmp / "tabs/DECIDE").unlink()
        # ROUTE's restart is queued, and the tab is there by the time it would be stopped
        code, out = self.in_route(hook=f'at("desks restart ROUTE", {self.tab("ROUTE")})')
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        inbox = self.state / "inbox/ROUTE.jsonl"
        self.until(lambda: "restart of ROUTE FAILED: ROUTE has 1 open tab" in inbox.read_text(), 60)
        self.assertEqual((self.panes_of()["ROUTE"], self.live("ROUTE"), self.sessions()), (panes["ROUTE"], True, before))
        self.assertNotEqual(self.panes_of()["DECIDE"], panes["DECIDE"])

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

    def test_the_rollback_brings_back_a_kept_desk_that_is_down(self):
        before = self.sessions()
        stop = """
at("desks restart OUTBOX", lambda: (__import__("subprocess").run([kit + "/bin/fleet", "stop", "OUTBOX"], check=True), die()))"""
        self.assertEqual(self.run_it(hook=stop)[0], 9)  # OUTBOX stopped and not started again; AUTH and ROUTE not touched yet
        code, out = self.fleet("desks", "off", "DECIDE", "--yes", "--why", "mine", "--no-compact")
        self.assertEqual((code, self.live("OUTBOX")), (0, False), out)
        panes = self.panes_of()
        self.damaged_off_file_refuses("rollback")
        transcript = self.tmp / f"claude/projects/slug/{before['OUTBOX']}.jsonl"
        text = transcript.read_text()
        transcript.unlink()
        self.refused("OUTBOX is down and did not come back: .*fleet desks up --only OUTBOX", "rollback")
        self.assertEqual((self.phase(), self.live("OUTBOX")), ("rolling-back", False))
        transcript.write_text(text)
        self.assertEqual(self.run_it("rollback", hook='at("desks restart OUTBOX", die, after=True)')[0], 9)
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions()), ("rolled-back", before))
        self.assertEqual([self.live(d) for d in ("ROUTE", "DECIDE", "OUTBOX", "AUTH")], [True, False, True, True])
        self.assertEqual([self.panes_of()[d] for d in ("ROUTE", "AUTH")], [panes[d] for d in ("ROUTE", "AUTH")])
        starts = [ln.split()[0] for ln in (self.tmp / "starts").read_text().splitlines()]
        self.assertEqual(sorted(starts[4:]), ["DECIDE", "OUTBOX"])  # DECIDE by the update, OUTBOX once by the rollback

    def test_the_rollback_waits_for_a_restart_that_a_killed_update_left_running(self):
        before, panes = self.sessions(), self.panes_of()
        self.status("DECIDE", "busy")  # the restart waits, and so it outlives the update
        pid = self.state / "locks/desk-restart-DECIDE/pid"
        left = f"""
import threading, time
def stop():
    while not Path({str(pid)!r}).exists(): time.sleep(0.1)
    die()
at("desks restart DECIDE", lambda: threading.Thread(target=stop).start())"""
        self.assertEqual(self.run_it(hook=left)[0], 9)
        self.assertEqual((pid.exists(), self.panes_of()), (True, panes))
        self.refused("a restart of DECIDE is still running", "rollback", FLEET_MIGRATION_LANE_WAIT="2")
        self.status("DECIDE", "idle")
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions(), self.live("DECIDE"), pid.exists()), ("rolled-back", before, True, False))
        self.assertNotEqual(self.panes_of()["DECIDE"], panes["DECIDE"])

    def test_the_rollback_brings_back_the_desk_that_restarts_last(self):
        before = self.sessions()
        self.ok()
        self.assertEqual(self.fleet("stop", "ROUTE")[0], 0)
        self.assertFalse(self.live("ROUTE"))
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions(), self.live("ROUTE")), ("rolled-back", before, True))


class Inbox(Case):
    modules = "fleet_migration_save fleet_migration_desks:late_units fleet_migration_readback"
    desks = "route,decide,watch"

    def setUp(self):
        super().setUp()
        self.save({"desk": "WATCH", "id": "w1", "kind": "task", "source": "session", "what": "a feed", "next": "read it",
                   "to": "INBOX"})

    def told(self, desk):
        path = self.state / f"inbox/{desk}.jsonl"
        rows = map(json.loads, path.read_text().splitlines()) if path.exists() else ()
        return [row["id"] for row in rows if row["id"].startswith("saved-work-")]

    def inbox_starts(self):
        return [ln for ln in (self.tmp / "starts").read_text().splitlines() if ln.startswith("INBOX ")]

    def roles(self, text):
        Path(self.env.get("FLEET_ROLES_FILE") or self.tmp / "config/roles.toml").write_text(text)

    def test_started_once_and_told_once_and_gone_after_the_rollback(self):
        polled, accepted = self.tmp / "polled", self.state / "inbox-poll/accepted.json"
        (self.tmp / "config/inbox.toml").write_text(f'[sources.mail]\ncmd = ["/usr/bin/touch", "{polled}"]\nkind = "mail"\n')
        config = self.config()
        self.ok("dry_run")
        self.assertEqual(self.inbox_starts(), [])
        self.assertEqual(self.run_it(hook='at("desks up --only INBOX", die, after=True)')[0], 9)
        self.assertEqual((self.live("INBOX"), self.told("INBOX")), (True, []))
        self.ok()
        self.assertEqual((self.phase(), self.live("INBOX"), self.schedule_runs()), ("complete", True, True))
        self.assertEqual((len(self.inbox_starts()), len(self.told("INBOX")), self.told("DECIDE")), (1, 1, []))
        # no source turned on, accepted or read, and no draft
        self.assertEqual((self.config(), accepted.exists(), polled.exists()), (config, False, False))
        self.assertFalse((self.state / "outbox/ledger.json").exists())
        # work that begins after the rollback's first check
        self.refused("INBOX has open work, then run the rollback again", "rollback", hook="""
import fleet_migration_desks as desks
at("_idle INBOX", lambda: setattr(desks, "running_work", lambda *_: "INBOX has open work"))""")
        self.assertTrue(self.live("INBOX"))
        self.ok("rollback")
        self.assertEqual((sorted(self.roster()), len(self.told("INBOX"))), (["DECIDE", "ROUTE", "WATCH"], 1))
        self.assertEqual((len(self.panes()), self.live("WATCH"), self.schedule_runs()), (3 + self.status_panes(), True, False))
        out = self.fleet("inbox", "poll")  # the control: a poll leaves both marks
        self.assertEqual((accepted.exists(), polled.exists()), (True, True), out)

    def config(self):
        return {str(p): p.read_bytes() for p in (self.tmp / "config").rglob("*") if p.is_file()}

    def status_panes(self):
        return self.sh("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{@fleet-watch-status}")[1].split().count("1")

    def test_not_started_when_left_out(self):
        self.roles('[cli]\ndesks = "codex"\n')
        self.refused("desk INBOX runs on codex", "dry_run")
        self.roles('desks = ["ROUTE", "DECIDE"]\n')
        self.ok()
        self.assertEqual((self.inbox_starts(), "INBOX" in self.roster(), self.told("INBOX")), ([], False, []))
        self.assertEqual(len(self.told("DECIDE")), 1)

    def test_not_started_when_turned_off(self):
        self.roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        (self.state / "desks-off.json").write_text('{"INBOX": {"since": "2026-12-01T00:00:00Z", "by": "human"}}')
        self.ok()
        self.assertEqual((self.inbox_starts(), self.told("INBOX"), self.phase()), ([], [], "complete"))
        self.assertEqual(len(self.told("DECIDE")), 1)

    def at_the_pane(self, then):
        """The environment with a tmux that does THEN right after it opened INBOX's pane, before the roster row is written."""
        shim = self.tmp / "shim/tmux"
        shim.parent.mkdir(exist_ok=True)
        shim.write_text(f"""#!/bin/bash
{shlex.quote(shutil.which("tmux", path=self.env["PATH"]))} "$@"; rc=$?
case " $* " in *" new-window "*launch/INBOX.sh*|*" split-window "*launch/INBOX.sh*) {then} ;; esac
exit $rc
""")
        shim.chmod(0o755)
        return {"PATH": f"{shim.parent}:{self.env['PATH']}"}

    def killed_launch(self):
        return self.at_the_pane("kill -9 -- \"-$(ps -o pgid= -p $$ | tr -d ' ')\"")

    def inbox_panes(self):
        out = self.sh("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_id} #{pane_start_command}")[1]
        return [ln.split()[0] for ln in out.splitlines() if "launch/INBOX.sh" in ln]

    def one_inbox(self):
        self.assertEqual((self.phase(), self.inbox_panes()), ("complete", [self.roster().get("INBOX", {}).get("pane")]))
        self.assertEqual((len(self.told("INBOX")), self.told("DECIDE")), (1, []))

    def test_launch_killed_between_the_pane_and_its_row(self):
        self.refused("INBOX did not start", **self.killed_launch())
        first = self.inbox_panes()
        self.assertEqual((len(first), "INBOX" in self.roster(), self.told("INBOX")), (1, False, []))
        # killed again, after that pane got a row and before it was closed
        self.assertEqual(self.run_it(hook='at("stop INBOX", die)')[0], 9)
        self.assertEqual((self.inbox_panes(), self.live("INBOX")), (first, True))
        self.ok()
        self.one_inbox()
        self.assertNotEqual(self.inbox_panes(), first)
        self.assertTrue(self.roster()["INBOX"]["session_id"])

    def test_rollback_after_a_launch_killed_before_the_row(self):
        self.refused("INBOX did not start", **self.killed_launch())
        self.assertEqual(len(self.inbox_panes()), 1)
        self.refused("INBOX was started with FLEET_TMUX_SOCKET=", "rollback", FLEET_TMUX_SOCKET=self.sock + "-other")
        self.assertEqual(len(self.inbox_panes()), 1)
        self.ok("rollback")
        self.assertEqual((self.inbox_panes(), sorted(self.roster())), ([], ["DECIDE", "ROUTE", "WATCH"]))

    def test_update_killed_while_the_launch_goes_on(self):
        pid = self.tmp / "update.pid"
        code, _ = self.run_it(hook=f"Path({str(pid)!r}).write_text(str(os.getpid()))",
                              **self.at_the_pane(f"kill -9 $(cat {pid}); sleep 8"))
        self.assertEqual((code, len(self.inbox_panes()), "INBOX" in self.roster()), (-9, 1, False))
        self.ok()
        self.one_inbox()
        self.assertEqual(len(self.inbox_starts()), 1)

    def test_rollback_waits_for_a_start_that_a_killed_update_left(self):
        """`fleet desks up` goes on and hasn't come to the launch yet, so nothing holds INBOX's own lock."""
        pid, armed = self.tmp / "update.pid", self.tmp / "armed"
        env = self.at_the_pane(":")
        shim = self.tmp / "shim/tmux"
        shim.write_text(shim.read_text().replace("#!/bin/bash\n", f"""#!/bin/bash
if [ -L {self.state}/locks/desks-layout ] && rm {armed} 2>/dev/null; then kill -9 $(cat {pid}); sleep 8; fi
""", 1))
        code, _ = self.run_it(hook=f"""
Path({str(pid)!r}).write_text(str(os.getpid()))
at("desks up --only INBOX", Path({str(armed)!r}).touch)""", **env)
        self.assertEqual((code, self.inbox_panes(), "INBOX" in self.roster()), (-9, [], False))
        self.ok("rollback")
        end = time.time() + 60  # without the wait, INBOX starts after the rollback
        while os.path.lexists(self.state / "locks/desks-layout") and time.time() < end:
            time.sleep(0.5)
        self.assertEqual((self.inbox_panes(), sorted(self.roster())), ([], ["DECIDE", "ROUTE", "WATCH"]))

    def test_a_stopped_one_comes_back_and_the_rollback_restores_its_row(self):
        for command in (("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", "inbox"), ("stop", "INBOX")):
            code, out = self.fleet(*command)
            self.assertEqual(code, 0, out)
        before = self.roster()["INBOX"]  # without a transcript: the update starts a new session
        self.ok()
        self.one_inbox()
        self.assertNotEqual(self.roster()["INBOX"]["session_id"], before["session_id"])
        self.ok("rollback")
        self.assertEqual((self.inbox_panes(), self.roster()["INBOX"]), ([], before))

    def test_one_that_already_runs_stays(self):
        code, out = self.fleet("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", "inbox")
        self.assertEqual(code, 0, out)
        self.transcripts()
        session, path = self.roster()["INBOX"]["session_id"], self.state / "roster.json"
        whole = path.read_text()
        path.write_text(json.dumps({name: row for name, row in json.loads(whole).items() if name != "INBOX"}))
        self.refused("INBOX runs in pane %", "dry_run")  # not the update's: it is named, not closed
        path.write_text(whole)
        for mode in ((), ("rollback",)):
            self.ok(*mode)
            self.assertEqual((self.roster()["INBOX"]["session_id"], self.live("INBOX")), (session, True))
            self.assertEqual((len(self.inbox_starts()), len(self.told("INBOX"))), (2, 1))  # the second is its restart


if __name__ == "__main__":
    unittest.main(verbosity=2)
