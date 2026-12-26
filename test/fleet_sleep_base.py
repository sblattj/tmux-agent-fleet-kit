"""What the tests of fleet sleep and fleet wake (issue #1077) share: Sleep, a box of real panes on a private tmux server with
stub CLIs (stubs/compactor), the real bin/fleet as the entry point, a scratch LaunchAgents folder and a stand-in for
launchctl: no agent is ever loaded here. No test file of its own (issue #1122)."""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_idle_compact import Case, rows_of  # noqa: E402

KIT = os.path.dirname(HERE)
import fleet_pause as fp  # noqa: E402
import fleet_sleep as fs  # noqa: E402
import fleet_sleep_timer as timer  # noqa: E402

FLEET = os.path.join(KIT, "bin", "fleet")


class Sleep(Case):
    def setUp(self):
        super().setUp()
        self.setting("")  # nothing here depends on the idle compaction of roles.toml
        self.agents = os.path.join(self.box.root, "agents")
        os.environ.update(FLEET_SLEEP_POLL="0.2", FLEET_SLEEP_DESK_WAIT="2", FLEET_SLEEP_TIMER_POLL="0.2", FLEET_WAKE_RETRY="0",
                          FLEET_WAKE_WAIT="60", FLEET_LAUNCH_AGENTS_DIR=self.agents, FLEET_RESUME_WAVE_WAIT="0",
                          FLEET_RESUME_LOAD_WAIT="0")
        self.no_screen()
        self.addCleanup(self.stop_children)

    def no_screen(self):
        """A failed timed wake shows a notice: here two stand-ins write it down. Should they be left out, an osascript
        first on PATH takes the notice, not this Mac's screen, and fails the test."""
        self.shown, spy = os.path.join(self.box.root, "shown.log"), os.path.join(self.box.root, "spy")
        os.makedirs(spy)
        for name, log, path in (("FLEET_AUTH_TMUX", self.shown, os.path.join(self.box.root, "screen-tmux")),
                                ("FLEET_AUTH_OSASCRIPT", self.shown, os.path.join(self.box.root, "screen-osascript")),
                                (None, os.path.join(spy, "log"), os.path.join(spy, "osascript"))):
            with open(path, "w") as fh:
                fh.write("#!/bin/bash\ncase \"$*\" in *list-clients*) echo client0; exit;; esac\n"
                         "a=\"$*\"; echo \"%s ${a//$'\\n'/ }\" >> '%s'\n" % (os.path.basename(path), log))
            os.chmod(path, 0o755)
            if name:
                os.environ[name] = path
        os.environ["PATH"] = spy + os.pathsep + os.environ["PATH"]
        self.addCleanup(lambda: self.assertFalse(os.path.exists(os.path.join(spy, "log")), "a notice went past the stand-in"))

    def notices(self, kind="osascript"):
        try:
            with open(self.shown) as fh:
                return [ln for ln in fh.read().splitlines() if ln.startswith("screen-" + kind)]
        except OSError:
            return []

    def stop_children(self):
        """What a test left running must not outlive its state folder."""
        rec = self.record() or {}
        timer.stop_waker(rec.get("waker"))
        r = (self.pause() or {}).get("runner")
        timer.stop_waker(r)

    def fleet(self, *args, **env):
        p = subprocess.run([FLEET] + list(args), env=dict(os.environ, **env), capture_output=True, text=True, timeout=150)
        self.assertNotIn("Traceback", p.stdout + p.stderr)
        return p.returncode, p.stdout + p.stderr

    def doc(self, *rel):
        try:
            with open(os.path.join(self.box.state, *rel)) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def record(self):
        return self.doc("sleep", "record.json")

    def last(self):
        return self.doc("sleep", "last.json")

    def pause(self):
        return self.doc("pause.json")

    def log(self):
        with open(os.path.join(self.box.state, "log", "sleep.log")) as fh:
            return fh.read()

    def inbox(self, name):
        try:
            with open(os.path.join(self.box.state, "inbox", name + ".jsonl")) as fh:
                return [json.loads(ln) for ln in fh if ln.strip()]
        except OSError:
            return []

    def driven(self, change, *args, stdin=None, **env):
        """A fleet sleep or wake in a process of its own with one thing CHANGEd in it first. Returns the Popen."""
        code = ("import os, sys, time\nsys.path.insert(0, %r)\nimport fleet_sleep as fs, fleet_restart as fr, fleet_pause as fp\n"
                "import fleet_idle_compact as ic, fleet_mesh as mesh\n%s\nsys.exit(fs.main(sys.argv[1:]))" % (
                    os.path.join(KIT, "lib"), change))
        p = subprocess.Popen([sys.executable, "-c", code] + list(args), env=dict(os.environ, FLEET_SLEEP_BY="human", **env),
                             stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(p.stdout.close)
        return p

    def runs_now(self):
        """A sleep at work, for the parts that are called here in this process."""
        fp.begin(fs.WHY)
        fp.update(phase="sleeping", runner={"pid": os.getpid(), "start": fp.start_of(os.getpid())})

    def fact(self, name):
        return {x["name"]: x for x in fp._facts()}[name]

    def works(self, f):
        """This session does something new, as after a notice of its own."""
        with open(f, "a") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows_of("claude", time.time() + 1)))

    def row(self, name):
        return ((self.record() or {}).get("lanes") or {}).get(name, {})

    def pane(self, name):
        return self.box.roster()[name]["pane"]

    def screen(self, name):
        return self.box.tmux("capture-pane", "-p", "-t", self.pane(name))

    def sid(self, name):
        return self.box.roster()[name]["session_id"]
