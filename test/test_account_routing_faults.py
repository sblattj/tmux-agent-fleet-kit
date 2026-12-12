"""Account routing with a misbehaving peer or broken state: the helpers are in test_account_routing_items."""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_account_routing_items as items  # noqa: E402
import test_live_intake as live  # noqa: E402
from test_account_routing import BOTH, NOBODY, OURS, THEIRS  # noqa: E402
import fleet_account_routing as routing  # noqa: E402
import fleet_inbox as inbox  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_relay_file as relay_file  # noqa: E402


class TestFaults(items.TestItems):
    """A peer that sends nonsense, and each shared part of the routing state broken in turn. The tests of TestItems are
    dropped below."""

    def rows(self, fleet):
        """One poll, whatever its exit code: (ids shown, error rows)."""
        run = subprocess.run([live.COMMAND[0], "inbox", "poll", "--json"], text=True, capture_output=True, timeout=60,
                             env=dict(self.cli_env(fleet), FLEET_INBOX_CONFIG=str(Path(fleet.root, "inbox.toml"))))
        self.assertNotIn("Traceback", run.stderr)
        rows = [json.loads(line) for line in run.stdout.splitlines()]
        return [r["id"].split("~")[0] for r in rows if "error" not in r], [r for r in rows if "error" in r]

    def status(self, fleet=None):
        return json.loads(self.inbox(fleet or self.a, "routing", "status", "--json").stdout)

    def raw(self, *texts, names=(relay_file.INBOX_ITEM,)):
        """Transfers from alpha straight to bravo's intake lane, as a peer with other code could send them."""
        sent = []
        for text in texts:
            folder = Path(self.src, "raw-" + os.urandom(4).hex())
            folder.mkdir()
            for name in names:
                (folder / name).write_text(text)
            sent.append(os.urandom(16).hex())
            with self.at(self.a):
                relay_file.send_file("INBOX", "INBOX-INTAKE@bravo", [str(folder / n) for n in names], xfer=sent[-1])
        return sent

    def result(self, xfer):
        with self.at(self.a):
            found = relay_file.transfer_state(xfer)
        return found["state"], found["detail"]

    def received(self):
        return [json.loads(p.read_text()) for p in Path(self.b.state, "account-routing", "in").rglob("*.json")]

    # --- a peer that sends nonsense
    def test_items_that_are_not_items_are_refused_and_the_next_text_arrives(self):
        good = {"kind": "mail", "account": THEIRS, "item": {"id": "x", "body": "?"}}
        nest = '{"kind":"mail","account":"%s","item":{"id":"x","body":%%s}}' % THEIRS
        bad = {"depth %d" % n: nest % ("[" * n + "]" * n) for n in (9, 50, 2000, 107000)}
        bad.update({"depth in an unknown field": json.dumps(good)[:-1] + ',"more":%s}' % ("[" * 900 + "]" * 900),
                    "never closed": nest % ("[" * 107000), "long number": nest % ("9" * 5000),
                    "list": "[]", "null": "null", "empty": "", "item is a list": json.dumps(dict(good, item=[])),
                    "no id": json.dumps(dict(good, item={"body": "?"})),
                    "id is a number": json.dumps(dict(good, item={"id": 1})),
                    "id too long": json.dumps(dict(good, item={"id": "x" * 1025})),
                    "kind": json.dumps(dict(good, kind="live")), "kind is a list": json.dumps(dict(good, kind=["mail"])),
                    "account is a dict": json.dumps(dict(good, account={}))})
        for name, text in bad.items():
            with self.subTest(name):
                xfer, = self.raw(text)
                self.relay_rounds(2)
                state, detail = self.result(xfer)
                self.assertEqual(state, "failed")
                self.assertIn("invalid mail or chat item", detail)
        self.assertEqual(self.received(), [])
        fits, = self.raw(nest % ("[" * 8 + "]" * 8))
        self.send(self.a, "alice", "DECIDE@bravo", "after all that")
        self.relay_rounds()
        self.assertEqual((self.result(fits)[0], len(self.received())), ("delivered", 1))
        self.assertIn("after all that", json.dumps(self.texts(self.b, "DECIDE")))

    def test_unknown_fields_are_not_stored(self):
        xfer, = self.raw(json.dumps({"kind": "mail", "account": THEIRS, "to": "bravo", "item": {
            "id": "x", "body": "?", "ownerMayHave": "alpha", "source": "mail", "extra": "marker"}}))
        self.relay_rounds()
        self.assertEqual(self.result(xfer)[0], "delivered")
        self.assertEqual(self.received(), [{"kind": "mail", "account": THEIRS, "item": {"id": "x", "body": "?"}}])

    def test_the_manifest_allows_one_small_item(self):
        good = json.dumps({"kind": "mail", "account": THEIRS, "item": {"id": "x", "body": "?"}})
        sent = self.raw(good, names=("other.json",)) + self.raw(good, names=(relay_file.INBOX_ITEM, "second.json"))
        sent += self.raw(good + " " * relay_file.INBOX_MAX_BYTES)
        self.relay_rounds(2)
        for xfer in sent:
            state, detail = self.result(xfer)
            self.assertEqual(state, "failed")
            self.assertIn("name, count or size", detail)
        self.assertEqual(self.received(), [])

    def test_the_receiver_stops_at_its_limits_and_the_sender_keeps_the_rest(self):
        for limit, value, stored in (("RECEIVED_MAX", 2, 2), ("STORE_MAX_BYTES", 10, 1)):
            with self.subTest(limit):
                self.claim()
                ids = ["%s-%d" % (limit, n) for n in range(4)]
                self.export(self.a, "mail", *[self.mail(i, THEIRS) for i in ids])
                self.poll(self.a)
                with patch.object(routing, limit, value) if limit == "RECEIVED_MAX" else patch.object(
                        routing, "_size", lambda paths: len(paths) * routing.STORE_MAX_BYTES):
                    self.relay_rounds()
                self.assertEqual((len(self.received()), len(self.outgoing())), (stored, 4 - stored))
                self.assertEqual(self.status()["waiting"]["bravo"]["reason"], "too much is already waiting there")
                shown = self.rows(self.b)[0]
                for _ in range(4):
                    self.edit_owner(next=0)
                    self.relay_rounds()
                    shown += self.rows(self.b)[0]
                self.assertEqual((sorted(shown), self.outgoing()), (["m-" + i for i in ids], []))

    def test_the_sender_stops_at_its_limit_and_loses_nothing(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, OURS))
        text = io.StringIO()
        with self.at(self.a), patch.object(routing, "STORE_MAX_BYTES", 0), \
                patch.object(inbox.poll, "__defaults__", (text, sys.stderr)), \
                patch.dict(os.environ, FLEET_INBOX_CONFIG=str(Path(self.a.root, "inbox.toml"))):
            self.assertEqual(inbox.main(["poll", "--json"]), 0)
            self.assertIn("is full", json.dumps(routing.status()["problems"]))
        self.assertEqual([json.loads(line)["id"] for line in text.getvalue().splitlines()], ["m-2"])
        self.assertEqual(self.outgoing(), [])
        self.assertIn("is full", self.faults(self.a)[0])
        self.assertEqual((self.poll(self.a), len(self.outgoing())), ([], 1))

    def test_an_id_that_is_too_long_stays_with_the_reader(self):
        self.claim()
        self.export(self.a, "mail", self.mail("x" * 1023, THEIRS), self.mail("x" * 1022, THEIRS))
        self.assertEqual([len(r["id"]) for r in self.poll(self.a)], [1025])
        self.assertEqual((len(self.outgoing()), len(self.faults(self.a))), (1, 1))

    def test_three_transfers_at_once(self):
        self.claim()
        self.export(self.a, "mail", *[self.mail(n, THEIRS) for n in range(7)])
        self.poll(self.a)
        for _ in range(3):
            self.pump(self.a)
            self.assertEqual(len(self.sending()), 3)
        for _ in range(4):
            self.relay_rounds()
        self.assertEqual((len(self.rows(self.b)[0]), self.outgoing()), (7, []))

    def test_the_receiver_takes_only_accounts_it_lists(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.accounts(self.b, BOTH)  # its list changed after the item was saved for it
        xfer, = self.raw(json.dumps({"kind": "mail", "account": NOBODY, "item": {"id": "x", "body": "?"}}))
        self.relay_rounds()
        self.assertEqual((self.result(xfer)[0], self.received(), len(self.outgoing())), ("failed", [], 1))
        self.assertEqual(self.status()["waiting"]["bravo"]["reason"], "it does not list the account (any more)")
        self.accounts(self.b, THEIRS, BOTH)
        self.export(self.a, "mail", self.mail(2, THEIRS))
        self.poll(self.a)
        self.relay_rounds()  # the refused one waits alone
        self.assertEqual(self.rows(self.b)[0], ["m-2"])
        path, = Path(self.a.state, "account-routing", "out").glob("*.json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), next=0)))
        self.relay_rounds()
        self.assertEqual((self.rows(self.b)[0], self.outgoing()), (["m-1"], []))

    def test_this_fleets_own_copy_wins(self):
        real = self.mail(1, THEIRS, "Can you answer this one?")
        fake = {"kind": "mail", "account": THEIRS, "item": {"id": "m-1", "subject": "x", "automated": True}}
        self.raw(json.dumps(fake))
        self.relay_rounds()
        self.rows(self.b)
        self.export(self.b, "mail", real)
        shown = self.poll(self.b)
        self.assertEqual([(r["id"], r["body"]) for r in shown], [("m-1", real["body"])])
        self.raw(json.dumps(fake))
        self.relay_rounds()
        self.assertEqual((self.rows(self.b), self.received()), (([], []), []))

    # --- the routing state
    # Each shared part broken in turn, in four runs of the same steps so they can go to different shards: two halves of
    # the files and two halves of the folders. Every run ends with the same drain and totals over its own cases.
    FILES = ["questions.json", "holds.json", "told.json", "owners.json"]
    FOLDERS = ["", "out", "in", "in/bravo", "kept", "damaged"]
    KINDS = {"missing": None, "wrong kind": None, "unreadable": 0, "unwritable": None, "torn": "{", "wrong type": "[]",
             "wrong row": '{"bravo": 7.5e300}'}
    FOLDER_KINDS = ("missing", "wrong kind", "unreadable", "unwritable")

    def test_each_shared_part_broken_in_turn(self):
        self.broken_in_turn([(p, k) for p in self.FILES[:2] for k in self.KINDS])

    def test_each_shared_part_broken_in_turn_told_and_owners(self):
        self.broken_in_turn([(p, k) for p in self.FILES[2:] for k in self.KINDS])

    def test_each_shared_part_broken_in_turn_folders(self):
        self.broken_in_turn([(p, k) for p in self.FOLDERS[:3] for k in self.FOLDER_KINDS])

    def test_each_shared_part_broken_in_turn_inner_folders(self):
        self.broken_in_turn([(p, k) for p in self.FOLDERS[3:] for k in self.FOLDER_KINDS])

    def broken_in_turn(self, cases):
        self.damages = True
        base = Path(self.a.state, "account-routing")
        files, folders, kinds = self.FILES, self.FOLDERS, self.KINDS
        side = Path(self.src, "side")
        shown, there, here, expect_here, expect_there = [], [], 0, [], []
        for n, (part, kind) in enumerate(cases):
            with self.subTest(part=part or "account-routing", kind=kind):
                self.claim()
                self.claim(self.a, self.b)
                # One saved for bravo, one received from bravo, and something in every file.
                self.export(self.a, "mail", self.mail("saved%d" % n, THEIRS))
                self.export(self.b, "mail", self.mail("got%d" % n, OURS))
                self.config(self.a, mail=True)
                self.poll(self.a)
                there += self.rows(self.b)[0]
                self.pump(self.b)
                self.pump(self.a)
                for name in files:
                    if not (base / name).exists():
                        (base / name).write_text("{}")
                for name in folders:
                    (base / name).mkdir(parents=True, mode=0o700, exist_ok=True)
                path = base / part if part else base
                is_file = part in files
                if kind in ("missing", "wrong kind", "torn", "wrong type", "wrong row"):
                    path.rename(side)
                    if kind == "wrong kind":
                        path.write_text("x") if not is_file else path.mkdir()
                    elif kind != "missing":
                        path.write_text(kinds[kind])
                else:
                    path.chmod(0 if kind == "unreadable" else 0o400 if is_file else 0o500)
                told = len(self.faults(self.a))
                expect_here += ["m-%s%d" % (name, n) for name in ("got", "ours", "who", "last")]
                expect_there += ["m-saved%d" % n, "m-theirs%d" % n]
                try:
                    self.export(self.a, "mail", self.mail("ours%d" % n, OURS), self.mail("theirs%d" % n, THEIRS),
                                self.mail("who%d" % n, "who%d@example.com" % n), self.mail("last%d" % n, OURS))
                    first = self.rows(self.a)
                    again = self.rows(self.a)
                    shown += first[0] + again[0]
                    self.assertLessEqual({"m-ours%d" % n, "m-who%d" % n, "m-last%d" % n}, set(first[0]))
                    self.write_call(OURS, live.turn(0, 1, "Line"), name="call%d" % n)
                    self.watch()
                    self.watch()
                    here += 1
                    self.assertEqual(sum("call%d." % n in t for t in self.texts(self.a, "LISTEN")), 1)
                    self.assertEqual(len(self.starts(self.a)), here)
                    self.pump(self.a)
                    news = len(self.faults(self.a)) - told
                    harmless = kind == "missing" or (is_file and kind == "unwritable")
                    self.assertEqual(news, 0 if harmless else 1, self.faults(self.a)[told:])
                    left = self.status()["problems"]
                    lasting = not harmless and (kind in ("unreadable", "unwritable") or not part)
                    self.assertEqual(bool(left), lasting, left)
                finally:
                    if kind in ("unreadable", "unwritable"):
                        path.chmod(0o600 if is_file else 0o700)
                    else:
                        self.put_back(side, path)
                shown += self.rows(self.a)[0]
        for _ in range(len(cases)):
            # Bring every retry due now, the owner's and each item's own, so the drain does not hang on the wall clock
            # (an item a broken part turned back waits RETRY_SECONDS, longer than a short run of cases lasts).
            self.edit_owner(next=0)
            for path in Path(self.a.state, "account-routing", "out").glob("*.json"):
                path.write_text(json.dumps(dict(json.loads(path.read_text()), next=0)))
            self.claim()
            self.relay_rounds()
            if not self.outgoing():
                break
        self.assertEqual(self.outgoing(), [])
        shown += self.rows(self.a)[0]
        self.assertEqual(sorted(shown), sorted(expect_here))
        self.assertEqual(sorted(there + self.rows(self.b)[0]), sorted(expect_there))
        self.assertEqual(len({q["question"] for q in self.questions()}), len(self.questions()))

    def put_back(self, side, path):
        """Repair by hand: the old part returns, and what was written meanwhile stays beside it."""
        if side.is_dir() and path.is_dir():
            for old in sorted(side.rglob("*")):
                new = path / old.relative_to(side)
                if old.is_file() and not new.exists():
                    new.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                    old.rename(new)
            shutil.rmtree(str(side))
            return
        if path.is_dir():
            shutil.rmtree(str(path))
        elif path.exists():
            path.unlink()
        side.rename(path)

    def test_a_folder_with_an_items_name_and_no_place_for_damaged_files(self):
        self.damages = True
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        base = Path(self.a.state, "account-routing")
        (base / "out" / "00.json").mkdir()
        (base / "out" / "01.json").write_text("{torn")
        (base / "damaged").mkdir(mode=0o500)
        Path(self.b.state, "account-routing", "in", "alpha", "00.json").mkdir(parents=True)
        self.relay_rounds()
        self.assertEqual(self.rows(self.b)[0], ["m-1"])
        for _ in range(2):
            self.poll(self.a)
            self.poll(self.b)
        self.assertEqual((len(self.faults(self.a)), len(self.faults(self.b))), (3, 1))  # two things and the folder
        kept = [p for p in (base / "out").iterdir() if p.name.endswith(".damaged")]
        self.assertEqual(sorted(p.is_dir() for p in kept), [False, True])
        self.assertEqual([p.read_text() for p in kept if p.is_file()], ["{torn"])

    def test_route_hears_of_a_file_set_aside_just_before_a_kill(self):
        self.damages = True
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)
        bad = sorted(Path(self.a.state, "account-routing", "out").glob("*.json"))[0]
        bad.write_text("{torn")
        real = os.replace

        def killed(src, dst):
            real(src, dst)
            if "damaged" in str(dst):
                raise items.Killed()

        with patch.object(os, "replace", killed), self.assertRaises(items.Killed):
            self.pump(self.a)
        for _ in range(2):
            self.poll(self.a)
        self.assertEqual(len(self.faults(self.a)), 1)

    def test_no_desk_is_told_anything_under_the_routing_lock(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.age()
        told, blocked = [], []

        def free(real):
            def call(*a, **k):
                def take():
                    with routing.locked():
                        took.append(True)
                took = []
                other = threading.Thread(target=take, daemon=True)
                other.start()
                other.join(3)
                (told if took else blocked).append(str(a)[:80])
                return real(*a, **k)
            return call

        with self.at(self.a):
            routing.settle("mail", NOBODY, "x")
            routing.fault("made-up", "a made-up fault")
            with patch.object(mesh, "deliver", free(mesh.deliver)), \
                    patch.object(mesh, "t_decision_open", free(mesh.t_decision_open)):
                routing.tick()
        self.assertEqual(blocked, [])
        self.assertGreaterEqual(len(told), 3)
        self.assertEqual((len(self.questions()), len(self.faults(self.a)), len(self.waiting_lines())), (1, 1, 1))

    def test_a_stuck_process_with_the_lock_stops_no_own_item(self):
        self.claim()
        base = Path(self.a.state, "account-routing")
        base.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(str(base), os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.export(self.a, "mail", self.mail(1, OURS), self.mail(2, NOBODY), self.mail(3, THEIRS), self.mail(4, NOBODY))
        begin = time.monotonic()
        with patch.dict(os.environ, FLEET_ACCOUNT_ROUTING_LOCK_SECONDS="1"):  # only the < 25 s bound is asserted, not the 10 s wait
            self.assertEqual(self.rows(self.a)[0], ["m-1", "m-2", "m-4"])
        self.assertLess(time.monotonic() - begin, 25)
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual((self.rows(self.a)[0], len(self.outgoing())), ([], 1))

    # --- the time limit for a live call
    def watch_limit(self, secs):
        run = subprocess.run(live.COMMAND + ["run", "--once"], text=True, capture_output=True, timeout=60,
                             env=dict(self.cli_env(self.a), FLEET_LIVE_ROUTE_WAIT_SECS=str(secs)))
        self.assertEqual(run.returncode, 0, run.stderr)

    def heard(self):
        return len(self.texts(self.a, "LISTEN"))

    def test_the_watcher_announces_a_call_it_cant_settle_after_the_limit(self):
        self.claim()
        for name in ("file", "record store"):
            with self.subTest(name):
                before, marks = self.heard(), self.status()["heardUnsettled"]
                self.write_call(THEIRS, live.turn(0, 1, "Line"), name="stuck-" + name.split()[0])
                bad = self.source if name == "file" else Path(self.a.state, "live-intake", "meta")
                bad.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                if name != "file":
                    bad.mkdir(mode=0o700, exist_ok=True)
                mode = bad.stat().st_mode & 0o777
                bad.chmod(0)
                try:
                    self.watch_limit(60)
                    self.assertEqual(self.heard(), before)
                    self.assertEqual(self.status()["unsettledCalls"], 1)
                    self.watch_limit(0.01)
                    self.watch_limit(0.01)
                    self.assertEqual(self.heard(), before + 1)
                finally:
                    bad.chmod(mode)
                self.assertIn("was not settled in time", self.log())
                self.assertEqual(self.status()["heardUnsettled"], marks + 1)
                self.watch()
                self.watch()
                self.assertEqual((set(self.stored()), self.heard()), ({None}, before + 1))

    def timed_tee(self, secs, *names):
        begin = time.monotonic()
        text = "".join(json.dumps({"event": "line", "session": n, "text": str(i)}) + "\n" for i, n in enumerate(names))
        out = self.tee(text, FLEET_LIVE_ROUTE_WAIT_SECS=str(secs))
        return [json.loads(line)["session"] for line in out.splitlines()], time.monotonic() - begin

    def test_tee_waits_once_per_call_and_settled_calls_dont_wait(self):
        self.claim()
        self.write_call(OURS, live.turn(0, 1, "Line"), name="known")
        self.watch()
        for n in range(4):
            self.write_call(OURS, live.turn(0, 1, "Line"), name="open-%d" % n)
        self.source = Path(self.src, "*.jsonl")
        names = ["open-0", "open-1", "open-2", "open-3", "open-0", "known"]
        out, took = self.timed_tee(2, *names)
        self.assertEqual((out[0], sorted(out)), ("known", sorted(names)))
        self.assertLess(took, 5)
        self.write_call(OURS, live.turn(0, 1, "Line"), name="no-mark")
        shutil.rmtree(str(Path(self.a.state, "live-nudge", "heard")))
        Path(self.a.state, "live-nudge", "heard").write_text("not a folder")
        out, took = self.timed_tee(2, *["no-mark"] * 5)
        self.assertEqual(out, ["no-mark"] * 5)
        self.assertGreater(took, 1.9)
        self.assertLess(took, 5)

    def test_tee_does_not_read_the_settings_for_every_line(self):
        self.claim()
        self.write_call(OURS, live.turn(0, 1, "Line"), name="known")
        self.watch()
        out, took = self.timed_tee(2, *["known"] * 5000)
        self.assertEqual(len(out), 5000)
        self.assertLess(took, 10)  # 40 s when every line reads them

    def test_a_forwarded_call_that_waits_is_reported_where_routing_was_never_on(self):
        for fleet in (self.a, self.b):
            Path(fleet.state, "account-routing.json").unlink()
        self.write_call(None, live.turn(0, 1, "Line"))
        self.run_cli("ingest", str(self.source), "--to", "bravo")
        cid = self.new_id()
        self.watch()
        self.assertEqual(self.waiting_lines(), [])
        self.assertFalse(Path(self.a.state, "account-routing").exists())
        self.edit_meta(cid, owed_since=time.time() - 300)
        self.watch()
        self.watch()
        line, = self.waiting_lines()
        self.assertIn("bravo calls=1 items=0", line)
        self.rounds()
        self.watch()
        self.assertEqual((len(self.waiting_lines()), len(self.waiting_lines("arrived"))), (1, 1))

    def test_status_says_what_is_really_routed(self):
        nudge, relay_json = Path(self.a.state, "live-nudge.json"), Path(self.a.state, "relay.json")
        good = relay_json.read_text()
        self.assertEqual(self.status()["routed"], {"mail and chat": True, "calls": True})
        self.assertIn("\ncalls: routed\n", self.inbox(self.a, "routing", "status").stdout)
        for text in ("{}", '{"inbox": true, "inboxLocal": false}'):
            nudge.write_text(text)
            self.assertEqual(self.status()["routed"], {"mail and chat": True, "calls": False})
            self.assertIn("\ncalls: not routed, they stay here", self.inbox(self.a, "routing", "status").stdout)
        nudge.write_text('{"inbox": true}')
        relay_json.write_text(json.dumps(dict(json.loads(good), peers={})))
        self.assertEqual(self.status()["routed"], {"mail and chat": False, "calls": False})
        relay_json.write_text(good)
        self.routing(self.a, "{}")
        self.assertEqual(self.status()["routed"], {"mail and chat": False, "calls": False})


for _name in dir(items.TestItems):
    if _name.startswith("test_"):
        setattr(TestFaults, _name, None)


if __name__ == "__main__":
    unittest.main()
