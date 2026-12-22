#!/usr/bin/env python3
"""A lettered outbox card (1b: the draft changed after its card was shown) through the real kit and the real whosaid,
so a card the kit makes is never refused by the sender it ships an example config for.

The kit shows the card, records the approval and writes the receipt itself (`fleet outbox add`, `preview`, `approve`,
`send`), from docs/outbox.whosaid-ledger.example.json. Its send command runs the real `whosaid drafts send` of the
version pinned in test/whosaid_pin.txt, installed from PyPI into its own venv. No stand-in answers for whosaid: the
command only goes through a recorder that keeps a copy of the receipt and runs it unchanged. The one stand-in is
outbox_reader.py, the made-up chat the kit reads for replies. The browser port is one nothing listens on, so "no browser
on DevTools port N" is whosaid saying every check before the browser passed. All state, drafts and HOME are throwaway;
nothing is staged, typed or sent.

whosaid's sender gets websockets through `uv run --with`, so the test fetches it first, under a 7 day age limit and into
its own uv cache, and the sends then run offline.

Without uv or a network the test skips and says so; in the tests workflow (TAFK_REQUIRE_WHOSAID=1) and wherever
GITHUB_ACTIONS is set that is a failure.
WHOSAID_PIN=<file> runs it against another pin (a red run against an older whosaid).
usage: test_outbox_lettered_card_whosaid.py [unittest args]
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402

PIN = Path(os.environ.get("WHOSAID_PIN") or HERE / "whosaid_pin.txt")
EXAMPLE = HERE.parent / "docs" / "outbox.whosaid-ledger.example.json"

# Runs the configured send command as it is. It keeps the kit's receipt (the kit removes it after the send) and what the
# command printed, and exits with its code.
RECORDER = r'''
import json, shutil, subprocess, sys
from pathlib import Path
root, mid, receipt = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
shutil.copytree(receipt.parent, root / "kept" / mid)
p = subprocess.run(sys.argv[4:], capture_output=True, text=True, timeout=60)
(root / "kept" / (mid + ".out.json")).write_text(json.dumps({"rc": p.returncode, "out": p.stdout, "err": p.stderr}))
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
'''


def unavailable(why):
    """Skip loudly; in CI fail, so that a green run always means the test ran."""
    message = "the lettered card was NOT checked against the real whosaid: " + why
    if os.environ.get("TAFK_REQUIRE_WHOSAID") == "1" or os.environ.get("GITHUB_ACTIONS") == "true":
        raise RuntimeError(message)
    print("SKIP " + message, file=sys.stderr, flush=True)
    raise unittest.SkipTest(message)


def uv(argv, **env):
    """Run a uv command. -> None when it passed, else its error; a command that fails for no missing network raises."""
    try:
        p = subprocess.run(["uv", *argv], capture_output=True, text=True, timeout=180, env=dict(os.environ, **env))
    except subprocess.TimeoutExpired:
        return "uv %s took more than 180 s" % argv[0]
    if not p.returncode:
        return None
    # only a missing network is a skip; a wrong pin, hash or flag is a failure
    if any(x in p.stderr.lower() for x in ("dns error", "network", "connect", "timed out", "offline")):
        return p.stderr.strip()[-400:]
    raise RuntimeError("uv %s failed: %s" % (argv[0], p.stderr.strip()[-800:]))


def works(command):
    try:
        return subprocess.run([str(command), "--version"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def install():
    """The pinned whosaid's command, in a venv cached by the pin file's content."""
    pin = PIN.read_bytes()
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "tafk-test"
    venv = cache / ("whosaid-" + hashlib.sha256(pin).hexdigest()[:16])
    command = venv / "bin" / "whosaid"
    if not shutil.which("uv"):
        unavailable("uv is not installed")
    if works(command):
        return command
    shutil.rmtree(venv, ignore_errors=True)  # half removed, or its Python is gone
    cache.mkdir(parents=True, exist_ok=True)
    build = Path(tempfile.mkdtemp(prefix="building-", dir=cache))
    try:
        for argv in (["venv", "--quiet", "--relocatable", "--python", ">=3.11", str(build)],
                     # whosaid only is let past a uv age limit: it is pinned to a version and its hashes
                     ["pip", "install", "--quiet", "--python", str(build / "bin" / "python"), "--no-deps",
                      "--require-hashes", "--exclude-newer-package", "whosaid=false", "-r", str(PIN)]):
            error = uv(argv)
            if error:
                unavailable(error)
        try:
            build.rename(venv)
        except OSError:
            if not works(command):  # not a run beside this one that got there first
                raise
    finally:
        shutil.rmtree(build, ignore_errors=True)
    return command


def fetch_sender_packages(whosaid):
    """What whosaid's sender asks uv for (websockets), fetched into a cache of the test's own under a 7 day age limit.
    -> the environment in which that `uv run` uses them, offline."""
    venv = whosaid.parent.parent
    env = {"UV_CACHE_DIR": str(venv.parent / "uv-cache"), "UV_EXCLUDE_NEWER": "7 days",
           "UV_PYTHON": str(venv / "bin" / "python"), "UV_PYTHON_DOWNLOADS": "never"}
    argv = ["run", "--quiet", "--no-project", "--with", "websockets", "python", "-c", "import websockets"]
    error = uv(argv, **env)
    if error and uv(argv, **env, UV_OFFLINE="1"):  # an earlier run's cache serves without a network
        unavailable(error)
    return dict(env, UV_OFFLINE="1")


class LetteredCard(LivingBase):
    @classmethod
    def setUpClass(cls):
        cls.whosaid = install()
        cls.uv_env = fetch_sender_packages(cls.whosaid)
        cls.version = subprocess.run([str(cls.whosaid), "--version"], capture_output=True, text=True, check=True,
                                     timeout=60).stdout.strip()
        print("real whosaid: %s (%s)" % (cls.whosaid, cls.version), file=sys.stderr, flush=True)

    def configure(self):
        self.port = "1"  # nothing listens there, as in outbox_common.sh: every connection is refused at once
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", int(self.port)), timeout=5).close()
        (self.root / "recorder.py").write_text(RECORDER)
        (self.root / "kept").mkdir()
        (self.root / "home").mkdir()
        cfg = json.loads(EXAMPLE.read_text())
        command = [str(self.whosaid) if x == "whosaid" else x for x in cfg["send"]["command"]]
        self.assertIn(str(self.whosaid), command)
        self.assertIn("--snapshot", command)
        cfg["adapter"] = {"format": "fleet"}
        cfg["switches"]["teams"] = True
        cfg["replies"] = {"teams": {"command": [sys.executable, str(HERE / "outbox_reader.py"), "{thread}"]}}
        cfg["send"].update(enabled=True, command=[
            sys.executable, str(self.root / "recorder.py"), str(self.root), "{id}", "{approval_file}",
            *command, "--cdp-port", self.port])
        self.config.write_text(json.dumps(cfg))
        for name in [k for k in self.env if k.startswith(("WHOSAID_", "TEAMS_", "CLAUDE_", "CDP_"))]:
            del self.env[name]
        self.env.update(HOME=str(self.root / "home"), FLEET_CONFIG_DIR=str(self.root / "config"),
                        FLEET_CDP_URL="http://127.0.0.1:" + self.port, WHOSAID_DRAFTS_DIR=str(self.root / "drafts"),
                        WHOSAID_SESSIONS_DIR=str(self.root / "sessions"), WHOSAID_TEAMS_CACHE="off",
                        WHOSAID_TEAMS_RELAUNCH="0", WHOSAID_TEAMS_CDP_PORT=self.port,
                        WHOSAID_BROWSER_CDP_PORT=self.port, WHOSAID_CDP_PORT=self.port,
                        CDP_BASE="http://127.0.0.1:" + self.port, FLEET_OUTBOX_TIMEOUT="60", **self.uv_env)

    # ---- helpers

    def draft(self, mid, text, thread):
        self.add(mid, text, thread=thread, chat="Pat Example")
        self.fleet("verify", mid)

    def words(self, mid, version, words, rc):
        return self.fleet("approve", mid, "--version", version, "--words", words, desk="decide", rc=rc)

    def kit_send(self, mid):
        """`fleet outbox send`, and what the real whosaid answered to the kit's own receipt."""
        kit = self.fleet("send", mid, desk="outbox", rc=None)
        path = self.root / "kept" / (mid + ".out.json")
        self.assertTrue(path.exists(), "the kit never ran the send command: " + kit)
        self.assertNotEqual(self.row(mid)["state"], "sent", kit)
        got = json.loads(path.read_text())
        answer = json.loads(got["out"].strip().splitlines()[-1])
        print("%s: whosaid exit %d: %s" % (mid, got["rc"], answer.get("error")), file=sys.stderr, flush=True)
        return got["rc"], answer

    def whosaid_send(self, mid, words):
        """The real whosaid on a copy of the kit's receipt for mid, with these words in place of the approved ones."""
        copy = Path(tempfile.mkdtemp(dir=self.root)) / "receipt"
        shutil.copytree(self.root / "kept" / mid, copy)
        rec = json.loads((copy / "approval.json").read_text())
        rec["words"] = words
        rec["body_file"] = str(copy / Path(rec["body_file"]).name)
        (copy / "approval.json").write_text(json.dumps(rec))
        p = subprocess.run([str(self.whosaid), "drafts", "send", mid, "--snapshot", "--approval-file",
                            str(copy / "approval.json"), "--cdp-port", self.port],
                           env=dict(self.env, WHOSAID_DRAFTS_SEND="1"), capture_output=True, text=True, timeout=60)
        answer = json.loads(p.stdout.strip().splitlines()[-1])
        print("%r on the receipt of %s: whosaid exit %d: %s" % (words, mid, p.returncode, answer.get("error")),
              file=sys.stderr, flush=True)
        return p.returncode, answer

    def assertReachesTheBrowser(self, got):
        rc, answer = got
        self.assertEqual((rc, answer.get("error")), (1, "no browser on DevTools port " + self.port))
        self.assertIs(answer.get("sent"), False)

    # ---- tests

    def test_the_version_is_the_pinned_one(self):
        pinned = PIN.read_text().split("whosaid==", 1)[1].split()[0]
        self.assertIn(pinned, self.version.split())

    def test_a_plain_card_reaches_the_browser_step(self):
        self.draft("plain", "A made-up note about the picnic.", "19:000000000000000000000000000000a1@thread.v2")
        card = self.preview("plain")
        self.assertEqual(card["label"], "1")
        self.words("plain", card["version"], "send 1", 0)
        self.assertReachesTheBrowser(self.kit_send("plain"))

    def test_a_lettered_card_reaches_the_browser_step_and_only_under_its_whole_label(self):
        thread = "19:000000000000000000000000000000b2@thread.v2"
        self.draft("lettered", "A made-up note about the picnic.", thread)
        self.assertEqual(self.preview("lettered")["label"], "1")
        self.draft("lettered", "A made-up note about the picnic, moved to Friday.", thread)
        card = self.preview("lettered")
        self.assertEqual(card["label"], "1b")
        others = ("send 1", "send 1c", "send 2b")  # the plain number, another letter, another number
        for words in others:
            self.words("lettered", card["version"], words, 1)
        self.words("lettered", card["version"], "send 1b", 0)
        self.assertReachesTheBrowser(self.kit_send("lettered"))
        receipt = json.loads((self.root / "kept" / "lettered" / "approval.json").read_text())
        self.assertEqual((receipt["number"], receipt["label"], receipt["words"]), (1, "1b", "send 1b"))
        # the same receipt, copied: unchanged it passes, so a refusal below is about the words
        self.assertReachesTheBrowser(self.whosaid_send("lettered", "send 1b"))
        for words in others:
            rc, answer = self.whosaid_send("lettered", words)
            self.assertEqual(rc, 1, answer)
            self.assertTrue(answer.get("error", "").startswith("the words say %s, but the receipt's card is 1b." % words),
                            answer)


if __name__ == "__main__":
    unittest.main()
