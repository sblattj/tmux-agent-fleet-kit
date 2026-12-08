"""Reconcile optional desk panes without restarting their tmux processes."""

import argparse
import fcntl
import json
import logging
import os
import shlex
import subprocess
import sys

import fleet_pane_owner as owner


OPTIONAL = ("AUTH", "INBOX", "OUTBOX")
ENABLED = "@fleet-desk-layout"
REQUEST = "@fleet-desk-layout-request-"
SUMMARY = "@fleet-desk-layout-summary"
SAVED = "@fleet-desk-layout-saved-status"
MIN_WIDTH = 80
MIN_ROUTE_WIDTH = 20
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
    if width < MIN_WIDTH + MIN_ROUTE_WIDTH + 1 and height >= 3:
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


STATUS_OPTIONS = {
    "status": "on",
    "status-position": "bottom",
    "status-right": "#{" + SUMMARY + "}",
    "status-right-length": "60",
}
HOOKS = (
    "client-active", "client-attached", "client-detached", "client-resized",
    "client-session-changed", "session-window-changed", "after-resize-pane",
    "after-resize-window",
)


def option(target, name):
    return tm("show-options", "-qv", "-t", target, name)


def hook_index(target, event):
    return f"{event}[{6700 + int(target[1:])}]"


def install(target):
    if option(target, ENABLED) == "1":
        return
    prior = {name: option(target, name) for name in STATUS_OPTIONS
             if tm("show-options", "-q", "-t", target, name)}
    tm("set-option", "-t", target, SAVED, json.dumps(prior))
    for name, value in STATUS_OPTIONS.items():
        tm("set-option", "-t", target, name, value)
    env = {
        "FLEET_STATE": owner.state_dir(),
        "FLEET_TMUX_SOCKET": os.environ.get("FLEET_TMUX_SOCKET", ""),
        "FLEET_TMUX_SESSION": os.environ.get("FLEET_TMUX_SESSION", "fleet"),
    }
    command = shlex.join(["env", *(f"{k}={v}" for k, v in env.items()),
                          sys.executable, os.path.abspath(__file__), "hook"])
    # Global hooks also see clients on sessions that link this session's deskA.
    log_path = shlex.quote(os.path.join(owner.state_dir(), "desk-layout.log"))
    command += f" >/dev/null 2>>{log_path} || :"
    hook = "run-shell -b " + shlex.quote(command.replace("#", "##"))
    for event in HOOKS:
        tm("set-hook", "-g", hook_index(target, event), hook)
    tm("set-option", "-t", target, ENABLED, "1")


def session_windows():
    rows = tm("list-windows", "-a", "-F",
              "#{session_id}:#{session_group}:#{window_id}:#{window_index}:#{window_active}:#{pane_id}")
    indexes, focus, groups = {}, {}, {}
    for row in rows.splitlines():
        session, group_name, window, index, active, pane = row.split(":", 5)
        indexes.setdefault(session, {})[int(index)] = window
        groups[session] = group_name
        if active == "1":
            focus[session] = (window, pane)
    return indexes, focus, groups


def allocate(indexes, session):
    index = 3
    while index in indexes[session]:
        index += 1
    indexes[session][index] = None
    return f"{session}:{index}"


def batch(commands, guards):
    """Put every move, geometry change and focus restoration in one server queue."""
    if not commands:
        return True
    script = " ; ".join(shlex.join(command) for command in commands)
    for target, condition in guards:
        script = shlex.join(["if-shell", "-F", "-t", target, condition, script,
                             "display-message -p retry"])
    return tm("if-shell", "-F", "1", script) != "retry"


def live_desks():
    roster = owner._roster()
    snapshot = owner.snapshot()
    return {name: entry["pane"] for name, entry in roster.items()
            if name in ("ROUTE", "DECIDE", "WATCH", "LEARN", "LISTEN", "BROWSE", *OPTIONAL)
            and isinstance(entry, dict)
            and owner.state(name, entry.get("pane"), snapshot, no_dead=True) == owner.OWN}


def note(message):
    logging.warning("%s", message)


def focus_guard(session, window, pane):
    return session + ":", f"#{{==:#{{window_id}}/#{{pane_id}},{window}/{pane}}}"


def layout_summary(target, requested, shown):
    waiting = [name for name in requested if name not in shown]
    summary = " | ".join(label + " " + ", ".join(names)
                         for label, names in (("Shown:", shown), ("Waiting:", waiting)) if names)
    text = " " + (summary or "Optional desks hidden") + " "
    if option(target, SUMMARY) != text.strip():
        tm("set-option", "-t", target, SUMMARY, text)


def reconcile(target, action, desk):
    if action in ("show", "hide"):
        tm("set-option", "-t", target, REQUEST + desk.lower(), "1" if action == "show" else "0")
    requested = [name for name in OPTIONAL if option(target, REQUEST + name.lower()) == "1"]
    for _ in range(4):
        desks = live_desks()
        if not {"ROUTE", "DECIDE"} <= desks.keys():
            return
        decide, route = desks["DECIDE"], desks["ROUTE"]
        window, width, height, zoom, base, previous = fmt(
            decide, "#{window_id} #{window_width} #{window_height} #{window_zoomed_flag} "
            "#{pane-base-index} #{window_layout}").split()
        current = panes_in(window)
        shown = [name for name in OPTIONAL if desks.get(name) in current]
        if zoom == "1":
            zoomed = fmt(window, "#{pane_id}")
            shown = [name for name in shown if desks[name] == zoomed]
        wanted, body = plan(int(width), int(height), desks, set(requested) & desks.keys())
        unrelated = set(current) - {desks[n] for n in ("ROUTE", "DECIDE", *OPTIONAL) if n in desks}
        if unrelated:
            if option(target, "@fleet-desk-layout-extra-pane") != "1":
                note("deskA has an extra or dead pane; layout skipped")
                tm("set-option", "-t", target, "@fleet-desk-layout-extra-pane", "1")
        elif option(target, "@fleet-desk-layout-extra-pane") == "1":
            tm("set-option", "-u", "-t", target, "@fleet-desk-layout-extra-pane")
        if unrelated or zoom == "1":
            break
        layout = checksum(body)
        commands = []
        indexes, focus, groups = session_windows()
        destinations = {}
        for name in OPTIONAL:
            pane = desks.get(name)
            if pane is None or pane in wanted:
                continue
            home = fmt(pane, "#{window_id}")
            if home == window or len(panes_in(home)) > 1:
                dest = allocate(indexes, target)
                commands.append(["break-pane", "-d", "-s", pane, "-t", dest,
                                 "-n", "hidden-" + name.lower()])
                for session, (active_window, selected) in focus.items():
                    if (active_window, selected) != (home, pane):
                        continue
                    mirror = dest
                    if session != target and (not groups[target] or groups[session] != groups[target]):
                        mirror = allocate(indexes, session)
                        commands.append(["link-window", "-d", "-s", dest, "-t", mirror])
                    elif session != target:
                        mirror = session + ":" + dest.split(":")[1]
                    destinations[session] = mirror
            elif fmt(pane, "#{window_name}") != "hidden-" + name.lower():
                commands.append(["rename-window", "-t", home, "hidden-" + name.lower()])
        arriving = []
        for pane in wanted:
            if pane in current:
                continue
            src = fmt(pane, "#{window_id}")
            arriving.append(pane)
            if pane == route:
                commands.append(["join-pane", "-d", "-f", "-v", "-l", "1", "-s", pane, "-t", decide])
            else:
                commands.append(["join-pane", "-d", "-f", "-v", "-l", "1", "-s", pane,
                                 "-t", route if pane == desks.get("AUTH") else decide])
            for session, (active_window, selected) in focus.items():
                if (active_window, selected) == (src, pane):
                    if window not in indexes[session].values():
                        commands.append(["link-window", "-d", "-s", window, "-t", allocate(indexes, session)])
                    destinations[session] = session + ":" + window

        occupants = {pane for active_window, pane in focus.values() if active_window == window and pane in wanted}
        followed = {pane for session, (_, pane) in focus.items()
                    if session in destinations and pane in arriving}
        # A shared tmux window has one active pane. Keep both existing inputs valid
        # until every affected session agrees on which pane should receive keys.
        if followed and len(occupants | followed) > 1:
            break
        if current != wanted or previous != layout:
            if current != wanted:
                for index, pane in enumerate(wanted, int(base)):
                    commands.append(["swap-pane", "-d", "-s", pane, "-t", f"{window}.{index}"])
            commands.append(["select-layout", "-t", window, layout])
            selected = fmt(window, "#{pane_id}")
            selected = next(iter(followed), selected)
            commands.append(["select-pane", "-t", selected if selected in wanted else decide])
        for dest in destinations.values():
            commands.append(["select-window", "-t", dest])
        guards = [focus_guard(s, w, p) for s, (w, p) in focus.items()]
        guards.append((window, f"#{{&&:#{{==:#{{window_width}}x#{{window_height}},{width}x{height}}},"
                               "#{==:#{window_zoomed_flag},0}}"))
        if batch(commands, guards):
            shown = [name for name in OPTIONAL if desks.get(name) in wanted]
            break
    else:
        note("desk layout deferred while the operator changed focus")
        shown = [name for name in OPTIONAL if desks.get(name) in panes_in(window)]

    layout_summary(target, requested, shown)
    if action == "show":
        print(f"{desk}: {'visible' if desk in shown else 'deferred'}")
    if action == "hide":
        print(f"{desk}: {'deferred' if desk in shown else 'hidden'}")


def disable(target):
    desks = live_desks()
    commands = []
    indexes, focus, groups = session_windows()
    if "ROUTE" in desks and "DECIDE" in desks:
        route_window = fmt(desks["ROUTE"], "#{window_id}")
        if route_window == fmt(desks["DECIDE"], "#{window_id}"):
            commands.append(["select-layout", "-t", route_window, "even-horizontal"])
    for name, hosts, window_name in (
            ("AUTH", ("ROUTE", "DECIDE"), "deskA"),
            ("INBOX", ("LEARN", "WATCH"), "deskB"),
            ("OUTBOX", ("LISTEN", "BROWSE"), "deskC")):
        pane = desks.get(name)
        if not pane:
            continue
        source = fmt(pane, "#{window_id}")
        host_name = next((key for key in hosts if key in desks), None)
        if host_name:
            host = desks[host_name]
            dest = fmt(host, "#{window_id}")
            if source != dest:
                flags = ["-v", "-b", "-l", "40%"] if name == "AUTH" else (
                    ["-v", "-l", "40%"] if host_name == "LEARN" else ["-h"])
                commands.append(["join-pane", "-d", *flags, "-s", pane, "-t", host])
                for session, selection in focus.items():
                    if selection == (source, pane):
                        if dest not in indexes[session].values():
                            commands.append(["link-window", "-d", "-s", dest,
                                             "-t", allocate(indexes, session)])
                        commands.extend([["select-window", "-t", session + ":" + dest],
                                         ["select-pane", "-t", pane]])
        elif len(panes_in(source)) == 1:
            commands.append(["rename-window", "-t", source, window_name])
        else:
            destination = allocate(indexes, target)
            commands.append(["break-pane", "-d", "-s", pane, "-t", destination, "-n", window_name])
            for session, selection in focus.items():
                if selection != (source, pane):
                    continue
                mirror = destination
                if session != target and (not groups[target] or groups[session] != groups[target]):
                    mirror = allocate(indexes, session)
                    commands.append(["link-window", "-d", "-s", destination, "-t", mirror])
                elif session != target:
                    mirror = session + ":" + destination.split(":")[1]
                commands.append(["select-window", "-t", mirror])
    if not batch(commands, [focus_guard(s, w, p) for s, (w, p) in focus.items()]):
        raise ValueError("focus changed while restoring the previous layout; retry")
    for event in HOOKS:
        tm("set-hook", "-gu", hook_index(target, event))
    prior = json.loads(option(target, SAVED) or "{}")
    for name in STATUS_OPTIONS:
        if name in prior:
            tm("set-option", "-t", target, name, prior[name])
        else:
            tm("set-option", "-u", "-t", target, name)
    for name in (ENABLED, SAVED, SUMMARY, "@fleet-desk-layout-extra-pane",
                 *(REQUEST + d.lower() for d in OPTIONAL)):
        tm("set-option", "-u", "-t", target, name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "disable", "show", "hide", "refresh", "hook"))
    parser.add_argument("desk", nargs="?", choices=OPTIONAL)
    args = parser.parse_args()
    if (args.action in ("show", "hide")) != bool(args.desk):
        parser.error("show and hide require AUTH, INBOX or OUTBOX")
    session = os.environ.get("FLEET_TMUX_SESSION", "fleet")
    hook = args.action == "hook"
    try:
        logging.basicConfig(filename=os.path.join(owner.state_dir(), "desk-layout.log"),
                            format="%(asctime)s %(message)s")
        target = fmt("=" + session + ":", "#{session_id}")
        with open(os.path.join(owner.state_dir(), "desk-layout.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            enabled = option(target, ENABLED) == "1"
            if args.action == "enable":
                install(target)
            elif args.action == "disable":
                if enabled:
                    disable(target)
                return 0
            elif not enabled:
                if hook:
                    return 0
                raise ValueError("adaptive desk layout is disabled; set FLEET_DESK_LAYOUT=1 for fleet desks up")
            reconcile(target, args.action, args.desk)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        message = (getattr(err, "stderr", None) or str(err)).strip()
        if hook:
            note(message)
        else:
            print("FAIL desk layout: " + message, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
