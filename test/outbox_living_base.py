"""What the test_outbox_living*.py files share: scratch state, a fake chat adapter, a fake copy command and the helpers."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lane_env import run_as_person  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

run_as_person()  # issue #999: bare fleet calls in these tests play the human

FLEET = str(HERE.parent / "bin" / "fleet")
HOUR = 3600

# The fake chat: "send" appends to dispatches, "list" prints list.json, both log that they ran.
ADAPTER = r'''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
verb = sys.argv[1]
with (root / "calls").open("a") as f:
    f.write(verb + "\n")
if verb == "send":
    receipt = json.loads(Path(sys.argv[3]).read_text())
    with (root / "dispatches").open("a") as f:
        f.write(json.dumps({"id": sys.argv[2], "text": Path(receipt["body_file"]).read_text()}) + "\n")
    with (root / "files").open("a") as f:
        f.write(json.dumps([Path(x["path"]).read_text() for x in receipt["attachments"]]) + "\n")
    (root / "sending").touch()
    while (root / "hold").exists():
        time.sleep(.02)
    if (root / "signal").exists():
        os.kill(os.getpid(), 9)
    print((root / "receipt").read_text())
    sys.exit(int((root / "rc").read_text()))
if verb == "list":
    if (root / "list-slow").exists():
        time.sleep(120)
    if (root / "list-fails").exists():
        sys.exit(7)
    print((root / "list.json").read_text())
if verb == "read":  # the chat as the reply check sees it: chat.json holds its messages, read-says replaces the answer
    while (root / "read-hold").exists():
        (root / "reading").touch()
        time.sleep(.02)
    if (root / "read-fails").exists():
        sys.exit(9)
    answer = {"chat": sys.argv[2], "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "messages": json.loads((root / "chat.json").read_text())}
    if (root / "read-says").exists():
        answer.update(json.loads((root / "read-says").read_text()))
    print(json.dumps(answer))
if verb == "copy":
    (root / "clipboard").write_text(Path(sys.argv[2]).read_text())
'''

# Kills the process at one os.replace: CRASH="before:ledger.json" or "after:bodies/". FULL="ledger.json" makes that replace
# fail like a full disk. PAUSE=send holds that verb at its first lock while the file "pause" exists.
SITE = r'''
import errno, fcntl, os, signal, sys, time
full = os.environ.get("FULL")
if full:
    whole = os.replace
    def no_space(src, dst, *a, **k):
        if full in str(dst):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(dst))
        whole(src, dst, *a, **k)
    os.replace = no_space
if os.environ.get("PAUSE"):
    flock, root = fcntl.flock, os.environ["FIXTURE"]
    def held(f, how):
        if sys.argv[0].endswith("fleet_outbox.py") and sys.argv[1:2] == [os.environ["PAUSE"]]:
            open(os.path.join(root, "paused"), "w").close()
            due = time.monotonic() + 30
            while os.path.exists(os.path.join(root, "pause")) and time.monotonic() < due:
                time.sleep(.02)
        return flock(f, how)
    fcntl.flock = held
when, _, part = os.environ.get("CRASH", "").partition(":")
if part:
    real = os.replace
    def replace(src, dst, *a, **k):
        hit = part in str(dst)
        if hit and when == "before":
            os.kill(os.getpid(), signal.SIGKILL)
        real(src, dst, *a, **k)
        if hit and when == "after":
            os.kill(os.getpid(), signal.SIGKILL)
    os.replace = replace
'''


# A command that hangs with a child of its own, and writes down both pids.
HANG = 'sleep 300 &\necho $! >> "$FIXTURE/pids"\necho $$ >> "$FIXTURE/pids"\nwait\n'


def removed(folder, wait=20):
    """Remove a test's folder. A send leaves a detached helper of the mesh (an unread watch) that can still write its log
    or lock there while the folder goes, so try again until it is empty."""
    due = time.monotonic() + wait
    while True:
        try:
            return folder.cleanup()
        except OSError:
            if time.monotonic() > due:
                raise
            time.sleep(.1)

# restore --apply is off in this version. This turns it on in the kit a test starts, then runs the sitecustomize that the
# rest of PYTHONPATH names, which Python alone would skip.
RESTORE_ON = r'''
import importlib.machinery, os, runpy, sys

class On:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != "fleet_outbox_backup":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        run = spec.loader.exec_module
        def exec_module(module):
            run(module)
            assert module.APPLY is False
            module.APPLY = True
        spec.loader.exec_module = exec_module
        return spec

sys.meta_path.insert(0, On)
for folder in os.environ["PYTHONPATH"].split(os.pathsep)[1:]:
    if os.path.exists(os.path.join(folder, "sitecustomize.py")):
        runpy.run_path(os.path.join(folder, "sitecustomize.py"))
        break
'''


class LivingBase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="outbox-living-")
        self.addCleanup(removed, folder)
        self.root = Path(folder.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.odir = self.state / "outbox"
        self.config = self.root / "outbox.json"
        (self.root / "adapter.py").write_text(ADAPTER)
        (self.root / "site").mkdir()
        (self.root / "site" / "sitecustomize.py").write_text(SITE)
        self.env = no_host_tick({k: v for k, v in os.environ.items() if k not in (
            "FLEET_ROLE", "FLEET_NAME", "FLEET_BIN", "FLEET_NOW", "FLEET_DECIDE", "FLEET_ROUTE", "TMUX", "TMUX_PANE")},
            str(self.root))
        (self.root / "tmux").mkdir()
        self.env.update(FLEET_STATE=str(self.state), FLEET_OUTBOX_CONFIG=str(self.config), FLEET_OUTBOX_TIMEOUT="20",
                        FLEET_OUTBOX_RELOOK="", FIXTURE=str(self.root), TMUX_TMPDIR=str(self.root / "tmux"),
                        FLEET_TMUX_SOCKET="outbox-living-%d" % os.getpid(), PYTHONDONTWRITEBYTECODE="1")
        self.answer_with('{"sent":true,"mid":"first-mid"}')
        (self.root / "list.json").write_text("[]")
        (self.root / "chat.json").write_text("[]")
        self.configure()

    # ---- helpers

    def configure(self, adapter=True, send=None, **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        cfg = {"switches": {"teams": True, "messages": True},
               "adapter": adapter if isinstance(adapter, dict) else {"list": run + ["list"]} if adapter else {},
               "copy": {"command": run + ["copy", "{body_file}"]},
               "replies": {app: {"command": run + ["read", "{thread}", "{since}"]} for app in ("teams", "messages")},
               "send": {"enabled": True, "snapshot": True, "command": run + ["send", "{id}", "{approval_file}"],
                        "unconfirmed_exit": [3], **(send or {})}}
        cfg.update(top)
        self.config.write_text(json.dumps(cfg))

    def says(self, mid, text="a reply", own=False, ago=0, **more):
        """Someone writes in the fake chat (or, with the same mid, edits what they wrote)."""
        path = self.root / "chat.json"
        rows = [x for x in json.loads(path.read_text()) if x["id"] != mid]
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))
        path.write_text(json.dumps(rows + [dict({"id": mid, "at": at, "own": own, "text": text}, **more)]))

    def answer_with(self, receipt, rc=0):
        (self.root / "receipt").write_text(receipt)
        (self.root / "rc").write_text(str(rc))

    def argv(self, *args, desk=None):
        cmd = [FLEET, "outbox", *args]
        who = "human" if desk == "human" else "lane:%s:%s" % (desk, (desk or "").upper())
        return [sys.executable, str(HERE / "fleet_as.py"), who, "--"] + cmd if desk else cmd

    def fleet(self, *args, desk=None, rc=0, text=None, **env):
        p = subprocess.run(self.argv(*args, desk=desk), env=dict(self.env, **env), input=text, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        if rc is not None:
            self.assertEqual(p.returncode, rc, "%s: %s" % (args, p.stdout))
        return p.stdout

    def restore_on(self, **env):
        """The environment for a fleet call in which restore --apply is on."""
        folder = self.root / "restore-on"
        folder.mkdir(exist_ok=True)
        (folder / "sitecustomize.py").write_text(RESTORE_ON)
        more = env.get("PYTHONPATH") or self.env.get("PYTHONPATH")
        return dict(env, PYTHONPATH=os.pathsep.join([str(folder)] + ([more] if more else [])))

    def add(self, mid, text, *extra, app="teams", thread="t-1", chat="Pat", rc=0, **env):
        where = (["--app", app] if app else []) + (["--thread", thread] if thread else [])
        return self.fleet("add", mid, "--chat", chat, *where, *extra, "--text-file", "-", text=text, rc=rc, **env)

    def ledger(self):
        return json.loads((self.odir / "ledger.json").read_text())

    def row(self, mid):
        return self.ledger()[mid]

    def edit(self, mid, **fields):
        d = self.ledger()
        d[mid].update(fields)
        (self.odir / "ledger.json").write_text(json.dumps(d))

    def preview(self, mid, rc=0):
        out = self.fleet("preview", mid, desk="decide", rc=rc)
        return json.loads(out) if rc == 0 else out

    def approve(self, mid, rc=0):
        card = self.preview(mid)
        return card, self.fleet("approve", mid, "--version", card["version"], "--words",
                                "send %s" % (card.get("label") or card["number"]), desk="decide", rc=rc)

    def card(self, mid):
        """The card DECIDE shows, and its number. self.label is the card's label (3, or 3b for a later version, #950),
        what the human types after send."""
        out = self.fleet("preview", mid, "--card", desk="decide")
        self.label = re.search(r"^Send card: ([1-9][0-9]*(?:[b-z][0-9]*)?) ", out, re.M).group(1)
        return out, int(re.match(r"[0-9]+", self.label).group(0))

    def typed(self, words, rc=0, run_rc=0):
        """What the human types in DECIDE: the queue names the command, and DECIDE runs it (run_rc: its exit code)."""
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--", words]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                           timeout=90)
        self.assertEqual(p.returncode, rc, p.stdout)
        route = json.loads(p.stdout) if rc == 0 else {}
        if route.get("run"):
            self.assertEqual(route["run"][:2], ["fleet", "outbox"])
            self.fleet(*route["run"][2:], desk="decide", rc=run_rc)
        return route or p.stdout

    def ready(self, mid, text="The report is done.\n", **kw):
        self.add(mid, text, **kw)
        self.fleet("verify", mid)

    def send(self, mid, rc=0, **env):
        return self.fleet("send", mid, desk="outbox", rc=rc, **env)

    def lines(self, name):
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []

    def sent(self):
        return [json.loads(x) for x in self.lines("dispatches")]

    def unclear(self, mid, **kw):
        self.ready(mid, **kw)
        self.approve(mid)
        self.answer_with("no idea", 3)
        self.send(mid)
        self.assertEqual(self.row(mid)["state"], "delivery-unclear")
        return self.row(mid)["approval"]

    def inbox(self, name, kind=""):
        path = self.state / "inbox" / (name + ".jsonl")
        rows = [json.loads(x)["text"] for x in path.read_text().splitlines()] if path.exists() else []
        return [x for x in rows if ("[outbox %s" % kind) in x] if kind else rows

    def tick(self, t=None, rc=0, **env):
        return self.fleet("tick", rc=rc, **(dict(env, FLEET_NOW=str(t)) if t is not None else env))

    def questions(self):
        path = self.state / "decisions.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def decide(self, qid, answer):
        code = "import sys; sys.path.insert(0, %r); import fleet_mesh as m; print(m.t_decision_answer({'id': %r, 'answer': %r}))"
        subprocess.run(self.argv(desk="decide")[:-2]
                       + [sys.executable, "-c", code % (str(HERE.parent / "lib"), qid, answer)], check=True, timeout=60,
                       env=dict(self.env, FLEET_NAME="DECIDE"), stdout=subprocess.DEVNULL)

    def lane(self, name, **row):
        path = self.state / "roster.json"
        d = json.loads(path.read_text()) if path.exists() else {}
        d[name] = {"name": name, "role": "worker", "cli": "test", "status": "live", **row}
        path.write_text(json.dumps(d))

    def parts(self, mid):
        return json.loads(self.fleet("merge", mid, "--json"))

    def combine(self, mid, text, token=None, rc=0, **env):
        return self.fleet("merge", mid, "--token", token or self.parts(mid)["token"], "--text-file", "-", text=text, rc=rc,
                          **env)

    def start(self, *args, desk, signal, **env):
        p = subprocess.Popen(self.argv(*args, desk=desk), env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding="utf-8")
        self.addCleanup(lambda: p.poll() is None and p.kill())
        due = time.monotonic() + 20
        while not (self.root / signal).exists() and p.poll() is None and time.monotonic() < due:
            time.sleep(.02)
        self.assertTrue((self.root / signal).exists(), "the fake adapter never started")
        return p

    def files(self):
        return [json.loads(x) for x in self.lines("files")]

    def merged(self, mid, *extra):
        """mid and mid-2 combined into mid, verified and approved."""
        self.add(mid, "one", *extra, thread=mid, chat=mid)
        self.add(mid + "-2", "two", "--join", mid, thread=mid, chat=mid)
        self.combine(mid, "one and two")
        self.fleet("verify", mid)
        self.approve(mid)

    def tree(self):
        """Everything a verb could write: the outbox, inboxes, decisions and what the fake chat and clipboard got."""
        found = {}
        for top in (self.odir, self.state / "inbox"):
            found.update({str(p): p.read_bytes() for p in top.rglob("*") if p.is_file()})
        for p in (self.state / "decisions.jsonl", *(self.root / n for n in ("calls", "dispatches", "clipboard"))):
            found[str(p)] = p.read_bytes() if p.exists() else None
        return found

    def old(self, mid, t, text="waiting", **kw):
        self.add(mid, text, thread=mid, chat=kw.pop("chat", mid), **kw)
        self.edit(mid, createdAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)))

    def script(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def alive(self, pids):
        running = []
        for pid in pids:
            stat = subprocess.run(["ps", "-o", "stat=", "-p", pid], stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()
            if stat and not stat.startswith("Z"):
                running.append(pid)
        return running

    def whosaid(self, *rows):
        """The adapter lists these drafts; `show` finds each by its id."""
        run = [sys.executable, "-c", "import json,sys; d=json.load(open(sys.argv[1])); "
               "print(json.dumps(next(x for x in d if x['id']==sys.argv[2]) if sys.argv[2:] else d))", str(self.root / "list.json")]
        self.configure(adapter={"format": "whosaid", "list": run, "show": run + ["{id}"]})
        (self.root / "list.json").write_text(json.dumps([
            dict({"state": "staged", "to": "Pat Doe", "thread_id": "t-1", "text": "Text of %s." % x["id"], "content_hash": x["id"] * 8,
                  "pages": [], "mentions": []}, **x) for x in rows]))
        self.fleet("sync")

    def dup(self):
        return sorted(m["id"] for m in json.loads(self.fleet("ll", "--json")) if "dup-chat" in m["flags"])

    def stopped(self, argv, *sent, ignored=(), **env):
        """Start it, wait until its hanging command runs, send the signals, and give its exit code and the pids left."""
        before = len(self.lines("pids"))
        p = subprocess.Popen(argv, env=dict(self.env, **env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             preexec_fn=lambda: [signal.signal(x, signal.SIG_IGN) for x in ignored])
        self.addCleanup(lambda: p.poll() is None and p.kill())
        due = time.monotonic() + 20
        while len(self.lines("pids")) < before + 2 and time.monotonic() < due:
            time.sleep(.05)
        self.assertEqual(len(self.alive(self.lines("pids"))), 2)  # control: until the signal both run
        self.while_it_runs()
        for x in sent:
            p.send_signal(x)
        rc = p.wait(timeout=10)
        due = time.monotonic() + 5
        while self.alive(self.lines("pids")) and time.monotonic() < due:
            time.sleep(.05)
        return rc, self.alive(self.lines("pids"))

    def while_it_runs(self):
        pass

    def hook(self, code):
        """Code that every Python under this `fleet` runs first, to send a signal at one exact moment."""
        folder = self.root / "hook"
        folder.mkdir(exist_ok=True)
        (folder / "sitecustomize.py").write_text("import json, os, signal, time\n" + code)
        return {"PYTHONPATH": str(folder)}

    # The second signal arrives when the cleanup is about to end the command's process group.
    SECOND = ("real = os.killpg\n"
              "def killpg(*a):\n"
              "    open(os.environ['FIXTURE'] + '/second', 'a').write('x\\n')\n"
              "    os.kill(os.getpid(), signal.SIGTERM)\n"
              "    time.sleep(.05)\n"
              "    real(*a)\n"
              "os.killpg = killpg\n")

    def stop_cases(self, argv, **env):
        hup, term = signal.SIGHUP, signal.SIGTERM
        return (("SIGTERM", 143, lambda: self.stopped(argv, term, **env)),
                ("SIGHUP", 129, lambda: self.stopped(argv, hup, **env)),
                ("SIGTERM, ignored by the caller", 143, lambda: self.stopped(argv, term, ignored=(term,), **env)),
                # nohup: the SIGHUP does nothing, so the exit code is that of the SIGTERM after it
                ("nohup", 143, lambda: self.stopped(argv, hup, term, ignored=(hup,), **env)),
                ("a second signal", 129, lambda: self.stopped(argv, hup, **dict(env, **self.hook(self.SECOND)))))
