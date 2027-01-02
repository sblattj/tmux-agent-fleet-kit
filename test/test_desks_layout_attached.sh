#!/usr/bin/env bash
# Part 2 of the desks layout test: the attached-client python scenarios (mirrors, resize, rollback conflict,
# watcher recovery). Re-states the setup lines of part 1 it relies on.
. "$(dirname "$0")/desks_layout_common.sh"
# state the earlier scenarios left (default up, status options, adaptive layout on, all popups shown)
up || exit 1
tm set-option -t "$FLEET_TMUX_SESSION" status-right 'test prior status'
tm set-option -t "$FLEET_TMUX_SESSION" status-position top
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
FLEET_DESK_LAYOUT=1 up || exit 1
for desk in AUTH INBOX OUTBOX; do layout show "$desk" || exit 1; done

python3 - "$FLEET" "$W" "$(pane ROUTE)" "$(pane DECIDE)" "$(pane AUTH)" "$(pane INBOX)" "$(pane OUTBOX)" <<'PYCLIENT'
import fcntl
import json
import os
import pty
import signal
import struct
import subprocess
import sys
import termios
import time

fleet, work, *ids = sys.argv[1:]
panes = dict(zip(("ROUTE", "DECIDE", "AUTH", "INBOX", "OUTBOX"), ids))
session = os.environ["FLEET_TMUX_SESSION"]
tmux = ["tmux", "-L", os.environ["FLEET_TMUX_SOCKET"]]


def tm(*args):
    return subprocess.check_output([*tmux, *args], text=True).strip()


def geo(pane, field):
    return tm("display-message", "-p", "-t", panes[pane], "#{" + field + "}")


def shown(desk):
    return geo(desk, "window_id") == geo("DECIDE", "window_id")


def poll(label, predicate):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            print("PASS", label, flush=True)
            return
        time.sleep(.15)
    state = tm("list-panes", "-s", "-t", session, "-F",
               "#{window_name} #{pane_id} #{pane_width}x#{pane_height} of #{window_width}x#{window_height}")
    raise AssertionError(f"{label}\n{state}\n{tm('show-options', '-t', session)}")


class Client:
    def __init__(self, target, width, height):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
            os.environ["TERM"] = "xterm-256color"
            os.execvp(tmux[0], [*tmux, "attach-session", "-t", target])
        os.set_blocking(self.fd, False)
        self.resize(width, height)
        poll("terminal client attached", lambda: tm("list-clients", "-t", target))

    def resize(self, width, height):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))

    def key(self, data):
        try:
            while os.read(self.fd, 16384):
                pass
        except BlockingIOError:
            pass
        os.write(self.fd, data)

    def close(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.read(self.fd, 16384)
            except OSError:
                pass
            if os.waitpid(self.pid, os.WNOHANG)[0]:
                break
            time.sleep(.02)
        os.close(self.fd)


def layout(*args):
    return subprocess.check_output([fleet, "desks", "layout", *args], text=True).strip()


def layout_flag():
    return tm("show-options", "-qv", "-t", session, "@fleet-desk-layout")


def watcher_pids():
    server = tm("display-message", "-p", "-t", session + ":", "#{pid}")
    processes = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
    return [int(pid) for row in processes.splitlines()
            for pid, command in [row.strip().split(maxsplit=1)]
            if "fleet_desk_layout.py watch " in command and command.endswith(" " + server)]


def typing(client, desk, action, popup, marker):
    command = [fleet, "desks", "layout", action]
    if popup:
        command.append(popup)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    count = 0
    while process.poll() is None or count < 20:
        client.key(marker.encode() + bytes([13]))
        count += 1
        time.sleep(.02)
    assert process.returncode == 0, process.communicate()
    for pane in panes:
        def count_lines():
            # Each pair may produce both an echo and a received line.
            # Include the pane's full history when a move takes longer.
            return tm("capture-pane", "-p", "-S", "-", "-t", panes[pane]).splitlines().count(
                "received " + marker)
        if pane == desk:
            poll(f"{action} {popup}: all {count} key pairs arrived in {desk}", lambda: count_lines() == count)
        else:
            assert count_lines() == 0, (action, popup, pane, marker)


first = Client(session, 170, 40)
second = mirror = None
try:
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "largest")
    tm("select-pane", "-t", panes["DECIDE"])
    poll("attached wide terminal has all popups", lambda: all(shown(d) for d in ("AUTH", "INBOX", "OUTBOX")))
    for action, popup, marker in (("hide", "INBOX", "k"), ("show", "INBOX", "l"),
                                  ("hide", "AUTH", "m"), ("show", "AUTH", "n"),
                                  ("hide", "OUTBOX", "p"), ("show", "OUTBOX", "q")):
        typing(first, "DECIDE", action, popup, marker)
    tm("select-pane", "-t", panes["OUTBOX"])
    typing(first, "OUTBOX", "hide", "OUTBOX", "r")
    typing(first, "OUTBOX", "show", "OUTBOX", "s")
    tm("select-pane", "-t", panes["DECIDE"])
    second = Client(session, 110, 25)
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "latest")
    second.key(bytes([118, 13]))
    poll("two terminals: half of the smaller one", lambda: geo("DECIDE", "pane_width") == "55"
         and int(geo("DECIDE", "pane_height")) >= 18 and not shown("OUTBOX"))
    second.close()
    second = None
    poll("small client detaches and requests return", lambda: shown("OUTBOX"))
    side = tm("new-window", "-d", "-P", "-F", "#{window_id}", "sleep 90")
    tm("select-window", "-t", session + ":" + side)
    first.resize(110, 26)
    tm("select-window", "-t", session + ":" + geo("DECIDE", "window_id"))
    poll("switching back to deskA recalculates the new terminal size",
         lambda: geo("DECIDE", "window_width") == "110" and geo("DECIDE", "pane_width") == "55")
    tm("kill-window", "-t", side)
    for width in (60, 83, 100, 110, 200):
        first.resize(width, 40)
        poll(f"terminal width {width} gives DECIDE available width",
             lambda: int(geo("DECIDE", "window_width")) == width
             and int(geo("DECIDE", "pane_width")) == (width if width < 101 else width // 2))  # half (#1233)
    tm("new-session", "-d", "-s", "layout-mirror", "-t", session)
    tm("select-window", "-t", "layout-mirror:" + geo("DECIDE", "window_id"))
    first.close()
    first = None
    mirror = Client("layout-mirror", 170, 40)
    poll("mirror attaches with all requested popups", lambda: all(shown(d) for d in ("AUTH", "INBOX", "OUTBOX")))
    tm("select-pane", "-t", panes["OUTBOX"])
    typing(mirror, "OUTBOX", "hide", "OUTBOX", "t")
    typing(mirror, "OUTBOX", "show", "OUTBOX", "u")
    tm("select-pane", "-t", panes["DECIDE"])
    mirror.resize(73, 17)
    poll("mirror resize updates shared deskA", lambda: not shown("OUTBOX") and geo("DECIDE", "pane_width") == "73")
    mirror.close()
    mirror = None
    tm("kill-session", "-t", "layout-mirror")

    first = Client(session, 170, 40)
    window = geo("DECIDE", "window_id")
    tm("select-window", "-t", session + ":" + window)
    tm("select-pane", "-t", panes["DECIDE"])
    # An unrelated session count must not affect the parser or resize recovery.
    for index in range(8):
        tm("new-session", "-d", "-s", f"unrelated-{index}", "sleep 90")
    assert layout("hide", "AUTH") == "AUTH: hidden"
    assert layout("show", "AUTH") == "AUTH: visible"
    first.resize(110, 27)
    poll("nine sessions allow show, hide and resize reconciliation",
         lambda: geo("DECIDE", "pane_width") == "55" and not shown("OUTBOX"))
    layout("disable")
    assert tm("show-options", "-qv", "-t", session, "@fleet-desk-layout") == "0"
    print("PASS nine sessions allow rollback")
    for index in range(8):
        tm("kill-session", "-t", f"unrelated-{index}")
    subprocess.run([fleet, "desks", "up", "--no-proof", "--dir", work, "--only", ",".join(panes)],
                   check=True, env={**os.environ, "FLEET_DESK_LAYOUT": "1"}, stdout=subprocess.DEVNULL)
    for popup in ("AUTH", "INBOX", "OUTBOX"):
        layout("show", popup)

    first.resize(170, 40)
    poll("wide window has all popups for recovery controls", lambda: all(shown(d) for d in ("AUTH", "INBOX", "OUTBOX")))
    tm("new-session", "-d", "-s", "linked", "sleep 90")
    tm("link-window", "-d", "-s", session + ":" + window, "-t", "linked:7")
    tm("select-window", "-t", "linked:7")
    mirror = Client("linked", 170, 40)
    before = tm("list-windows", "-t", session, "-F", "#{window_index}:#{window_id}")
    mirror_before = tm("list-windows", "-t", "linked", "-F", "#{window_index}:#{window_id}")
    subprocess.run([fleet, "desks", "up", "--no-proof", "--dir", work,
                    "--only", ",".join(panes)], check=True, stdout=subprocess.DEVNULL)
    assert tm("list-windows", "-t", session, "-F", "#{window_index}:#{window_id}") == before
    assert tm("list-windows", "-t", "linked", "-F", "#{window_index}:#{window_id}") == mirror_before
    assert tm("display-message", "-p", "-t", "linked:", "#{pane_id}") == panes["DECIDE"]
    print("PASS linked mirror with a different index leaves both window orders and focus intact")
    mirror.close()
    mirror = None

    # Leave deskA as the detached mirror's last window. tmux 3.8 can
    # crash if the join closes the current window before our select-window.
    poll("linked mirror is detached", lambda: not tm("list-clients", "-t", "linked"))
    layout("hide", "OUTBOX")
    hidden = geo("OUTBOX", "window_id")
    server_pid = geo("DECIDE", "pid")
    outbox_pid = geo("OUTBOX", "pane_pid")
    tm("link-window", "-d", "-s", session + ":" + hidden, "-t", "linked:8")
    tm("select-window", "-t", "linked:7")
    tm("select-window", "-t", "linked:8")
    assert layout("show", "OUTBOX") == "OUTBOX: visible"
    assert geo("DECIDE", "pid") == server_pid
    assert geo("OUTBOX", "pane_pid") == outbox_pid
    assert tm("display-message", "-p", "-t", "linked:", "#{window_id}") == window
    print("PASS show survives closing the detached mirror's current window with the same server and pane", flush=True)
    first.resize(110, 34)
    poll("clientless linked mirror does not veto DECIDE size repair",
         lambda: geo("DECIDE", "window_width") == "110" and geo("DECIDE", "pane_width") == "55")
    tm("kill-session", "-t", "linked")

    # Hold the watcher while arranging two hidden desks by hand. Each show
    # and refresh below reconciles the same topology an operator can create.
    first.resize(170, 40)
    poll("wide window ready for shared optional windows", lambda: geo("DECIDE", "window_width") == "170")
    poll("watcher ready for shared optional windows", lambda: len(watcher_pids()) == 1)
    paused = watcher_pids()[0]
    with open(os.path.join(os.environ["FLEET_STATE"], "desk-layout.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.kill(paused, signal.SIGSTOP)
    try:
        for grouped in (False, True):
            for attached in (False, True):
                kind = ("grouped" if grouped else "linked") + (" attached" if attached else " detached")
                for action, selected in ((("show", "OUTBOX"), "INBOX"), (("refresh",), "OUTBOX")):
                    layout("hide", "INBOX")
                    layout("hide", "OUTBOX")
                    tm("join-pane", "-d", "-s", panes["INBOX"], "-t", panes["OUTBOX"])
                    shared = geo("OUTBOX", "window_id")
                    assert geo("INBOX", "window_id") == shared
                    if grouped:
                        tm("new-session", "-d", "-s", "shared", "-t", session)
                    else:
                        tm("new-session", "-d", "-s", "shared", "sleep 90")
                        tm("link-window", "-d", "-k", "-s", shared, "-t", "shared:0")
                    tm("select-window", "-t", "shared:" + shared)
                    tm("select-pane", "-t", panes[selected])
                    if attached:
                        mirror = Client("shared", 170, 40)
                    try:
                        layout(*action)
                        assert geo("DECIDE", "pid") == server_pid
                        assert tm("display-message", "-p", "-t", "shared:", "#{pane_id}") == panes[selected]
                        assert shown("OUTBOX") == (action[0] == "show")
                        assert geo("INBOX", "window_id") != geo("OUTBOX", "window_id")
                        if action[0] == "refresh":
                            assert geo("OUTBOX", "window_id") == shared
                        if attached:
                            assert tm("list-clients", "-t", "shared")
                        print(f"PASS shared optional window {kind}, {action[0]} keeps server and focus", flush=True)
                    finally:
                        if mirror:
                            mirror.close()
                            mirror = None
                    tm("kill-session", "-t", "shared")

        tm("new-session", "-d", "-s", "failed-join", "sleep 90")
        hidden = geo("OUTBOX", "window_id")
        tm("link-window", "-d", "-s", hidden, "-t", "failed-join:7")
        tm("select-window", "-t", "failed-join:7")
        shim = os.path.join(os.environ["LAYOUT_SHIM_STATE"], "shim")
        failed = subprocess.run([fleet, "desks", "layout", "show", "OUTBOX"], capture_output=True,
                                text=True, env={**os.environ, "PATH": shim + ":" + os.environ["PATH"],
                                                "LAYOUT_SHIM_MODE": "join-failure"})
        assert failed.returncode == 1 and "99999" in failed.stderr, failed
        assert tm("display-message", "-p", "-t", "failed-join:", "#{window_id}") == hidden
        assert geo("OUTBOX", "window_id") == hidden
        assert geo("DECIDE", "pid") == server_pid
        print("PASS failed join returns the mirror to its original pane", flush=True)
        tm("kill-session", "-t", "failed-join")
    finally:
        os.kill(paused, signal.SIGCONT)

    # Recreate the shared window while the watcher is the only layout caller.
    layout("hide", "INBOX")
    layout("show", "OUTBOX")
    inbox_window = geo("INBOX", "window_id")
    tm("new-session", "-d", "-s", "watched-shared", "sleep 90")
    tm("link-window", "-d", "-k", "-s", inbox_window, "-t", "watched-shared:0")
    tm("join-pane", "-d", "-s", panes["OUTBOX"], "-t", panes["INBOX"])
    poll("watcher repairs shared optional window and retains mirror focus",
         lambda: geo("DECIDE", "pid") == server_pid and shown("OUTBOX")
         and tm("display-message", "-p", "-t", "watched-shared:", "#{pane_id}") == panes["INBOX"])
    tm("kill-session", "-t", "watched-shared")

    layout("show", "INBOX")
    layout("show", "OUTBOX")
    first.resize(170, 40)
    poll("wide window restores popups", lambda: shown("OUTBOX"))
    layout("hide", "INBOX")
    tm("resize-pane", "-Z", "-t", panes["DECIDE"])
    assert layout("show", "INBOX") == "INBOX: deferred"
    first.key(b"\x02o")
    poll("prefix-o unzooms and shows the waiting pane", lambda: shown("INBOX"))
    tm("select-pane", "-t", panes["DECIDE"])

    first.resize(170, 26)
    poll("26-row client initially has INBOX", lambda: shown("INBOX") and geo("DECIDE", "window_height") == "25")
    tm("set-option", "-t", session, "status", "3")
    poll("status height changes defer INBOX and keep DECIDE at least 18 rows",
         lambda: int(geo("DECIDE", "pane_height")) >= 18 and not shown("INBOX")
         and "Waiting: INBOX, OUTBOX" in tm("show-options", "-qv", "-t", session, "@fleet-desk-layout-summary"))
    tm("set-option", "-t", session, "status", "on")
    tm("set-hook", "-t", "=" + session + ":", "client-resized", "set-option -g @test-resized yes")
    first.resize(110, 32)
    poll("session's own resize handler and DECIDE repair both run",
         lambda: tm("show-options", "-gqv", "@test-resized") == "yes"
         and geo("DECIDE", "window_width") == "110" and geo("DECIDE", "pane_width") == "55")
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "manual")
    tm("resize-window", "-t", panes["DECIDE"], "-x", "170", "-y", "40")
    poll("manual window size shows OUTBOX", lambda: shown("OUTBOX"))
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "latest")
    poll("window-size option change alone restores terminal geometry", lambda: not shown("OUTBOX")
         and geo("DECIDE", "window_width") == "110" and geo("DECIDE", "pane_width") == "55")

    first.resize(170, 40)
    poll("large client restores OUTBOX before ignore-size test", lambda: shown("OUTBOX"))
    second = Client(session, 110, 32)
    second.key(b"\x0d")
    poll("second client is initially counted for sizing", lambda: geo("DECIDE", "window_width") == "110")
    clients = dict(line.split(" ", 1) for line in tm("list-clients", "-F", "#{client_pid} #{client_name}").splitlines())
    tm("refresh-client", "-t", clients[str(second.pid)], "-f", "ignore-size")
    poll("ignoring the small client restores the requested popup", lambda: shown("OUTBOX"))
    second.close()
    second = None

    first.resize(83, 19)
    poll("83 by 18 window can give DECIDE 80 by 18",
         lambda: geo("DECIDE", "window_width") == "83" and geo("DECIDE", "pane_width") == "80"
         and geo("DECIDE", "pane_height") == "18")
    # Stress the event path without using process-name polling or the live server.
    for index in range(45):
        first.resize(100 + index, 38 + index % 5)
        time.sleep(.015)
    first.resize(170, 40)
    poll("resize burst converges without queued global hooks", lambda: shown("OUTBOX")
         and "fleet_desk_layout" not in tm("show-hooks", "-g"))

    # Witness that a conflict changes neither the journal nor live focus.
    tm("select-pane", "-t", panes["DECIDE"])
    layout("hide", "AUTH")
    tm("new-session", "-d", "-s", "rollback-conflict", "-t", session)
    tm("select-window", "-t", "rollback-conflict:" + geo("AUTH", "window_id"))
    mirror = Client("rollback-conflict", 170, 40)
    before = tm("show-options", "-t", session)
    refused = subprocess.run([fleet, "desks", "layout", "disable"], capture_output=True, text=True)
    assert refused.returncode == 1 and "two attached sessions" in refused.stderr, refused
    if tm("show-options", "-t", session) != before:
        print("FAIL refused rollback changed session options", flush=True)
        open(work + "/review3-failed", "a").close()
    else:
        print("PASS refused rollback leaves session options untouched", flush=True)

    # Model a previous rollback interrupted after starting. Up must launch a
    # missing desk even while the same focus conflict prevents completion.
    tm("set-option", "-t", session, "@fleet-desk-layout", "disabling")
    tm("kill-pane", "-t", panes["OUTBOX"])
    up_command = [fleet, "desks", "up", "--no-proof", "--dir", work, "--only", ",".join(panes)]
    result = subprocess.run(up_command, capture_output=True, text=True)
    with open(os.path.join(os.environ["FLEET_STATE"], "roster.json")) as source:
        replacement = json.load(source)["OUTBOX"]["pane"]
    if result.returncode or replacement == panes["OUTBOX"]:
        print("FAIL pending rollback prevented OUTBOX launch", flush=True)
        open(work + "/review3-failed", "a").close()
    else:
        print("PASS pending rollback still starts missing OUTBOX", flush=True)
        panes["OUTBOX"] = replacement
    mirror.close()
    mirror = None
    tm("kill-session", "-t", "rollback-conflict")
    layout("disable")
    subprocess.run(up_command, check=True, env={**os.environ, "FLEET_DESK_LAYOUT": "1"},
                   stdout=subprocess.DEVNULL)
    with open(os.path.join(os.environ["FLEET_STATE"], "roster.json")) as source:
        panes["OUTBOX"] = json.load(source)["OUTBOX"]["pane"]
    for desk in ("AUTH", "INBOX", "OUTBOX"):
        layout("show", desk)

    def probe(label, predicate):
        try:
            poll(label, predicate)
        except AssertionError:
            print("FAIL", label, flush=True)
            open(work + "/review3-failed", "a").close()

    tm("rename-window", "-t", window, "operator-desk")
    # Let the watcher observe the rename before sending a separate resize.
    time.sleep(2)
    first.resize(110, 29)
    probe("renamed deskA still reconciles on resize",
          lambda: geo("DECIDE", "pane_width") == "55" and not shown("OUTBOX"))
    tm("rename-window", "-t", window, "deskA")
    first.resize(170, 40)
    layout("refresh")

    roster = os.path.join(os.environ["FLEET_STATE"], "roster.json")
    os.rename(roster, roster + ".held")
    try:
        first.resize(111, 29)
        time.sleep(2)
    finally:
        os.rename(roster + ".held", roster)
    probe("restored roster retries the same resize without another event",
          lambda: geo("DECIDE", "pane_width") == "55" and not shown("OUTBOX"))
    first.resize(170, 40)
    layout("refresh")

    # Freeze only this test's private tmux server long enough to time out.
    server = int(tm("display-message", "-p", "-t", session + ":", "#{pid}"))
    os.kill(server, signal.SIGSTOP)
    try:
        time.sleep(12)
    finally:
        os.kill(server, signal.SIGCONT)
    first.resize(110, 29)
    probe("watcher survives a real tmux timeout and repairs geometry",
          lambda: geo("DECIDE", "pane_width") == "55" and not shown("OUTBOX"))

    for action in (("refresh",), ("hide", "AUTH"), ("show", "AUTH")):
        for pid in watcher_pids():
            os.kill(pid, signal.SIGKILL)
        layout(*action)
        probe(action[0] + " revives the watcher", lambda: len(watcher_pids()) == 1)

    first.resize(170, 40)
    layout("refresh")
    for desk, marker in (("INBOX", "w"), ("OUTBOX", "x")):
        tm("select-pane", "-t", panes[desk])
        typing(first, desk, "disable", None, marker)
        assert tm("display-message", "-p", "-t", session + ":", "#{pane_id}") == panes[desk]
        subprocess.run([fleet, "desks", "up", "--no-proof", "--dir", work, "--only", ",".join(panes)],
                       check=True, env={**os.environ, "FLEET_DESK_LAYOUT": "1"}, stdout=subprocess.DEVNULL)
        for popup in ("AUTH", "INBOX", "OUTBOX"):
            layout("show", popup)
finally:
    for client in (mirror, second, first):
        if client is not None:
            client.close()
PYCLIENT
[ "$?" = 0 ] || exit 1

t "third review attached-client checks passed" test ! -e "$W/review3-failed"

exit "$((FAILS != 0))"
