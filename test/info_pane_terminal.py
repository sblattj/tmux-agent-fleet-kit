#!/usr/bin/env python3
"""A person's terminal for tests of issue #683: a tmux client attached through a pty this process owns, so writing to
the pty master is the human typing (no tmux command puts the keys in).

  info_pane_terminal.py SOCKET SESSION FIFO READY [--attached]

The client runs `tmux -L SOCKET attach -t SESSION`. Bytes written to FIFO are typed into it; the word QUIT on its own
line ends it. READY gets the client's pid once it runs. By default the process detaches first (double fork, setsid,
the fleet identity vars removed), so the test runner's own ancestry (a lane, when a lane runs the suite) is not above
the client, as with a person's terminal. --attached stays a child of its caller (for "a lane attached its own
client").
"""
import os
import pty
import select
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_env import LANE_ENV as IDENT  # noqa: E402  issue #720: the one list


def run(sock, session, fifo, ready):
    pid, master = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execvp("tmux", ["tmux", "-L", sock, "attach", "-t", session])
    with open(ready + ".tmp", "w") as f:
        f.write(str(pid))
    os.replace(ready + ".tmp", ready)
    fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)  # RDWR: never EOF when a writer closes
    buf = b""
    while True:
        try:
            r, _, _ = select.select([master, fd], [], [], 1.0)
        except InterruptedError:
            continue
        if master in r:
            try:
                if not os.read(master, 65536):
                    break
            except OSError:
                break
        if fd in r:
            buf += os.read(fd, 4096)
            if b"QUIT\n" in buf:
                break
            if buf:
                os.write(master, buf)
                buf = b""
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done:
            break
    try:
        os.kill(pid, 15)
    except OSError:
        pass
    os._exit(0)


def main():
    sock, session, fifo, ready = sys.argv[1:5]
    for k in IDENT:
        os.environ.pop(k, None)
    if "--attached" not in sys.argv[5:]:
        if os.fork():
            os._exit(0)
        os.setsid()
        if os.fork():
            os._exit(0)
        null = os.open(os.devnull, os.O_RDWR)
        for n in (0, 1, 2):
            os.dup2(null, n)
    run(sock, session, fifo, ready)


if __name__ == "__main__":
    main()
