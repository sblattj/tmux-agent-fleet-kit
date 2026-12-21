"""Window layouts on tmux 3.8 (issue #1032).

tmux 3.8 prints #{window_layout} as JSON, with the active pane and the last-pane order in it. Older tmux prints
`csum,WxH,x,y{...}`, which 3.8 still takes. Two things must hold on both: a layout pass with nothing changed sends no
select-layout, and putting a saved layout back leaves the active pane where it was just before.

Real tmux on a private socket, the first `tmux` on PATH. select-layout commands are counted by a hook in the server, so
one sent through `source-file` counts too.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_account_dialog as dialog  # noqa: E402
import fleet_desk_layout as layout  # noqa: E402
from fleet_tmux_layout import plain_layout  # noqa: E402
import fleet_wake_box as wake  # noqa: E402

_N = [0]


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
def setUpModule():
    """The log says which tmux the run used."""
    print(subprocess.run(["tmux", "-V"], stdout=subprocess.PIPE, universal_newlines=True).stdout.strip(), flush=True)


# One window of three panes as tmux 3.8a and 3.6b each print it.
JSON_38 = ('{"V":2,"L":{"t":"h","w":170,"h":38,"x":0,"y":0,"c":[{"t":"v","w":85,"h":38,"x":0,"y":0,"c":['
           '{"t":"p","w":85,"h":19,"x":0,"y":0,"a":true,"i":0,"I":"%0"},'
           '{"t":"p","w":85,"h":18,"x":0,"y":20,"i":1,"I":"%2"}]},'
           '{"t":"p","w":84,"h":38,"x":86,"y":0,"i":2,"I":"%1"}]}}')
OLD_36 = "baed,170x38,0,0{85x38,0,0[85x19,0,0,0,85x18,0,20,2],84x38,86,0,1}"


class Convert(unittest.TestCase):
    """The converter, on any tmux."""

    def test_json_becomes_what_the_older_tmux_prints(self):
        self.assertEqual(plain_layout(JSON_38), OLD_36)

    def test_the_older_form_and_broken_json_pass_through(self):
        for text in (OLD_36, "", '{"V":2', '{"V":2}'):
            self.assertEqual(plain_layout(text), text)


class Layout(unittest.TestCase):
    def setUp(self):
        _N[0] += 1
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tmuxlay-*"), "fleetlay")
        self.sock = "fleetlay-%d-%d" % (os.getpid(), _N[0])
        self.tmp = tempfile.mkdtemp(prefix="tmuxlay-")
        env = {"FLEET_STATE": self.tmp, "FLEET_TMUX_SOCKET": self.sock}
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.addCleanup(shutil.rmtree, self.tmp, True)
        guard_own_tmux(self.sock, None, [self.tmp])
        self.addCleanup(kill_own_tmux, self.sock)
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", "170",
                        "-y", "38", "sleep 600"], check=True)
        route = self.tm("display-message", "-p", "-t", "w", "#{pane_id}")
        decide = self.tm("split-window", "-h", "-d", "-P", "-F", "#{pane_id}", "-t", route, "sleep 600")
        auth = self.tm("split-window", "-v", "-d", "-P", "-F", "#{pane_id}", "-t", route, "sleep 600")
        self.desks = {"ROUTE": route, "DECIDE": decide, "AUTH": auth}
        self.tm("set-hook", "-g", "after-select-layout", "set-option -ga @layouts x")

    def tm(self, *args):
        return subprocess.run(["tmux", "-u", "-L", self.sock] + list(args), stdout=subprocess.PIPE,
                              universal_newlines=True, check=True).stdout.rstrip("\n")

    def sent(self):
        """select-layout commands the server has run."""
        return len(self.tm("show-options", "-gqv", "@layouts"))

    def active(self):
        return self.tm("display-message", "-p", "-t", "w", "#{pane_id}")

    def geometry(self):
        return self.tm("list-panes", "-t", "w", "-F", "#{pane_id} #{pane_left},#{pane_top} #{pane_width}x#{pane_height}")

    def choose(self, name):
        """The person goes to desk NAME's pane, by way of ROUTE's, so the last pane is ROUTE's."""
        self.tm("select-pane", "-t", self.desks["ROUTE"])
        self.tm("select-pane", "-t", self.desks[name])

    def test_second_pass_sends_no_layout(self):
        real, layout.live_desks = layout.live_desks, lambda: dict(self.desks)
        self.addCleanup(setattr, layout, "live_desks", real)
        self.tm("set-option", "-t", "w", layout.REQUEST + "auth", "1")
        self.assertTrue(layout.reconcile("w", "refresh", None))
        self.assertEqual(self.sent(), 1, "control: the first pass sets the layout once")
        self.choose("DECIDE")
        before = self.geometry(), self.active()
        self.assertTrue(layout.reconcile("w", "refresh", None))
        self.assertEqual(self.sent(), 1, "a pass with nothing changed set the layout again")
        self.assertEqual((self.geometry(), self.active()), before)
        self.tm("resize-pane", "-t", self.desks["AUTH"], "-y", "5")
        self.assertTrue(layout.reconcile("w", "refresh", None))
        self.assertEqual((self.sent(), self.geometry(), self.active()), (2,) + before, "a moved border is put right")

    def test_legacy_restore_sends_no_layout_the_second_time(self):
        layout.restore_deska("w", self.desks)
        self.assertEqual(self.sent(), 1, "control: the first restore sets the layout once")
        layout.restore_deska("w", self.desks)
        self.assertEqual(self.sent(), 1, "a restore with nothing changed set the layout again")

    def grown(self, grow):
        """The layout restored after GROW: its geometry is back, and the panes picked meanwhile stay picked."""
        self.tm("select-pane", "-t", self.desks["AUTH"])
        before = self.geometry()
        grow()
        self.assertEqual(self.geometry(), before, "the old layout is back")
        self.assertEqual(self.active(), self.desks["DECIDE"], "the restore moved the focus")
        self.tm("last-pane", "-t", "w")
        self.assertEqual(self.active(), self.desks["ROUTE"], "the restore changed which pane was last")

    def test_wake_box_put_back_keeps_the_focus(self):
        argv = ["tmux", "-u", "-L", self.sock]

        def grow():
            was = wake._look(argv, self.desks["AUTH"])
            self.tm("resize-pane", "-t", self.desks["AUTH"], "-y", "30")
            self.choose("DECIDE")
            self.assertTrue(wake.put_back(argv, self.desks["AUTH"], was), "put back exactly")
        self.grown(grow)

    def test_wake_box_put_back_is_exact_after_a_pane_change_alone(self):
        argv = ["tmux", "-u", "-L", self.sock]
        was = wake._look(argv, self.desks["AUTH"])
        self.choose("DECIDE")
        self.assertTrue(wake.put_back(argv, self.desks["AUTH"], was))
        self.assertEqual((self.sent(), self.active()), (0, self.desks["DECIDE"]))

    def test_account_dialog_room_keeps_the_focus(self):
        def grow():
            with dialog._room(self.desks["AUTH"]):
                self.assertGreaterEqual(int(self.tm("display-message", "-p", "-t", self.desks["AUTH"],
                                                    "#{pane_height}")), 30, "control: the pane was grown")
                self.choose("DECIDE")
        self.grown(grow)


if __name__ == "__main__":
    unittest.main()
