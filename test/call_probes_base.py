"""Probes INBOX starts from a live call (issue #493), run through the real `fleet` command.

Two scratch fleets, the real sealed relay protocol, a loopback GitHub and made-up calls. No lane, repo or call is real:
ROUTE is an inbox file, and what `fleet tick` says about a probe's lane comes from a file (the real one is covered by
test_probe_stall_park.sh). Every claim has a control that must differ.

The shared part of the test_call_probes*.py files; it has no tests of its own.
"""
# own-tmux: tmux is a fake on PATH; each fleet has private state.
import http.server
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loopback_httpd  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
import test_live_intake as live  # noqa: E402
from test_live_intake import STARTED, turn  # noqa: E402
from test_relay_file import ROOT  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
MINUTE = 60
WRAPPER = """#!/bin/sh
case "$*" in
  "inbox source-enabled live") exit 0 ;;
  "tick --json --no-hooks") cat "$FLEET_STATE/lanes.json"; exit ;;
esac
exec %s "$@"
""" % FLEET
# Ends the process right after the Nth state write or message of the real command. The count goes to a file.
CRASH = """
if os.environ.get("CALL_PROBE_CRASH"):
    import sys
    N, SEEN = int(os.environ["CALL_PROBE_CRASH"]), [0]
    NAMES = {"_write", "_flock_rw", "_append_line", "_atomic_write", "deliver", "remove_scratch", "append_decision",
             "register"}
    def crash(frame, event, arg):
        c = frame.f_code
        if event == "return" and c.co_name in NAMES and "/lib/fleet_" in c.co_filename:
            SEEN[0] += 1
            if SEEN[0] == N:
                os._exit(9)
    sys.setprofile(crash)
"""


class GitHub(http.server.BaseHTTPRequestHandler):
    status = {}  # repo -> HTTP status; 404 for any other
    moved = {}  # repo -> the name it has now: a redirect on the same host, as after a rename or a transfer
    body = {}  # repo -> the body it answers with
    broken = set()  # repos whose answer is no HTTP
    seen = []

    def do_GET(self):
        GitHub.seen.append(self.path)
        m = re.match(r"/(repos|moved)/([^/?]+/[^/?]+)", self.path)
        repo = m.group(2) if m else ""
        if repo in GitHub.broken:
            self.wfile.write(b"NOT HTTP AT ALL\r\n\r\n")
            return
        if m and m.group(1) == "repos" and repo in GitHub.moved:
            self.send_response(301)
            self.send_header("Location", "/moved/" + GitHub.moved[repo])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        code = 200 if m and m.group(1) == "moved" else GitHub.status.get(repo, 404)
        body = GitHub.body.get(repo) or json.dumps(
            {"full_name": repo} if code == 200 else {"message": "made up"}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Base(live.TestLiveIntake):
    @classmethod
    def setUpClass(cls):
        cls.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), GitHub)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        super().setUp()
        GitHub.seen, GitHub.moved, GitHub.body, GitHub.broken = [], {}, {}, set()
        GitHub.status = {"acme/widget": 200, "acme/gadget": 200, "acme/docs": 200}
        self.switch.write_text(WRAPPER, encoding="utf-8")
        with open(self.clock_path, "a", encoding="utf-8") as f:
            f.write(CRASH)
        for fleet in (self.a, self.b):
            for name, pane in (("ROUTE", "%7"), ("DECIDE", "%8")):
                fleet.roster[name] = dict(name=name, cli="claude", mode="desk", pane=pane, status="live")
            fleet.write_roster()
            Path(fleet.bin, "tmux.panes").write_text("%5\n%6\n%7\n%8\n", encoding="utf-8")
            self.lanes({}, fleet)
            self.serving(False, fleet)
        self.set_clock()
        self.said = []

    # -- the world

    def lanes(self, active, fleet=None):
        """What `fleet tick` says: {lane: lastActive}. ROUTE is always there."""
        rows = [{"name": "ROUTE", "lastActive": 0}] + [
            {"name": k, "role": "probe", "status": "live", "lastActive": v} for k, v in active.items()]
        Path((fleet or self.a).state, "lanes.json").write_text(json.dumps(rows), encoding="utf-8")

    def serving(self, yes, fleet=None):
        """Whether `whosaid live serve` runs. The host's own pgrep can fail on another process's arguments."""
        pgrep = Path((fleet or self.a).bin, "pgrep")
        pgrep.write_text("#!/bin/sh\nexit %d\n" % (not yes), encoding="utf-8")
        pgrep.chmod(0o755)

    def env(self, fleet=None, role="", name="", crash=0):
        e = no_host_tick(self.cli_env(fleet or self.a), self.tmp)  # #383
        e.update(FLEET_PROBE_GH_API="http://127.0.0.1:%d" % self.srv.server_address[1], FLEET_PROBE_NOW=str(self.clock),
                 FLEET_ROLE=role, FLEET_NAME=name, PYTHONPATH=self.src, FLEET_TMUX_SESSION="none")
        e["CALL_PROBE_CRASH"] = str(crash) if crash else ""
        return e

    def fleet_cmd(self, *args, fleet=None, role="", name="", want=0, crash=0, text=None):
        r = subprocess.run([FLEET, *args], env=self.env(fleet, role, name, crash), input=text, capture_output=True,
                           text=True, timeout=60)
        if want is not None:
            self.assertEqual(r.returncode, want, " ".join(args) + "\n" + r.stdout + r.stderr)
        return r

    def switch_on(self, on=True, fleet=None, **more):
        Path((fleet or self.a).state, "live-nudge.json").write_text(
            json.dumps(dict({"inboxProbes": True} if on else {}, **more)), encoding="utf-8")

    def tick(self, fleet=None, want=0, crash=0, **more):
        self.switch_on(fleet=fleet, **more)
        return self.fleet_cmd("probe", "call", "tick", fleet=fleet, role="inbox", name="INBOX", want=want, crash=crash)

    def intake(self, fleet=None, *args):
        """One intake scan. inboxProbes is off for it, so the pass it would start never races the test's own."""
        self.switch_on(False, fleet=fleet)
        self.cli("intake", "--once", *args, fleet=fleet)

    def call(self, *texts, ended=False, started=STARTED, scan=True):
        """The call now says exactly these lines."""
        self.write_source(*[turn(i, 3 + i, t) for i, t in enumerate(texts)], ended=ended, started=started)
        if scan:
            self.intake()

    # -- what came of it

    def rows(self, fleet=None):
        p = Path((fleet or self.a).state, "decide", "probes.jsonl")
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def things(self, fleet=None):
        return [r.get("callThing") for r in self.rows(fleet)]

    def got(self, lane, start, fleet=None):
        return [t for t in self.texts(fleet or self.a, lane) if t.startswith(start)]

    def items(self, fleet=None):
        out = json.loads(self.fleet_cmd("probe", "call", "status", "--json", fleet=fleet).stdout)
        return {x["thing"]: x for d in out for x in d["items"]}

    def states(self, fleet=None):
        return {k: v["state"] for k, v in self.items(fleet).items()}

    def report(self, pid, *args, fleet=None, want=0, crash=0):
        return self.fleet_cmd("probe", "report", "--id", pid, *(args or ("--nothing", "--summary", "Nothing found")),
                              fleet=fleet, role="probe",
                              name=pid, want=want, crash=crash)

    def found(self, pid, summary="The cache is never emptied", **kw):
        return self.report(pid, "--found", "--summary", summary, "--quote", "cache = {}", "--solutions", "[]", **kw)

    def tokens(self, **by_owner):
        """The probe credentials: {owner: reference}."""
        Path(self.a.state, "probe.json").write_text(json.dumps({"probe": {"authByOwner": {
            k: {"type": "bearer", "token": v} for k, v in by_owner.items()}}}), encoding="utf-8")

    def marks(self, text=None):
        """The private marks: account `hidden` with shared/listed, or this text."""
        p = Path(self.a.state, "watch", "suggested.json")
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps({"accounts": {"hidden": {"private": True, "repos": [{"repo": "shared/listed"}]}}})
                     if text is None else text, encoding="utf-8")

    def ledger(self):
        p, = Path(self.a.state, "call-probes", "calls").glob("*.json")
        return p

    def everything_said(self):
        """Every byte the fleet has stored."""
        return b"".join(p.read_bytes() for p in Path(self.a.state).rglob("*") if p.is_file())


# the intake's own tests run in test_live_intake
for _name in [n for n in dir(Base) if n.startswith("test_")]:
    setattr(Base, _name, None)
