#!/usr/bin/env python3
"""OUTBOX's Outlook on the web channel (issue #944): an email draft names its recipients and subject on the card, is
staged by the kit in its own tab and read back, and goes out only on the human's own send N through OUTBOX.

Everything runs through the real `fleet outbox` against scratch state. The browser cases use their own headless test
browser (own profile and debug port, --use-mock-keychain --password-store=basic, stopped in tearDownClass and at exit;
the binary comes from test_auth_idp_front.find_browser, which never picks Google Chrome) with a fixture compose page
served from 127.0.0.1. cdp-toolkit is a stdio MCP shim (test/fixtures/outlook_web/fake_cdp_mcp) set as FLEET_CDP_CLI,
which drives only that test browser. A press of the fixture's Send button only counts. The human's browser, its debug port
and real mail are never touched. Addresses use example.com.

Skipped (the browser cases only) when no Chromium-family browser is found; FLEET_TEST_BROWSER names one.
usage: test_outbox_outlook_web.py [unittest args]"""
import atexit
import json
import shlex
import signal
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import http.server

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import loopback_httpd  # noqa: E402
import outbox_living_base as base  # noqa: E402
import test_auth_idp_front as IDP  # noqa: E402  (as a module: its Browser and find_browser only)

FIX = HERE / "fixtures" / "outlook_web"
SHIM = FIX / "fake_cdp_mcp"
TO, TO2 = "pat@example.com", "Lee.Smith@example.com"
SUBJECT = "Quarterly numbers, final"
TEXT = "Hi both,\n\nthe numbers are in the sheet. \u00e9t\u00e9 \U0001F44D\nSee you Thursday.\n"


class Mail:
    """The fixture page's server: its mode, and every press of its Send button."""

    def __init__(self):
        self.mode, self.presses = {}, []
        page = (FIX / "compose.html").read_bytes()
        mail = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.split("?")[0] != "/mail/deeplink/compose":
                    self.send_error(404)
                    return
                body = page.replace(b"/*MODE*/{}", json.dumps(mail.mode).encode())
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if self.path == "/pressed":
                    mail.presses.append(json.loads(self.rfile.read(n)))
                self.send_response(204)
                self.end_headers()

        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.host = "http://127.0.0.1:%d" % self.srv.server_address[1]


class Outlook(unittest.TestCase):
    """Scratch outbox state with the Outlook channel configured. No browser."""
    argv, fleet, ledger, row = base.LivingBase.argv, base.LivingBase.fleet, base.LivingBase.ledger, base.LivingBase.row
    preview, approve, send, card = base.LivingBase.preview, base.LivingBase.approve, base.LivingBase.send, base.LivingBase.card
    lines = base.LivingBase.lines
    host = "http://127.0.0.1:9"  # no browser case: nothing listens there and nothing may open it

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="outbox-outlook-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state, self.config, self.art = self.root / "state", self.root / "outbox.json", self.root / "cdp"
        for d in (self.state, self.art, self.root / "tmux"):
            d.mkdir()
        self.odir = self.state / "outbox"
        (self.root / "adapter.py").write_text(base.ADAPTER)
        self.env = base.no_host_tick({k: v for k, v in os.environ.items() if k not in (
            "FLEET_ROLE", "FLEET_NAME", "FLEET_BIN", "FLEET_NOW", "FLEET_DECIDE", "FLEET_ROUTE", "TMUX", "TMUX_PANE",
            "CDP_BASE", "CDP_PORT")}, str(self.root))
        self.env.update(FLEET_STATE=str(self.state), FLEET_OUTBOX_CONFIG=str(self.config), FLEET_OUTBOX_TIMEOUT="60",
                        FIXTURE=str(self.root), TMUX_TMPDIR=str(self.root / "tmux"), PYTHONDONTWRITEBYTECODE="1",
                        FLEET_TMUX_SOCKET="outbox-outlook-%d" % os.getpid(), CDP_ARTIFACT_DIR=str(self.art),
                        FLEET_CDP_CLI="%s %s" % (shlex.quote(sys.executable), shlex.quote(str(SHIM))), OUTLOOK_TEST_DIR=str(self.root),
                        OUTLOOK_TEST_CDP=getattr(self, "cdp", "http://127.0.0.1:9"),
                        FLEET_OUTLOOK_WAIT="15", FLEET_OUTLOOK_CLOSE_WAIT="5")
        (self.root / "receipt").write_text('{"sent":true,"mid":"teams-mid"}')
        (self.root / "rc").write_text("0")
        (self.root / "list.json").write_text("[]")
        self.configure()

    def configure(self, switch=True, builtin=("outlook",), **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        cfg = {"switches": {"teams": True, "outlook": switch}, "copy": {"command": run + ["copy", "{body_file}"]},
               "send": {"enabled": True, "apps": [], "builtin": list(builtin), "snapshot": True,
                        "command": run + ["send", "{id}", "{approval_file}"], "unconfirmed_exit": [3]},
               "outlook": {"host": self.host}, **top}
        self.config.write_text(json.dumps(cfg))

    def ready(self, mid="m1", to=TO + "," + TO2, subject=SUBJECT, text=TEXT, rc=0):
        topic = ["--topic", subject] if subject is not None else []
        out = self.fleet("add", mid, "--chat", "Pat and Lee", "--app", "outlook", "--thread", to, *topic,
                         "--text-file", "-", text=text, rc=rc)
        if rc == 0:
            self.fleet("verify", mid)
        return out

    def calls(self):
        return self.lines("shim-calls")

    # ---- the card and what send N approves (no browser)

    def test_the_card_names_the_recipients_and_the_subject(self):
        self.ready()
        card, _number = self.card("m1")
        self.assertIn("Subject: " + SUBJECT, card)
        self.assertIn("Goes to: an email to 2 people", card)
        self.assertIn(TO, card)
        shown = self.preview("m1")
        self.assertEqual((shown["subject"], shown["delivery"]["way"]), (SUBJECT, "send"))

    def test_a_new_subject_or_recipient_needs_a_new_card(self):
        self.ready()
        first = self.preview("m1")
        self.fleet("add", "m1", "--chat", "Pat and Lee", "--app", "outlook", "--thread", TO + "," + TO2,
                   "--topic", "Quarterly numbers, draft")
        self.fleet("verify", "m1")
        second = self.preview("m1")
        self.assertNotEqual(first["version"], second["version"])
        self.assertEqual(second["subject"], "Quarterly numbers, draft")
        self.fleet("add", "m1", "--chat", "Pat and Lee", "--app", "outlook", "--thread", TO,
                   "--topic", "Quarterly numbers, draft")
        self.fleet("verify", "m1")
        self.assertNotEqual(second["version"], self.preview("m1")["version"])

    def test_off_by_default_nothing_opens(self):
        for switch, builtin in ((False, ("outlook",)), (True, ())):
            with self.subTest(switch=switch, builtin=builtin):
                self.configure(switch=switch, builtin=builtin)
                mid = "off%d%d" % (switch, len(builtin))
                self.ready(mid)
                self.assertEqual(self.preview(mid)["delivery"]["way"], "copy")
                out = self.fleet("stage", mid, rc=1)
                self.assertEqual(self.row(mid)["state"], "verified")
                self.assertIn("outlook switch is off", out)
        self.assertEqual(self.calls(), [])

    def test_a_draft_without_addresses_or_a_subject_is_refused(self):
        self.ready("bad1", to="Pat")
        self.assertIn("isn't a list of email addresses", self.fleet("stage", "bad1", rc=1))
        self.ready("bad2", subject=None)
        self.assertIn("--topic SUBJECT", self.fleet("stage", "bad2", rc=1))
        self.configure(outlook={"host": "https://mail.example.com"})
        self.ready("bad3")
        self.assertIn("outlook.host must be", self.fleet("stage", "bad3", rc=1))
        self.assertEqual(self.calls(), [])

    def test_an_approved_draft_that_was_never_staged_sends_nothing(self):
        self.ready()
        self.approve("m1")
        self.assertIn("stage the draft", self.send("m1", rc=1))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.row("m1")["state"], "verified")

    def test_other_apps_keep_their_fingerprint_fields(self):
        sys.path.insert(0, str(HERE.parent / "lib"))
        import fleet_outbox
        self.assertNotIn("subject", fleet_outbox.content("teams", "Pat", "t-1", "0" * 64, [], None, subject="a topic"))
        self.assertEqual(fleet_outbox.content("outlook", "Pat", TO, "0" * 64, [], None, subject=SUBJECT)["subject"], SUBJECT)


BROWSER = None


def _stop_browser():
    global BROWSER
    if BROWSER is not None:
        BROWSER.close()
        BROWSER = None


atexit.register(_stop_browser)  # the trap on exit: the test browser never outlives the run
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a per-file timeout's TERM runs the atexit stop too


@unittest.skipUnless(IDP.find_browser(), "no Chromium-family test browser (FLEET_TEST_BROWSER names one)")
class OutlookInBrowser(Outlook):
    """The stage and the send against the fixture compose page, in the test's own headless browser."""

    @classmethod
    def setUpClass(cls):
        global BROWSER
        binary = IDP.find_browser()
        assert "Google Chrome" not in binary
        BROWSER = IDP.Browser(binary)
        cls.browser, cls.cdp = BROWSER, BROWSER.base
        assert cls.cdp != os.environ.get("CDP_BASE")  # its own port 0, never the human's browser
        cls.mail = Mail()
        cls.host = cls.mail.host
        print("outlook-web: test browser %s on %s" % (binary, cls.cdp), file=sys.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.mail.srv.shutdown()
        _stop_browser()

    def setUp(self):
        super().setUp()
        self.mail.mode, self.mail.presses[:] = {}, []
        for t in self.browser.pages():
            if t.get("url", "").startswith(self.host):
                self.browser.close_tab(t["id"])

    def box(self, tab):
        return json.loads(self.browser.eval(tab, """JSON.stringify((() => {
            const b = document.querySelector('[aria-label="Message body"]');
            return {open: !!b, body: b ? b.innerText : null,
                    subject: (document.querySelector('[aria-label="Add a subject"]') || {}).value || null,
                    to: [...document.querySelectorAll('[aria-label="To"] [title]')].map((x) => x.title)};
        })())"""))

    def staged(self, mid="m1", **kw):
        self.ready(mid, **kw)
        out = self.fleet("stage", mid)
        self.assertIn("OK %s staged" % mid, out)
        return self.row(mid)["stagedTab"]

    def assert_argv_private(self):
        for line in self.lines("shim-argv"):
            for secret in ("pat@", "lee.smith@", "Quarterly", "numbers"):
                self.assertNotIn(secret, line.lower() if "@" in secret else line)

    def test_stage_puts_the_draft_in_the_kits_own_tab_and_reads_it_back(self):
        tab = self.staged()
        row = self.row("m1")
        self.assertEqual((row["state"], row["stagedSurface"]), ("staged", "tab"))
        self.assertTrue((self.art / ("origin-chrome-%s.json" % tab)).exists())
        box = self.box(tab)
        self.assertEqual(sorted(x.lower() for x in box["to"]), sorted([TO, TO2.lower()]))
        self.assertEqual(box["subject"], SUBJECT)
        # innerText adds blank lines at block edges, so only the words and their order are compared here; the
        # kit's own read-back (exact lines) is what refused or passed the stage
        self.assertEqual([x for x in box["body"].replace("\u00a0", " ").split("\n") if x.strip()],
                         [x for x in TEXT.split("\n") if x.strip()])
        self.assertEqual([json.loads(x) for x in self.lines("shim-new")], [{"label": "outbox-m1", "focus": False}])
        self.assertEqual(self.mail.presses, [])  # a stage never sends
        self.assert_argv_private()

    def test_send_n_presses_send_once_and_records_sent_unverified(self):
        tab = self.staged()
        self.approve("m1")
        out = self.send("m1")
        self.assertIn("WARN sent m1 (message outlook-press-", out)  # sent, but the kit says it can't prove arrival
        self.assertIn("can't prove the email arrived", out)
        self.assertEqual(len(self.mail.presses), 1)
        pressed = self.mail.presses[0]
        self.assertEqual((sorted(x.lower() for x in pressed["to"]), pressed["subject"]), (sorted([TO, TO2.lower()]), SUBJECT))
        row = self.row("m1")
        self.assertEqual(row["state"], "sent")
        self.assertTrue(row["messageId"].startswith("outlook-press-"))
        self.assertIn("sent-unverified", row.get("flag", ""))
        self.assertFalse(self.box(tab)["open"])
        self.send("m1", rc=1)  # spent: never a second press
        self.assertEqual(len(self.mail.presses), 1)
        self.assert_argv_private()

    def test_a_box_changed_after_the_stage_is_never_sent(self):
        for what, js in (("text", "document.querySelector('[aria-label=\"Message body\"]').append(' and more')"),
                         ("subject", "document.querySelector('[aria-label=\"Add a subject\"]').value = 'Other'"),
                         ("recipients", "document.querySelector('[aria-label=\"To\"] [title]').remove()"),
                         ("cc", "const s = document.createElement('span'); s.title = 'boss@example.com';"
                                " document.querySelector('[aria-label=\"Cc\"]').appendChild(s)")):
            with self.subTest(changed=what):
                mid = "c" + what[:3]
                tab = self.staged(mid)
                self.approve(mid)
                self.browser.eval(tab, js)
                out = self.send(mid, rc=None)
                self.assertIn("doesn't hold exactly the approved recipients, subject and text", out)
                self.assertNotIn("Quarterly", out)
                self.assertEqual(self.mail.presses, [])
                self.assertIn(self.row(mid)["state"], ("staged", "verified"))

    def test_a_tab_with_no_origin_record_is_refused(self):
        (self.root / "no-origin").touch()
        self.ready()
        self.assertIn("no cdp-toolkit origin record", self.fleet("stage", "m1", rc=1))
        self.assertEqual(self.row("m1")["state"], "verified")

    def test_a_staged_tab_that_lost_its_origin_record_is_not_pressed(self):
        tab = self.staged()
        self.approve("m1")
        (self.art / ("origin-chrome-%s.json" % tab)).unlink()
        self.assertIn("no cdp-toolkit origin record", self.send("m1", rc=None))
        self.assertEqual(self.mail.presses, [])

    def test_a_page_that_changes_the_draft_is_refused_at_stage(self):
        for mode, words in (({"sig": True}, "isn't empty"), ({"extra": "boss@example.com"}, "differs: recipients"),
                            ({"cc": "boss@example.com"}, "differs: cc")):
            with self.subTest(mode=mode):
                self.mail.mode = mode
                mid = "p" + "".join(sorted(mode))
                self.ready(mid)
                out = self.fleet("stage", mid, rc=1)
                self.assertIn(words, out)
                self.assertNotIn("boss@", out)
                self.assertEqual(self.row(mid)["state"], "verified")
        self.assertEqual(self.mail.presses, [])

    def test_a_slow_compose_box_is_waited_for(self):
        self.mail.mode = {"late": 1500}
        tab = self.staged()
        self.assertEqual(self.box(tab)["subject"], SUBJECT)

    def test_a_box_that_stays_open_after_send_is_unclear(self):
        self.mail.mode = {"stuck": True}
        self.staged()
        self.approve("m1")
        self.send("m1", rc=None)
        self.assertEqual((self.row("m1")["state"], len(self.mail.presses)), ("delivery-unclear", 1))

    def test_no_send_button_sends_nothing(self):
        self.mail.mode = {"nosend": True}
        self.staged()
        self.approve("m1")
        self.assertIn("no single Send button", self.send("m1", rc=None))
        self.assertEqual(self.mail.presses, [])
        self.assertNotEqual(self.row("m1")["state"], "sent")

    def test_replace_closes_the_old_agent_tab_and_stages_anew(self):
        old = self.staged()
        self.assertIn("already staged", self.fleet("stage", "m1", rc=1))
        self.fleet("stage", "m1", "--replace")
        new = self.row("m1")["stagedTab"]
        self.assertNotEqual(old, new)
        end = time.time() + 10
        while time.time() < end and old in [t["id"] for t in self.browser.pages()]:
            time.sleep(0.1)
        self.assertNotIn(old, [t["id"] for t in self.browser.pages()])
        self.assertEqual(self.box(new)["subject"], SUBJECT)


if __name__ == "__main__":
    unittest.main()
