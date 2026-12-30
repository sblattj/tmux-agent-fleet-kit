#!/usr/bin/env python3
"""Issue #1210: a watcher pass that finds nothing to do starts a fixed number of programs and reads no transcript's
account rows, however many Claude lanes there are; a change is seen on the next pass, and a key or a roster write still
follows a fresh read, also when a lane is parked, moved or renamed in the middle of a pass.
Real panes on the test's own tmux server; Claude's home, the vault and the state are made up in the test's own dir."""
import collections
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

T = tempfile.mkdtemp(prefix="fleet-idle-", dir="/tmp")  # short: a tmux socket path has a length limit
SOCK = "idle-%d" % os.getpid()
for k in ("TMUX", "TMUX_PANE", "FLEET_ROLE", "FLEET_NAME", "FLEET_TMUX_SESSION", "FLEET_ROLES_FILE", "XDG_STATE_HOME",
          "XDG_CONFIG_HOME", "MACSUB_HOME", "FLEET_CLAUDE_HOME", "FLEET_CLAUDE_JSON", "CLAUDE_CONFIG_DIR"):
    os.environ.pop(k, None)
os.environ.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home", CODEX_HOME=T + "/codex",
                  FLEET_TMUX_SOCKET=SOCK, TMUX_TMPDIR=T)
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_account_dialog as ad  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_roster  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402

IDS = {"accountUuid": "aaaa-1", "organizationUuid": "oooo-1"}
DIALOG = ("\n " + "▔" * 60 + "\n This session belongs to another account\n\n Started as    old@example.com\n"
          " Logged in as  new@example.com\n\n ❯ Exit Claude Code\n   Change login\n\n Enter to confirm · Esc to exit\n")


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def tmux(*args):
    return subprocess.run(["tmux", "-L", SOCK, "-f", "/dev/null"] + list(args), check=True, stdout=subprocess.PIPE,
                          universal_newlines=True, stdin=subprocess.DEVNULL).stdout.strip()


def until(what, ok, secs=20):
    end = time.time() + secs
    while not ok():
        if time.time() > end:
            raise AssertionError("waited %ss for %s" % (secs, what))
        time.sleep(0.05)


def lane(name, sid):
    """A live Claude lane in a real pane: its launch script waits for a flag file, then shows the dialog."""
    script = "%s/state/launch/%s.sh" % (T, name)
    flag = "%s/%s.dialog" % (T, name)
    put(T + "/dialog.txt", DIALOG)
    put(script, "clear; printf 'ready\\n> '; while [ ! -e %s ]; do sleep 0.05; done; clear; cat %s; exec sleep 600\n"
        % (shlex.quote(flag), shlex.quote(T + "/dialog.txt")))
    pane = tmux("new-window", "-d", "-t", "fake:", "-P", "-F", "#{pane_id}", "bash " + shlex.quote(script))
    until("the pane of " + name, lambda: "ready" in tmux("capture-pane", "-p", "-t", pane))
    pid = int(tmux("display-message", "-p", "-t", pane, "#{pane_pid}"))
    put("%s/home/.claude/sessions/%d.json" % (T, pid), json.dumps({"pid": pid, "sessionId": sid, "status": "idle"}))
    put("%s/home/.claude/projects/p/%s.jsonl" % (T, sid),
        json.dumps(dict(IDS, type="session-owner")) + "\n"
        + json.dumps({"type": "assistant", "message": {"model": "m", "content": []}}) + "\n")
    fleet_roster.merge(name, {"name": name, "cli": "claude", "status": "live", "pane": pane, "session_id": sid,
                              "pid": pid, "role": "worker"})
    return pane


class Base(unittest.TestCase):
    mode = "copy"

    def setUp(self):
        shutil.rmtree(T + "/state", ignore_errors=True)
        shutil.rmtree(T + "/home", ignore_errors=True)
        for f in os.listdir(T):
            if f.endswith(".dialog"):
                os.remove(os.path.join(T, f))
        put(T + "/home/.macsub/accounts/1.json", json.dumps({"oauthAccount": IDS}))
        put(T + "/home/.claude.json", json.dumps({"oauthAccount": IDS}))
        put(T + "/config/roles.toml", 'account_dialog = "%s"\nlimit_resume = "on"\n' % self.mode)
        tmux("new-session", "-d", "-x", "200", "-y", "50", "-s", "fake", "sleep 600")

    def tearDown(self):
        kill_own_tmux(SOCK)

    def counted(self):
        """One pass: what it did and every program it started."""
        started = []
        real = subprocess.Popen

        class Counting(real):
            def __init__(self, args, *a, **kw):
                started.append(args[0])
                super().__init__(args, *a, **kw)
        with mock.patch.object(subprocess, "Popen", Counting):
            out = ad.scan(ad.watches_on())
        return out, collections.Counter(started)


class Idle(Base):
    def test_programs_do_not_grow_with_the_lanes(self):
        for i in range(3):
            lane("a%d" % i, "sid-a%d" % i)
        out, few = self.counted()
        self.assertEqual(out, [])
        for i in range(6):
            lane("b%d" % i, "sid-b%d" % i)
        out, many = self.counted()
        self.assertEqual(out, [])
        self.assertEqual(many, few)
        self.assertLessEqual(sum(many.values()), 3, many)  # the panes, their screens, the processes

    def test_the_watcher_as_it_really_runs_starts_as_few(self):
        """The script itself, not the imported module: its steps in other modules must see the same pass."""
        for i in range(5):
            lane("a%d" % i, "sid-a%d" % i)
        log = T + "/programs"
        for prog in ("tmux", "ps"):
            put("%s/count/%s" % (T, prog), '#!/bin/sh\necho %s "$@" >> %s\nexec %s "$@"\n' % (
                prog, shlex.quote(log), shlex.quote(shutil.which(prog))))
            os.chmod("%s/count/%s" % (T, prog), 0o755)
        put(log, "")
        p = subprocess.run([sys.executable, ad.__file__, "run", "--once"], timeout=60, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           env=dict(os.environ, PATH="%s/count:%s" % (T, os.environ["PATH"])))
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        with open(log) as f:
            started = f.read().splitlines()
        self.assertTrue(started, "control: the programs are counted")
        self.assertLessEqual(len(started), 3, "\n".join(started))

    def test_other_kinds_of_lane_do_not_add_programs(self):
        def mixed(group):
            lane(group + "c", "sid-%sc" % group)
            for cli in ("agy", "codex"):
                fleet_roster.merge(group + cli, {"cli": cli, "name": group + cli, "session_id": "sid-" + group + cli,
                                                 "pane": lane(group + cli, "sid-" + group + cli)})
            lane(group + "l", "sid-%sl" % group)  # stopped at a usage limit whose reset is far off
            with open("%s/home/.claude/projects/p/sid-%sl.jsonl" % (T, group), "a") as f:
                f.write(json.dumps({"type": "assistant", "uuid": "E" + group, "isApiErrorMessage": True,
                                    "apiError": ad.stopped.LIMIT, "quotaLimits": {"resetsAt": 4000000000},
                                    "message": {"model": "<synthetic>"}}) + "\n")
        mixed("a")
        ad.scan(ad.watches_on())
        _, few = self.counted()
        mixed("b")
        mixed("d")
        ad.scan(ad.watches_on())
        _, many = self.counted()
        self.assertEqual(many, few)

    def test_an_idle_pass_reads_no_account_rows(self):
        for i in range(3):
            lane("a%d" % i, "sid-a%d" % i)
        with mock.patch.object(ad.owner, "session_owner_ids", wraps=ad.owner.session_owner_ids) as read, \
                mock.patch.object(ad, "_vaulted", wraps=ad._vaulted) as vaulted:
            self.assertEqual(ad.scan(ad.watches_on()), [])
        self.assertEqual((read.call_count, vaulted.call_count), (0, 0))


    def parses(self):
        """One idle pass: how many times it parsed the roster file."""
        real, count = json.load, []

        def load(f, *a, **kw):
            count.extend([1] if str(getattr(f, "name", "")).endswith("/roster.json") else [])
            return real(f, *a, **kw)
        with mock.patch.object(json, "load", load):
            self.assertEqual(ad.scan(ad.watches_on()), [])
        return len(count)

    def settled(self):
        """Past mesh._Kept's guard: a file written this instant is read again."""
        path = mesh._roster_path()
        until("the roster to settle", lambda: time.time_ns() - os.stat(path).st_ctime_ns > 4 * mesh._Kept.STEP_NS)

    def test_roster_parses_do_not_grow_with_the_lanes(self):
        seen = []
        for group, n in (("a", 3), ("b", 6)):
            for i in range(n):
                lane(group + str(i), "sid-%s%d" % (group, i))
            self.settled()
            ad.scan(ad.watches_on())
            unchanged = self.parses()
            fleet_roster.merge("a0", {"note": group})
            self.settled()
            seen.append((unchanged, self.parses()))
        self.assertEqual(seen, [(0, 1), (0, 1)])  # none while the file is unchanged, one after it was written


class Changes(Base):
    mode = "continue"

    def setUp(self):
        super().setUp()
        self.panes = {n: lane(n, "sid-" + n) for n in ("a", "b", "c")}
        self.pressed = []
        p = mock.patch.object(ad, "press", lambda pane, sid, want: self.pressed.append((pane, sid)) or "continued")
        p.start()
        self.addCleanup(p.stop)

    def show_dialog(self, name):
        put("%s/%s.dialog" % (T, name), "")
        until("the dialog of " + name, lambda: "another account" in tmux("capture-pane", "-p", "-t", self.panes[name]))

    def test_a_dialog_is_answered_on_the_next_pass(self):
        self.assertEqual(ad.scan(ad.watches_on()), [])
        self.show_dialog("b")
        self.assertEqual(ad.scan(ad.watches_on()), [("b", "account-dialog: continued")])
        self.assertEqual(self.pressed, [(self.panes["b"], "sid-b")])

    def middle(self, change):
        """A pass in which lane c changes after its step has read its row and its screen, before the step acts."""
        self.show_dialog("c")
        real, changed = ad._shows, []

        def shows(pane):
            res = real(pane)
            if pane == self.panes["c"] and not changed:
                changed.append(change())
            return res
        with mock.patch.object(ad, "_shows", shows):
            out = ad.scan(ad.watches_on())
        self.assertEqual(len(changed), 1)
        return out

    def test_parked_in_the_middle_of_a_pass(self):
        self.assertEqual(self.middle(lambda: fleet_roster.merge("c", {"status": "parked"})), [])
        self.assertEqual(self.pressed, [])

    def test_renamed_in_the_middle_of_a_pass(self):
        def rename():
            def apply(r):
                r["z"] = dict(r.pop("c"), name="z")
                return r
            fleet_roster.update(apply)
        self.assertEqual(self.middle(rename), [])
        self.assertEqual(self.pressed, [])

    def test_moved_in_the_middle_of_a_pass(self):
        def move():
            fleet_roster.merge("c", {"pane": self.panes["a"]})
        self.assertEqual(self.middle(move), [])
        self.assertEqual(self.pressed, [])

    def test_a_pane_gone_in_the_middle_does_not_blind_the_others(self):
        self.show_dialog("b")
        real, killed = ad._screens, []

        def screens(panes):  # after the pass listed its panes, before it reads them: the chain ends at a's
            if not killed:  # the pass reads the screens again after a lane acts
                killed.append(tmux("kill-pane", "-t", self.panes["a"]))
            return real(panes)
        with mock.patch.object(ad, "_screens", screens):
            self.assertEqual(ad.scan(ad.watches_on()), [("b", "account-dialog: continued")])
        self.assertEqual(len(killed), 1)

    def refused(self):
        """Lane c's last turn was stopped by the login change: a message is due."""
        self.path = "%s/home/.claude/projects/p/sid-c.jsonl" % T
        self.add({"type": "assistant", "uuid": "E1", "isApiErrorMessage": True, "apiError": ad.stopped.LOGIN,
                  "message": {"model": "<synthetic>"}})

    def add(self, row):
        with open(self.path, "a") as f:
            f.write(json.dumps(row) + "\n")

    def test_a_turn_that_went_on_in_the_middle_of_a_pass_gets_no_message(self):
        self.refused()
        real, done = ad.still_so, []

        def still_so(name, got, *a):
            if name == "c" and not done:
                done.append(self.add({"type": "assistant", "uuid": "R2", "message": {"model": "m"}}))
            return real(name, got, *a)
        with mock.patch.object(ad, "still_so", still_so), \
                mock.patch.object(ad, "_nudge", side_effect=AssertionError("a message to a turn that went on")):
            self.assertEqual(ad.scan(ad.watches_on()), [])
        self.assertEqual(len(done), 1)

    def test_a_dialog_opened_after_the_look_keeps_the_gave_up_record(self):
        ad._save_try("c", {"sid": "sid-c", "pane": self.panes["c"], "gaveUp": "refused"})
        real, shown = ad._screens, []

        def screens(panes):
            out = real(panes)
            if not shown:
                shown.append(self.show_dialog("c"))
            return out
        with mock.patch.object(ad, "_screens", screens):
            self.assertEqual(ad.scan(ad.watches_on()), [])
        self.assertTrue(ad.gave_up("c", "sid-c", self.panes["c"]))

    def late_dialog(self):
        """Lane c's dialog opens after the pass has read the screens."""
        real, shown = ad._screens, []

        def screens(panes):
            out = real(panes)
            if not shown:
                shown.append(self.show_dialog("c"))
            return out
        return mock.patch.object(ad, "_screens", screens)

    def test_a_dialog_opened_after_the_look_is_answered_and_nothing_is_sent(self):
        self.refused()
        with self.late_dialog(), mock.patch.object(ad, "_nudge", side_effect=AssertionError("sent past a dialog")):
            self.assertEqual(ad.scan(ad.watches_on()), [("c", "account-dialog: continued")])

    def test_a_dialog_opened_after_the_look_holds_back_the_roster_write(self):
        pid = mesh.load_roster()["c"]["pid"]
        put("%s/home/.claude/sessions/%d.json" % (T, pid), json.dumps({"pid": pid, "sessionId": "sid-new"}))
        put(T + "/home/.claude/projects/p/sid-new.jsonl", json.dumps(dict(IDS, type="session-owner")) + "\n")
        put(T + "/config/roles.toml", 'account_dialog = "copy"\n')
        with self.late_dialog(), mock.patch.object(ad, "_adopt_copied_session",
                                                   side_effect=AssertionError("written past a dialog")):
            self.assertEqual(ad.scan(ad.watches_on()), [])

    def test_a_damaged_session_id_is_no_error(self):
        with mock.patch.dict(ad.stopped._AT, {("home", "sid"): ("path", 0)}):  # an empty dict hashes nothing
            ad.stopped.forget(["damaged"])

    def test_a_failed_process_list_is_asked_for_again(self):
        real = ad._processes
        answers = iter([lambda: ""])
        with mock.patch.object(ad, "_processes", side_effect=lambda: next(answers, real)()) as ps:
            self.assertEqual(ad.scan(ad.watches_on()), [])
        self.assertEqual(ps.call_count, 2)

    def test_a_dialog_on_the_passs_screen_is_read_again(self):
        with mock.patch.object(ad, "_glimpse", lambda pane: DIALOG):
            self.assertFalse(ad.shows_now("%1", mesh.account_dialog, lambda pane: False))
        with mock.patch.object(ad, "_glimpse", lambda pane: "> "):
            self.assertFalse(ad.shows_now("%1", mesh.account_dialog, lambda pane: self.fail("read again")))


class Transcripts(unittest.TestCase):
    """A stop is read from the transcript's end, kept while the file is unchanged and seen once it changes."""

    def setUp(self):
        self.sid = "sid-t-" + self._testMethodName
        self.path = "%s/home/.claude/projects/p/%s.jsonl" % (T, self.sid)
        self.stop = json.dumps({"type": "assistant", "uuid": "E1", "isApiErrorMessage": True,
                                "apiError": ad.stopped.LOGIN, "message": {"model": "<synthetic>"}}) + "\n"
        self.reply = json.dumps({"type": "assistant", "uuid": "R1", "message": {"model": "m"}}) + "\n"
        self.noise = json.dumps({"type": "system", "text": "x" * 1000}) + "\n"

    def write(self, text, age=60):
        put(self.path, text)
        then = time.time() - age
        os.utime(self.path, (then, then))

    def later(self):
        """The clock as if the file had long been still, so that what is read of it is kept."""
        real = time.time_ns
        return mock.patch.object(time, "time_ns", lambda: real() + 10 ** 10)

    def found(self):
        return (ad.stopped.stop(self.sid, ad.stopped.LOGIN) or {}).get("uuid")

    def test_the_same_answer_as_reading_every_row(self):
        for text in (self.reply + self.stop, self.stop + self.reply, self.stop + self.noise * 200, self.noise,
                     self.stop + "cut off {", self.stop + self.noise * 2000):  # the last: further back than TAIL
            self.write(text)
            ad.stopped._LAST.clear()
            all_rows = ad.stopped.stop(self.sid, ad.stopped.LOGIN, ad.stopped.rows(self.sid))
            self.assertEqual(ad.stopped.stop(self.sid, ad.stopped.LOGIN), all_rows, len(text))

    def test_a_change_is_seen_at_once(self):
        with self.later():
            self.write(self.reply)
            self.assertIsNone(self.found())
            self.assertIn(self.path, ad.stopped._LAST)
            with mock.patch.object(ad.stopped, "_end_rows", side_effect=AssertionError("read an unchanged file")):
                self.assertIsNone(self.found())
            self.write(self.reply + self.stop, age=30)
            self.assertEqual(self.found(), "E1")
            self.write(self.reply + self.stop + self.reply, age=10)
            self.assertIsNone(self.found())

    def test_owner_ids_follow_a_change_of_a_kept_file(self):
        rows = [json.dumps(dict(IDS, type="session-owner", accountUuid=who)) + "\n" for who in ("cccc-3", "dddd-4")]
        with self.later():
            for i, row in enumerate(rows):
                self.write("".join(rows[:i + 1]), age=60 - i)
                self.assertEqual(ad.owner.session_owner_ids(self.sid), ad.owner.ids_of(json.loads(row)))
                self.assertIn(self.path, ad.owner._OWNERS)

    def test_rows_cut_at_a_chunks_edge(self):
        with mock.patch.object(ad.stopped, "CHUNK", 64):
            self.test_the_same_answer_as_reading_every_row()

    def test_a_check_before_an_act_searches_for_the_transcript_again(self):
        self.write(self.reply)
        self.assertIsNone(self.found())
        with self.second(self.stop):
            self.assertIsNone(self.found())
            ad.still_so("nobody", ({}, self.sid, "%1"))
            self.assertEqual(self.found(), "E1")

    def second(self, text):
        """A second transcript of the session, which a new search finds first."""
        other = "%s/home/.claude/projects/0/%s.jsonl" % (T, self.sid)
        put(other, text)
        self.addCleanup(os.remove, other)
        return mock.patch.object(ad.stopped.mesh, "_claude_transcript", lambda sid: other)

    def test_the_check_before_typing_searches_again(self):
        self.write(self.stop)
        self.assertEqual(self.found(), "E1")
        with self.second(self.reply), mock.patch.object(mesh, "not_own_pane", lambda *a: None), \
                mock.patch.object(mesh, "no_type", lambda entry: False), \
                mock.patch.object(mesh, "type_wake", lambda pane, text, cli, still: (still(), "asked")):
            got = ad.stopped.wake("x", "n", {}, self.sid, "%1", ad.stopped.LOGIN, "E1", "go on")
        self.assertEqual(got, (False, "asked"))

    def test_the_hooks_signal_is_checked_by_a_new_search(self):
        self.write(self.stop)
        self.assertEqual(self.found(), "E1")
        signal = ad.stopped.signal_path("n")
        put(signal, json.dumps({"row": "E1", "text": "go on"}))
        with self.second(self.reply):
            self.assertIsNone(ad.stopped._take_signal("n", self.sid))

    def test_owner_row_near_the_end_and_far_from_it(self):
        own = json.dumps(dict(IDS, type="session-owner")) + "\n"
        for text in (own + self.noise, own + self.noise * 400, self.noise * 400):  # 400 rows: past the near part
            self.write(text, age=60 + len(text) % 50)
            ad.owner._OWNERS.clear()
            self.assertEqual(ad.owner.session_owner_ids(self.sid), ad.owner.ids_of(ad.owner._owner_row(self.sid)))

    def test_the_latest_of_two_owner_rows_wins(self):
        old = json.dumps(dict(IDS, type="session-owner")) + "\n"
        new = json.dumps(dict(IDS, type="session-owner", accountUuid="bbbb-2")) + "\n"
        for age, text in enumerate((old + self.noise * 400 + new, old + new, old + new + self.noise * 400)):
            self.write(text, age=60 + age)
            ad.owner._OWNERS.clear()
            self.assertEqual(ad.owner.session_owner_ids(self.sid), ad.owner.ids_of(json.loads(new)), age)


class Fork(Base):
    """Claude's Copy gave the lane's process a new session: the roster follows, after a fresh process list."""

    def test_a_fork_is_adopted(self):
        pane = lane("a", "sid-a")
        pid = mesh.load_roster()["a"]["pid"]
        put("%s/home/.claude/sessions/%d.json" % (T, pid), json.dumps({"pid": pid, "sessionId": "sid-new"}))
        put(T + "/home/.claude/projects/p/sid-new.jsonl", json.dumps(dict(IDS, type="session-owner")) + "\n")
        out, started = self.counted()
        self.assertEqual(out, [("a", "account-dialog: copied (sid-a -> sid-new)")])
        self.assertEqual(mesh.load_roster()["a"]["session_id"], "sid-new")
        self.assertEqual(mesh.load_roster()["a"]["pane"], pane)
        self.assertGreaterEqual(started["ps"], 2)  # the pass's list found it; a second one, read just before the write


def tearDownModule():
    shutil.rmtree(T, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
