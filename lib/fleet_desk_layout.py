"""Reconcile optional desk panes without restarting their tmux processes."""

import argparse
import fcntl
import os
import shlex
import subprocess
import sys

import fleet_pane_owner as owner


OPTIONAL = ("AUTH", "INBOX", "OUTBOX")
ENABLED = "@fleet-desk-layout"
REQUEST = "@fleet-desk-layout-request-"
SUMMARY = "@fleet-desk-layout-summary"
MIN_WIDTH = 80
MIN_HEIGHT = 18
POPUP_HEIGHT = 6


def tm(*args):
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    command = ["tmux", *(["-L", socket] if socket else []), *args]
    return subprocess.run(command, check=True, capture_output=True, text=True,
                          timeout=10).stdout.strip()


def fmt(target, expression):
    return tm("display-message", "-p", "-t", target, expression)


def panes_in(window):
    return tm("list-panes", "-t", window, "-F", "#{pane_id}").splitlines()


def cell(width, height, left, top, pane):
    return f"{width}x{height},{left},{top},{pane[1:]}"


def group(width, height, left, top, children, vertical=False):
    start, end = ("[", "]") if vertical else ("{", "}")
    return f"{width}x{height},{left},{top}{start}{','.join(children)}{end}"


def plan(width, height, desks, requested):
    """Return the desired pane order and serialized tmux geometry."""
    route, decide = desks["ROUTE"], desks["DECIDE"]
    if width < MIN_WIDTH + 2 and height >= 3:
        return [route, decide], group(width, height, 0, 0, [
            cell(width, 1, 0, 0, route),
            cell(width, height - 2, 0, 2, decide),
        ], vertical=True)

    left = min((width - 1) // 2, max(1, width - 1 - MIN_WIDTH))
    right = width - 1 - left
    x = left + 1
    order = [route, decide]
    left_body = cell(left, height, 0, 0, route)
    right_body = cell(right, height, x, 0, decide)
    if right >= MIN_WIDTH and height >= MIN_HEIGHT:
        if "AUTH" in requested:
            auth = desks["AUTH"]
            auth_height = (height - 1) * 2 // 5
            order.insert(0, auth)
            left_body = group(left, height, 0, 0, [
                cell(left, auth_height, 0, 0, auth),
                cell(left, height - auth_height - 1, 0, auth_height + 1, route),
            ], vertical=True)
        top = 0
        bottom = height
        right_cells = []
        if "INBOX" in requested and bottom >= MIN_HEIGHT + POPUP_HEIGHT + 1:
            inbox = desks["INBOX"]
            order.insert(-1, inbox)
            right_cells.append(cell(right, POPUP_HEIGHT, x, 0, inbox))
            top = POPUP_HEIGHT + 1
        if "OUTBOX" in requested and bottom - top >= MIN_HEIGHT + POPUP_HEIGHT + 1:
            bottom -= POPUP_HEIGHT + 1
        right_cells.append(cell(right, bottom - top, x, top, decide))
        if bottom != height:
            outbox = desks["OUTBOX"]
            order.append(outbox)
            right_cells.append(cell(right, POPUP_HEIGHT, x, bottom + 1, outbox))
        if len(right_cells) > 1:
            right_body = group(right, height, x, 0, right_cells, vertical=True)
    return order, group(width, height, 0, 0, [left_body, right_body])


def checksum(body):
    value = 0
    for char in body:
        value = ((value >> 1) + ((value & 1) << 15) + ord(char)) & 0xffff
    return f"{value:04x},{body}"


def install(target):
    tm("set-option", "-t", target, ENABLED, "1")
    tm("set-option", "-t", target, "status", "on")
    tm("set-option", "-t", target, "status-position", "bottom")
    tm("set-option", "-t", target, "status-right", "#{" + SUMMARY + "}")
    tm("set-option", "-t", target, "status-right-length", "60")
    env = {
        "FLEET_STATE": owner.state_dir(),
        "FLEET_TMUX_SOCKET": os.environ.get("FLEET_TMUX_SOCKET", ""),
        "FLEET_TMUX_SESSION": os.environ.get("FLEET_TMUX_SESSION", "fleet"),
    }
    command = shlex.join(["env", *(f"{k}={v}" for k, v in env.items()),
                          sys.executable, os.path.abspath(__file__), "refresh"])
    hook = "run-shell -b " + shlex.quote(command.replace("#", "##"))
    for event in ("client-attached", "client-resized", "after-resize-window"):
        tm("set-hook", "-t", target, f"{event}[6700]", hook)


def reconcile(target, action, desk):
    roster = owner._roster()
    snapshot = owner.snapshot()
    desks = {name: entry["pane"] for name, entry in roster.items()
             if name in ("ROUTE", "DECIDE", *OPTIONAL) and isinstance(entry, dict)
             and owner.state(name, entry.get("pane"), snapshot, no_dead=True) == owner.OWN}
    if not {"ROUTE", "DECIDE"} <= desks.keys():
        if action in ("enable", "refresh"):
            return
        raise ValueError("deskA needs live ROUTE and DECIDE panes")

    route, decide = desks["ROUTE"], desks["DECIDE"]
    window, width, height = fmt(decide, "#{window_id} #{window_width} #{window_height}").split()
    current = panes_in(window)
    if set(current) - set(desks.values()):
        raise ValueError("deskA has unrelated panes; layout left alone")

    if action in ("show", "hide"):
        tm("set-option", "-t", target, REQUEST + desk.lower(), "1" if action == "show" else "0")
    requested = [name for name in OPTIONAL
                 if tm("show-options", "-qv", "-t", target, REQUEST + name.lower()) == "1"]
    wanted, body = plan(int(width), int(height), desks, set(requested) & desks.keys())
    active_window, active_pane = fmt(target + ":", "#{window_id} #{pane_id}").split()
    # Remember deskA's selection even when the operator is focused on another window.
    desk_focus = next((p for p in current if fmt(p, "#{pane_active}") == "1"), decide)
    try:
        for name in OPTIONAL:
            pane = desks.get(name)
            if pane is None or pane in wanted:
                continue
            home = fmt(pane, "#{window_id}")
            if home == window or len(panes_in(home)) > 1:
                tm("break-pane", "-d", "-s", pane, "-t", target + ":",
                   "-n", "hidden-" + name.lower())
            elif fmt(pane, "#{window_name}") != "hidden-" + name.lower():
                tm("rename-window", "-t", home, "hidden-" + name.lower())
        if route not in current:
            tm("join-pane", "-d", "-h", "-s", route, "-t", decide)
        for pane in wanted:
            if pane not in (route, decide) and fmt(pane, "#{window_id}") != window:
                tm("join-pane", "-d", "-v", "-l", "3", "-s", pane,
                   "-t", route if pane == desks.get("AUTH") else decide)

        # tmux applies custom layout cells in pane order.
        for i, pane in enumerate(wanted):
            actual = panes_in(window)[i]
            if pane != actual:
                tm("swap-pane", "-d", "-s", pane, "-t", actual)
        layout = checksum(body)
        if fmt(decide, "#{window_layout}") != layout:
            tm("select-layout", "-t", window, layout)
    finally:
        if desk_focus in panes_in(window) and fmt(desk_focus, "#{pane_active}") != "1":
            tm("select-pane", "-t", desk_focus)
        # Moving a pane can change tmux's selection. Follow the live pane if it moved.
        final_window = fmt(active_pane, "#{window_id}")
        if fmt(target + ":", "#{window_id}") != final_window:
            tm("select-window", "-t", final_window)
        if fmt(active_pane, "#{pane_active}") != "1":
            tm("select-pane", "-t", active_pane)

    visible = [name for name in requested if desks.get(name) in wanted]
    waiting = [name for name in requested if name not in visible]
    summary = " | ".join(label + " " + ", ".join(names)
                         for label, names in (("Shown:", visible), ("Waiting:", waiting)) if names)
    tm("set-option", "-t", target, SUMMARY, " " + (summary or "Optional desks hidden") + " ")
    if action == "show":
        print(f"{desk}: {'visible' if desks.get(desk) in wanted else 'deferred'}")
    if action == "hide":
        print(f"{desk}: hidden")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "show", "hide", "refresh"))
    parser.add_argument("desk", nargs="?", choices=OPTIONAL)
    args = parser.parse_args()
    if (args.action in ("show", "hide")) != bool(args.desk):
        parser.error("show and hide require AUTH, INBOX or OUTBOX")
    session = os.environ.get("FLEET_TMUX_SESSION", "fleet")
    try:
        target = fmt("=" + session + ":", "#{session_id}")
        enabled = tm("show-options", "-qv", "-t", target, ENABLED) == "1"
        if args.action != "enable" and not enabled:
            raise ValueError("adaptive desk layout is disabled; set FLEET_DESK_LAYOUT=1 for fleet desks up")
        with open(os.path.join(owner.state_dir(), "desk-layout.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.action == "enable":
                install(target)
            reconcile(target, args.action, args.desk)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        print("FAIL desk layout: " + (getattr(err, "stderr", None) or str(err)).strip(),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
