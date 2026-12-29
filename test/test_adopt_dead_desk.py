#!/usr/bin/env python3
"""`fleet desks adopt` and a DECIDE desk that died (issue #895).

The report: a DECIDE desk resumed by hand has a roster row with mode `resume`, its pane and process end, and a new session
waits. The card command from the new session is refused and names `fleet desks adopt DECIDE`, and adopt refuses the row
("no standing desk (mode resume)"), or finds no pane to take. Going the other way, `adopt --pane %N` replaced a desk that
was registered and alive.

Covered: what counts as dead (Proof), one desk at a time (LivePane, Races), what a takeover voids (Approvals), who may
run it (Callers), and that the command the refusal names works in each state (DeadDesk, NamedCommand).

Stub CLIs as in test_adopt_background_job.py; NamedCommand runs its own tmux server. Every state dir is a scratch one.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lane_env import without_lane  # noqa: E402
from outbox_living_base import FLEET, HERE  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402
from test_unregistered_desk import stub_python, wait_for  # noqa: E402
import test_adopt_background_job as jobs  # noqa: E402

sys.path.insert(0, str(HERE.parent / "lib"))
import fleet_desk_adopt as adoption  # noqa: E402
import fleet_name_holder as nh  # noqa: E402
import fleet_outbox  # noqa: E402
import fleet_pane_owner as po  # noqa: E402
import test_jira_mcp_send as jira_mcp  # noqa: E402
from test_outbox_refused_retry_once import REFUSED  # noqa: E402

SID = jobs.SID
WORKER_SID = "9c9c9c9c-aaaa-bbbb-cccc-0123456789ab"
NAMED = re.compile(r"`((?:FLEET_DECIDE=\S+ )?fleet [^`]+)`")


def named(text):
    """The first command a refusal names, as fleet's arguments."""
    words = NAMED.search(text).group(1).split()
    return words[words.index("fleet") + 1:]


def named_all(text):
    """Every command a refusal names, in order, each as fleet's arguments."""
    return [w[w.index("fleet") + 1:] for w in (m.split() for m in NAMED.findall(text))]


class Jobs(jobs.AdoptBackgroundJob):
    """Jobs outside tmux, and a DECIDE row whose process and pane are gone."""
    test_background_job_is_adopted_by_pid_and_then_previews = None
    test_a_paneless_record_needs_the_marker = None

    def setUp(self):
        super().setUp()
        self.dead_row = self.row()

    def events(self, event=None):
        path = self.state / adoption.LOG
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if event in (None, r["event"])]

    def end(self, pid):
        """End a job and wait until it is gone, or a zombie (its stub daemon never reaps it)."""
        self.kill(pid)
        due = time.monotonic() + 20
        while pid in adoption.proc_table() and not po._zombie(pid):
            self.assertLess(time.monotonic(), due, "the job did not end")
            time.sleep(.05)

    def adopt_ok(self, pid):
        rc, out = self.adopt("--pid", str(pid))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.row()["pid"], pid)
        return out

    def card_from(self, job, mid="d1"):
        rc, out = self.in_job([FLEET, "outbox", "preview", mid], job=job)
        self.assertEqual(rc, 0, out)
        return json.loads(out)

    def draft(self, mid="d1"):
        return json.loads((self.odir / "ledger.json").read_text())[mid]

    def job_with(self, label, extra=(), **env):
        """(daemon pid, job pid) of a job whose own environment has more in it; its stub daemon's has too."""
        with mock.patch.object(jobs, "without_lane", lambda e: dict(without_lane(e), **env)):
            return self.start_job(label, extra)

    def late(self, argv, verb, label):
        """Start a command as a child of the registered desk and hold it past its caller check, before the ledger lock:
        (output file, exit code file)."""
        (self.root / "pause").touch()
        out, rc = self.root / (label + "-out"), self.root / (label + "-rc")
        script = "%s > %s 2>&1; echo $? > %s.tmp; mv %s.tmp %s" % (argv, out, rc, rc, rc)
        d, n = getattr(self, "dir_%d" % self.job)
        (d / "req.tmp").write_text(json.dumps({"argv": ["sh", "-c", script], "input": None, "env": dict(
            without_lane(self.env), PYTHONPATH=str(self.root / "site"), PAUSE=verb)}))
        os.replace(d / "req.tmp", d / ("req-%d.json" % n[0]))  # #929: the runner never reads a half-written request
        wait_for(self.root / "paused")
        return out, rc

    def approve_from(self, job, card, mid="d1", **env):
        return self.in_job([FLEET, "outbox", "approve", mid, "--version", card["version"], "--words",
                            "send %s" % card.get("label", card["number"])], job=job, **env)  # #950: 1b, not 1


class DeadDesk(Jobs):
    def test_the_named_command_takes_over_a_dead_row_of_a_resumed_desk(self):
        for mode in ("desk", "resume"):
            with self.subTest(mode=mode):
                self.roster({"DECIDE": dict(self.dead_row, mode=mode)})
                rc, out = self.preview()
                print("verdict %s: preview from the new session: rc=%d %r" % (mode, rc, out))
                self.assertEqual(rc, 1)
                self.assertIn("requires the live DECIDE desk", out)
                rc, out = self.as_who("human", *named(out))
                print("verdict %s: the command it names: rc=%d %r" % (mode, rc, out))
                self.assertEqual(rc, 0, out)
                row = self.row()
                self.assertEqual((row["pid"], row["mode"], row["status"]), (self.job, "desk", "live"))
                self.assertIn("ROUTE", json.loads((self.state / "roster.json").read_text()))  # the other rows stay
                rc, out = self.preview()
                self.assertEqual(rc, 0, out)
        took = self.events("adopted")
        self.assertEqual(len(took), 2, took)
        self.assertEqual((took[1]["old"]["pid"], took[1]["old"]["mode"], took[1]["new"]["pid"], took[1]["caller"]["by"]),
                         (self.dead_row["pid"], "resume", self.job, "human"))
        self.assertIn("no process %d" % self.dead_row["pid"], took[1]["proof"]["process"])
        self.assertIn("no pane %999", took[1]["proof"]["pane"])

    def test_the_refusal_names_the_live_desk_when_another_session_is_it(self):
        self.adopt_ok(self.job)
        _, other = self.start_job("other")
        rc, out = self.in_job([FLEET, "outbox", "preview", "d1"], job=other)
        print("verdict preview beside a live desk: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("The live DECIDE desk is pid %d" % self.job, out)
        self.assertNotIn("desks adopt", out)
        self.assertEqual(named(out), ["desks", "status"])
        rc, out = self.as_who("human", *named(out))
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"DECIDE.*pid %d" % self.job)

    def test_a_session_that_lives_outside_tmux_keeps_its_row(self):
        """The row's process and pane are gone, but a CLI outside tmux runs the desk's session: it is alive."""
        _, back = self.start_job("back", extra=["--resume", SID])
        rc, out = self.adopt("--pid", str(self.job))
        print("verdict adopt while the old session runs elsewhere: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertRegex(out, r"its session %s runs in pid .*\b%d\b" % (SID, back))
        self.assertEqual(self.row(), self.dead_row)
        rc, out = self.preview()
        print("verdict preview meanwhile: rc=%d %r" % (rc, out))
        self.assertEqual(named(out), ["desks", "adopt", "DECIDE", "--pid", str(back)])
        self.adopt_ok(back)  # control: that session itself can have its row back


    def test_the_desks_session_is_found_wherever_it_lives(self):
        """Its pid and pane are gone and a process ps names otherwise, or one with its own config dir, has the session."""
        cli, node = self.cli, self.root / "bin" / "node"
        os.symlink(stub_python(), node)
        self.cli = str(node)
        _, other = self.start_job("node", extra=["--resume", SID])
        self.cli = cli
        rc, out = self.adopt("--pid", str(self.job))
        print("verdict the session in a process named node: rc=%d %r" % (rc, out))
        self.assertEqual((rc, self.row()), (1, self.dead_row))
        self.assertIn("its session %s runs in pid %d" % (SID, other), out)
        self.end(other)

        home = self.root / "its-home"
        (home / "sessions").mkdir(parents=True)
        _, other = self.job_with("home", CLAUDE_CONFIG_DIR=str(home))
        record = home / "sessions" / ("%d.json" % other)
        record.write_text(json.dumps({"pid": other, "sessionId": SID, "name": ""}))
        rc, out = self.adopt("--pid", str(self.job))
        print("verdict the session recorded in its own config dir: rc=%d %r" % (rc, out))
        self.assertEqual((rc, self.row()), (1, self.dead_row))
        self.assertIn("its session %s runs in pid %d" % (SID, other), out)
        self.end(other)
        record.unlink()

        # Every adopt on this machine reads the folder a running process names, and one record that can't be read refuses
        # them all: the other parts of this file run at the same time. So only this adopt sees the damaged one, as its ~/.claude.
        home = self.root / "cut" / ".claude"
        (home / "sessions").mkdir(parents=True)
        _, other = self.job_with("cut")
        record = home / "sessions" / ("%d.json" % other)
        record.write_text('{"pid": %d, "sessi' % other)
        rc, out = self.adopt("--pid", str(self.job), HOME=str(home.parent))
        print("verdict a record that can't be read: rc=%d %r" % (rc, out))
        self.assertEqual((rc, self.row()), (1, self.dead_row))
        self.assertIn("the session record of pid %d can't be read" % other, out)
        self.end(other)
        record.unlink()

        daemon, other = self.job_with("env", FLEET_ROLE="decide", FLEET_STATE=str(self.state))
        rc, out = self.adopt("--pid", str(self.job))
        print("verdict a CLI launched as the desk: rc=%d %r" % (rc, out))
        self.assertEqual((rc, self.row()), (1, self.dead_row))
        self.assertRegex(out, r"pid .*\b%d\b.* runs under the name DECIDE or was launched as it" % other)
        self.end(other)
        self.end(daemon)
        self.adopt_ok(self.job)  # control: none of them runs

    def test_the_named_command_works_for_a_desk_by_another_name_and_a_row_with_no_role(self):
        for name in ("decisions", "DECISIONS"):
            with self.subTest(name):
                (self.state / "roster.json").write_text(json.dumps({name: dict(self.dead_row, name=name)}))
                rc, out = self.in_job([FLEET, "outbox", "preview", "d1"], FLEET_DECIDE=name)
                self.assertEqual(rc, 1, out)
                command = NAMED.search(out).group(1)
                print("verdict desk %s: the refusal names %r" % (name, command))
                self.assertTrue(command.startswith("FLEET_DECIDE=%s fleet " % name), out)
                rc, out = self.as_who("human", *named(out), FLEET_DECIDE=name)
                self.assertEqual(rc, 0, out)
                rc, out = self.in_job([FLEET, "outbox", "preview", "d1"], FLEET_DECIDE=name)
                self.assertEqual(rc, 0, out)
        (self.state / "roster.json").write_text(json.dumps({"DECIDE": {
            k: v for k, v in self.dead_row.items() if k != "role"}}))
        rc, out = self.preview()
        self.assertEqual(rc, 1, out)
        rc, out = self.as_who("human", *named(out))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.row()["role"], "decide")
        rc, out = self.preview()
        print("verdict preview after adopt of a row with no role: rc=%d" % rc)
        self.assertEqual(rc, 0, out)


class Races(Jobs):
    def test_the_old_desk_coming_back_is_no_second_desk(self):
        self.adopt_ok(self.job)
        rc, out = self.preview()  # control: a registered desk previews
        self.assertEqual(rc, 0, out)
        _, old = self.start_job("old", extra=["--resume", SID])
        for env in ({}, {"FLEET_ROLE": "decide", "FLEET_NAME": "DECIDE"}):
            rc, out = self.in_job([FLEET, "outbox", "preview", "d1"], job=old, **env)
            print("verdict preview from the old desk, back with %s: rc=%d %r" % (env, rc, out))
            self.assertEqual(rc, 1)
        rc, out = self.adopt("--pid", str(old))
        print("verdict adopt of the old desk: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("registered already", out)
        rc, out = self.as_who("human", "launch", "--cli", "claude", "--role", "decide", "--no-desks", "--no-proof",
                              "DECIDE", "resume", SID, FLEET_CLAUDE_BIN=self.cli)
        print("verdict launch of the old desk: rc=%d %r" % (rc, out))
        self.assertNotEqual(rc, 0)
        self.assertIn("already live", out)
        self.assertEqual(self.row()["pid"], self.job)

    def test_two_takeovers_at_once_leave_one_desk(self):
        _, other = self.start_job("other")
        runs = {pid: subprocess.Popen([sys.executable, str(HERE / "fleet_as.py"), "human", "--", FLEET, "desks", "adopt",
                                       "DECIDE", "--pid", str(pid)], env=self.env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True) for pid in (self.job, other)}
        ends = {pid: (p.communicate(timeout=120)[0], p.returncode) for pid, p in runs.items()}
        print("verdict two at once: %r" % ends)
        won = [pid for pid, (_, rc) in ends.items() if rc == 0]
        self.assertEqual(len(won), 1, ends)
        self.assertEqual(self.row()["pid"], won[0])
        lost = ({self.job, other} - set(won)).pop()
        self.assertIn("registered already", ends[lost][0])
        previews = {pid: self.in_job([FLEET, "outbox", "preview", "d1"], job=pid)[0] for pid in ends}
        self.assertEqual(previews, {won[0]: 0, lost: 1})


class Approvals(Jobs):
    def new_desk(self, old):
        """End the old desk and let another job take over through the command the refusal names."""
        self.end(old)
        _, new = self.start_job("new")
        rc, out = self.in_job([FLEET, "outbox", "preview", "d1"], job=new)
        self.assertEqual(rc, 1, out)
        rc, out = self.as_who("human", *named(out))
        print("verdict takeover: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.row()["pid"], new)
        return new, out

    def test_a_send_typed_before_the_takeover_sends_nothing_and_a_new_one_sends_once(self):
        self.ready("d2", text="Second.\n", thread="t-2", chat="Sam")
        self.adopt_ok(self.job)
        card, shown = self.card_from(self.job), self.card_from(self.job, "d2")
        rc, out = self.approve_from(self.job, card)
        self.assertEqual(rc, 0, out)
        new, out = self.new_desk(self.job)
        self.assertIn("2 send card(s) from before are void", out)

        out = self.send("d1", rc=None)
        print("verdict send of an approval from before: %r" % out)
        self.assertEqual(self.sent(), [])
        for mid, c in (("d1", card), ("d2", shown)):
            rc, out = self.approve_from(new, c, mid)
            print("verdict old send %d for %s typed to the new desk: rc=%d %r" % (c["number"], mid, rc, out))
            self.assertNotEqual(rc, 0)
        self.send("d2", rc=None)
        self.assertEqual(self.sent(), [])

        fresh = self.card_from(new)
        self.assertGreater(fresh["number"], max(card["number"], shown["number"]))
        self.assertNotEqual(fresh["version"], card["version"])
        old = dict(fresh, number=card["number"], label=card.get("label", str(card["number"])))
        rc, out = self.approve_from(new, old)  # the old number on the new card
        self.assertNotEqual(rc, 0, out)
        rc, out = self.approve_from(new, fresh)
        self.assertEqual(rc, 0, out)
        self.send("d1")
        self.assertEqual([x["id"] for x in self.sent()], ["d1"])

    def test_an_approve_the_old_desk_started_cannot_land_after_the_takeover(self):
        self.adopt_ok(self.job)
        card = self.card_from(self.job)
        out, rc = self.late("%s outbox approve d1 --version %s --words 'send %d'" % (
            FLEET, card["version"], card["number"]), "approve", "late")
        self.new_desk(self.job)
        (self.root / "pause").unlink()
        wait_for(rc)
        print("verdict the late approve: rc=%s %r" % (rc.read_text().strip(), out.read_text()))
        self.assertNotEqual(rc.read_text().strip(), "0")
        path = self.odir / "approvals.jsonl"
        self.assertEqual(path.read_text() if path.exists() else "", "")
        self.send("d1", rc=None)
        self.assertEqual(self.sent(), [])

    def test_a_preview_the_old_desk_started_shows_no_card_after_the_takeover(self):
        for i, verb in enumerate(("preview d1", "preview d1 --card", "cards")):
            with self.subTest(verb):
                self.adopt_ok(self.job)
                out, rc = self.late("%s outbox %s" % (FLEET, verb), verb.split()[0], "late-%d" % i)
                self.end(self.job)
                _, new = self.start_job("new-%d" % i)
                self.adopt_ok(new)
                (self.root / "pause").unlink()
                wait_for(rc)
                print("verdict the late %s: rc=%s %r" % (verb, rc.read_text().strip(), out.read_text()))
                self.assertNotEqual(rc.read_text().strip(), "0")
                self.assertIn("the live DECIDE desk", out.read_text())
                self.assertNotIn("sendPreview", self.draft())
                (self.root / "paused").unlink()
                self.job = new

    def test_a_card_of_a_draft_marked_sent_is_void_when_the_mark_is_undone(self):
        self.adopt_ok(self.job)
        card = self.card_from(self.job)
        rc, out = self.as_who("human", "outbox", "mark-sent", "d1", "--version", card["version"])
        self.assertEqual(rc, 0, out)
        new, _ = self.new_desk(self.job)
        rc, out = self.as_who("human", "outbox", "mark-unsent", "d1", "--reason", "a slip")
        self.assertEqual((rc, self.draft()["state"]), (0, "verified"), out)
        rc, out = self.approve_from(new, card)
        print("verdict the old send %d after the undo: rc=%d %r" % (card["number"], rc, out))
        self.assertNotEqual(rc, 0)
        self.send("d1", rc=None)
        self.assertEqual(self.sent(), [])
        rc, out = self.approve_from(new, self.card_from(new))  # control: a new card does it
        self.assertEqual(rc, 0, out)
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_roster_that_cannot_be_written_is_a_refusal_and_the_log_says_so(self):
        self.adopt_ok(self.job)
        self.card_from(self.job)
        self.end(self.job)
        _, new = self.start_job("new")
        before, n = self.row(), len(self.events())
        lock = self.state / "roster.lock.d"
        lock.mkdir()
        (lock / "pid").write_text(str(os.getpid()))
        rc, out = self.adopt("--pid", str(new), FLEET_ROSTER_LOCK_TIMEOUT="1")
        print("verdict adopt with the roster locked: rc=%d %r" % (rc, out))
        (lock / "pid").unlink()
        lock.rmdir()
        self.assertEqual((rc, self.row()), (1, before))
        self.assertIn("refused: the roster could not be written", out)
        self.assertNotIn("Traceback", out)
        self.assertIn("sendPreview", self.draft())  # no takeover, so nothing was voided
        self.assertEqual([e["event"] for e in self.events()[n:]], ["refused"])
        rc, out = self.adopt("--pid", str(new), PYTHONPATH=str(self.root / "site"), FULL="roster.json")
        print("verdict adopt with a full disk at the roster: rc=%d %r" % (rc, out))
        self.assertEqual((rc, self.row()), (1, before))
        self.assertIn("1 send card(s) are void all the same", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual([e["event"] for e in self.events()[n + 1:]], ["adopted", "not-adopted", "refused"])
        self.adopt_ok(new)  # control

    def test_a_proven_non_delivery_hands_no_approval_past_a_takeover(self):
        self.configure(send={"not_delivered_exit": [1]})
        self.adopt_ok(self.job)
        rc, out = self.approve_from(self.job, self.card_from(self.job))
        self.assertEqual(rc, 0, out)
        self.answer_with(REFUSED, 1)
        (self.root / "hold").touch()
        p = self.start("send", "d1", desk="outbox", signal="sending")
        self.end(self.job)
        _, new = self.start_job("new")
        take = subprocess.Popen([sys.executable, str(HERE / "fleet_as.py"), "human", "--", FLEET, "desks", "adopt",
                                 "DECIDE", "--pid", str(new)], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        out, _ = take.communicate(timeout=120)
        self.assertEqual(take.returncode, 0, out)
        (self.root / "hold").unlink()
        out = p.communicate(timeout=60)[0]
        print("verdict the refused send: %r" % out)
        self.assertIn("not sent, nothing typed", out)  # without a takeover the approval is kept for one retry
        self.assertEqual(len(self.sent()), 1)  # the attempt that was under way
        self.answer_with('{"sent":true,"mid":"m"}')
        print("verdict a retry without a new card: %r" % self.send("d1", rc=None))
        self.assertEqual(len(self.sent()), 1)
        rc, out = self.approve_from(new, self.card_from(new))
        self.assertEqual(rc, 0, out)
        self.send("d1")
        self.assertEqual(len(self.sent()), 2)

    def test_no_takeover_when_the_cards_cannot_be_voided(self):
        self.adopt_ok(self.job)
        card = self.card_from(self.job)
        rc, out = self.approve_from(self.job, card)
        self.assertEqual(rc, 0, out)
        self.end(self.job)
        _, new = self.start_job("new")
        before = self.row()
        for part in ("ledger.json", "approvals.jsonl"):
            rc, out = self.adopt("--pid", str(new), PYTHONPATH=str(self.root / "site"), FULL=part)
            print("verdict adopt with a full disk at %s: rc=%d %r" % (part, rc, out))
            self.assertEqual(rc, 1)
            self.assertIn("could not be voided", out)
            self.assertEqual(self.row(), before)
        self.send("d1", rc=None)
        self.assertEqual(self.sent(), [])
        self.adopt_ok(new)  # control


class JiraText(Jobs, jira_mcp.JiraMcp):
    """Approved text that waits for the MCP post when the desk is taken over."""
    for _name in [n for n in dir(jira_mcp.JiraMcp) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def test_text_approved_before_a_takeover_is_not_handed_out_after_it(self):
        self.adopt_ok(self.job)
        attempts = []
        for mid in ("j1", "j2"):
            self.ready(mid, key="ABC-" + mid[1:])
            rc, out = self.approve_from(self.job, self.card_from(self.job, mid), mid)
            self.assertEqual(rc, 0, out)
            attempts.append(re.search(r"attempt=(\S+)", self.send(mid)).group(1))
        self.assertEqual(self.body("j1", attempts[0]).strip(), jira_mcp.TEXT.strip())  # control: handed out while its desk lives
        self.end(self.job)
        _, new = self.start_job("new")
        self.adopt_ok(new)
        out = self.body("j2", attempts[1], rc=None)
        print("verdict the approved text after a takeover: %r" % out)
        self.assertIn("was taken over after attempt", out)
        self.assertNotIn(jira_mcp.TEXT.strip(), out)
        self.assertEqual(self.draft("j2")["state"], "delivery-unclear")
        self.posted("j1", attempts[0], said=jira_mcp.TEXT)  # what was posted before is still recorded


class Callers(Jobs):
    def test_only_route_or_the_human_takes_over_and_each_refusal_is_logged(self):
        script = self.root / "helper.sh"
        script.write_text('#!/bin/sh\nexec env -u FLEET_ROLE -u FLEET_NAME "$@"\n')
        script.chmod(0o755)
        args = ["desks", "adopt", "DECIDE", "--pid", str(self.job)]
        tries = [
            ("a worker's role", lambda: self.as_who("human", *args, FLEET_ROLE="worker")),
            ("a desk's role", lambda: self.as_who("human", *args, FLEET_ROLE="outbox")),
            ("a worker lane", lambda: self.as_who("lane:worker:W-DEAD", *args)),
            ("a worker lane that says it is ROUTE",
             lambda: self.as_who("lane:worker:W-DEAD", *args, FLEET_ROLE="route", FLEET_NAME="ROUTE")),
            ("the OUTBOX desk", lambda: self.as_who("lane:outbox:OUTBOX", *args)),
            ("a process launched as a worker", lambda: self.as_who("env:worker", *args)),
            ("a worker lane's helper script", lambda: (lambda p: (p.returncode, p.stdout))(subprocess.run(
                [sys.executable, str(HERE / "fleet_as.py"), "lane:worker:W-DEAD", "--", str(script), FLEET] + args,
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120))),
            ("the session itself", lambda: self.in_job([FLEET] + args)),
        ]
        for i, (label, run) in enumerate(tries, 1):
            with self.subTest(label):
                rc, out = run()
                print("verdict adopt by %s: rc=%d %r" % (label, rc, out))
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.row(), self.dead_row)
                log = self.events("refused")
                self.assertEqual(len(log), i, log[-1:])
                self.assertIn(log[-1]["reason"], out)
                self.assertEqual((log[-1]["new"]["pid"], log[-1]["old"]["pid"]), (self.job, self.dead_row["pid"]))
                self.assertTrue(log[-1]["caller"]["by"])
        self.assertEqual(self.events("adopted"), [])
        rc, out = self.as_who("lane:route:ROUTE-2", *args)  # control
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.events("adopted")[-1]["caller"]["by"], "ROUTE-2")

    def test_a_lane_never_becomes_decide(self):
        with mock.patch.object(jobs, "without_lane", lambda env: dict(without_lane(env), FLEET_ROLE="worker")):
            _, lane = self.start_job("w")
        rc, out = self.adopt("--pid", str(lane))
        print("verdict adopt of a process launched as a worker: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("a lane's session never becomes the DECIDE desk", out)
        self.roster({"W-ROW": {"name": "W-ROW", "role": "worker", "mode": "goal", "cli": "claude", "status": "live",
                               "pid": 4194000, "pane": "%998"}})
        rc, out = self.as_who("human", "desks", "adopt", "W-ROW", "--pid", str(self.job))
        print("verdict adopt of a worker's row: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("no standing desk", out)
        self.assertEqual(self.row(), self.dead_row)


TABLE = {1: (0, "launchd"), 50: (1, "tmux"), 100: (50, "claude"), 200: (50, "claude"), 300: (50, "claude"),
         400: (1, "claude"), 60: (1, "tmux"), 500: (60, "bash"), 501: (500, "claude")}
PANES = [("%1", 100, "decide"), ("%2", 200, ""), ("%3", 300, "")]
ROW = {"name": "DECIDE", "role": "decide", "mode": "resume", "cli": "claude", "status": "live", "pid": 4194000,
       "pane": "%9", "session_id": SID, "at": "2026-01-01T00:01:00Z"}


class Forged(unittest.TestCase):
    """In-process, with a forged process table and pane list."""

    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="adopt-dead.")
        self.addCleanup(shutil.rmtree, self.state, True)
        self.commands = {p: c for p, (_, c) in TABLE.items()}
        self.args = {}  # pid -> (argv, env), as fleet_name_holder.procargs reads them
        for m in (mock.patch.dict(os.environ, {"FLEET_STATE": self.state, "FLEET_ROLE": "",
                                               "FLEET_CLAUDE_HOME": self.state, "HOME": self.state}),
                  mock.patch.object(nh, "procargs", lambda p: self.args.get(p)),
                  mock.patch.object(adoption, "proc_commands", lambda: dict(self.commands)),
                  mock.patch.object(adoption, "proc_start", return_value=1767225600),
                  mock.patch.object(adoption, "proc_command", return_value="claude"),
                  mock.patch.object(adoption, "_caller_gate", return_value="human"),
                  mock.patch.object(adoption, "_who", return_value={"by": "human"}),
                  mock.patch.object(adoption, "_void", return_value=0),
                  mock.patch.object(fleet_outbox, "_env_roles", lambda pids: {}),
                  mock.patch.object(po, "_zombie", return_value=False),
                  mock.patch.object(subprocess, "run")):
            m.start()
            self.addCleanup(m.stop)

    def rows(self, rows=None):
        path = os.path.join(self.state, "roster.json")
        if rows is not None:
            with open(path, "w") as f:
                json.dump(rows, f)
        with open(path) as f:
            return json.load(f)

    def run_adopt(self, *args, table=None, panes=PANES, **kw):
        with mock.patch.object(adoption, "proc_table", return_value=dict(TABLE if table is None else table)), \
                mock.patch.object(adoption, "panes", return_value=panes):
            return adoption.adopt("DECIDE", *args, **kw)

    def refused(self, label, want, *args, rows=None, **kw):
        before = self.rows(rows or {"DECIDE": ROW})
        with self.assertRaises(adoption.Refused, msg=label) as cm:
            self.run_adopt(*args, **kw)
        print("verdict %s: %s" % (label, cm.exception))
        self.assertIn(want, str(cm.exception), label)
        self.assertEqual(self.rows(), before, label)


class LivePane(Forged):
    def test_a_registered_desk_is_not_replaced_by_another_pane(self):
        rows = {"DECIDE": dict(ROW, pid=100, pane="%1"),
                "W-1": {"name": "W-1", "role": "worker", "cli": "claude", "status": "live", "pid": 300, "pane": "%3"}}
        self.refused("--pane %2 on a live desk", "registered already", "%2", rows=rows)
        self.refused("--pane %3 (a lane's) on a live desk", "another live lane's session", "%3", rows=rows)
        self.refused("--pid on a live desk", "registered already", pid=400, rows=rows)


class Proof(Forged):
    def test_a_dead_row_is_taken(self):
        for label, row, kw in (
                ("process and pane gone", ROW, {}),
                ("no tmux server at all", ROW, {"panes": [], "pid": 400}),
                ("parked row", dict(ROW, status="parked"), {}),
                ("a new CLI in the desk's own pane", dict(ROW, pane="%2"), {}),
                ("the row's shell still runs it", dict(ROW, pane="%2", pid=200, at="2020-01-01T00:00:00Z"), {})):
            with self.subTest(label):
                self.rows({"DECIDE": row, "W-9": {"name": "W-9"}})
                self.run_adopt(*([] if "pid" in kw else ["%2"]), **kw)
                got = self.rows()
                self.assertEqual((got["DECIDE"]["pid"], got["DECIDE"]["mode"], got["DECIDE"]["status"]),
                                 (kw.get("pid", 200), "desk", "live"))
                self.assertIn("W-9", got)

    def test_a_zombie_is_dead(self):
        table = dict(TABLE)
        table[700] = (1, "claude")
        with mock.patch.object(po, "_zombie", return_value=True):
            self.rows({"DECIDE": dict(ROW, pid=700)})
            self.run_adopt("%2", table=table)
        self.assertEqual(self.rows()["DECIDE"]["pid"], 200)

    def test_what_cannot_be_told_counts_as_alive(self):
        table = dict(TABLE)
        table[700] = (1, "zsh")
        self.refused("a process that took over the pid", "pid 700, which its row records, runs now", "%2", table=table,
                     rows={"DECIDE": dict(ROW, pid=700)})
        self.refused("a pid ps does not list", "ps does not list it", "%2",
                     rows={"DECIDE": dict(ROW, pid=os.getpid())})
        self.refused("a row with no pid", "records no process id", "%2", rows={"DECIDE": dict(ROW, pid=None)})
        self.refused("a pane that runs something else", "its pane %3 is open", "%2",
                     rows={"DECIDE": dict(ROW, pane="%3")})
        self.refused("tmux can't answer", "can't answer", "%2", panes=None)
        with mock.patch.object(adoption, "proc_commands", side_effect=OSError("ps exited 1")):
            self.refused("ps can't answer", "can't answer", "%2")
        self.commands[500] = "bash %s/launch/DECIDE.sh" % self.state
        self.refused("its pane on another tmux server", "pid 500 runs its launch script", "%2")
        self.commands[500] = "bash"
        self.commands[400] = "claude --resume " + SID
        self.refused("its session outside tmux", "runs in pid 400", "%2")
        self.commands[400] = "claude"
        with mock.patch.object(adoption, "name_holders", return_value=[400]):
            self.refused("a session under its name", "pid 400 runs under the name DECIDE or was launched as it", "%2")
        self.run_adopt("%2")  # control: none of it
        self.assertEqual(self.rows()["DECIDE"]["pid"], 200)

    def test_name_holders_finds_a_process_by_its_exact_argument(self):
        args = {400: (["claude", "-n", "DECIDE"], []), 501: (["claude", "-n", "DECIDE"], ["FLEET_STATE=/elsewhere"]),
                300: (["claude", "talk about claude -n DECIDE"], []),
                200: (["claude", "daemon", "run"], ["FLEET_NAME=DECIDE"])}  # the job daemon a desk started is no desk
        with mock.patch.object(nh, "procargs", args.get):
            self.assertEqual(adoption.name_holders("DECIDE", TABLE), [400])
            self.assertEqual(adoption.name_holders("DECIDE", TABLE, but=400), [])

    def test_a_desk_with_no_pid_counts_by_its_pane(self):
        """The outbox takes such a row by its pane, so a second one beside it would be a second approver."""
        rows = {"DECIDE": ROW, "D-2": {"name": "D-2", "role": "decide", "status": "live", "pid": None, "pane": "%3"}}
        self.refused("a live DECIDE row with no pid", "D-2 (pane %3) is a live DECIDE desk too", "%2", rows=rows)
        rows["D-2"]["pane"] = "%77"
        self.commands[500] = "bash %s/launch/D-2.sh" % self.state
        self.refused("its launch script runs elsewhere", "D-2 (pane %77) is a live DECIDE desk too", "%2", rows=rows)
        self.commands[500] = "bash"
        self.rows(rows)
        self.run_adopt("%2")  # control: neither
        self.assertEqual(self.rows()["DECIDE"]["pid"], 200)

    def test_a_lanes_session_is_refused_however_it_is_named(self):
        rows = {"DECIDE": ROW, "W-1": {"name": "W-1", "role": "worker", "status": "parked", "pid": 4194001, "pane": "%77",
                                       "session_id": WORKER_SID, "cli": "claude"}}
        want = "it runs the session or the name of W-1"
        self.commands[200] = self.commands[400] = "claude --resume " + WORKER_SID
        self.refused("a worker's session resumed in a pane", want, "%2", rows=rows)
        self.refused("a worker's session resumed outside tmux", want, pid=400, rows=rows)
        self.commands[200] = self.commands[400] = "claude"
        self.args[200] = (["claude", "-n", "W-1"], [])
        self.refused("a session under a worker's name", want, "%2", rows=rows)
        self.args.clear()
        os.mkdir(os.path.join(self.state, "sessions"))
        record = os.path.join(self.state, "sessions", "400.json")
        for d in ({"sessionId": WORKER_SID}, {"sessionId": SID, "name": "W-1"}):
            with open(record, "w") as f:
                json.dump(dict(d, pid=400), f)
            self.refused("Claude Code's record names the worker", want, pid=400, rows=rows)
        os.unlink(record)
        self.run_adopt(pid=400)  # control
        self.assertEqual(self.rows()["DECIDE"]["pid"], 400)

    def test_a_lanes_session_is_refused_whatever_cli_runs_it(self):
        for cli, command, sid in (("codex", "codex resume %s", WORKER_SID), ("opencode", "opencode -s %s", "ses_abc123DEF"),
                                  ("opencode", "opencode --session %s", "ses_abc123DEF"),
                                  ("kiro-cli", "kiro-cli chat --resume-id %s", "sess_" + WORKER_SID)):
            table = dict(TABLE)
            table[400] = (1, cli)
            self.commands[400] = command % sid
            lane = {"name": "W-1", "role": "worker", "status": "parked", "session_id": sid, "cli": cli}
            self.refused(self.commands[400], "it runs the session or the name of W-1", pid=400, table=table,
                         rows={"DECIDE": ROW, "W-1": lane})
        self.commands[400] = "claude"
        self.args[400] = (["claude"], ["FLEET_NAME=W-1"])
        rows = {"DECIDE": ROW, "W-1": {"name": "W-1", "role": "worker", "status": "parked"}}
        self.refused("launched with the lane's name", "the name of W-1", pid=400, rows=rows)
        self.args.clear()
        self.commands[400] = "claude --resume " + SID
        rows["OLD"] = {"name": "OLD", "role": "decide", "status": "retired", "session_id": SID}
        self.rows(rows)
        self.run_adopt(pid=400)  # control: the desk's own session, which its retired row of the same role has too
        self.assertEqual(self.rows()["DECIDE"]["pid"], 400)

    def test_a_session_record_counts_unless_it_is_older_than_its_process(self):
        os.mkdir(os.path.join(self.state, "sessions"))
        born = adoption.proc_start(300)
        for text, want in (("", "the session record of pid 300 can't be read"), ('{"pid": 3', "of pid 300 can't be read"),
                           (json.dumps({"pid": 300, "sessionId": SID}), "its session %s runs in pid 300" % SID),
                           (json.dumps({"pid": 300, "sessionId": "x", "name": "DECIDE"}), "pid 300 runs under the name")):
            path = os.path.join(self.state, "sessions", "300.json")
            with open(path, "w") as f:
                f.write(text)
            os.utime(path, (born - 5, born - 5))
            self.refused("a record as old as its process: %r" % text, want, "%2")
            os.utime(path, (born - 86400, born - 86400))
            self.rows({"DECIDE": ROW})
            self.run_adopt("%2")  # a crash left it and the number was used again
            self.assertEqual(self.rows()["DECIDE"]["pid"], 200)
        os.rename(path, os.path.join(self.state, "sessions", "200.json"))
        with open(os.path.join(self.state, "sessions", "200.json"), "w") as f:
            f.write("{")
        self.refused("the adopted session's own record", "can't be read, so it may be another lane's", "%2")

    def test_a_desk_launched_with_an_empty_state_dir_is_this_fleets(self):
        for state in ("FLEET_STATE=", "FLEET_STATE=" + self.state):
            self.args[300] = (["claude"], ["FLEET_ROLE=decide", state])
            self.refused(state, "pid 300 runs under the name DECIDE or was launched as it", "%2")
        self.args[300] = (["claude"], ["FLEET_ROLE=decide", "FLEET_STATE=/elsewhere"])
        self.rows({"DECIDE": ROW})
        self.run_adopt("%2")  # control: another fleet's
        self.assertEqual(self.rows()["DECIDE"]["pid"], 200)

    def test_a_row_or_a_list_that_is_damaged_is_refused(self):
        for key, value in (("session_id", 12345678), ("session_id", ["x"]), ("pane", 9)):
            self.refused("%s is %r" % (key, value), "is no text", "%2", rows={"DECIDE": dict(ROW, **{key: value})})
        short = dict(ROW, session_id="abc12")
        self.commands[400] = "claude --resume abc12"
        self.refused("a short session id", "its session abc12 runs in pid 400", "%2", rows={"DECIDE": short})
        self.commands[900] = "claude --resume " + SID  # started after the process table was read
        self.refused("a process only the second list has", "runs in pid 900", "%2")
        for pid in (0, 1, -5):
            self.refused("--pid %d" % pid, "no process %d" % pid, pid=pid)

    def test_a_process_list_cut_short_is_no_list(self):
        mock.patch.stopall()
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "  400 claude\n", "ps: cut short")), self.assertRaises(OSError):
            adoption.proc_commands()

    def test_a_second_desk_of_the_role_and_a_lane_are_refused(self):
        self.refused("another live DECIDE row", "D-2 (pid 400) is a live DECIDE desk too", "%2", rows={
            "DECIDE": ROW, "D-2": {"name": "D-2", "role": "decide", "status": "live", "pid": 400}})
        self.refused("a lane's pane", "another live lane's session", "%3", rows={
            "DECIDE": ROW, "W-1": {"name": "W-1", "role": "worker", "status": "live", "pid": None, "pane": "%3"}})
        self.commands[50] = "bash %s/launch/W-2.sh" % self.state
        self.refused("a session under a lane's launch script", "the launch script of W-2", "%2")

    def test_the_row_is_written_only_if_it_is_still_the_one_that_was_proven_dead(self):
        def relaunched():
            self.rows({"DECIDE": dict(ROW, pid=300, pane="%3")})
            return {"by": "human"}
        self.rows({"DECIDE": ROW})
        with mock.patch.object(adoption, "_who", side_effect=relaunched), \
                mock.patch.object(adoption, "_void") as void, self.assertRaises(adoption.Refused) as cm:
            self.run_adopt("%2")
        void.assert_not_called()
        print("verdict a row that changed meanwhile: %s" % cm.exception)
        self.assertIn("changed meanwhile", str(cm.exception))
        self.assertEqual(self.rows()["DECIDE"]["pid"], 300)

    def test_a_desk_or_lane_that_registers_while_adopt_waits_for_the_roster_stops_it(self):
        for label, row, want in (
                ("a second DECIDE", {"role": "decide", "pid": 300, "pane": "%3"}, "X-2 (pid 300) is a live DECIDE desk too"),
                ("a lane for the same session", {"role": "worker", "pid": 200, "pane": "%2"}, "another live lane's session")):
            def late():
                self.rows({"DECIDE": ROW, "X-2": dict(row, name="X-2", status="live")})
                return {"by": "human"}
            self.rows({"DECIDE": ROW})
            with self.subTest(label), mock.patch.object(adoption, "_who", side_effect=late), \
                    mock.patch.object(adoption, "_void") as void:
                with self.assertRaises(adoption.Refused) as cm:
                    self.run_adopt("%2")
                print("verdict %s registers meanwhile: %s" % (label, cm.exception))
                self.assertIn(want, str(cm.exception))
                void.assert_not_called()
                self.assertEqual(self.rows()["DECIDE"], ROW)

    def test_no_takeover_without_its_log_line(self):
        with mock.patch.object(adoption, "log_event", side_effect=OSError("full")):
            self.refused("a log that can't be written", "could not be logged", "%2")


class NamedCommand(Jobs):
    """The states adopt can't repair: the refusal names `fleet desks up --only DECIDE`, or for a pane that is still open
    with no desk session in it the lane-stop command and then that one, and those commands, run in order, bring a desk up.
    A tmux server of its own and a stub claude that idles."""

    def setUp(self):
        super().setUp()
        self.sock = self.env["FLEET_TMUX_SOCKET"]
        self.addCleanup(self.kill_tmux)
        home = self.root / "claude-home"
        (home / "projects").mkdir(parents=True)
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "claude").write_text("#!/bin/sh\nprintf '> '\nexec sleep 600\n")
        (stub / "claude").chmod(0o755)
        work = self.root / "work"
        work.mkdir()
        self.env.update(FLEET_TMUX_SESSION="add", FLEET_CLAUDE_HOME=str(home), FLEET_CLAUDE_BIN=str(stub / "claude"),
                        FLEET_SIDE_WATCH_SPAWN="0", FLEET_CDP_URL="http://127.0.0.1:1", FLEET_STOP_WAIT="1",
                        CDP_ARTIFACT_DIR=str(self.root / "cdp"))
        self.more = ["--no-proof", "--dir", str(work)]  # the stub proves nothing; the command is otherwise as named

    def kill_tmux(self):
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.env["TMUX_TMPDIR"]}):
            os.environ.pop("TMUX", None)
            kill_own_tmux(self.sock)
        # a launch script outlives the server's SIGHUP while its CLI runs
        subprocess.run(["bash", "-c", '. "$1" && reap_run_procs "$2"', "reap", str(HERE / "reap_run_procs.sh"),
                        str(self.root)], check=True, timeout=30)

    def refusal(self):
        """What a caller that is no desk and no CLI session reads."""
        rc, out = self.as_who("human", "outbox", "preview", "d1")
        self.assertEqual(rc, 1, out)
        print("verdict refusal: %r" % out)
        return out

    def works(self, out, *wants):
        self.assertEqual(named_all(out) if len(wants) > 1 else [named(out)], list(wants))
        for want in wants:
            rc, said = self.as_who("human", *want, *(self.more if want[1:2] == ["up"] else []))
            print("verdict %s: rc=%d %r" % (" ".join(want), rc, said[-600:]))
            self.assertEqual(rc, 0, said)
        row = self.row()
        self.assertEqual(row["status"], "live")
        alive = subprocess.run(["tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_id} #{pane_dead}"],
                               env=self.env, stdout=subprocess.PIPE, text=True).stdout.splitlines()
        self.assertIn(row["pane"] + " 0", alive)

    def test_no_row(self):
        path = self.state / "roster.json"
        d = json.loads(path.read_text())
        d.pop("DECIDE")
        path.write_text(json.dumps(d))
        self.works(self.refusal(), ["desks", "up", "--only", "DECIDE"])

    def test_a_dead_row_and_no_session_that_could_take_it(self):
        self.works(self.refusal(), ["desks", "up", "--only", "DECIDE"])

    def test_a_pid_something_else_runs_under(self):
        sleeper = subprocess.Popen(["sleep", "300"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        self.roster({"DECIDE": dict(self.dead_row, pid=sleeper.pid)})
        self.works(self.refusal(), ["desks", "up", "--only", "DECIDE"])

    def test_two_leftovers_hold_the_desks_name(self):
        """Neither can be adopted because of the other, and fleet launch refuses the name: the refusal says to end them."""
        left = [self.start_job("left-%d" % i, extra=["-n", "DECIDE"])[1] for i in (1, 2)]
        out = self.refusal()
        for pid in left:
            self.assertRegex(out, r"pid [\d, ]*\b%d\b[\d, ]* runs under that name .* end it first" % pid)
        rc, said = self.as_who("human", *named(out), *self.more[1:])  # with the launch proof, which checks the name
        print("verdict the command before they end: rc=%d %r" % (rc, said[-300:]))
        self.assertNotEqual(rc, 0)
        self.assertIn("a claude named DECIDE is already live", said)
        for pid in left:
            self.end(pid)
        self.works(out, ["desks", "up", "--only", "DECIDE"])

    def test_an_old_session_record_of_a_number_used_again(self):
        sessions = Path(self.env["FLEET_CLAUDE_HOME"]) / "sessions"
        sessions.mkdir()
        record = sessions / ("%d.json" % self.job)
        record.write_text(json.dumps({"pid": self.job, "sessionId": SID, "name": "DECIDE"}))
        rc, said = self.as_who("human", "desks", "up", "--only", "DECIDE", *self.more[1:])
        self.assertIn("a claude named DECIDE is already live (pid %d" % self.job, said)  # control: a record of now
        os.utime(record, (time.time() - 86400,) * 2)
        self.works(self.refusal(), ["desks", "up", "--only", "DECIDE"])
        self.assertEqual(nh.session_pids(self.env["FLEET_CLAUDE_HOME"], "DECIDE"), [])
        # the launch proof's own name check, which --no-proof skips
        fn = subprocess.run(["sed", "-n", "/^session_name_pid()/,/^}/p", FLEET], env=self.env, stdout=subprocess.PIPE,
                            text=True).stdout
        for age, want in ((86400, ""), (0, str(self.job))):
            os.utime(record, (time.time() - age,) * 2)
            got = subprocess.run(["bash", "-c", 'claude_home() { echo "$FLEET_CLAUDE_HOME"; }\n%s\nsession_name_pid DECIDE' % fn],
                                 env=dict(self.env, ROOT=str(HERE.parent), STATE=str(self.state)),
                                 stdout=subprocess.PIPE, text=True).stdout
            self.assertEqual(got, want)

    def test_the_desks_session_ended_and_its_pane_is_open(self):
        rc, out = self.as_who("human", "desks", "up", "--only", "DECIDE", *self.more)
        self.assertEqual(rc, 0, out)
        row = self.row()
        tmux = ["tmux", "-L", self.sock]
        # its pane stays with its launch script as the start command, and runs nothing
        subprocess.run(tmux + ["set-option", "-p", "-t", row["pane"], "remain-on-exit", "on"], env=self.env, check=True)
        os.kill(row["pid"], 9)
        due = time.monotonic() + 30
        while row["pid"] in adoption.proc_table() and not po._zombie(row["pid"]):
            self.assertLess(time.monotonic(), due)
            time.sleep(.05)
        out = self.refusal()
        self.assertIn("(%s) is open" % row["pane"], out)
        self.assertNotIn("restart", out)  # a restart resumes the ended session, which may have no transcript left
        self.works(out, ["stop", "DECIDE"], ["desks", "up", "--only", "DECIDE"])
        self.assertNotEqual(self.row()["pid"], row["pid"])


if __name__ == "__main__":
    unittest.main()
