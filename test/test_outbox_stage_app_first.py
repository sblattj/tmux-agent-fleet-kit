#!/usr/bin/env python3
"""Issue #843: a Teams draft stages in the desktop app first. The agent's browser tab is a fallback, used only when that
chat's app compose box holds text, when the app is not up, or on an explicit --tab. --replace clears an app box only when
whosaid reads it back as the kit's own earlier stage of that draft (--replace-if-box), and a draft staged in the app is
sent from the app.

A stub `whosaid` (the only one on PATH) models the Teams app (one window, APPWIN, up while $FIXTURE/app_up exists) and
the browser (the tabs in $FIXTURE/tabs), with one compose box per page under $FIXTURE/box/<page>. Like the real stager,
a stage with no --tab goes to the app when it is up, else to the first browser tab. It knows #302's --app-only and
--replace-if-box only from version 1.73.0 on, and answers --version from $FIXTURE/version. A stub DevTools endpoint
(FLEET_CDP_URL) lists the browser's tabs, and cdp-toolkit origin records mark the agent's. No tmux, no real app or
browser. OUTBOX_TEST_FLEET runs an older tree for the red run."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import outbox_living_base as base  # noqa: E402
from outbox_living_base import LivingBase  # noqa: E402

if os.environ.get("OUTBOX_TEST_FLEET"):
    base.FLEET = os.environ["OUTBOX_TEST_FLEET"]

APP = "APPWIN0000000000000000000000000A"
TAB_A = "A0A0A0A0A0A0A0A0A0A0A0A0A0A0A0A0"  # the agent's tab (an origin record)
TAB_B = "B1B1B1B1B1B1B1B1B1B1B1B1B1B1B1B1"  # the human's tab
HUMAN = "human-is-typing-here"
THREAD = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2"

WHOSAID = r'''
import hashlib, json, os, sys
from pathlib import Path
fx = Path(os.environ["FIXTURE"])
APP = %(app)r
args = sys.argv[1:]
if args == ["--version"]:
    print("whosaid " + ((fx / "version").read_text().strip() if (fx / "version").exists() else "1.73.0"))
    sys.exit(0)
with (fx / "whosaid-calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
new = tuple(int(x) for x in ((fx / "version").read_text().strip() if (fx / "version").exists() else "1.73.0").split("."))
new = new >= (1, 73, 0)
if args[:1] == ["teams"]:
    os.execv(sys.executable, [sys.executable, %(teams)r] + args)
if args[:1] != ["drafts"]:
    sys.exit(2)
verb, rest = args[1], args[2:]
def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def tabs():
    return (fx / "tabs").read_text().split() if (fx / "tabs").exists() else []
def app_up():
    return (fx / "app_up").exists()
def box(t):
    p = fx / "box" / t
    return p.read_text() if p.exists() else ""
def put(t, s):
    (fx / "box" / t).write_text(s)
def bad(flag):
    print("usage: whosaid drafts %%s ...\nwhosaid: error: unrecognized arguments: %%s" %% (verb, flag), file=sys.stderr)
    sys.exit(2)
def page(tab, app_only=False):
    """(target, surface) the way the stager picks it: a tab the app lists is the app's; no tab: the app, else the first
    browser tab"""
    if tab:
        if tab == APP:
            return (APP, "app") if app_up() else (None, None)
        return (tab, "browser") if tab in tabs() else (None, None)
    if app_up():
        return APP, "app"
    if app_only:
        return None, None
    return (tabs()[0], "browser") if tabs() else (None, None)
def out(obj, rc):
    print(json.dumps(obj))
    sys.exit(rc)
if verb == "stage-file":
    f, rest = rest[0], rest[1:]
    tab = prev = None
    rep = app_only = False
    while rest:
        w = rest.pop(0)
        if w == "--tab":
            tab = rest.pop(0)
        elif w == "--replace":
            rep = True
        elif w == "--app-only" and new:
            app_only = True
        elif w == "--replace-if-box" and new:
            prev = rest.pop(0)
        else:
            bad(w)
    s = json.loads(Path(f).read_text())
    h = sha(s["body_file"])
    if h != s["bodyHash"]:
        out({"staged": False, "exit": 2, "error": "bodyHash mismatch"}, 2)
    target, surface = page(tab, app_only)
    if target is None:
        out({"id": s["id"], "staged": False, "exit": 1, "reason": "no_app" if app_only else "no_page",
             "error": "no Teams page"}, 1)
    have = box(target)
    if have:
        if prev is not None:
            p = json.loads(Path(prev).read_text())
            if have != sha(p["body_file"]):
                out({"id": s["id"], "staged": False, "exit": 1, "reason": "box_not_ours",
                     "error": "compose box holds %%d chars that are not the earlier stage" %% len(have)}, 1)
        elif not rep:
            out({"id": s["id"], "staged": False, "exit": 1, "reason": "box_not_empty",
                 "error": "compose box already holds %%d chars; rerun with --replace" %% len(have)}, 1)
    put(target, h)
    if os.environ.get("OUTBOX_CHAT_AFTER_STAGE"):  # a reply comes in while the text is being staged
        import time
        Path(os.environ["OUTBOX_CHAT_AFTER_STAGE"]).write_text(json.dumps([{"message_id": "3",
            "epoch_ms": int(time.time() * 1000), "self": False, "author_mri": "8:stub", "text": "wait"}]))
    with (fx / "staged").open("a") as f:
        f.write("%%s %%s %%s\n" %% (s["id"], target, h))
    res = {"id": s["id"], "to": "Test Person", "thread_id": "t", "bodyHash": h, "staged": True, "exit": 0}
    if new:
        res.update(surface=surface, target=target)
    out(res, 0)
if verb == "send":
    mid, rest = rest[0], rest[1:]
    tab = afile = None
    dry = False
    while rest:
        w = rest.pop(0)
        if w == "--approval-file":
            afile = rest.pop(0)
        elif w == "--tab":
            tab = rest.pop(0)
        elif w == "--dry-run":
            dry = True
        elif w != "--snapshot":
            bad(w)
    if os.environ.get("WHOSAID_DRAFTS_SEND") != "1":
        sys.exit(1)
    r = json.loads(Path(afile).read_text())
    target, _ = page(tab)
    if target is None or box(target) != sha(r["body_file"]):
        out({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
             "error": "the compose box is not the staged draft"}, 1)
    if dry:
        out({"id": mid, "ok": True, "result": "dry-run", "sent": False, "hash": r["hash"], "target": target}, 0)
    put(target, "")
    with (fx / "presses").open("a") as f:
        f.write("%%s %%s\n" %% (mid, target))
    out({"id": mid, "chat": "Test Person", "thread_id": r.get("threadId"), "hash": r["hash"], "target": target,
         "title": "Test Person", "ok": True, "result": "sent", "sent": True, "box_emptied": True,
         "message_shown": True, "mid": None, "attempt_at": "2026-01-01T00:00:00Z", "exit": 0,
         "approval": {"by": r.get("by"), "words": r.get("words"), "decision_id": r.get("decision_id")}}, 0)
sys.exit(2)
'''


class AppFirst(LivingBase):
    def setUp(self):
        super().setUp()
        fx = self.root
        (fx / "box").mkdir()
        (fx / "cdp" / "json").mkdir(parents=True)
        (fx / "origins").mkdir()
        stub = fx / "stub"
        stub.mkdir()
        (stub / "whosaid").write_text("#!%s\n%s" % (sys.executable, WHOSAID % {"app": APP, "teams": str(HERE / "outbox_whosaid_teams.py")}))
        (stub / "whosaid").chmod(0o755)
        (stub / "cdp").write_text("#!/bin/sh\necho 'browser did not answer' >&2\nexit 1\n")  # never opens a tab
        (stub / "cdp").chmod(0o755)
        (fx / "cdp" / "json" / "version").write_text('{"Browser":"stub"}')
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        httpd = subprocess.Popen([sys.executable, str(HERE / "loopback_httpd.py"), "--port", str(port), "--directory",
                                  str(fx / "cdp")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (httpd.kill(), httpd.wait()))
        url = "http://127.0.0.1:%d" % port
        due = time.monotonic() + 20
        while True:
            try:
                urllib.request.urlopen(url + "/json/version", timeout=2).read()
                break
            except OSError:
                if time.monotonic() > due:
                    raise
                time.sleep(.05)
        self.env.update(PATH="%s:%s" % (stub, self.env["PATH"]), FLEET_CDP_URL=url, CDP_ARTIFACT_DIR=str(fx / "origins"),
                        FLEET_CDP_CLI=str(stub / "cdp"), HOME=str(fx), WHOSAID_DRAFTS_DIR=str(fx / "drafts"))
        self.agent_tab(TAB_A)
        self.tabs(TAB_B, TAB_A)
        (fx / "box" / TAB_B).write_text(HUMAN)
        (fx / "app_up").write_text("")
        self.setcfg()

    # ---- fixture helpers

    def setcfg(self, ledger=True, **extra):
        """docs/outbox.whosaid-ledger.example.json (adapter.stage is drafts stage-file), or with ledger False
        docs/outbox.example.json (stage on send); send on, teams on, no delivery check."""
        name = "outbox.whosaid-ledger.example.json" if ledger else "outbox.example.json"
        cfg = json.loads((HERE.parent / "docs" / name).read_text())
        for k in ("posted", "arrived", "delivered", "reconcile", "close", "list", "show"):
            cfg["adapter"].pop(k, None)
        cfg["send"]["enabled"] = True
        cfg["switches"]["teams"] = True
        cfg.update(extra)
        self.config.write_text(json.dumps(cfg))

    def tabs(self, *ids):
        (self.root / "tabs").write_text("\n".join(ids) + "\n")
        (self.root / "cdp" / "json" / "list").write_text(json.dumps([
            {"id": i, "type": "page", "url": "https://teams.microsoft.com/v2/", "title": "Chat | Test Person"}
            for i in ids]))

    def agent_tab(self, tab):
        (self.root / "origins" / ("origin-chrome-%s.json" % tab)).write_text(json.dumps(
            {"backend": "chrome", "targetId": tab, "openedBy": "cli", "kept": False, "label": "outbox", "createdAt": 1,
             "pid": 1}))

    def box(self, page):
        p = self.root / "box" / page
        return p.read_text() if p.exists() else ""

    def sha(self, mid):
        return hashlib.sha256((self.odir / "bodies" / ("%s.md" % mid)).read_bytes()).hexdigest()

    def draft(self, mid, text):
        self.add(mid, text + "\n", thread=THREAD, chat="Test Person")
        self.fleet("verify", mid)

    def calls(self, verb=None):
        rows = [json.loads(x) for x in self.lines("whosaid-calls")]
        return [r for r in rows if verb is None or r[1:2] == [verb]]

    def presses(self):
        return [x.split() for x in self.lines("presses")]

    def stage(self, mid, *args, rc=0):
        return self.fleet("stage", mid, *args, rc=rc)

    # ---- the issue's acceptance cases

    def test_one_agent_tab_and_the_app_up_stages_in_the_app(self):
        self.draft("af-1", "First text.")
        self.stage("af-1")
        self.assertEqual(self.box(APP), self.sha("af-1"), "the draft is in the app's compose box")
        self.assertEqual(self.box(TAB_A), "", "the agent tab is not used while the app takes the draft")
        self.assertEqual(self.box(TAB_B), HUMAN)
        row = self.row("af-1")
        self.assertEqual(row.get("stagedSurface"), "app")
        self.assertEqual(row.get("stagedTab"), APP, "the app page whosaid staged in is recorded for the send")
        call = self.calls("stage-file")[0]
        self.assertNotIn("--tab", call, "no --tab: whosaid's stager would read a tab the app doesn't list as the browser's")
        self.assertIn("--app-only", call)

    def test_a_full_app_box_falls_back_to_the_agent_tab_and_says_why(self):
        (self.root / "box" / APP).write_text("the human's own words")
        self.draft("af-2", "Second text.")
        out = self.stage("af-2")
        self.assertEqual(self.box(APP), "the human's own words", "the app box is never cleared")
        self.assertEqual(self.box(TAB_A), self.sha("af-2"))
        self.assertEqual(self.box(TAB_B), HUMAN)
        self.assertEqual(self.row("af-2").get("stagedSurface"), "tab")
        self.assertEqual(self.row("af-2").get("stagedTab"), TAB_A)
        self.assertIn("compose box", out)
        self.assertIn(TAB_A, out)

    def test_the_app_down_falls_back_to_the_agent_tab_never_the_humans(self):
        (self.root / "app_up").unlink()
        self.draft("af-3", "Third text.")
        out = self.stage("af-3")
        self.assertEqual(self.box(TAB_B), HUMAN, "the first browser tab (the human's) is never staged into")
        self.assertEqual(self.box(TAB_A), self.sha("af-3"))
        self.assertEqual(self.row("af-3").get("stagedSurface"), "tab")
        self.assertIn("app", out)

    def test_in_app_with_a_full_box_is_refused_and_nothing_is_staged(self):
        (self.root / "box" / APP).write_text("the human's own words")
        self.draft("af-4", "Fourth text.")
        out = self.stage("af-4", "--in-app", rc=1)
        self.assertIn("compose box", out)
        self.assertEqual(self.box(APP), "the human's own words")
        self.assertEqual(self.box(TAB_A), "")
        self.assertEqual(self.row("af-4")["state"], "verified")
        self.assertEqual(len(self.calls("stage-file")), 1, "no fallback stage with --in-app")

    def test_in_app_and_tab_together_are_refused(self):
        self.draft("af-4b", "Text.")
        self.stage("af-4b", "--in-app", "--tab", TAB_A, rc=1)
        self.assertEqual(self.calls("stage-file"), [])

    def test_replace_in_the_app_when_the_box_is_the_earlier_stage(self):
        self.draft("af-5", "Fifth text.")
        self.stage("af-5")
        first = self.sha("af-5")
        self.assertEqual(self.box(APP), first)
        self.draft("af-5", "Fifth text, edited.")
        self.stage("af-5", "--replace")
        self.assertEqual(self.box(APP), self.sha("af-5"), "the app box now holds only the new text")
        self.assertNotEqual(first, self.sha("af-5"))
        self.assertEqual(self.box(TAB_A), "")
        self.assertEqual(self.row("af-5").get("stagedSurface"), "app")
        call = self.calls("stage-file")[-1]
        self.assertIn("--replace-if-box", call)
        self.assertNotIn("--tab", call)

    def test_replace_falls_back_without_clearing_when_the_app_box_changed(self):
        self.draft("af-6", "Sixth text.")
        self.stage("af-6")
        (self.root / "box" / APP).write_text("the human typed over it")
        self.draft("af-6", "Sixth text, edited.")
        out = self.stage("af-6", "--replace")
        self.assertEqual(self.box(APP), "the human typed over it", "a box that is not the earlier stage is never cleared")
        self.assertEqual(self.box(TAB_A), self.sha("af-6"))
        self.assertEqual(self.row("af-6").get("stagedSurface"), "tab")
        self.assertIn(TAB_A, out)

    def test_stage_target_agent_tab_keeps_the_711_rule(self):
        self.setcfg(teams={"stageTarget": "agent-tab"})
        self.draft("af-7", "Seventh text.")
        self.stage("af-7")
        self.assertEqual(self.box(TAB_A), self.sha("af-7"))
        self.assertEqual(self.box(APP), "")
        self.assertEqual(self.row("af-7").get("stagedSurface"), "tab")
        call = self.calls("stage-file")[0]
        self.assertNotIn("--app-only", call)
        self.assertEqual(call[call.index("--tab") + 1], TAB_A)

    def test_a_bad_stage_target_is_refused(self):
        self.setcfg(teams={"stageTarget": "browser"})
        out = self.fleet("switches", rc=1)
        self.assertIn("teams.stageTarget", out)

    def test_a_whosaid_older_than_the_app_only_stage_keeps_the_711_rule(self):
        (self.root / "version").write_text("1.72.4")
        self.draft("af-8", "Eighth text.")
        self.stage("af-8")
        self.assertEqual(self.box(TAB_A), self.sha("af-8"))
        self.assertEqual(self.box(APP), "")
        self.assertNotIn("--app-only", self.calls("stage-file")[0])

    def test_no_bare_replace_reaches_the_app_with_no_tab(self):
        # #711 with no browser Teams tab: the stager picks the app. A --replace there must never clear a box the kit
        # can't prove is its own earlier stage.
        self.setcfg(teams={"stageTarget": "agent-tab"})
        self.tabs()
        self.draft("af-9", "Ninth text.")
        self.stage("af-9")
        self.assertEqual(self.box(APP), self.sha("af-9"))
        (self.root / "box" / APP).write_text("the human typed over it")
        self.draft("af-9", "Ninth text, edited.")
        self.stage("af-9", "--replace", rc=1)
        self.assertEqual(self.box(APP), "the human typed over it")
        self.assertTrue(all("--replace" not in c or "--tab" in c or "--replace-if-box" in c
                            for c in self.calls("stage-file")), self.calls("stage-file"))

    def test_a_draft_staged_in_the_app_is_sent_from_the_app(self):
        self.draft("af-10", "Tenth text.")
        self.stage("af-10")
        self.approve("af-10")
        stages = len(self.calls("stage-file"))
        self.send("af-10")
        self.assertEqual(self.presses(), [["af-10", APP]], "one press, in the app; none in the agent's or human's tab")
        self.assertEqual(len(self.calls("stage-file")), stages, "no second stage before the send")
        self.assertEqual(self.box(TAB_B), HUMAN)
        dry = [c for c in self.calls("send") if "--dry-run" in c]
        self.assertTrue(dry, "the app box is read back before the press")
        self.assertEqual(dry[-1][dry[-1].index("--tab") + 1], APP)
        self.assertEqual(self.row("af-10")["state"], "sent")

    def test_an_app_stage_whose_box_changed_is_not_sent(self):
        self.draft("af-11", "Eleventh text.")
        self.stage("af-11")
        self.approve("af-11")
        (self.root / "box" / APP).write_text("the human typed over it")
        self.send("af-11", rc=1)
        self.assertEqual(self.presses(), [])
        self.assertEqual(self.box(APP), "the human typed over it")

    def test_stage_on_send_stages_in_the_app_and_sends_from_it(self):
        self.setcfg(ledger=False)
        self.draft("af-12", "Twelfth text.")
        self.approve("af-12")
        self.send("af-12")
        self.assertEqual(self.presses(), [["af-12", APP]])
        self.assertEqual(self.box(TAB_A), "")
        self.assertEqual(self.box(TAB_B), HUMAN)
        call = self.calls("stage-file")[0]
        self.assertNotIn("--tab", call)
        self.assertIn("--app-only", call)

    def test_a_reply_stops_a_stage_on_send_and_the_text_it_staged_is_named(self):
        """#890: staging takes seconds, so the last read comes after it; the stop says the text may be in the box."""
        self.setcfg(ledger=False)
        self.draft("af-20", "Twentieth text.")
        self.approve("af-20")
        chat = self.root / "chat.json"
        self.env["OUTBOX_CHAT"] = str(chat)
        self.env["OUTBOX_CHAT_AFTER_STAGE"] = str(chat)
        out = self.send("af-20", rc=1)
        self.assertEqual((len(self.calls("stage-file")), self.presses()), (1, []))
        self.assertIn("1 new message", out)
        self.assertIn("may still be in the chat's compose box", "\n".join(map(str, self.inbox("DECIDE"))))
        self.send("af-20", rc=1)
        self.assertEqual(self.presses(), [])

    def test_stage_on_send_falls_back_to_the_agent_tab_when_the_app_box_is_full(self):
        self.setcfg(ledger=False)
        (self.root / "box" / APP).write_text("the human's own words")
        self.draft("af-13", "Thirteenth text.")
        self.approve("af-13")
        self.send("af-13")
        self.assertEqual(self.presses(), [["af-13", TAB_A]])
        self.assertEqual(self.box(APP), "the human's own words")
        self.assertEqual(self.box(TAB_B), HUMAN)

    def test_show_and_switches_name_the_next_stage_surface(self):
        self.draft("af-14", "Fourteenth text.")
        sw = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
        self.assertEqual(sw["teams"]["stage"]["surface"], "app")
        self.assertIn("app", sw["teams"]["stage"]["why"])
        self.assertIn("stage", self.fleet("switches"))
        shown = json.loads(self.fleet("show", "af-14", "--json"))
        self.assertEqual(shown["nextStage"]["surface"], "app")
        (self.root / "box" / APP).write_text("the human's own words")
        self.stage("af-14")
        shown = json.loads(self.fleet("show", "af-14", "--json"))
        self.assertEqual(shown["stagedSurface"], "tab")
        self.assertIn("compose box", shown["stagedWhy"])
        self.setcfg(teams={"stageTarget": "agent-tab"})
        sw = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
        self.assertEqual(sw["teams"]["stage"]["surface"], "agent-tab")


if __name__ == "__main__":
    unittest.main()
