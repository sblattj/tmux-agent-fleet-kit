"""One notice on the human's own screen: a tmux message on every attached client, and a macOS notification.

For what can't wait until somebody looks: the number of a GitHub sign-in (#266) and a timed fleet wake that failed (#1077).
Best effort: a tmux or osascript that isn't there is skipped. FLEET_AUTH_TMUX and FLEET_AUTH_OSASCRIPT name others; a test
always sets both to a stand-in (#317). Python 3.8+ stdlib only."""
import os
import shutil
import subprocess

SCRIPT = ("on run argv\ndisplay notification (item 1 of argv) with title (item 2 of argv) sound name \"Glass\"\nend run")
QUIET = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


def show(text, title, tag):
    """TEXT as one line under TITLE; TAG is what tmux has in place of a title. Returns whether anything took it, and
    which of the two failed."""
    text, seen, failed = " ".join(str(text).split()), False, []
    tmux = os.environ.get("FLEET_AUTH_TMUX") or shutil.which("tmux")
    if tmux:
        base = [tmux] + (["-L", os.environ["FLEET_TMUX_SOCKET"]] if os.environ.get("FLEET_TMUX_SOCKET") else [])
        plain = text.replace("#", "##").replace("%", "%%")  # else tmux runs a #(command) in it
        try:
            got = subprocess.run(base + ["list-clients", "-F", "#{client_name}"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
                                 universal_newlines=True)
            sent = [subprocess.run(base + ["display-message", "-c", c, "-d", "60000", "[%s] %s" % (tag, plain)], **QUIET).returncode
                    for c in (got.stdout or "").split()]
            seen = 0 in sent
            if got.returncode or any(sent):
                failed.append("tmux message")
        except (OSError, subprocess.TimeoutExpired):
            failed.append("tmux message")
    osa = os.environ.get("FLEET_AUTH_OSASCRIPT") or shutil.which("osascript")
    if osa:
        try:
            if subprocess.run([osa, "-e", SCRIPT, text, title], **QUIET).returncode:
                failed.append("notification")
            else:
                seen = True
        except (OSError, subprocess.TimeoutExpired):
            failed.append("notification")
    return seen, failed
