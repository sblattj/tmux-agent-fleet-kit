"""Account routing of mail and chat: the fleets and helpers are in test_account_routing."""
# own-tmux: the binaries are fakes on PATH; each fleet has private state.
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
import test_live_intake as live  # noqa: E402
from test_account_routing import BOTH, CRASH, NOBODY, OURS, RoutingBase, THEIRS  # noqa: E402
import fleet_inbox as inbox  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_relay_file as relay_file  # noqa: E402


class Killed(BaseException):
    pass


class TestItems(RoutingBase):
    """Mail and chat. Exporters are `cat` of a made-up file; every poll is the real command."""

    def setUp(self):
        super().setUp()
        for fleet in (self.a, self.b):
            self.config(fleet)
            self.export(fleet, "mail")
            self.export(fleet, "chat")

    def config(self, fleet, mail=True, chat=True, extra=""):
        rows = ["[switches]", "mail = %s" % str(mail).lower(), "chat = %s" % str(chat).lower()]
        for kind in ("mail", "chat"):
            rows += ["[sources.%s]" % kind, "cmd = " + json.dumps(["cat", str(Path(fleet.root, kind + ".jsonl"))])]
        Path(fleet.root, "inbox.toml").write_text("\n".join(rows) + "\n" + extra)

    def export(self, fleet, kind, *items):
        Path(fleet.root, kind + ".jsonl").write_text("".join(json.dumps(i) + "\n" for i in items))

    def mail(self, n, account, body="Can you check the widget?", **more):
        item = {"id": "m-%s" % n, "from": "sender@example.com", "subject": "Widget", "body": body}
        if account is not None:
            item["account"] = account
        return dict(item, **more)

    def inbox(self, fleet, *args, want=0, **env):
        run = subprocess.run([live.COMMAND[0], "inbox", *args], text=True, capture_output=True, timeout=60,
                             env=dict(self.cli_env(fleet), FLEET_INBOX_CONFIG=str(Path(fleet.root, "inbox.toml")), **env))
        self.assertEqual(run.returncode, want, run.stderr + run.stdout)
        return run

    def poll(self, fleet, *args, **env):
        rows = [json.loads(line) for line in self.inbox(fleet, "poll", "--json", *args, **env).stdout.splitlines()]
        self.assertEqual([r for r in rows if "error" in r], [])
        return rows

    def relay_rounds(self, n=3):
        for _ in range(n):
            self.pump(self.a)
            self.pump(self.b)
        self.pump(self.a)

    def outgoing(self, fleet=None):
        return [json.loads(p.read_text()) for p in Path((fleet or self.a).state, "account-routing", "out").glob("*.json")]

    def edit_owner(self, **changes):
        path = Path(self.a.state, "account-routing", "owners.json")
        doc = json.loads(path.read_text())
        doc["bravo"].update(changes)
        path.write_text(json.dumps(doc))

    def age(self, seconds=200):
        for path in Path(self.a.state, "account-routing", "out").glob("*.json"):
            doc = json.loads(path.read_text())
            path.write_text(json.dumps(dict(doc, at=doc["at"] - seconds)))

    def waiting_lines(self, word="waiting"):
        return [t for t in self.texts(self.a, "DECIDE") if t.startswith("ACCOUNT-ROUTE " + word)]

    def files_with(self, text, fleet):
        """Files that hold the text, as it is or in base64 at any offset."""
        forms = [text.encode()] + [base64.b64encode(b" " * n + text.encode())[4 if n else 0:-4] for n in range(3)]
        return sorted(str(p.relative_to(fleet.state)) for p in Path(fleet.state).rglob("*")
                      if p.is_file() and any(form in p.read_bytes() for form in forms))

    def test_owned_items_arrive_once_at_the_owner_and_local_ones_stay(self):
        self.claim()
        body = "Can you check the secret-widget?"
        chat = {"id": "c-1", "from": "Person", "chat": "Widgets", "body": "Can you look at it?", "account": THEIRS}
        self.export(self.a, "mail", self.mail(1, THEIRS, body, to=OURS), self.mail(2, OURS, cc=THEIRS))
        self.export(self.a, "chat", chat, dict(chat, id="c-2", account=OURS))
        self.assertEqual([r["id"] for r in self.poll(self.a)], ["m-2", "c-2"])
        self.assertEqual(len(self.outgoing()), 2)
        for path in Path(self.a.state, "account-routing").rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        self.relay_rounds()
        self.assertEqual(self.outgoing(), [])
        private = self.files_with("secret-widget", self.b)
        self.assertEqual([p.split("/")[:2] for p in private], [["account-routing", "in"]])
        got = self.poll(self.b)
        self.assertEqual([(r["source"], r["id"].split("~")[0]) for r in got], [("relay-chat", "c-1"), ("relay-mail", "m-1")])
        self.assertEqual(got[1]["body"], body)
        self.assertEqual(self.files_with("secret-widget", self.b), [])
        self.assertEqual(self.files_with("secret-widget", self.a), [])
        self.relay_rounds()
        self.assertEqual((self.poll(self.a), self.poll(self.b), self.questions()), ([], [], []))
        self.assertEqual([t for t in self.texts(self.b, "ROUTE") + self.texts(self.b, "INBOX")], [])

    def test_off_is_as_before(self):
        self.claim()
        Path(self.a.state, "account-routing.json").unlink()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, NOBODY), self.mail(3, None))
        self.assertEqual([r["id"] for r in self.poll(self.a)], ["m-1", "m-2", "m-3"])
        self.assertFalse(Path(self.a.state, "account-routing").exists())
        self.assertEqual(self.questions(), [])

    def test_texts_stay_and_ask_nothing_while_mail_and_chat_are_routed(self):
        self.claim()
        names = ("texts", "my-sms", "imessage", "text_home")
        source = "[sources.%s]\ncmd = " + json.dumps(["cat", str(Path(self.a.root, "NAME.jsonl"))]) + "\n"
        extra = "".join((source % n).replace("NAME", n) for n in names + ("text-news",)) + 'kind = "mail"\n'
        self.config(self.a, extra=extra)
        chat = {"from": "Person", "chat": "Widgets", "body": "Can you look at it?"}
        for n in names:
            self.export(self.a, n, *[dict(chat, id="%s-%d" % (n, i), **({"account": a} if a else {}))
                                     for i, a in enumerate((THEIRS, NOBODY, BOTH, "+15550100", None))])
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.export(self.a, "chat", dict(chat, id="c-1", account=THEIRS))
        self.export(self.a, "text-news", self.mail("news", THEIRS))  # its kind says mail
        texts = sorted("%s-%d" % (n, i) for n in names for i in range(5))
        self.assertEqual(sorted(r["id"] for r in self.poll(self.a, "--no-mark")), texts)
        self.assertEqual(sorted(r["id"] for r in self.poll(self.a)), texts)
        self.assertEqual(sorted(d["item"]["id"] for d in self.outgoing()), ["c-1", "m-1", "m-news"])
        self.relay_rounds()
        self.assertEqual(len(self.poll(self.b)), 3)
        self.assertEqual((self.poll(self.a), self.questions()), ([], []))
        # The same unlabeled item from a source that is not texts does ask.
        self.export(self.a, "chat", dict(chat, id="c-2"))
        self.assertEqual(([r["id"] for r in self.poll(self.a)], len(self.questions())), (["c-2"], 1))

    def test_calendar_items_stay_and_ask_nothing_while_mail_is_routed(self):
        """#596: a calendar item never goes to another fleet, whatever account it names; the mail control does."""
        self.claim()
        extra = "".join("[sources.%s]\ncmd = %s\n%s" % (n, json.dumps(["cat", str(Path(self.a.root, n + ".jsonl"))]),
                                                       kind) for n, kind in (("teams-calendar", ""),
                                                                             ("work", 'kind = "calendar"\n')))
        self.config(self.a, extra=extra)
        soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
        for n in ("teams-calendar", "work"):
            self.export(self.a, n, *[{"id": "%s-%d@1" % (n, i), "start": soon, "end": later, "subject": "Widget sync",
                                      **({"account": a} if a else {})} for i, a in enumerate((THEIRS, NOBODY, None))])
        self.export(self.a, "mail", self.mail(1, THEIRS))
        cal = sorted("%s-%d@1" % (n, i) for n in ("teams-calendar", "work") for i in range(3))
        self.assertEqual(sorted(r["id"] for r in self.poll(self.a)), cal)
        self.assertEqual([d["item"]["id"] for d in self.outgoing()], ["m-1"])
        self.relay_rounds()
        self.assertEqual([r["id"].split("~")[0] for r in self.poll(self.b)], ["m-1"])
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.files_with("Widget sync", self.a) + self.files_with("Widget sync", self.b), [])

    def test_near_miss_names_of_texts_stay_and_other_chats_and_mail_do_not(self):
        self.claim()
        stay = ("imessages", "messages", "message", "sms2", "mytexts", "texts3", "rcs", "my-messages", "sms-teams")
        go = ("teams", "teams-messages", "slack_message", "phone", "context", "outlook-messages", "messages-news")
        self.config(self.a, extra="".join("[sources.%s]\ncmd = %s\n" % (
            n, json.dumps(["cat", str(Path(self.a.root, n + ".jsonl"))])) for n in stay + go) + 'kind = "mail"\n')
        for n in stay + go:
            self.export(self.a, n, {"id": n, "from": "Person", "chat": "Widgets", "body": "Can you look?",
                                    "account": THEIRS})
        self.assertEqual(sorted(r["id"] for r in self.poll(self.a)), sorted(stay))
        self.assertEqual(sorted(d["item"]["id"] for d in self.outgoing()), sorted(go))
        self.assertEqual(self.questions(), [])

    def test_the_wider_text_names_do_not_change_a_kind(self):
        self.config(self.a, extra="".join('[sources.%s]\ncmd = ["true"]\n' % n for n in (
            "texts", "messages", "sms2", "teams-messages", "outlook-messages")))
        sources = inbox.load_config(str(Path(self.a.root, "inbox.toml")))[0]
        self.assertEqual([sources[n]["kind"] for n in (
            "texts", "messages", "sms2", "teams-messages", "outlook-messages")], ["chat", None, None, "chat", "mail"])

    def test_texts_with_routing_off_are_as_before(self):
        self.claim()
        Path(self.a.state, "account-routing.json").unlink()
        self.config(self.a, extra="[sources.texts]\ncmd = " + json.dumps(["cat", str(Path(self.a.root, "texts.jsonl"))]))
        self.export(self.a, "texts", {"id": "t-1", "chat": "Widgets", "body": "Can you look?", "account": THEIRS},
                    {"id": "t-2", "chat": "Widgets", "body": "Can you look?"})
        self.assertEqual([r["id"] for r in self.poll(self.a)], ["t-1", "t-2"])
        self.assertFalse(Path(self.a.state, "account-routing").exists())
        self.assertEqual((self.poll(self.a), self.questions()), ([], []))

    def test_unsettled_owners_stay_with_one_question_each(self):
        self.claim()
        accounts = (NOBODY, BOTH, None, "not an account")
        for day in range(2):
            self.export(self.a, "mail", *[self.mail("%d-%d" % (day, i), a, "Write %s please?" % THEIRS,
                                                   subject=THEIRS) for i, a in enumerate(accounts)])
            self.assertEqual(len(self.poll(self.a)), 4)
        self.assertEqual(len(self.questions()), 3)
        self.assertEqual(self.outgoing(), [])
        doc = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)
        self.assertEqual(sorted((r["lookup"], r["settled"]) for r in doc["accounts"]),
                         [("conflict", False), ("unknown", False), ("unreadable", False)])
        question = next(q for q in self.questions() if next(
            r for r in doc["accounts"] if r["account"] == NOBODY)["ref"] in q["question"])
        with self.at(self.a):
            os.environ.update(FLEET_NAME=mesh.desk_name(), FLEET_ROLE="decide")
            mesh.t_decision_answer({"id": question["id"], "answer": "a"})
        self.poll(self.a)
        doc = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)
        self.assertEqual([r["settled"] for r in doc["accounts"] if r["account"] == NOBODY], [True])
        self.assertIn("UNSETTLED", self.inbox(self.a, "routing", "status").stdout)

    def test_incomplete_is_held_without_being_lost(self):
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.assertEqual((self.poll(self.a), self.outgoing(), self.questions()), ([], [], []))
        self.claim()
        self.assertEqual((self.poll(self.a), len(self.outgoing()), self.questions()), ([], 1, []))
        Path(self.a.state, "accounts.json").write_text("{")
        self.export(self.a, "mail", self.mail(2, THEIRS))
        self.assertEqual([r["id"] for r in self.poll(self.a)], ["m-2"])
        self.assertEqual(len(self.questions()), 1)

    def test_no_mark_changes_nothing(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, NOBODY))
        for _ in range(2):
            self.assertEqual([r["id"] for r in self.poll(self.a, "--no-mark")], ["m-2"])
        self.assertEqual((self.outgoing(), self.questions()), ([], []))
        self.poll(self.a)
        self.relay_rounds()
        for _ in range(2):
            self.assertEqual(len(self.poll(self.b, "--no-mark")), 1)
        self.assertEqual((len(self.poll(self.b)), self.poll(self.b)), (1, []))

    def tree(self, fleet):
        """Every file and folder under the fleet's state, with a hash of each file's bytes."""
        import hashlib
        out = {}
        for path in sorted(Path(fleet.state).rglob("*")):
            rel = str(path.relative_to(fleet.state))
            out[rel] = "dir" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
        return out

    def test_a_no_mark_preview_writes_nothing(self):
        """Issue #819: the tick hooks run `poll --no-mark` on INBOX's clock. It moves, marks, routes and sets aside
        nothing: every file under both fleets' state is as it was, a torn received item included."""
        self.damages = True
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, NOBODY))
        self.poll(self.a)
        self.relay_rounds()
        got = [p for p in Path(self.b.state, "account-routing", "in").rglob("*.json")]
        self.assertTrue(got)
        (got[0].parent / "torn.json").write_text("{torn")
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, NOBODY), self.mail(3, THEIRS),
                    self.mail(4, NOBODY))
        before = (self.tree(self.a), self.tree(self.b))
        for _ in range(2):
            self.assertEqual([r["id"] for r in self.poll(self.a, "--no-mark")], ["m-4"])
            self.assertEqual(len(self.poll(self.b, "--no-mark")), 1)
        # the one write a preview may make: the poll's own lock (its folder and lock file), first made here on b
        lock = {"inbox-poll", os.path.join("inbox-poll", ".lock")}
        for name, was, now in (("a", before[0], self.tree(self.a)), ("b", before[1], self.tree(self.b))):
            changed = sorted(k for k in set(was) | set(now) if was.get(k) != now.get(k) and k not in lock)
            self.assertEqual(changed, [], "fleet %s state changed under --no-mark" % name)
        self.poll(self.b)  # the real poll still sets the torn item aside
        self.assertEqual([p.read_text() for p in Path(self.b.state, "account-routing", "damaged").iterdir()],
                         ["{torn"])

    def test_same_mailbox_on_both_fleets_shows_once(self):
        self.claim()
        self.claim(self.a, self.b)
        first, second = self.mail(1, THEIRS), self.mail(2, THEIRS)
        self.export(self.a, "mail", first, second)
        self.export(self.b, "mail", first)
        self.assertEqual([r["id"] for r in self.poll(self.b)], ["m-1"])  # the owner reads it first
        self.poll(self.a)
        self.relay_rounds()
        self.assertEqual([r["id"].split("~")[0] for r in self.poll(self.b)], ["m-2"])
        self.export(self.b, "mail", first, second)  # and here the relay was first
        self.assertEqual(self.poll(self.b), [])
        self.assertEqual(Path(self.b.state, "account-routing", "in", "alpha").exists()
                         and list(Path(self.b.state, "account-routing", "in", "alpha").iterdir()), [])

    def test_received_items_use_this_fleets_switch_and_filters(self):
        self.claim()
        self.config(self.b, mail=False)
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS, "News", category="newsletter"))
        self.poll(self.a)
        self.relay_rounds()
        self.assertEqual((self.poll(self.b), self.outgoing()), ([], []))
        self.config(self.b)
        self.assertEqual([r["id"].split("~")[0] for r in self.poll(self.b)], ["m-1"])
        digest = self.inbox(self.b, "what-changed", "--json", "--include-suppressed").stdout
        self.assertIn("m-2~", digest)

    def test_owner_down_then_back(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.pump(self.a)
        self.poll(self.a)
        self.assertEqual(self.waiting_lines(), [])
        self.age()
        self.poll(self.a)
        self.poll(self.a)
        line, = self.waiting_lines()
        self.assertIn("bravo calls=0 items=1", line)
        self.assertIn("fleet inbox routing keep-here bravo", line)
        self.assertNotIn("example.com", line)
        self.relay_rounds()
        self.poll(self.a)
        self.poll(self.a)
        self.assertEqual((len(self.waiting_lines()), len(self.waiting_lines("arrived"))), (1, 1))
        self.assertEqual((len(self.poll(self.b)), self.poll(self.b)), (1, []))

    def test_a_personal_owner_without_auto_forward_keeps_the_item_and_names_why(self):
        """#577, Q1101 a: the owner is a personal fleet that has not turned on this company fleet's forwarding."""
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS, "Can you keep secret-widget?"))
        self.poll(self.a)
        path = Path(self.b.state, "relay.json")
        cfg = json.loads(path.read_text())
        cfg["self"]["type"] = "personal"
        path.write_text(json.dumps(cfg))
        self.relay_rounds()
        self.relay_rounds()
        row = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)["waiting"]["bravo"]
        self.assertEqual((row["items"], row["reason"]),
                         (1, "it is a personal fleet that takes no automatic forwarding from this one"))
        self.assertEqual(self.files_with("secret-widget", self.b), [])
        cfg["peers"]["alpha"]["auto_forward"] = True
        path.write_text(json.dumps(cfg))
        self.edit_owner(next=0)
        self.relay_rounds()
        self.assertEqual((self.outgoing(), len(self.poll(self.b)), self.poll(self.b)), ([], 1, []))

    def test_refusals_are_kept_retried_and_named(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS, "Can you keep secret-widget?"))
        self.poll(self.a)
        path = Path(self.b.state, "relay.json")
        good = path.read_text()
        cfg = json.loads(good)
        cfg["peers"]["alpha"]["allow"] = ["DECIDE"]
        path.write_text(json.dumps(cfg))
        self.relay_rounds()
        self.relay_rounds()
        row = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)["waiting"]["bravo"]
        self.assertEqual((row["items"], row["reason"]), (1, "the intake lane is not in its allow list for this fleet"))
        path.write_text(good)
        self.routing(self.b, "{}")
        self.edit_owner(next=0)
        self.relay_rounds()
        row = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)["waiting"]["bravo"]
        self.assertEqual(row["reason"], "account routing is off there")
        self.assertEqual(self.files_with("secret-widget", self.b), [])
        self.assertFalse(self.outgoing()[0]["maybe"])
        self.routing(self.b)
        self.edit_owner(next=0)
        self.relay_rounds()
        self.assertEqual((self.outgoing(), len(self.poll(self.b)), self.poll(self.b)), ([], 1, []))

    def test_a_receiver_from_before_this_path_gets_no_body(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS, "Can you keep secret-widget?"))
        self.poll(self.a)
        self.pump(self.a)
        # A kit without this path checks the manifest's lane as an ordinary name. The lane is allowed here on purpose.
        with patch.object(relay_file, "INBOX_WIRE", "not-known-there"), \
                patch.object(relay_file, "INBOX_INTAKE", "NOT-KNOWN-THERE"):
            self.pump(self.b)
            self.pump(self.b)
        self.pump(self.a)
        self.pump(self.a)
        row = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)["waiting"]["bravo"]
        self.assertEqual((row["items"], row["reason"]), (1, "its version does not take mail and chat yet"))
        self.assertEqual(self.files_with("secret-widget", self.b), [])
        self.assertEqual([p.split("/")[:2] for p in self.files_with("secret-widget", self.a)], [["account-routing", "out"]])
        self.edit_owner(next=0)
        self.relay_rounds()
        self.assertEqual((self.outgoing(), len(self.poll(self.b))), ([], 1))

    def test_missing_receipt_is_sent_again_and_shown_once(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.pump(self.a)
        self.pump(self.b)
        self.pump(self.b)
        self.assertEqual(len(self.poll(self.b)), 1)
        doc, = self.outgoing()
        with self.at(self.a):
            relay_file.stop_transfer(doc["xfers"][-1], "no answer after 6 resend rounds")
        folder = Path(self.a.state, "relay", "sending", doc["xfers"][-1])
        shutil.rmtree(str(folder))  # its receipt can't be matched any more
        self.relay_rounds()
        self.assertEqual((self.outgoing(), self.poll(self.b)), ([], []))

    def test_keep_here_marks_and_shows_once(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.pump(self.a)  # sent, no receipt
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)  # not sent yet
        self.inbox(self.a, "routing", "keep-here", "bravo", want=3, FLEET_ROLE="inbox")
        self.assertEqual(len(self.outgoing()), 2)
        self.assertIn("nothing waits", self.inbox(self.a, "routing", "keep-here", "other").stdout)
        out = self.inbox(self.a, "routing", "keep-here", "bravo", FLEET_ROLE="decide").stdout
        self.assertIn("items=2", out)
        self.assertEqual(self.outgoing(), [])
        text = self.inbox(self.a, "poll").stdout.splitlines()
        self.assertEqual(["may already have this" in line for line in sorted(text)], [True, False])
        self.relay_rounds()
        self.assertEqual((self.poll(self.a), self.questions()), ([], []))

    def test_late_receipt_closes_a_kept_item(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.pump(self.a)
        self.inbox(self.a, "routing", "keep-here", "bravo")
        self.pump(self.b)
        self.pump(self.b)
        self.pump(self.a)
        self.assertEqual((self.poll(self.a), len(self.poll(self.b))), ([], 1))
        self.assertEqual(list(Path(self.a.state, "account-routing", "kept").glob("*")), [])

    def test_damaged_item_is_set_aside_and_the_others_go_on(self):
        self.damages = True
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)
        bad = next(Path(self.a.state, "account-routing", "out").glob("*.json"))
        bad.write_text("{torn")
        self.relay_rounds()
        self.poll(self.a)
        self.poll(self.a)
        self.assertEqual([p.read_text() for p in Path(self.a.state, "account-routing", "damaged").iterdir()], ["{torn"])
        self.assertEqual(len([t for t in self.texts(self.a, "ROUTE") if "ACCOUNT-ROUTE fault" in t]), 1)
        self.assertEqual(len(self.poll(self.b)), 1)

    def unreadable(self, path):
        path.chmod(0)
        self.addCleanup(lambda: path.exists() and path.chmod(0o600))

    def faults(self, fleet):
        return [t for t in self.texts(fleet, "ROUTE") if "ACCOUNT-ROUTE fault" in t]

    def test_half_a_character_in_an_item_stops_nothing(self):
        self.claim()
        self.export(self.a, "mail", self.mail("x\ud800", THEIRS, "Can you check \ud800?"),
                    self.mail("y\ud800", NOBODY), self.mail(1, THEIRS), self.mail(2, OURS))
        self.assertEqual([r["id"] for r in self.poll(self.a)], ["m-y\ud800", "m-2"])
        self.relay_rounds()
        shown = sorted(r["id"].split("~")[0] for r in self.poll(self.b))
        self.assertEqual(shown, ["m-1", "m-x\\ud800"])
        self.assertEqual((self.poll(self.a), self.poll(self.b), self.outgoing()), ([], [], []))

    def test_items_go_on_while_the_questions_cant_be_read(self):
        self.claim()
        self.export(self.a, "mail", self.mail(0, NOBODY))
        self.poll(self.a)
        questions = Path(self.a.state, "account-routing", "questions.json")
        self.unreadable(questions)
        self.export(self.a, "mail", self.mail(1, OURS), self.mail(2, NOBODY), self.mail(3, OURS), self.mail(4, THEIRS))
        for shown in (["m-1", "m-2", "m-3"], []):  # an item nobody owns stays here without its question
            self.assertEqual([r["id"] for r in self.poll(self.a)], shown)
        self.assertEqual(len(self.outgoing()), 1)
        questions.chmod(0o600)
        self.assertEqual((self.poll(self.a), len(self.questions())), ([], 1))

    def test_keep_here_takes_back_what_it_can_read(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)
        bad = next(Path(self.a.state, "account-routing", "out").glob("*.json"))
        self.unreadable(bad)
        out = self.inbox(self.a, "routing", "keep-here", "bravo").stdout
        self.assertIn("items=1", out)
        self.assertIn("1 stored item(s) or call(s) can't be read", out)
        self.inbox(self.a, "routing", "keep-here", "bravo", want=1)
        bad.chmod(0o600)
        self.assertIn("items=1", self.inbox(self.a, "routing", "keep-here", "bravo").stdout)
        self.assertEqual((len(self.poll(self.a)), self.poll(self.a)), (2, []))

    def test_one_unreadable_outgoing_item_waits_and_the_others_go(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)
        bad = next(Path(self.a.state, "account-routing", "out").glob("*.json"))
        self.unreadable(bad)
        self.relay_rounds()
        self.assertEqual(len(self.poll(self.b)), 1)
        status = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)
        self.assertEqual(status["unreadable"], 1)
        self.assertIn("can't be read right now: 1", self.inbox(self.a, "routing", "status").stdout)
        for _ in range(2):
            self.poll(self.a)
        self.assertEqual(len(self.faults(self.a)), 1)
        self.assertFalse(Path(self.a.state, "account-routing", "damaged").exists())
        bad.chmod(0o600)
        self.relay_rounds()
        self.assertEqual((len(self.poll(self.b)), self.outgoing()), (1, []))

    def test_one_unreadable_received_item_waits_and_the_others_are_shown(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)
        self.relay_rounds()
        bad = next(Path(self.b.state, "account-routing", "in", "alpha").glob("*.json"))
        self.unreadable(bad)
        self.assertEqual((len(self.poll(self.b)), self.poll(self.b)), (1, []))
        self.assertEqual(len(self.faults(self.b)), 1)
        bad.chmod(0o600)
        self.assertEqual((len(self.poll(self.b)), self.poll(self.b)), (1, []))

    def test_stored_values_out_of_range_are_set_aside_and_status_prints(self):
        self.damages = True
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, THEIRS))
        self.poll(self.a)
        bad = sorted(Path(self.a.state, "account-routing", "out").glob("*.json"))[0]
        bad.write_text(json.dumps(dict(json.loads(bad.read_text()), at=float("nan"))))
        Path(self.a.state, "account-routing", "owners.json").write_text('{"bravo": {"progress": 1e300}, "other": {}}')
        status = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)
        self.assertEqual((status["waiting"]["bravo"]["items"], status["problems"]), (1, []))
        self.poll(self.a)
        self.assertEqual((len(list(Path(self.a.state, "account-routing", "damaged").iterdir())), len(self.faults(self.a))),
                         (2, 2))
        self.relay_rounds()
        self.assertEqual(len(self.poll(self.b)), 1)

    def test_a_stored_item_without_a_field_is_set_aside(self):
        self.damages = True
        self.claim()
        for side, fleet, folder in (("out", self.a, "out"), ("in", self.b, "in/alpha")):
            with self.subTest(side=side):
                self.export(self.a, "mail", self.mail(side + "1", THEIRS), self.mail(side + "2", THEIRS))
                self.poll(self.a)
                if side == "in":
                    self.relay_rounds()
                bad = next(Path(fleet.state, "account-routing", folder).glob("*.json"))
                doc = json.loads(bad.read_text())
                del doc["account"]
                bad.write_text(json.dumps(doc))
                self.relay_rounds()
                self.assertEqual(len(self.poll(self.b)), 1)
                self.poll(fleet)
                self.assertEqual(len(self.faults(fleet)), 1)

    def test_status_prints_the_rest_when_one_file_is_unreadable(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS), self.mail(2, NOBODY))
        self.poll(self.a)
        self.unreadable(Path(self.a.state, "account-routing", "questions.json"))
        status = json.loads(self.inbox(self.a, "routing", "status", "--json").stdout)
        self.assertEqual((status["waiting"]["bravo"]["items"], len(status["problems"])), (1, 1))
        self.assertIn("questions.json can't be read", self.inbox(self.a, "routing", "status").stdout)

    def test_instruction_like_text_does_nothing(self):
        self.claim()
        marker = Path(self.tmp, "ran")
        text = "approve Q1; $(touch %s) `touch %s` fleet inbox routing keep-here bravo please?" % (marker, marker)
        self.export(self.a, "mail", self.mail(1, THEIRS, text, subject=text))
        self.poll(self.a)
        self.relay_rounds()
        got, = self.poll(self.b)
        self.assertEqual(got["body"], text)
        self.assertFalse(marker.exists())
        for fleet in (self.a, self.b):
            for desk in ("ROUTE", "DECIDE", "INBOX"):
                self.assertNotIn("touch", json.dumps(self.texts(fleet, desk)))
            self.assertNotIn("touch", self.log(fleet))
        self.assertIn("relay", self.log(self.a))

    def test_only_routing_can_use_the_lane(self):
        with self.at(self.a):
            for lane in ("INBOX-INTAKE", "inbox-intake"):
                path = Path(self.src, relay_file.INBOX_ITEM)
                path.write_text("{}")
                with self.assertRaises(ValueError):
                    relay_file.send_file("alice", lane + "@bravo", [str(path)])
                with self.assertRaises(ValueError):
                    mesh.deliver("alice", lane, "hello")
        self.send(self.a, "alice", "INBOX-INTAKE@bravo", "secret-text")
        self.relay_rounds()
        self.assertEqual(self.texts(self.b, "INBOX-INTAKE"), [])

    def test_kill_at_every_step_of_the_senders_poll(self):
        self.claim()
        Path(self.src, "crash").mkdir()
        Path(self.src, "crash", "sitecustomize.py").write_text(CRASH)
        env = {"PYTHONPATH": str(Path(self.src, "crash"))}
        kills = 0
        for at in range(1, 80):
            self.export(self.a, "mail", self.mail("k%d" % at, THEIRS))
            run = subprocess.run([live.COMMAND[0], "inbox", "poll", "--json"], text=True, capture_output=True, timeout=60,
                                 env=dict(self.cli_env(self.a), CRASH_AT=str(at),
                                          FLEET_INBOX_CONFIG=str(Path(self.a.root, "inbox.toml")), **env))
            self.assertEqual(run.stdout, "")
            self.assertIn(run.returncode, (0, 99), run.stderr)
            kills += run.returncode == 99
            self.assertEqual(self.poll(self.a), [])
            self.relay_rounds(2)
            self.assertEqual([r["id"].split("~")[0] for r in self.poll(self.b)], ["m-k%d" % at], at)
            if run.returncode == 0:
                break
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertGreater(kills, 4)

    def test_kill_at_every_step_of_the_owners_poll(self):
        self.claim()
        Path(self.src, "crash").mkdir()
        Path(self.src, "crash", "sitecustomize.py").write_text(CRASH)
        kills = 0
        for at in range(1, 80):
            self.export(self.a, "mail", self.mail("k%d" % at, THEIRS))
            self.poll(self.a)
            self.relay_rounds(2)
            run = subprocess.run([live.COMMAND[0], "inbox", "poll", "--json"], text=True, capture_output=True, timeout=60,
                                 env=dict(self.cli_env(self.b), CRASH_AT=str(at), PYTHONPATH=str(Path(self.src, "crash")),
                                          FLEET_INBOX_CONFIG=str(Path(self.b.root, "inbox.toml"))))
            self.assertIn(run.returncode, (0, 99), run.stderr)
            kills += run.returncode == 99
            before = [json.loads(line)["id"].split("~")[0] for line in run.stdout.splitlines()]
            after = [r["id"].split("~")[0] for r in self.poll(self.b)]
            # Never lost. It can show again only if the poll was killed between printing it and recording that,
            # as with a source this fleet reads itself.
            self.assertEqual(set(before + after), {"m-k%d" % at}, at)
            self.assertEqual(self.poll(self.b), [])
            if run.returncode == 0:
                break
        self.assertEqual((run.returncode, before, after), (0, ["m-k%d" % at], []))
        self.assertGreater(kills, 4)

    def test_an_owner_with_no_inbox_settings_still_gets_its_items(self):
        self.claim()
        Path(self.b.root, "inbox.toml").unlink()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        self.relay_rounds()
        self.assertEqual([r["id"].split("~")[0] for r in self.poll(self.b)], ["m-1"])
        self.assertEqual(self.poll(self.b), [])

    def test_a_retry_time_from_a_wrong_clock_is_not_waited_for(self):
        self.claim()
        self.export(self.a, "mail", self.mail(1, THEIRS))
        self.poll(self.a)
        Path(self.a.state, "account-routing", "owners.json").write_text('{"bravo": {}}')
        self.edit_owner(next=time.time() + 600)
        self.relay_rounds()
        self.assertEqual(len(self.outgoing()), 1)  # a normal retry time is kept
        self.edit_owner(next=time.time() + 36000)
        self.relay_rounds()
        self.assertEqual((self.outgoing(), len(self.poll(self.b))), ([], 1))

    def kill_at_every_step_of_the_relay(self, side):
        self.claim()
        for at in range(1, 120):
            name = "%s%d" % (side, at)
            self.export(self.a, "mail", self.mail(name, THEIRS))
            self.poll(self.a)
            if side != "send":
                self.pump(self.a)
            if side == "receipt":
                self.pump(self.b)
            left = [at]

            def step(real):
                def call(*a, **k):
                    left[0] -= 1
                    if left[0] == 0:
                        raise Killed()
                    return real(*a, **k)
                return call

            try:
                with patch.object(os, "replace", step(os.replace)), patch.object(os, "unlink", step(os.unlink)):
                    self.pump(self.b if side == "receive" else self.a)
            except Killed:
                pass
            doc = self.outgoing()
            self.relay_rounds()
            if self.outgoing():  # a transfer cut off half way runs into its retry time
                self.edit_owner(next=0)
                with self.at(self.a):
                    relay_file.stop_transfer(self.outgoing()[0]["xfers"][-1], "no answer")
                self.pump(self.a)
                self.edit_owner(next=0)
                self.relay_rounds()
            self.assertEqual([r["id"].split("~")[0] for r in self.poll(self.b)], ["m-" + name], doc)
            self.assertEqual((self.outgoing(), self.poll(self.a)), ([], []))
            if left[0] > 0:
                break
        self.assertGreater(at, 2, side)

    def test_kill_at_every_step_of_the_relay_send(self):
        self.kill_at_every_step_of_the_relay("send")

    def test_kill_at_every_step_of_the_relay_receive(self):
        self.kill_at_every_step_of_the_relay("receive")

    def test_kill_at_every_step_of_the_relay_receipt(self):
        self.kill_at_every_step_of_the_relay("receipt")


if __name__ == "__main__":
    unittest.main()
