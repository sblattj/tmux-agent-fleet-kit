"""Kill the real fleet dispatch process at controlled adapter boundaries."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

SITE_HOOK = """
import os
from pathlib import Path
import subprocess
import time

start, finish = subprocess.Popen.__init__, subprocess.Popen.communicate
def checkpoint():
    p = Path(os.environ["CRASH_CHECKPOINT"])
    p.write_text(str(os.getpid()))
    time.sleep(30)
def sending(argv, when):
    return argv[0] == os.environ["CRASH_ADAPTER"] and os.environ["CRASH_WHEN"] == when
def started(self, argv, *args, **kwargs):
    if sending(argv, "before"):
        checkpoint()
    start(self, argv, *args, **kwargs)
def finished(self, *args, **kwargs):
    result = finish(self, *args, **kwargs)
    if sending(self.args, "after"):
        checkpoint()
    return result
subprocess.Popen.__init__, subprocess.Popen.communicate = started, finished
"""

ADAPTER = """
import os
from pathlib import Path
import sys
import time
import json

if not sys.argv[1].startswith("crash-"):
    raise SystemExit(2)
receipt = json.loads(Path(sys.argv[2]).read_text())
body = Path(receipt["body_file"])
Path(os.environ["CRASH_DISPATCHES"]).open("a").write(f"{sys.argv[1]}\\n")
if os.environ["CRASH_WHEN"] == "during":
    checkpoint = Path(os.environ["CRASH_CHECKPOINT"])
    checkpoint.write_text(str(os.getppid()))
    release = checkpoint.with_suffix(".release")
    due = time.monotonic() + 25
    while not release.exists() and time.monotonic() < due:
        time.sleep(0.02)
    body.read_bytes()
print('{"sent":true,"mid":"fixture-mid"}')
"""


def wait_for_pid(checkpoint, process):
    until = time.monotonic() + 15
    while time.monotonic() < until:
        if process.poll() is not None:
            raise AssertionError(f"dispatch exited before reaching its checkpoint: {process.stdout.read()}")
        if checkpoint.exists():
            value = checkpoint.read_text()
            if value.isdigit():
                return int(value)
        time.sleep(0.02)
    raise AssertionError("dispatch did not reach its checkpoint")


def scenario(root, fleet, fleet_as, adapter, when):
    state = root / f"state-{when}"
    state.mkdir()
    config = root / f"outbox-{when}.json"
    config.write_text(json.dumps({"switches": {"teams": True},
        "replies": {"teams": {"command": [sys.executable, str(Path(__file__).resolve().parent / "outbox_reader.py"), "{thread}"]}},
        "send": {
        "enabled": True, "snapshot": True, "command": [str(adapter), "{id}", "{approval_file}"],
    }}))
    env = dict(os.environ, FLEET_STATE=str(state), FLEET_OUTBOX_CONFIG=str(config))
    for key in ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE", "FLEET_NOW"):
        env.pop(key, None)
    decide = [sys.executable, fleet_as, "lane:decide:DECIDE", "--", fleet, "outbox"]
    outbox = [sys.executable, fleet_as, "lane:outbox:OUTBOX", "--", fleet, "outbox"]
    cli = [fleet, "outbox"]
    mid = f"crash-{when}"

    def command(args, expected=0):
        r = subprocess.run(args, env=env, capture_output=True, text=True, timeout=12)
        assert r.returncode == expected, (args, r.returncode, r.stdout, r.stderr)
        return r.stdout

    message = root / "body.txt"
    message.write_text("Crash test message.\n")
    command([*cli, "add", mid, "--app", "teams", "--chat", mid, "--thread", "t-" + mid, "--text-file", str(message)])
    command([*cli, "verify", mid])
    card = json.loads(command([*decide, "preview", mid]))
    command([*decide, "approve", mid, "--version", card["version"], "--words", f"send {card['number']}"])
    checkpoint = root / f"{when}.pid"
    dispatched = root / f"{when}.dispatches"
    hooked = dict(env, PYTHONPATH=str(root), CRASH_ADAPTER=str(adapter), CRASH_WHEN=when,
                  CRASH_CHECKPOINT=str(checkpoint), CRASH_DISPATCHES=str(dispatched))
    with subprocess.Popen([*outbox, "send", mid], env=hooked, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True) as proc:
        try:
            pid = wait_for_pid(checkpoint, proc)
            ps = subprocess.check_output(["/bin/ps", "-o", "command=", "-p", str(pid)], text=True)
            assert "fleet_outbox.py send " + mid in ps, (pid, ps)
            body = list((state / "outbox").glob("send-*/body"))
            assert len(body) == 1 and body[0].read_bytes() == message.read_bytes().rstrip()
            # ll has its own timeout and succeeds while the adapter boundary is blocked.
            row, = json.loads(command([*cli, "ll", "--json"]))
            assert row["id"] == mid and row["state"] == "delivery-unclear"
            assert body[0].exists()
            os.kill(pid, signal.SIGKILL)
            if when == "during":
                # The orphaned adapter still owns the snapshot.
                assert json.loads(command([*cli, "show", mid, "--json"]))["state"] == "delivery-unclear"
                assert body[0].exists()
        finally:
            checkpoint.with_suffix(".release").touch()
        _, _ = proc.communicate(timeout=15)
        assert proc.returncode != 0

    due = time.monotonic() + 10
    while time.monotonic() < due:
        assert json.loads(command([*cli, "show", mid, "--json"]))["state"] == "delivery-unclear"
        if not body[0].exists():
            break
        time.sleep(0.02)
    assert not list((state / "outbox").glob("send-*"))
    command([*outbox, "send", mid], expected=1)
    expected = [] if when == "before" else [mid]
    actual = dispatched.read_text().splitlines() if dispatched.exists() else []
    assert actual == expected, (when, actual, expected)
    print(f"PASS SIGKILL {when} dispatch: {len(actual)} fake adapter call(s), unclear delivery, no replay or leaked snapshot")


def main():
    fleet, fleet_as = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="outbox-crash-") as temp:
        root = Path(temp)
        (root / "sitecustomize.py").write_text(SITE_HOOK)
        adapter = root / "adapter"
        adapter.write_text(f"#!{sys.executable}\n{ADAPTER}")
        adapter.chmod(0o700)
        for when in ("before", "during", "after"):
            scenario(root, fleet, fleet_as, adapter, when)


if __name__ == "__main__":
    main()
