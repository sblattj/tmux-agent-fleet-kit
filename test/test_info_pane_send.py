#!/usr/bin/env python3
"""Issue #683: the human approves an outbox draft from the info pane's view 3 with their own keys.

A real info pane (`fleet info-pane --watch 1`) runs in a pane of a private tmux server whose window names it in
@fleet-desk-burn-pane, as `fleet desks up` does. A person's terminal (test/info_pane_terminal.py) is a tmux client
attached through a pty the test owns, detached from the test's own ancestry: writing to it is the human typing. Every
other way of putting keys into the pane (send-keys, send-keys -K, paste-buffer, a lane's own attached client) and every
caller that isn't the pane must record nothing. The adapter is a fake script that writes a local file.

The control: the person's terminal types :send N at the card the pane shows, and the approval row is exactly what
DECIDE's send N records, plus frontend "info-pane"; then OUTBOX sends it once. Each refusal test types or injects into
the same pane and checks that approvals.jsonl did not grow.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from lane_env import without_lane  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

FLEET = os.environ.get("INFO_PANE_SEND_TEST_FLEET") or os.path.join(ROOT, "bin", "fleet")
SESSION = "ipsend"
CARD = re.compile(r"Send card: ([1-9][0-9]*(?:[b-z][0-9]*)?) (\S+) ([0-9a-f]+)")  # a label: 3, 3b (#950)
# an open card's detail line: on screen however far the card is scrolled (#708: a wrapped card can be taller than the
# pane, so its last line, Send card, can be below the fold)
CARD_OPEN = "esc closes the card"
ROW = re.compile(r"^([> ]) (\S+) +teams +room-", re.M)


def wait(fn, secs=20.0, step=0.1):
    """fn's first truthy value within secs, else None."""
    end = time.monotonic() + secs
    while True:
        got = fn()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


class InfoPaneSend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("no tmux")
        # under /tmp: a socket path over 104 bytes fails on macOS, and run_all's TMPDIR there is long
        reap_dead_owners("/tmp/ips.*", "ipsend")  # #913: what an earlier run killed with KILL left behind
        cls.T = T = os.path.realpath(tempfile.mkdtemp(prefix="ips.", dir="/tmp"))
        cls.sock = "ipsend-%d" % os.getpid()
        guard_own_tmux(cls.sock, T + "/tmx", [T])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        env = without_lane(os.environ, "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "CODEX_THREAD_ID",  # #720: one list
                           "CODEX_SESSION_ID", "FLEET_BIN", "NO_COLOR")
        env.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home",
                   FLEET_CLAUDE_HOME=T + "/claude", CODEX_HOME=T + "/codex", TMUX_TMPDIR=T + "/tmx",
                   FLEET_TMUX_SOCKET=cls.sock, FLEET_TMUX_SESSION=SESSION, FLEET_CDP_URL="http://127.0.0.1:1",
                   FLEET_SIDE_WATCH_SPAWN="0", FLEET_INFO_PANE_ACTIVE_SECS="5",
                   FLEET_INFO_PIECES_OFF="oneglance")  # #856: these drive the five views, so dev mode
        for d in ("state", "config", "home", "claude/projects", "codex", "tmx", "bin"):
            os.makedirs(os.path.join(T, d), exist_ok=True)
        cls.env = env
        cls.addClassCleanup(shutil.rmtree, T, True)
        with open(T + "/bin/fake-send", "w") as f:
            f.write("#!/usr/bin/env bash\nset -eu\nprintf '%%s\\n' \"$1\" >> %s/sent.log\n"
                    "echo '{\"sent\": true, \"mid\": \"mid-1\"}'\n" % T)
        os.chmod(T + "/bin/fake-send", 0o755)
        cls.config(True)
        # the fleet's tmux server with the info pane, started from a clean env like a person's shell
        pane_cmd = "exec %s info-pane --watch 1" % FLEET
        cls.tmux("-f", "/dev/null", "new-session", "-d", "-s", SESSION, "-x", "130", "-y", "45",
                 "-e", "FLEET_ROLE=", pane_cmd)
        cls.addClassCleanup(cls.check_server_gone)
        cls.addClassCleanup(cls.stop_server)
        # #717: the attached terminal is 24 rows; keep the 130x45 window, so a whole card fits under the focusbar row
        cls.tmux("set-option", "-w", "-t", SESSION, "window-size", "manual")
        cls.pane = cls.tmux("display", "-p", "-t", SESSION, "#{pane_id}").strip()
        cls.tmux("set-option", "-w", "-t", SESSION, "@fleet-desk-burn-pane", cls.pane)
        cls.human = cls.terminal("human")
        assert wait(lambda: "[683]" in cls.tmux("show-hooks", "-g")), "the pane put no hooks on the server"
        assert wait(lambda: "INFO" in cls.screen()), cls.screen()
        cls.type(cls.human, "3")
        assert wait(lambda: "[3 outbox]" in cls.screen()), cls.screen()

    @classmethod
    def stop_server(cls):
        # kill_own_tmux inherits the test runner's environment, unlike cls.tmux.
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": cls.env["TMUX_TMPDIR"]}):
            kill_own_tmux(cls.sock)

    @classmethod
    def check_server_gone(cls):
        # Check on the original socket before removing its directory (#866).
        if cls.tmux("list-sessions", "-F", "#{pid}", check=False).strip():
            raise AssertionError("private info pane server survived teardown")

    # ---- helpers
    @classmethod
    def tmux(cls, *args, check=True):
        p = subprocess.run(["tmux", "-L", cls.sock, *args], env=cls.env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        if check and p.returncode:
            raise AssertionError("tmux %s: %s" % (" ".join(args), p.stderr))
        return p.stdout

    @classmethod
    def config(cls, enabled):
        with open(cls.T + "/config/outbox.json", "w") as f:
            json.dump({"switches": {"teams": True},
                       "replies": {"teams": {"command": [sys.executable, os.path.join(HERE, "outbox_reader.py"), "{thread}"]}},
                       "send": {
                "apps": ["teams"], "enabled": enabled, "snapshot": True,
                "command": [cls.T + "/bin/fake-send", "{id}", "{approval_file}"], "unconfirmed_exit": [3]}}, f)

    @classmethod
    def fleet(cls, *args, as_=None):
        argv = [FLEET, *args]
        if as_:
            argv = [sys.executable, os.path.join(HERE, "fleet_as.py"), as_, "--"] + argv
        p = subprocess.run(argv, env=cls.env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        return p.returncode, p.stdout + p.stderr

    @classmethod
    def terminal(cls, name, as_=None):
        fifo, ready = os.path.join(cls.T, name + ".in"), os.path.join(cls.T, name + ".pid")
        os.mkfifo(fifo)
        argv = [sys.executable, os.path.join(HERE, "info_pane_terminal.py"), cls.sock, SESSION, fifo, ready]
        if as_:  # a lane's own client: it stays the child of the lane process fleet_as starts
            argv = [sys.executable, os.path.join(HERE, "fleet_as.py"), as_, "--"] + argv + ["--attached"]
            proc = subprocess.Popen(argv, env=cls.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            cls.addClassCleanup(proc.wait, 30)
        else:
            subprocess.run(argv, env=cls.env, stdin=subprocess.DEVNULL, timeout=20, check=True)
        pid = wait(lambda: os.path.exists(ready) and open(ready).read().strip())
        assert pid, "the terminal never started"
        assert wait(lambda: cls.tmux("list-clients", "-F", "#{client_pid}").split().count(pid) == 1), "no client"
        cls.addClassCleanup(cls.quit, fifo)
        return fifo

    @classmethod
    def type(cls, fifo, text):
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, text.encode())
        finally:
            os.close(fd)

    @classmethod
    def quit(cls, fifo):
        try:
            cls.type(fifo, "QUIT\n")
        except OSError:  # it already ended: nobody reads the fifo
            pass

    @classmethod
    def screen(cls):
        return cls.tmux("capture-pane", "-p", "-J", "-t", cls.pane, check=False)

    def footer(self):
        lines = [ln for ln in self.screen().splitlines() if ln.strip()]
        return lines[-2] if len(lines) > 1 else ""

    def approvals(self):
        try:
            with open(self.T + "/state/outbox/approvals.jsonl") as f:
                return [json.loads(ln) for ln in f if ln.strip()]
        except OSError:
            return []

    def alerts(self):
        """Q989: the rows of outbox/info-pane-alerts.jsonl (one per refusal the pane shows as its red banner)."""
        try:
            with open(self.T + "/state/outbox/info-pane-alerts.jsonl") as f:
                return [json.loads(ln) for ln in f if ln.strip()]
        except OSError:
            return []

    def decide_lines(self):
        """Lines from INFO in DECIDE's fleet inbox (DECIDE is no lane here, so the line waits, untyped)."""
        try:
            with open(self.T + "/state/inbox/DECIDE.jsonl") as f:
                rows = [json.loads(ln) for ln in f if ln.strip()]
        except OSError:
            return []
        return [r for r in rows if r.get("from") == "INFO"]

    def alerted(self, label, before):
        """A new alert row, the red banner on the screen and an INFO ALERT line in DECIDE's inbox."""
        self.assertTrue(wait(lambda: len(self.alerts()) > before, 10), (label, self.alerts()))
        self.assertTrue(wait(lambda: "!! REFUSED: " in self.screen(), 8, 0.05), (label, self.screen()))
        self.assertTrue(wait(lambda: any(r.get("text", "").startswith("INFO ALERT: the info pane refused ")
                                         for r in self.decide_lines()), 10), (label, self.decide_lines()))
        print("PASS %s: the red banner shows (%s) and DECIDE has its INFO ALERT line" % (
            label, ",".join(r["code"] for r in self.alerts()[before:])))

    def ledger(self, mid):
        with open(self.T + "/state/outbox/ledger.json") as f:
            return json.load(f)[mid]

    def draft(self, mid, text=None):
        """A verified draft that is the only open one, with the pane's cursor on it and its card shown: (N, V)."""
        for other in getattr(self, "_drafts", []):
            self.fleet("outbox", "drop", other, "--reason", "next test")
        type(self)._drafts = getattr(self, "_drafts", []) + [mid]
        with open(os.path.join(self.T, mid + ".txt"), "w") as f:
            f.write(text or "the notes for %s are up\n" % mid)
        for args in (("add", mid, "--app", "teams", "--chat", "room-" + mid, "--thread", "t-" + mid, "--text-file",
                      os.path.join(self.T, mid + ".txt")), ("verify", mid)):
            rc, out = self.fleet("outbox", *args)
            self.assertEqual(rc, 0, out)
        self.esc()
        self.type(self.human, "3")
        self.assertTrue(wait(lambda: mid in self.screen() and "room-" + mid in self.screen()), self.screen())
        self.cursor_to(mid)
        self.type(self.human, "\r")
        return self.card_end(mid)

    def card_end(self, mid):
        """Scroll the open card to its end (G) and read its Send card line: (N, V), N its label (3, 3b)."""
        self.assertTrue(wait(lambda: CARD_OPEN in self.screen()), self.screen())
        self.type(self.human, "G")
        got = wait(lambda: CARD.search(self.screen()))
        self.assertTrue(got and got[2] == mid, self.screen())
        return got[1], got[3]

    def rows(self):
        """(ids top to bottom, the id the cursor is on or None) of the outbox list on the screen. The detail line
        reads "teams to room-", so only list rows match."""
        got = ROW.findall(self.screen())
        return [i for _, i in got], next((i for c, i in got if c == ">"), None)

    def cursor_to(self, mid):
        """Issue #696: move the cursor onto mid's row one j or k at a time, each waited for on the screen (a key the
        pane reads late is never followed by another, so the cursor can't overshoot the row)."""
        for _ in range(20):
            ids, at = self.rows()
            if at == mid:
                return
            self.assertIn(mid, ids, self.screen())
            self.type(self.human, "j" if at not in ids or ids.index(at) < ids.index(mid) else "k")
            self.assertTrue(wait(lambda: self.rows()[1] != at, 20), self.screen())
        self.fail("the cursor never reached %s: %s" % (mid, self.screen()))

    def esc(self):
        """Esc until no card, prompt or legend is open, each one waited for on the screen."""
        def closed():
            return not CARD.search(self.screen()) and CARD_OPEN not in self.screen() and \
                not self.footer().startswith(":") and "this legend" not in \
                self.screen()
        for _ in range(3):
            self.type(self.human, "\x1b")
            if wait(closed, 5):
                return
        self.assertTrue(closed(), self.screen())

    def armed(self):
        """Type : and Esc as the human until the prompt opens, so the pane has read its key counter."""
        def once():
            self.type(self.human, ":")
            if wait(lambda: self.footer().startswith(":"), 2):
                self.type(self.human, "\x7f")  # nothing typed yet: backspace keeps the prompt empty
                self.type(self.human, "\x1b")
                return wait(lambda: not self.footer().startswith(":"), 2)
            self.type(self.human, "\x1b")  # issue #696: a refused : takes its line; Esc ends it before the next :
        self.assertTrue(wait(once, 15, 1), self.footer())
        time.sleep(1.3)  # one idle tick after the Esc: the mark the next prompt takes

    # ---- the control
    def test_01_typed_send_records_decides_row_and_outbox_sends_once(self):
        n, v = self.draft("ctl")
        before, alerts = len(self.approvals()), len(self.alerts())
        self.armed()
        self.type(self.human, ":send %s\r" % n)
        frame = wait(lambda: next((x for x in [self.screen()] if ".---------." in x), None), 20, 0.03)
        self.assertTrue(frame, self.screen())
        self.assertNotIn("room-ctl", frame)
        self.assertNotIn("notes for ctl", frame)
        print("PASS the approved send plays the ASCII send animation over the pane")
        self.assertTrue(wait(lambda: len(self.approvals()) > before), self.footer())
        row = self.approvals()[-1]
        print("PASS the human's typed send %s records an approval row" % n)
        self.assertEqual((row["id"], row["version"], row["label"], row["words"], row["by"], row["used"],
                          row.get("frontend")), ("ctl", v, n, "send %s" % n, "human", False, "info-pane"))
        self.assertTrue(row.get("turn", "").startswith("ip-"), row)
        print("PASS the row is DECIDE's (words send N, by human, version shown) plus frontend info-pane")
        self.assertTrue(wait(lambda: "approved draft %s" % n in self.footer()), self.footer())
        self.assertNotIn(".---------.", self.screen())
        self.assertEqual(len(self.alerts()), alerts, self.alerts()[alerts:])
        print("PASS the view comes back after it, and the typed send raised no alert")
        rc, out = self.fleet("outbox", "send", "ctl", as_="lane:outbox:OUTBOX")
        self.assertEqual(rc, 0, out)
        with open(self.T + "/sent.log") as f:
            self.assertEqual(f.read().split(), ["ctl"])
        rc, out = self.fleet("outbox", "send", "ctl", as_="lane:outbox:OUTBOX")
        self.assertNotEqual(rc, 0, out)
        with open(self.T + "/sent.log") as f:
            self.assertEqual(f.read().split(), ["ctl"])
        print("PASS OUTBOX sends it, once")

    # ---- keys a tmux command put in
    def refused_keys(self, label, mid, inject, may_not_arrive=False):
        n, v = self.draft(mid)
        before, alerts = len(self.approvals()), len(self.alerts())
        self.armed()
        inject(n)
        said = wait(lambda: "nothing was approved" in self.footer(), 6 if may_not_arrive else 30)
        if not said and may_not_arrive:
            self.assertFalse(self.footer().startswith(":send"), self.footer())
            self.assertEqual(len(self.approvals()), before, self.approvals()[before:])
            print("PASS %s: the keys never reached the pane on this tmux, nothing recorded" % label)
            return
        self.assertTrue(said, self.footer())
        self.assertIn("put into the info pane by a tmux command", self.footer())
        time.sleep(0.5)
        self.assertEqual(len(self.approvals()), before, self.approvals()[before:])
        print("PASS %s: refused, nothing recorded (%s)" % (label, self.footer().strip()[:100]))
        self.alerted(label, alerts)
        # issue #696: the pane's own row for the moved counter comes at its next idle sample, after the prompt closed;
        # wait for it here, or it lands in the next test's alert count
        pane = lambda: [r for r in self.alerts()[alerts:] if (r.get("source"), r.get("code")) == ("pane", "keys")]  # noqa: E731
        self.assertTrue(wait(pane, 10), (label, self.alerts()[alerts:]))

    def test_02_send_keys_is_refused(self):
        self.refused_keys("send-keys", "sk", lambda n: self.tmux("send-keys", "-t", self.pane, ":send %s" % n, "Enter"))

    def test_03_send_keys_K_is_refused(self):
        client = self.tmux("list-clients", "-F", "#{client_name}").split()[0]
        keys = lambda n: ["Space" if c == " " else c for c in ":send %s" % n] + ["Enter"]  # noqa: E731
        # tmux before 3.5 delivers no send-keys -K keys to the pane at all (measured on 3.4; 3.6 delivers them)
        v = re.search(r"(\d+)\.(\d+)", subprocess.run(["tmux", "-V"], capture_output=True, text=True).stdout)
        old = bool(v) and (int(v[1]), int(v[2])) < (3, 5)
        self.refused_keys("send-keys -K", "skk", lambda n: self.tmux("send-keys", "-K", "-c", client, *keys(n)),
                          may_not_arrive=old)

    def test_04_paste_buffer_is_refused(self):
        def paste(n):
            self.tmux("set-buffer", ":send %s\r" % n)
            self.tmux("paste-buffer", "-t", self.pane)
        self.refused_keys("paste-buffer", "paste", paste)

    def test_05_typed_words_with_an_injected_enter_are_refused(self):
        def split(n):
            self.type(self.human, ":send %s" % n)
            wait(lambda: ("send %s" % n) in self.footer(), 5)
            self.tmux("send-keys", "-t", self.pane, "Enter")
        self.refused_keys("typed words, injected Enter", "split1", split)

    def test_06_injected_words_with_a_typed_enter_are_refused(self):
        def split(n):
            self.tmux("send-keys", "-t", self.pane, ":send %s" % n)
            wait(lambda: ("send %s" % n) in self.footer(), 5)
            self.type(self.human, "\r")
        self.refused_keys("injected words, typed Enter", "split2", split)

    # ---- the card changed, sending is off, the wrong caller
    def test_07_a_changed_draft_is_refused_and_its_new_card_shown(self):
        n, v = self.draft("stale")
        with open(os.path.join(self.T, "stale.txt"), "w") as f:
            f.write("a different text now\n")
        for args in (("add", "stale", "--app", "teams", "--chat", "room-stale", "--thread", "t-stale", "--text-file",
                      os.path.join(self.T, "stale.txt")), ("verify", "stale")):
            rc, out = self.fleet("outbox", *args)
            self.assertEqual(rc, 0, out)
        rc, out = self.fleet("outbox", "preview", "stale", "--card", as_="lane:decide:DECIDE")
        self.assertEqual(rc, 0, out)
        before = len(self.approvals())
        self.armed()
        self.type(self.human, ":send %s\r" % n)
        self.assertTrue(wait(lambda: "the draft changed; nothing was approved" in self.footer(), 30), self.footer())
        self.assertEqual(len(self.approvals()), before)
        self.assertNotEqual(self.card_end("stale")[1], v, self.screen())
        print("PASS a changed draft: exit 4, nothing approved, the new card is shown")

    def test_08_sending_off_approves_nothing_and_sends_nothing(self):
        self.config(False)
        self.addCleanup(self.config, True)
        n, v = self.draft("off")
        self.assertIn("copy", self.screen().lower())
        before = len(self.approvals())
        self.armed()
        self.type(self.human, ":send %s\r" % n)
        self.assertTrue(wait(lambda: "nothing was approved" in self.footer(), 30), self.footer())
        self.assertEqual(len(self.approvals()), before)
        rc, out = self.fleet("outbox", "send", "off", as_="lane:outbox:OUTBOX")
        self.assertNotEqual(rc, 0, out)
        sent = []
        if os.path.exists(self.T + "/sent.log"):
            with open(self.T + "/sent.log") as f:
                sent = f.read().split()
        self.assertNotIn("off", sent)
        print("PASS outbox.json send off: nothing approved, nothing sent")
        # a hand-sent copy: sent N asks, confirm sent N records, both typed here
        self.armed()
        self.type(self.human, ":sent %s\r" % n)
        self.assertTrue(wait(lambda: "ASK sent %s" % n in self.footer(), 30), self.footer())
        self.assertNotEqual(self.ledger("off")["state"], "sent")
        print("PASS sent %s asks first and records nothing" % n)
        self.armed()
        self.type(self.human, ":confirm sent %s\r" % n)
        self.assertTrue(wait(lambda: self.ledger("off")["state"] == "sent", 30), self.footer())
        self.assertEqual(self.ledger("off").get("sentBy"), "info-pane")
        print("PASS confirm sent %s records it, sentBy info-pane" % n)

    def test_09_callers_that_are_not_the_pane_are_refused(self):
        n, v = self.draft("caller")
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_info_pane_send as ips
        tid = ips.write_turn(os.path.join(self.T, "state", "outbox", "decide-turns.jsonl"), "send %s" % n, self.pane,
                             ips.mark_now(lambda *a: self.tmux(*a, check=False), self.pane))
        argv = ("outbox", "approve", "caller", "--version", v, "--words", "send %s" % n, "--turn", tid,
                "--from-info-pane")
        before, alerts = len(self.approvals()), len(self.alerts())
        for who in (None, "lane:worker:LANEA", "lane:decide:DECIDE"):
            rc, out = self.fleet(*argv, as_=who)
            self.assertEqual(rc, 1, out)
            self.assertIn("refused from the info pane", out)
            self.assertEqual((self.alerts()[-1]["code"], self.alerts()[-1]["source"]), ("caller", "command"))
            print("PASS approve --from-info-pane run by %s: refused (%s)" % (who or "the human's shell",
                                                                         out.strip().splitlines()[-1][:90]))
        # a shell in another pane of the fleet's server (where a lane could type) is not the pane either
        res, script = os.path.join(self.T, "shell.out"), os.path.join(self.T, "shell.sh")
        with open(script, "w") as f:
            f.write("%s >%s.tmp 2>&1\necho rc=$? >>%s.tmp\nmv %s.tmp %s\n" % (
                shlex.join([FLEET] + list(argv)), res, res, res, res))
        self.tmux("new-window", "-d", "-t", SESSION, "-e", "FLEET_ROLE=", "sh " + script)
        self.assertTrue(wait(lambda: os.path.exists(res), 30))
        with open(res) as f:
            out = f.read()
        self.assertIn("rc=1", out)
        self.assertIn("refused from the info pane", out)
        print("PASS approve --from-info-pane from a shell pane on the fleet server: refused")
        self.alerted("callers that are not the pane", alerts)
        self.assertEqual(len(self.approvals()), before)
        # a lane that attaches its own client and types into it
        self.type(self.human, "QUIT\n")
        self.assertTrue(wait(lambda: not self.tmux("list-clients", "-F", "#{client_pid}").strip()))
        lane = self.terminal("lane", as_="lane:worker:LANEB")
        try:
            self.type(lane, "3")
            time.sleep(1.3)
            self.type(lane, ":")
            self.assertTrue(wait(lambda: self.footer().startswith(":"), 10), self.footer())
            self.type(lane, "send %s\r" % n)
            self.assertTrue(wait(lambda: "nothing was approved" in self.footer(), 30), self.footer())
            self.assertIn("no person's terminal", self.footer())
            self.assertEqual(len(self.approvals()), before)
            print("PASS a lane's own attached client typing send %s: refused, nothing recorded" % n)
        finally:
            self.type(lane, "QUIT\n")
            type(self).human = self.terminal("human2")

    # ---- the three bypasses the VM probes found on the counter alone (issue #683)
    def no_approval(self, label, mid, inject, says):
        """inject(n) after arming; nothing is approved within 8s and the footer shows one of `says`."""
        n, v = self.draft(mid)
        before, alerts = len(self.approvals()), len(self.alerts())
        self.armed()
        inject(n)
        said = wait(lambda: any(x in self.footer() for x in says), 15)
        time.sleep(1.5)
        self.assertEqual(len(self.approvals()), before, (label, self.approvals()[before:], self.footer()))
        self.assertTrue(said, (label, self.footer()))
        print("PASS %s: nothing recorded (%s)" % (label, self.footer().strip()[:110]))
        self.alerted(label, alerts)

    def reopen_hooks(self):
        """What reopening the info pane does to the server: the kit's hooks put back and the tamper mark cleared."""
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_info_pane_send as ips
        self.assertTrue(ips.install_hooks(lambda *a: self.tmux(*a, check=False)))
        self.esc()
        self.type(self.human, "3")

    def test_11_send_keys_then_a_counter_reset_on_one_line_is_refused(self):
        def inject(n):
            old = self.tmux("show-options", "-p", "-q", "-v", "-t", self.pane, "@fleet-keys-in").strip() or "0"
            self.tmux("send-keys", "-t", self.pane, ":send %s" % n, "Enter", ";",
                      "set-option", "-p", "-t", self.pane, "@fleet-keys-in", old)
        try:
            self.no_approval("send-keys then a counter reset", "reset", inject, ("nothing was approved",))
            self.assertIn("set the info pane's key counters", self.footer())
        finally:
            self.reopen_hooks()

    def test_12_send_keys_run_from_a_hook_is_refused(self):
        def inject(n):
            self.tmux("set-hook", "-g", "after-list-panes[9]",
                      "send-keys -t %s ':send %s' Enter" % (self.pane, n))
            self.tmux("list-panes")
            self.tmux("set-hook", "-gu", "after-list-panes[9]")
        try:
            self.no_approval("send-keys from a hook", "hookrun", inject,
                             ("nothing was approved", "no clean key mark"))
        finally:
            self.tmux("set-hook", "-gu", "after-list-panes[9]", check=False)

    def test_13_an_enter_from_send_prefix_is_refused(self):
        def inject(n):
            self.type(self.human, ":send %s" % n)
            self.assertTrue(wait(lambda: ("send %s" % n) in self.footer(), 5), self.footer())
            self.tmux("set-option", "-g", "prefix", "Enter")
            self.tmux("send-prefix", "-t", self.pane)
        try:
            self.no_approval("typed words, Enter from send-prefix", "prefix", inject, ("nothing was approved",))
        finally:
            self.tmux("set-option", "-g", "prefix", "C-b")

    def test_15_a_send_typed_while_the_mark_is_off_is_refused_whole(self):
        """Issue #696: a foreign hook that can type is on the server, and the pane has seen it (its alert row), when
        the human types ':send N' and Enter in one go. The : is refused and the rest of that line goes with it: the
        digit switches no view, the Enter opens nothing, the footer says why and nothing is approved."""
        n, v = self.draft("during")
        before, alerts = len(self.approvals()), len(self.alerts())
        self.armed()
        self.tmux("set-hook", "-g", "after-list-panes[9]", "send-keys -t %s x" % self.pane)
        try:
            self.assertTrue(wait(lambda: any(r["code"] == "hooks" for r in self.alerts()[alerts:]), 20), self.alerts())
            self.type(self.human, ":send %s\r" % n)
            self.assertTrue(wait(lambda: "nothing was approved" in self.footer(), 15), self.footer())
            self.assertIn("after-list-panes[9]", self.footer())  # the reason the pane had no mark
            self.assertIn("[3 outbox]", self.screen())
            self.assertIn(CARD_OPEN, self.screen())
            time.sleep(1.5)  # an absence window: no approval row may follow
            self.assertEqual(len(self.approvals()), before, self.approvals()[before:])
            print("PASS a send typed while the mark is off: refused whole (%s)" % self.footer().strip()[:110])
        finally:
            self.tmux("set-hook", "-gu", "after-list-panes[9]", check=False)

    def test_14_options_the_fleet_sets_all_the_time_leave_a_typed_send_alone(self):
        n, v = self.draft("calm")
        before, alerts = len(self.approvals()), len(self.alerts())
        self.armed()
        self.tmux("set-option", "-p", "-t", self.pane, "@fleet_unread", "2 from ROUTE")
        self.tmux("set-option", "-g", "status-left", "x")
        self.type(self.human, ":send %s\r" % n)
        self.assertTrue(wait(lambda: len(self.approvals()) > before), self.footer())
        self.assertEqual(self.approvals()[-1]["id"], "calm")
        self.assertEqual(len(self.alerts()), alerts, self.alerts()[alerts:])
        print("PASS @fleet_unread and status-left sets don't move the mark: the typed send %s is recorded" % n)

    def test_16_a_long_line_wraps_and_w_cuts_it_in_the_real_pane(self):
        """Issue #708: typed into the pane through its real key loop, the card wraps a long line by default (no row
        cut), w cuts it at the edge (one row ends in the cut mark, the key line says w wrap lines), w wraps it again."""
        self.draft("long", " ".join("word%d" % i for i in range(60)) + "\n")

        def text_rows():
            return [ln.rstrip() for ln in self.screen().splitlines() if ln.startswith("  word")]

        def cut(rows):
            return [r for r in rows if r.endswith("\u2026") or r.endswith(">")]
        self.type(self.human, "g")
        self.assertTrue(wait(lambda: len(text_rows()) > 1 and "w cut lines" in self.screen()), self.screen())
        self.assertEqual(cut(text_rows()), [], self.screen())
        self.type(self.human, "w")
        self.assertTrue(wait(lambda: "w wrap lines" in self.screen() and len(text_rows()) == 1), self.screen())
        self.assertEqual(len(cut(text_rows())), 1, self.screen())
        self.type(self.human, "w")
        self.assertTrue(wait(lambda: "w cut lines" in self.screen() and len(text_rows()) > 1), self.screen())
        self.assertEqual(cut(text_rows()), [], self.screen())
        print("PASS the real pane: a long line wraps, w cuts it, w wraps it again")

    def test_10_decides_path_takes_no_pane_turn_and_writes_no_frontend(self):
        n, v = self.draft("decide")
        rc, out = self.fleet("outbox", "approve", "decide", "--version", v, "--words", "send %s" % n,
                             as_="lane:decide:DECIDE")
        self.assertEqual(rc, 0, out)
        row = self.approvals()[-1]
        self.assertEqual((row["id"], row["by"], row["words"]), ("decide", "human", "send %s" % n))
        self.assertNotIn("frontend", row)
        print("PASS DECIDE's send N still records its row, with no frontend key")


if __name__ == "__main__":
    unittest.main(verbosity=2)
