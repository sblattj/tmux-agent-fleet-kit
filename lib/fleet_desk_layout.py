"""Reconcile optional desk panes without restarting their tmux processes."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import shlex
import signal
import subprocess
import sys
import time

import fleet_cred_env as cred_env
import fleet_desk_divider as divider
import fleet_pane_owner as owner
import fleet_rows
from fleet_tmux_keys import table_key
from fleet_tmux_layout import checksum, plain_layout


BROWSER_JOBS = "BROWSER-JOBS"
OPTIONAL_DESKS = {
    "AUTH": (("ROUTE", "DECIDE"), "deskA"),
    "INBOX": (("LEARN", "WATCH"), "deskB"),
    "OUTBOX": (("LISTEN", "BROWSE"), "deskC"),
    BROWSER_JOBS: ((), BROWSER_JOBS),
}
OPTIONAL = tuple(OPTIONAL_DESKS)
ENABLED = "@fleet-desk-layout"
REQUEST = "@fleet-desk-layout-request-"
BROWSER_REQUEST = REQUEST + BROWSER_JOBS.lower()
SUMMARY = "@fleet-desk-layout-summary"
SAVED = "@fleet-desk-layout-saved-status"
MIN_WIDTH = 80
MIN_ROUTE_WIDTH = 20
MIN_SPLIT_WIDTH = 40  # issue #1233: DECIDE's least width beside ROUTE while the divider is kept
MIN_HEIGHT = 18
POPUP_HEIGHT = 6
# Issue #644: roles.toml deska_burn_pane = "on" puts the burn pane (`fleet burn-pane --watch 30`) where ROUTE sits in
# deskA and ROUTE in a window of its own, hidden-route, still live. Only a CLI entry reads roles.toml (resolve_burn);
# the switch, the pane and the swap are session options, so the watcher reads tmux only.
BURN = "@fleet-desk-burn"
BURN_PANE = "@fleet-desk-burn-pane"
ROUTE_SHOWN = "@fleet-desk-route-shown"
BURN_KEY = "@fleet-desk-burn-key"
SWAP_KEY = "R"  # prefix R: unbound in a stock tmux
# Issue #657: a swap asked for while deskA is zoomed waits here and applies once it is unzoomed; the note option keeps
# the zoomed deferral to one desk-layout.log line per zoom.
SWAP_PENDING = "@fleet-desk-route-swap-pending"
ZOOMED = "@fleet-desk-layout-zoomed"
ZOOM_DEFERRED = "deferred: deskA is zoomed; unzoom to apply"
BURN_OPTIONS = (BURN, BURN_PANE, ROUTE_SHOWN, BURN_KEY, SWAP_PENDING)
HIDDEN_ROUTE = "hidden-route"
HIDDEN_BURN = "hidden-burn"
# Issue #674: the session options above die with the tmux server. This file, in the fleet state dir, keeps the human's
# choice (on or off) so fleet desks up and the restore path on a new server put the layout back by themselves.
STATE_FILE = "desk-layout.json"


def state_path():
    return os.path.join(owner.state_dir(), STATE_FILE)


def read_state():
    """'on', 'off', or None when the file is missing or can't be read."""
    try:
        with open(state_path()) as f:
            value = json.load(f).get("layout")
    except (OSError, ValueError, AttributeError):
        return None
    return value if value in ("on", "off") else None


def write_state(value):
    """Best effort: a state dir that can't be written never stops the layout."""
    if read_state() == value:
        return
    path = state_path()
    try:
        with open(path + ".tmp", "w") as f:
            json.dump({"layout": value, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, f)
            f.write("\n")
        os.replace(path + ".tmp", path)
    except OSError as err:
        note(f"{STATE_FILE} not written ({err})")


def burn_wanted():
    try:
        import fleet_roles
        return fleet_roles.resolve("deska_burn_pane")[0] == "on"
    except Exception:  # fleet_roles.RolesError and friends: an unreadable roles.toml asks for nothing
        return False


def saved():
    """What a session with no layout options should get (#674): (value, why). '1' when the state file says on, or when
    there is no file and roles.toml deska_burn_pane = "on" (the burn pane needs the layout); '0' when the file says off
    (the human's disable); '' with neither."""
    value = read_state()
    if value == "on":
        return "1", STATE_FILE + " says on"
    if value == "off":
        return "0", STATE_FILE + " says off"
    if burn_wanted():
        return "1", 'roles.toml deska_burn_pane = "on"'
    return "", "no saved layout"


def tm(*args, stdin=None):
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    command = ["tmux", *(["-uL", socket] if socket else ["-u"]), *args]
    return fleet_rows.run(command, check=True, capture_output=True,
                          timeout=10, input=stdin).stdout.removesuffix("\n")


def prefix_key(key):
    """KEY's line in the prefix table, or "". Read from the whole listing: tmux 3.7c prints nothing for any filtered
    `list-keys -T prefix <key>` and exits 0, even while the key is bound (#810)."""
    return table_key(tm("list-keys"), "prefix", key)


def fmt(target, expression):
    return tm("display-message", "-p", "-t", target, expression)


def panes_in(window):
    return fleet_rows.split(tm("list-panes", "-t", window, "-F", "#{pane_id}"))


def cell(width, height, left, top, pane):
    return f"{width}x{height},{left},{top},{pane[1:]}"


def group(width, height, left, top, children, vertical=False):
    start, end = ("[", "]") if vertical else ("{", "}")
    return f"{width}x{height},{left},{top}{start}{','.join(children)}{end}"


def split_ratios():
    """Issue #1233: {key: [a, b]} of the dividers the human moved ({}: half and half), or None with the switch off."""
    on, ratios = divider.load()
    return ratios if on else None


def plan(width, height, desks, requested, left_pane=None, ratios=None):
    """Return the desired pane order and serialized tmux geometry. LEFT_PANE takes ROUTE's cell (the burn pane, #644).
    RATIOS (split_ratios) sets ROUTE | DECIDE and AUTH / ROUTE on a window wide enough for both (#1233)."""
    route, decide = left_pane or desks["ROUTE"], desks["DECIDE"]
    columns = MIN_WIDTH + MIN_ROUTE_WIDTH + 1
    needs_full_height = width >= MIN_WIDTH + 2 and MIN_HEIGHT <= height < MIN_HEIGHT + 2
    if width < columns and height >= 3 and not needs_full_height:
        return [route, decide], group(width, height, 0, 0, [
            cell(width, 1, 0, 0, route),
            cell(width, height - 2, 0, 2, decide),
        ], vertical=True)

    left = min((width - 1) // 2, max(1, width - 1 - MIN_WIDTH))
    if ratios is not None and width >= columns:
        left = divider.share(width - 1, ratios.get(divider.COLUMNS, [1, 1]), [MIN_ROUTE_WIDTH, MIN_SPLIT_WIDTH])[0]
    right = width - 1 - left
    x = left + 1
    order = [route, decide]
    left_body = cell(left, height, 0, 0, route)
    right_body = cell(right, height, x, 0, decide)
    if width >= columns and height >= MIN_HEIGHT:
        auth_height = (height - 1) * 2 // 5 if "AUTH" in requested else 0
        if auth_height and divider.COLUMN in (ratios or {}):
            least = [POPUP_HEIGHT, POPUP_HEIGHT]
            popup = POPUP_HEIGHT + 1 if BROWSER_JOBS in requested else 0
            auth_height = divider.share(height - 1 - popup, ratios[divider.COLUMN], least)[0]
            if popup and (height - 1 - popup < 2 * POPUP_HEIGHT or height - auth_height - 1 < 2 * popup - 1):  # the browser pane waits: AUTH and ROUTE have it all
                auth_height = divider.share(height - 1, ratios[divider.COLUMN], least)[0]
        left_top = auth_height + 1 if auth_height else 0
        left_bottom = height
        left_cells = []
        if auth_height:
            order.insert(0, desks["AUTH"])
            left_cells.append(cell(left, auth_height, 0, 0, desks["AUTH"]))
        if BROWSER_JOBS in requested and height - left_top >= 2 * (POPUP_HEIGHT + 1) - 1:
            left_bottom -= POPUP_HEIGHT + 1
        left_cells.append(cell(left, left_bottom - left_top, 0, left_top, route))
        if left_bottom != height:
            order.insert(-1, desks[BROWSER_JOBS])
            left_cells.append(cell(left, POPUP_HEIGHT, 0, left_bottom + 1, desks[BROWSER_JOBS]))
        if len(left_cells) > 1:
            left_body = group(left, height, 0, 0, left_cells, vertical=True)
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


STATUS_OPTIONS = {
    "status": "on",
    "status-position": "bottom",
    "status-right": "#{" + SUMMARY + "}",
    "status-right-length": "60",
}


def option(target, name):
    return tm("show-options", "-qv", "-t", target, name)


# fleet_update_migration.LAYOUT_PENDING: the 1.0 move's layout step has not worked yet, so the next update would turn the
# layout on over a 0. Once the layout is on by any way, a later 0 is the human's own disable (#446, Q788).
MOVE_PENDING = ("migration-1.0", "layout-pending")


def install(target):
    if option(target, ENABLED) != "1":
        # The snapshot is the install journal. Save it before changing any
        # option and keep it through subsequent attempts until rollback ends.
        if not option(target, SAVED):
            prior = {name: option(target, name) for name in STATUS_OPTIONS
                     if tm("show-options", "-q", "-t", target, name)}
            tm("set-option", "-t", target, SAVED, json.dumps(prior))
        for name, value in STATUS_OPTIONS.items():
            tm("set-option", "-t", target, name, value)
        # A server started by the opt-in command inherits its environment.
        # Launches and restarts use the persisted session setting instead.
        tm("set-environment", "-gu", "FLEET_DESK_LAYOUT")
        tm("set-option", "-t", target, ENABLED, "1")
    try:  # only once it is on: a failed install leaves the update's retry in place
        os.unlink(os.path.join(owner.state_dir(), *MOVE_PENDING))
    except OSError:
        pass


WATCH_LOCK, WATCH_PID = "desk-layout.watch.lock", "desk-layout.watch.pid"


def watcher_running(state=None):
    """True while a watcher holds desk-layout.watch.lock."""
    with open(os.path.join(state or owner.state_dir(), WATCH_LOCK), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


WATCH_CODE = "@fleet-desk-layout-watch-code"


def watch_code():
    """Which code a watcher started now runs: an update replaces one that still runs the old (#1233)."""
    digest = hashlib.sha256()
    for path in (os.path.abspath(__file__), divider.__file__):
        with open(path, "rb") as f:
            digest.update(f.read())
    return digest.hexdigest()[:12]


def stop_old_watcher(target):
    """True once the running watcher, which has older code, is gone. Only a pid whose command line names this watcher,
    session and server is stopped (fleet_watchers.dl_holder)."""
    try:
        import fleet_watchers
        pid = fleet_watchers.dl_holder(target, fmt(target, "#{pid}"))
        if not pid:
            return not watcher_running()
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except Exception as err:  # a reader that fails leaves the old watcher at work, as before
        note(f"old desk layout watcher left running ({err}); fleet watchers restart replaces it")
        return False
    end = time.time() + 5
    while watcher_running():
        if time.time() > end:
            note("old desk layout watcher still holds its lock; fleet watchers restart replaces it")
            return False
        time.sleep(.05)
    return True


def start_script(target, script, *args):
    """Run SCRIPT ARGS TARGET SERVER-PID in the background, as a child of the tmux server."""
    env = {
        "FLEET_STATE": owner.state_dir(),
        "FLEET_TMUX_SOCKET": os.environ.get("FLEET_TMUX_SOCKET", ""),
        "FLEET_TMUX_SESSION": os.environ.get("FLEET_TMUX_SESSION", "fleet"),
    }
    if os.environ.get("FLEET_DIVIDER_POLL"):  # set by tests only
        env["FLEET_DIVIDER_POLL"] = os.environ["FLEET_DIVIDER_POLL"]
    server_pid = fmt(target, "#{pid}")
    # issue #923: run-shell hands the watcher the tmux server's env; drop a static credential (fleet_cred_env)
    command = shlex.join(["env", *cred_env.unset_args(), *(f"{k}={v}" for k, v in env.items()),
                          sys.executable, script, *args, target, server_pid])
    tm("run-shell", "-b", (command + " >/dev/null 2>&1 || :").replace("#", "##"))


def ensure_watcher(target):
    code = watch_code()
    if watcher_running() and (option(target, WATCH_CODE) == code or not stop_old_watcher(target)):
        return
    tm("set-option", "-t", target, WATCH_CODE, code)
    start_script(target, os.path.abspath(__file__), "watch")


FOCUS_ROW = "#{session_id}/#{window_id}/#{pane_id}/#{session_attached}|"
FOCUS = "#{S:" + FOCUS_ROW + "}"
DESK_NAMES = "|".join(name.lower() for name in ("ROUTE", "DECIDE", *OPTIONAL))
DIVIDED_WINDOW = "#{P:#{?#{m/ri:^(" + "|".join((*divider.ORDER, BROWSER_JOBS)) + ")$,#{@fleet-desk}},1,}}"  # deskB, C too
DESK_WINDOW = "#{P:#{?#{m/r:^(" + DESK_NAMES + ")$,#{@fleet-desk}},1,}}"


def matching_loop(scope, condition, body):
    return f"#{{{scope}:#{{?{condition},{body},}}}}"


def focus_snapshot(target):
    snapshot = fmt(target + ":", FOCUS)
    focus, attached = {}, set()
    for row in snapshot.rstrip("|").split("|"):
        session, window, pane, count = row.split("/")
        focus[session] = window, pane
        if int(count):
            attached.add(session)
    return snapshot, focus, attached


def session_windows():
    rows = tm("list-windows", "-a", "-F",
              "#{session_id}:#{session_group}:#{window_id}:#{window_index}")
    indexes, groups = {}, {}
    for row in fleet_rows.split(rows):
        session, group_name, window, index = row.split(":", 3)
        indexes.setdefault(session, {})[int(index)] = window
        groups[session] = group_name
    return indexes, groups


def allocate(indexes, session):
    index = 3
    while index in indexes[session]:
        index += 1
    indexes[session][index] = None
    return f"{session}:{index}"


def tmux_quote(value):
    # Source files are parsed as tmux commands. Quote every argument so its
    # spaces, embedded quotes and semicolons survive parsing as literal data.
    return "'" + value.replace("'", "'\\''") + "'"


def script_line(command):
    return " ".join(map(tmux_quote, command))


WINDOW_MOVES = {"join-pane", "move-pane", "move-window", "swap-window", "kill-window", "unlink-window"}


def batch_script(commands):
    moved = False
    for command in commands:
        verb = command[0]
        if moved and verb == "select-window":
            raise ValueError("select-window must precede window moves in a desk layout batch")
        moved = moved or verb in WINDOW_MOVES
    # Newlines create separate tmux command groups. A semicolon chain
    # discards its remaining commands when any command fails.
    separator = " ; "
    lines = []
    for command in reversed(commands):
        lines.append(script_line(command))
        if command[0] == "break-pane":
            # Recheck at execution time in case another tmux command removed
            # a pane after planning. The branch owns the entire remainder
            # so a refused break cannot be followed by a link or selection.
            pane = command[command.index("-s") + 1]
            check = script_line(["if-shell", "-F", "-t", pane, "#{>:#{window_panes},1}"])
            lines = [check + " { " + separator.join(reversed(lines)) + " } { display-message -p retry }"]
    return separator.join(reversed(lines)) + "\n"


def batch(commands, target, snapshot, windows, geometry=None):
    """Validate once in the server, then apply the entire command list."""
    if not commands:
        return True
    body = batch_script([part for command in commands for part in (
        [command, divider.own_mark(command[2])] if command[:2] == ["select-layout", "-t"] else [command])])
    windows = {window for window in windows if window}
    pattern = "|".join(sorted(windows))
    relevant = f"#{{m/r:^({pattern})$,#{{window_id}}}}"
    current = matching_loop("S", relevant, FOCUS_ROW)
    expected = "".join(row + "|" for row in snapshot.rstrip("|").split("|")
                       if row and row.split("/")[1] in windows)
    guard = f"#{{==:{current},{expected}}}"
    if geometry:
        window, width, height, *more = geometry
        target = window
        dimensions = f"#{{==:#{{window_width}}x#{{window_height}},{width}x{height}}}"
        zoom = "#{==:#{window_zoomed_flag},0}"
        guard = f"#{{&&:{guard},#{{&&:{dimensions},{zoom}}}}}"
        for condition in more:
            guard = f"#{{&&:{guard},{condition}}}"
    script = (script_line(["if-shell", "-F", "-t", target, guard]) +
              " {\n" + body + "} { display-message -p retry }\n")
    return "retry" not in tm("source-file", "-", stdin=script).splitlines()


def link_for_viewer(commands, indexes, groups, session, source):
    for index, window in indexes[session].items():
        if window == source:
            return f"{session}:{index}"
    slot = allocate(indexes, session)
    commands.append(["link-window", "-d", "-s", source, "-t", slot])
    index = int(slot.split(":")[1])
    for sibling, slots in indexes.items():
        if sibling == session or (groups[session] and groups[session] == groups[sibling]):
            slots[index] = source
    return slot


def select_join_destination(commands, recovery, indexes, groups, session, source, pane, dest):
    link_for_viewer(commands, indexes, groups, session, dest)
    target = session + ":" + dest
    commands.append(["select-window", "-t", target])
    commands.append(["display-message", "-p", "-t", target, "selected " + session + " #{pane_id}"])
    recovery[session] = (source, pane, dest)


def apply_moves(commands, target, snapshot, affected, recovery, geometry=None):
    try:
        return batch(commands, target, snapshot, affected, geometry)
    except subprocess.CalledProcessError as failure:
        if recovery:
            try:
                current, focus, _ = focus_snapshot(target)
                selections = dict(line.split()[1:] for line in (failure.stdout or "").splitlines()
                                  if line.startswith("selected "))
                restore = []
                for session, (source, pane, dest) in recovery.items():
                    # A completed join or a change of focus after the error
                    # takes precedence over our preselection.
                    if focus.get(session) == (dest, selections.get(session)) and fmt(pane, "#{window_id}") == source:
                        restore.append(["select-window", "-t", session + ":" + source])
                batch(restore, target, current, affected)
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                note(f"could not restore focus after a failed desk move: {err}")
        raise


def can_break(remaining, window):
    if window not in remaining:
        remaining[window] = len(panes_in(window))
    if remaining[window] <= 1:
        return False
    remaining[window] -= 1
    return True


def live_desks():
    roster = owner._roster()
    snapshot = owner.snapshot()
    return {name: entry["pane"] for name, entry in roster.items()
            if name in ("ROUTE", "DECIDE", "WATCH", "LEARN", "LISTEN", "BROWSE", *OPTIONAL)
            and isinstance(entry, dict)
            and (name != BROWSER_JOBS or entry.get("role") == "browse")
            and owner.state(name, entry.get("pane"), snapshot, no_dead=name != BROWSER_JOBS) == owner.OWN}


def burn_panes(target):
    """(known, live) for the burn pane (#644): KNOWN is its pane id while that pane exists (dead or not), LIVE the same
    id only while the switch is on and its command still runs. A dead or missing pane is never respawned here: ROUTE
    takes its cell back, and only a CLI entry (resolve_burn) starts a new one."""
    pane = option(target, BURN_PANE)
    if not pane.startswith("%"):
        return None, None
    try:
        found, dead = fmt(pane, "#{pane_id} #{pane_dead}").split()
    except (subprocess.CalledProcessError, ValueError):
        return None, None
    if found != pane:
        return None, None
    return pane, pane if option(target, BURN) == "1" and dead == "0" else None


def burn_command():
    command = os.environ.get("FLEET_BURN_PANE_COMMAND")
    if command:
        return command
    fleet = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "fleet")
    return shlex.join([fleet, "info-pane", "--watch", "30"])  # issue #659: the info pane (burn-pane: its old name)


def burn_env():
    env = {"FLEET_STATE": owner.state_dir(),
           "FLEET_TMUX_SOCKET": os.environ.get("FLEET_TMUX_SOCKET", ""),
           "FLEET_TMUX_SESSION": os.environ.get("FLEET_TMUX_SESSION", "fleet"),
           # issue #683: the info pane is the human's, so no FLEET_ROLE a lane started the tmux server with reaches it.
           # Issue #757: nor its FLEET_NAME or FLEET_SIDE, or a letter on a call runs as that lane and is refused
           "FLEET_ROLE": "", "FLEET_NAME": "", "FLEET_SIDE": ""}
    for name in ("FLEET_CONFIG_DIR", "FLEET_ROLES_FILE"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def ensure_burn_pane(target):
    known, live = burn_panes(target)
    if live:
        return live
    if known:  # a dead pane kept by remain-on-exit: make room for the new one
        tm("kill-pane", "-t", known)
    indexes, _ = session_windows()
    dest = allocate(indexes, target)
    flags = [arg for key, value in burn_env().items() for arg in ("-e", f"{key}={value}")]
    pane = tm("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", dest, "-n", HIDDEN_BURN, *flags, burn_command())
    tm("set-option", "-t", target, BURN_PANE, pane)
    return pane


# issue #717: the info pane's own background while it is the active pane of its window, and its plain style otherwise.
# Pane options (set -p): no other pane's style changes, and they travel with the pane through join, break and swap.
# Issue #726: the colour is roles.toml info_pane_tint, kit default #18202e (a deep slate; it was colour17), off for none.
DEFAULT_TINT = "#18202e"


def tint():
    """Issue #726: roles.toml info_pane_tint, normalised ("off" or a tmux colour). A bad value is a bad key like any
    other (the reader WARNs, fleet roles check names it) and the default applies; this logs a note for it too."""
    try:
        import fleet_roles
        settings, _, err = fleet_roles.load()
        if err and "info_pane_tint" in err:
            note(f"roles.toml info_pane_tint is not a tmux colour; the default {fleet_roles.KIT_TOP['info_pane_tint']} "
                 "applies (fleet roles check)")
        return fleet_roles.resolve("info_pane_tint", settings=settings)[0] or DEFAULT_TINT
    except Exception as err:  # fleet_roles.RolesError and friends: an unreadable roles.toml keeps the default
        note(f"roles.toml info_pane_tint not read ({err}); the default {DEFAULT_TINT} applies")
        return DEFAULT_TINT


def focus_styles(colour=None):
    colour = tint() if colour is None else colour
    return (("window-style", "default"), ("window-active-style", "default" if colour == "off" else "bg=" + colour))


def own_socket():
    """True when the fleet runs on its own tmux server (-L NAME, issue #680), not the human's default socket."""
    sock = os.environ.get("FLEET_TMUX_SOCKET") or ""
    return sock not in ("", "default")


def style_burn_pane(pane):
    """Issue #717: tint the info pane while it has focus. Its pane styles are set when they differ (desks up, layout
    enable and refresh come through here, so a pane made before the upgrade gets them too). On the
    fleet's own tmux server focus-events goes on, so tmux tells the pane at once when it gains or loses focus (the
    FOCUSED bar, lib/fleet_info_views.py); on the human's default server that server-wide option is left alone and the
    pane's once-a-second #{pane_active} poll draws the bar instead. A tmux without pane options only logs a note.
    Issue #726: the tint is roles.toml info_pane_tint; off sets window-active-style back to default."""
    if not pane:
        return
    try:
        for name, value in focus_styles():
            if tm("show-options", "-pqv", "-t", pane, name) != value:
                tm("set-option", "-p", "-t", pane, name, value)
        if own_socket() and tm("show-options", "-sqv", "focus-events") != "on":
            tm("set-option", "-s", "focus-events", "on")
    except subprocess.CalledProcessError as err:
        note(f"info pane focus tint not set: {(err.stderr or '').strip() or err}")


def swap_binding(target):
    command = shlex.join(["env", *(f"{k}={v}" for k, v in burn_env().items()),
                          sys.executable, os.path.abspath(__file__), "swap-route"]) + " >/dev/null 2>&1 || :"
    return ["if-shell", "-F", "#{==:#{session_id}," + target + "}",
            "run-shell -b " + tmux_quote(command.replace("#", "##")),
            "display-message " + tmux_quote("prefix " + SWAP_KEY + " swaps ROUTE and the burn pane in the fleet session")]


def bind_swap(target):
    """prefix R swaps ROUTE and the burn pane back and forth. Key tables are server-wide: a key bound to something
    else is left alone (fleet desks layout swap-route still works), and only a binding the kit made is taken out."""
    try:
        current = prefix_key(SWAP_KEY)
    except subprocess.CalledProcessError:
        current = ""
    if current and "swap-route" not in current:
        if option(target, BURN_KEY) != "taken":
            note(f"prefix {SWAP_KEY} is bound to something else; fleet desks layout swap-route swaps ROUTE back")
            tm("set-option", "-t", target, BURN_KEY, "taken")
        return
    tm("bind-key", "-T", "prefix", SWAP_KEY, *swap_binding(target))
    if option(target, BURN_KEY) != "1":
        tm("set-option", "-t", target, BURN_KEY, "1")


def unbind_swap(target):
    if option(target, BURN_KEY) == "1":
        try:
            if "swap-route" in prefix_key(SWAP_KEY):
                tm("unbind-key", "-T", "prefix", SWAP_KEY)
        except subprocess.CalledProcessError:
            pass
    if option(target, BURN_KEY):
        tm("set-option", "-u", "-t", target, BURN_KEY)


def resolve_burn(target):
    """Read roles.toml deska_burn_pane at a CLI entry and persist it for the watcher. An unreadable file keeps what the
    session has."""
    try:
        import fleet_roles
        on = fleet_roles.resolve("deska_burn_pane")[0] == "on"
    except Exception as err:  # fleet_roles.RolesError and friends: keep the session's state
        note(f"roles.toml deska_burn_pane not read ({err}); burn pane left as it was")
        return
    want = "1" if on else "0"
    if option(target, BURN) != want:
        tm("set-option", "-t", target, BURN, want)
    if on:
        style_burn_pane(ensure_burn_pane(target))
        bind_swap(target)
    else:
        unbind_swap(target)


def drop_burn(target):
    """With the switch off, end a burn pane once reconcile has moved it out of deskA."""
    if option(target, BURN) == "1":
        return
    known, _ = burn_panes(target)
    if known:
        desks = live_desks()
        decide = desks.get("DECIDE")
        if decide and fmt(known, "#{window_id}") == fmt(decide, "#{window_id}"):
            return
        tm("kill-pane", "-t", known)
    if option(target, BURN_PANE):
        tm("set-option", "-u", "-t", target, BURN_PANE)
    for name in (ROUTE_SHOWN, SWAP_PENDING):
        if option(target, name):
            tm("set-option", "-u", "-t", target, name)


def deska_zoomed():
    decide = live_desks().get("DECIDE")
    return bool(decide) and fmt(decide, "#{window_zoomed_flag}") == "1"


def swap_route(target):
    """Swap ROUTE and the burn pane: True when ROUTE is in deskA now, False when the burn pane is. While deskA is zoomed
    nothing can move (#657): the swap is kept pending (a second one cancels it) and None is returned."""
    if not burn_panes(target)[1]:
        raise ValueError("no burn pane runs (roles.toml deska_burn_pane = \"on\" and fleet desks layout refresh start it)")
    if deska_zoomed():
        if option(target, SWAP_PENDING) == "1":
            tm("set-option", "-u", "-t", target, SWAP_PENDING)
        else:
            tm("set-option", "-t", target, SWAP_PENDING, "1")
        return None
    if option(target, SWAP_PENDING):
        # Unzoomed before the watcher's pass applied the pending swap: this swap undoes it, so the two cancel.
        tm("set-option", "-u", "-t", target, SWAP_PENDING)
        return option(target, ROUTE_SHOWN) == "1"
    shown = option(target, ROUTE_SHOWN) == "1"
    tm("set-option", "-t", target, ROUTE_SHOWN, "0" if shown else "1")
    return not shown


def note(message):
    logging.warning("%s", message)


def layout_summary(target, requested, shown):
    waiting = [name for name in requested if name not in shown]
    summary = " | ".join(label + " " + ", ".join(names)
                         for label, names in (("Shown:", shown), ("Waiting:", waiting)) if names)
    text = " " + (summary or "Optional desks hidden") + " "
    if option(target, SUMMARY) != text:
        tm("set-option", "-t", target, SUMMARY, text)


def shown_desks(window, desks, zoom):
    usable = set()
    active = fmt(window, "#{pane_id}") if zoom else None
    for row in fleet_rows.split(tm("list-panes", "-t", window, "-F", "#{pane_id} #{pane_width} #{pane_height}")):
        pane, width, height = row.split()
        if (not zoom or pane == active) and int(width) >= MIN_ROUTE_WIDTH and int(height) >= POPUP_HEIGHT:
            usable.add(pane)
    return [name for name in OPTIONAL if desks.get(name) in usable]


def set_split(target, now, layout):
    """One select-layout of LAYOUT, unless the window changed or a person moved a divider since the look NOW (#1233)."""
    snapshot, _, _ = focus_snapshot(target)
    return batch([["select-layout", "-t", now.window, layout]], target, snapshot, {now.window},
                 (now.window, now.width, now.height, now.still()))


class SplitRefused(subprocess.CalledProcessError):
    """tmux refused a layout that only splits deskA another way; no pane had to come or go (#1233)."""


def reconcile(target, action, desk, seen=None):
    """True once the layout holds, "zoomed" when deskA is zoomed and nothing could move (#657), False when deferred.
    SEEN is the watcher's look at deskA: nothing moves when a person moved a divider since (#1233)."""
    zoomed = False
    for attempt in range(4):
        desks = live_desks()
        browser = desks.get(BROWSER_JOBS)
        # A retained dead browser pane still belongs to us and can be moved
        # out of deskA, but cannot satisfy a show request.
        browser_live = browser and fmt(browser, "#{pane_dead}") == "0"
        if attempt == 0:
            if action == "show" and desk == BROWSER_JOBS and not browser_live:
                raise ValueError(f"{BROWSER_JOBS} has no live pane")
            if action in ("show", "hide"):
                request = REQUEST + desk.lower()
                value = (browser if desk == BROWSER_JOBS else "1") if action == "show" else "0"
                if option(target, request) != value:
                    tm("set-option", "-t", target, request, value)
        if not {"ROUTE", "DECIDE"} <= desks.keys():
            return False
        requested = [name for name in OPTIONAL if name != BROWSER_JOBS
                     and option(target, REQUEST + name.lower()) == "1"]
        browser_request = option(target, BROWSER_REQUEST)
        if browser_request.startswith("%"):
            if browser_live and browser_request == browser:
                requested.append(BROWSER_JOBS)
            else:
                tm("set-option", "-t", target, BROWSER_REQUEST, "0")
        decide, route = desks["DECIDE"], desks["ROUTE"]
        burn_known, burn = burn_panes(target)
        anchor = burn if burn and option(target, ROUTE_SHOWN) != "1" else route
        window, width, height, zoom, base, previous = fmt(
            decide, "#{window_id} #{window_width} #{window_height} #{window_zoomed_flag} "
            "#{pane-base-index} #{window_layout}").split()
        zoomed = zoom == "1"
        if not zoomed and option(target, SWAP_PENDING) == "1":  # #657: the swap asked for while zoomed
            tm("set-option", "-u", "-t", target, SWAP_PENDING)
            if burn:
                shown = option(target, ROUTE_SHOWN) == "1"
                tm("set-option", "-t", target, ROUTE_SHOWN, "0" if shown else "1")
                anchor = route if not shown else burn
        previous = plain_layout(previous)
        if seen and not zoomed and window == seen.window and previous != seen.layout:
            return False
        current = panes_in(window)
        wanted, body = plan(int(width), int(height), desks, set(requested) & desks.keys(), anchor,
                            split_ratios())
        unrelated = set(current) - {desks[n] for n in ("ROUTE", "DECIDE", *OPTIONAL) if n in desks} - {burn_known}
        if unrelated:
            if option(target, "@fleet-desk-layout-extra-pane") != "1":
                note("deskA has an extra or dead pane; layout skipped")
                tm("set-option", "-t", target, "@fleet-desk-layout-extra-pane", "1")
        elif option(target, "@fleet-desk-layout-extra-pane") == "1":
            tm("set-option", "-u", "-t", target, "@fleet-desk-layout-extra-pane")
        if zoomed:  # #657: one log line per zoom, and the callers say it was deferred
            if option(target, ZOOMED) != "1":
                note("deskA is zoomed; desk layout deferred until it is unzoomed")
                tm("set-option", "-t", target, ZOOMED, "1")
        elif option(target, ZOOMED) == "1":
            tm("set-option", "-u", "-t", target, ZOOMED)
        if unrelated or zoomed:
            break
        layout = checksum(body)
        commands, joins = [], []
        snapshot, focus, attached = focus_snapshot(target)
        indexes, groups = session_windows()
        remaining, recovery = {}, {}
        affected = {window}
        # ROUTE leaves deskA for the burn pane and the burn pane for ROUTE (#644) the way an optional desk does, except
        # that nobody's focus follows them: a session on ROUTE stays in deskA, on DECIDE.
        movable = [(name, desks.get(name)) for name in OPTIONAL]
        movable += [("ROUTE", route), ("BURN", burn_known)]
        for name, pane in movable:
            if pane is None or pane in wanted:
                continue
            home = fmt(pane, "#{window_id}")
            hidden_name = {BROWSER_JOBS: BROWSER_JOBS, "ROUTE": HIDDEN_ROUTE,
                           "BURN": HIDDEN_BURN}.get(name, "hidden-" + name.lower())
            affected.add(home)
            if can_break(remaining, home):
                dest = allocate(indexes, target)
                commands.append(["break-pane", "-d", "-s", pane, "-t", dest,
                                 "-n", hidden_name])
                for session, (active_window, selected) in focus.items():
                    if name in ("ROUTE", "BURN"):
                        break
                    if (active_window, selected) != (home, pane) or session not in indexes:
                        continue
                    mirror = dest
                    if session != target and (not groups[target] or groups[session] != groups[target]):
                        mirror = link_for_viewer(commands, indexes, groups, session, dest)
                    elif session != target:
                        mirror = session + ":" + dest.split(":")[1]
                    commands.append(["select-window", "-t", mirror])
            elif fmt(pane, "#{window_name}") != hidden_name:
                commands.append(["rename-window", "-t", home, hidden_name])
        followers = set()
        for pane in [anchor, *(pane for pane in wanted if pane != anchor)]:
            if pane in current:
                continue
            src = fmt(pane, "#{window_id}")
            affected.add(src)
            for session, (active_window, selected) in focus.items():
                if (active_window, selected) != (src, pane) or session not in indexes:
                    continue
                select_join_destination(commands, recovery, indexes, groups, session, src, pane, window)
                followers.add(session)
            join_target = anchor if pane in (desks.get("AUTH"), browser) else decide
            joins.append(["join-pane", "-d", "-f", "-v", "-l", "1", "-s", pane, "-t", join_target])

        occupants = {pane for session, (active_window, pane) in focus.items()
                     if session in attached and active_window == window and pane in wanted}
        followed = {focus[session][1] for session in followers & attached}
        # A shared tmux window has one active pane. Keep both existing inputs valid
        # until every affected session agrees on which pane should receive keys.
        if followed and len(occupants | followed) > 1:
            break
        commands.extend(joins)
        if current != wanted or previous != layout:
            if current != wanted:
                for index, pane in enumerate(wanted, int(base)):
                    commands.append(["swap-pane", "-d", "-s", pane, "-t", f"{window}.{index}"])
            commands.append(["select-layout", "-t", window, layout])
            selected = next((pane for active, pane in focus.values() if active == window), None)
            if selected is None:
                selected = fmt(window, "#{pane_id}")
            selected = next(iter(followed), selected)
            if not attached and target in followers:
                selected = focus[target][1]
            commands.append(["select-pane", "-t", selected if selected in wanted else decide])
        try:
            if apply_moves(commands, target, snapshot, affected, recovery,
                           (window, width, height, *([seen.still()] if seen and window == seen.window else []))):
                break
        except subprocess.CalledProcessError as err:
            if attempt or "index in use:" not in (err.stderr or ""):
                if {command[0] for command in commands} <= {"select-layout", "select-pane"}:
                    raise SplitRefused(err.returncode, err.cmd, err.stdout, err.stderr) from err
                raise
    else:
        note("desk layout deferred while the operator changed focus")
        return False

    if not browser_live:
        desks.pop(BROWSER_JOBS, None)
    shown = shown_desks(window, desks, fmt(window, "#{window_zoomed_flag}") == "1")
    layout_summary(target, requested, shown)
    if action == "show":
        print(f"{desk}: {'visible' if desk in shown else 'deferred'}")
    if action == "hide":
        print(f"{desk}: {'deferred' if desk in shown else 'hidden'}")
    return "zoomed" if zoomed else True


def place(target, window, index):
    for _ in range(4):
        snapshot, focus, _ = focus_snapshot(target)
        indexes, groups = session_windows()
        slots = indexes[target]
        linked = [slot for slot, wid in slots.items() if wid == window]
        grouped_focus = {session: active for session, (active, _) in focus.items()
                         if session == target or (groups[target] and groups[session] == groups[target])}
        dest = f"{target}:{index}"
        displaced = slots.get(index)
        if not linked:
            slot = allocate(indexes, target) if displaced else dest
            if batch([["link-window", "-d", "-s", window, "-t", slot]], target, snapshot, {window, displaced}):
                if slot == dest:
                    return
            continue
        if index in linked:
            aliases = [f"{target}:{slot}" for slot in linked if slot != index]
            commands = [["select-window", "-t", f"{session}:{index}"]
                        for session, active in grouped_focus.items() if active == window and aliases]
            commands.extend(["unlink-window", "-t", alias] for alias in aliases)
            if batch(commands, target, snapshot, {window}):
                return
            continue
        old_index = linked[0]
        source = f"{target}:{old_index}"
        commands = [] if displaced else [["link-window", "-d", "-s", source, "-t", dest]]
        for session, active in grouped_focus.items():
            if active == window:
                commands.append(["select-window", "-t", f"{session}:{index}"])
            elif active == displaced:
                commands.append(["select-window", "-t", f"{session}:{old_index}"])
        # Without -d, swap-window keeps the active slot. A move links the
        # new slot before releasing the old one, so neither needs a late select.
        if displaced:
            commands.append(["swap-window", "-s", source, "-t", dest])
        else:
            commands.append(["unlink-window", "-t", source])
        if batch(commands, target, snapshot, {window, displaced}):
            return
    raise ValueError("focus changed while placing desk windows; retry")


def plan_restore(target):
    desks = live_desks()
    if not {"ROUTE", "DECIDE"} <= desks.keys():
        decide = owner._roster().get("DECIDE")
        if "DECIDE" not in desks and owner.paneless_state(decide) == owner.PANELESS:
            # issue #836: a DECIDE adopted by pid (a background job) is up but has no pane for the layout to place
            raise ValueError("DECIDE runs with no pane (pid %s, adopted by pid): the layout has no DECIDE pane to "
                             "restore around; the layout is left as is" % decide.get("pid"))
        raise ValueError("cannot verify ROUTE and DECIDE panes; retry disable when both are readable")
    # Journal rollback only after checking conflicts, in the same guarded
    # command list as the pane moves. A rejected batch changes nothing.
    commands = [["set-option", "-t", target, ENABLED, "disabling"]]
    snapshot, focus, attached = focus_snapshot(target)
    indexes, groups = session_windows()
    affected = set()
    joins, remaining, recovery = [], {}, {}
    # #644: the burn pane goes and ROUTE comes back beside DECIDE first, so AUTH's join below finds ROUTE in deskA.
    decide_window = fmt(desks["DECIDE"], "#{window_id}")
    burn_known, _ = burn_panes(target)
    if burn_known:
        affected.add(fmt(burn_known, "#{window_id}"))
        commands.append(["kill-pane", "-t", burn_known])
    route = desks["ROUTE"]
    route_window = fmt(route, "#{window_id}")
    if route_window != decide_window:
        affected.update((route_window, decide_window))
        for session, selection in focus.items():
            if selection == (route_window, route) and session in indexes:
                select_join_destination(commands, recovery, indexes, groups, session, route_window, route,
                                        decide_window)
        joins.append(["join-pane", "-d", "-h", "-b", "-s", route, "-t", desks["DECIDE"]])
    for name, (hosts, window_name) in OPTIONAL_DESKS.items():
        pane = desks.get(name)
        if not pane:
            continue
        source = fmt(pane, "#{window_id}")
        affected.add(source)
        host_name = next((key for key in hosts if key in desks), None)
        if host_name:
            host = desks[host_name]
            dest = decide_window if host_name == "ROUTE" else fmt(host, "#{window_id}")
            affected.add(dest)
            if source != dest:
                watching = {selected for session, (window, selected) in focus.items()
                            if session in attached and window in (source, dest)}
                if pane in watching and len(watching) > 1:
                    raise ValueError(f"two attached sessions are using {name}'s windows; retry after switching one")
                flags = ["-h"]
                if name == "AUTH":
                    flags = ["-f", "-v", "-b", "-l", "40%"]
                elif host_name == "LEARN":
                    flags = ["-v", "-l", "40%"]
                elif name in ("INBOX", "OUTBOX"):
                    flags = ["-f", "-h"]
                restore_focus = False
                for session, selection in focus.items():
                    if selection == (source, pane) and session in indexes:
                        select_join_destination(commands, recovery, indexes, groups, session, source, pane, dest)
                        restore_focus = not watching or pane in watching
                joins.append(["join-pane", "-d", *flags, "-s", pane, "-t", host])
                if restore_focus:
                    joins.append(["select-pane", "-t", pane])
        elif not can_break(remaining, source):
            commands.append(["rename-window", "-t", source, window_name])
        else:
            destination = allocate(indexes, target)
            commands.append(["break-pane", "-d", "-s", pane, "-t", destination, "-n", window_name])
            for session, selection in focus.items():
                if selection != (source, pane) or session not in indexes:
                    continue
                mirror = destination
                if session != target and (not groups[target] or groups[session] != groups[target]):
                    mirror = link_for_viewer(commands, indexes, groups, session, destination)
                elif session != target:
                    mirror = session + ":" + destination.split(":")[1]
                commands.append(["select-window", "-t", mirror])
    return desks, commands + joins, snapshot, affected, recovery


def restore_deska(target, desks):
    if not {"ROUTE", "DECIDE"} <= desks.keys():
        return
    route, decide = desks["ROUTE"], desks["DECIDE"]
    auth = desks.get("AUTH")
    window, width, height, zoom, base, previous = fmt(
        decide, "#{window_id} #{window_width} #{window_height} #{window_zoomed_flag} "
        "#{pane-base-index} #{window_layout}").split()
    current = panes_in(window)
    wanted = [auth, route, decide] if auth else [route, decide]
    if zoom == "1" or set(current) != set(wanted):
        return
    w, h = int(width), int(height)
    left = (w - 1) // 2
    right = w - left - 1
    if min(left, right) < 1 or h < (3 if auth else 1):
        return
    if auth:
        top = max(1, (h - 1) * 40 // 100)
        left_body = group(left, h, 0, 0, [
            cell(left, top, 0, 0, auth),
            cell(left, h - top - 1, 0, top + 1, route),
        ], vertical=True)
    else:
        left_body = cell(left, h, 0, 0, route)
    layout = checksum(group(w, h, 0, 0, [left_body, cell(right, h, left + 1, 0, decide)]))
    if plain_layout(previous) == layout and current == wanted:
        return
    snapshot, _, _ = focus_snapshot(target)
    selected = fmt(window, "#{pane_id}")
    commands = []
    if current != wanted:
        commands.extend(["swap-pane", "-d", "-s", pane, "-t", f"{window}.{i}"]
                        for i, pane in enumerate(wanted, int(base)))
    commands.extend([["select-layout", "-t", window, layout], ["select-pane", "-t", selected]])
    if not batch(commands, target, snapshot, {window}, (window, width, height)):
        raise ValueError("deskA changed while restoring legacy geometry; retry")


def disable(target):
    prior = option(target, SAVED)
    if not prior:
        return
    prior = json.loads(prior)
    enabled = option(target, ENABLED)
    desks, commands, snapshot, affected, recovery = plan_restore(target)
    try:
        if apply_moves(commands, target, snapshot, affected, recovery):
            finish_disable(target, desks, prior)
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        if option(target, ENABLED) == "disabling":
            # A failed rollback leaves manual controls usable. A killed
            # process still leaves the journal for the next up.
            if enabled in ("1", "disabling"):
                tm("set-option", "-t", target, ENABLED, "1")
                ensure_watcher(target)
            elif enabled:
                tm("set-option", "-t", target, ENABLED, enabled)
            else:
                tm("set-option", "-u", "-t", target, ENABLED)
        raise
    raise ValueError("focus changed while restoring the previous layout; retry")


def finish_disable(target, desks, prior):
    unbind_swap(target)
    restore_deska(target, desks)
    for index, hosts in enumerate((("ROUTE", "DECIDE", "AUTH"), ("WATCH", "LEARN", "INBOX"),
                                   ("LISTEN", "BROWSE", "OUTBOX"))):
        desk = next((name for name in hosts if name in desks), None)
        if desk:
            place(target, fmt(desks[desk], "#{window_id}"), index)
    commands = []
    for name in STATUS_OPTIONS:
        if name in prior:
            commands.append(["set-option", "-t", target, name, prior[name]])
        else:
            commands.append(["set-option", "-u", "-t", target, name])
    for name in (SAVED, SUMMARY, "@fleet-desk-layout-extra-pane", ZOOMED, *BURN_OPTIONS,
                 *(REQUEST + d.lower() for d in OPTIONAL)):
        commands.append(["set-option", "-u", "-t", target, name])
    commands.append(["set-option", "-t", target, ENABLED, "0"])
    tm("set-environment", "-gu", "FLEET_DESK_LAYOUT")
    tm("source-file", "-", stdin=batch_script(commands))
    write_state("off")


def deska_event(target, tracker):
    """(what happened to DECIDE's window since the last look, the look); a divider the human moved is remembered (#1233)."""
    desks = live_desks()
    if "DECIDE" not in desks:
        return None, None
    now = divider.Look(fmt(desks["DECIDE"], divider.LOOK))
    if now.tree is None:
        return None, None
    event = tracker.step(now)
    if event == "human" and now.width > MIN_WIDTH + MIN_ROUTE_WIDTH:  # narrower, plan() does not go by the ratio
        names = {pane: name for name, pane in desks.items()}
        known, _ = burn_panes(target)
        if known:
            names[known] = "ROUTE"  # it stands in ROUTE's place (#644)
        moved = divider.learned(tracker.base, now.tree, names, (divider.COLUMNS, divider.COLUMN))
        if moved:
            on, ratios = divider.load()
            ratios.update(moved)
            divider.save(on, ratios)
    return event, now


def divider_cli(target, verb, adaptive):
    """fleet desks layout divider status|on|off|reset, and ensure for desks up (#1233). Under the layout lock."""
    on, ratios = divider.load()
    if verb == "on":
        divider.save(True, ratios)
    elif verb == "off":
        divider.save(False, ratios)
        divider.remove_hooks()
    elif verb == "reset":
        divider.save(on, {**{pair: [1, 1] for pair in ratios}, **divider.HALF})
    if verb != "off" and not divider.ensure(target):
        raise ValueError(("" if verb == "ensure" else "the choice is saved, but ") +
                         "the old divider watcher did not end; run this again")
    if adaptive:
        ensure_watcher(target)
        if verb != "ensure" and reconcile(target, "refresh", None) == "zoomed":
            print(ZOOM_DEFERRED)
    if verb != "ensure":
        print(divider.status())


def watch(target, state, server_pid):
    # One watcher per fleet session. It samples server state, so unrelated
    # events, overridable hooks and resize bursts never queue workers.
    focus = matching_loop("S", f"#{{&&:#{{session_attached}},{DESK_WINDOW}}}", FOCUS_ROW)
    windows = matching_loop("W", DIVIDED_WINDOW,
                            "#{window_id}/#{window_layout}/#{window_zoomed_flag}/#{pane_id}"
                            "/#{P:#{pane_dead}}/#{" + divider.HUMAN + "}/#{" + divider.OTHER + "}/#{" +
                            divider.RESIZED + "}|")
    # A request can arrive and unzoom before the watcher samples either
    # zoom transition. Include request options so that pass still runs.
    requests = "/".join("#{" + REQUEST + name.lower() + "}" for name in OPTIONAL if name != BROWSER_JOBS)
    burn = "/".join("#{" + name + "}" for name in (BURN, BURN_PANE, ROUTE_SHOWN, SWAP_PENDING))
    template = ("#{pid}/#{" + ENABLED + "}\t#{" + BROWSER_REQUEST + "}\t" + requests + "/" + burn + "/" + focus +
                windows)
    with open(os.path.join(state, "desk-layout.watch.lock"), "a") as watcher:
        try:
            fcntl.flock(watcher, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:  # issue #923: who holds the lock, for fleet watchers status|restart
            with open(os.path.join(state, WATCH_PID), "w") as f:
                f.write("%d\n" % os.getpid())
        except OSError:
            pass
        previous = None
        outage = False
        # Issue #1233: who moved deskA's divider since the last look, and the splits of every other desk window.
        tracker, keeper, settling, moving = divider.Tracker(), divider.Keeper(target), 0, False
        refused = None, 0  # the window's size and the person's last move at a split tmux refused, and how often it did
        while True:
            time.sleep(2 if outage else divider.SETTLE if settling else divider.POLL)
            with open(os.path.join(state, "desk-layout.lock"), "a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    try:
                        identity, browser, fingerprint = fmt(target + ":", template).split("\t", 2)
                    except subprocess.CalledProcessError:
                        # The target session or server no longer exists.
                        return
                    if identity != f"{server_pid}/1":
                        return
                    if browser.startswith("%"):
                        try:
                            browser += "/" + fmt(browser, "#{pane_dead}")
                        except subprocess.CalledProcessError:
                            browser += "/gone"
                    fingerprint = browser + "/" + fingerprint + "/" + divider.stamp()
                    changed = fingerprint != previous or outage
                    event = now = None
                    kept = divider.load()[0]
                    if not kept:  # what happens while it is off is nobody's move
                        tracker, keeper = divider.Tracker(), divider.Keeper(target)
                    if (changed or settling or moving or keeper.due()) and kept:
                        event, now = deska_event(target, tracker)
                        busy = keeper.run(lambda look, split: set_split(target, look, split), ("ROUTE", "DECIDE"))
                        # one fix for a burst of resizes, once the size stays put for a moment
                        settling = settling + 1 if (busy or event == "resized") and settling < divider.SETTLE_MAX else 0
                        moving = moving or event == "resized"
                        if settling:
                            previous = None
                            continue
                    else:
                        settling = 0
                    if event in ("human", "held"):  # their hand may still be on it: lay out again once it rests
                        previous, moving = fingerprint, True
                        continue
                    if changed or moving:
                        try:
                            held = reconcile(target, "refresh", None, now)
                            if held != "zoomed":  # a zoomed window was not laid out: what was given up stays so
                                refused = None, 0
                        except SplitRefused as err:
                            if now is None:  # the divider is off: as it always was
                                raise
                            at = now.width, now.height, now.resized, now.human, now.shape, divider.stamp()
                            refused = at, refused[1] + 1 if at == refused[0] else 1
                            if refused[1] == divider.TRIES:
                                divider.gave_up(now.window, err)
                            held, previous = refused[1] >= divider.TRIES, None
                        if held:
                            previous, moving = fingerprint, False
                except (OSError, ValueError, subprocess.SubprocessError) as err:
                    if not outage:
                        note(getattr(err, "stderr", None) or str(err))
                    outage = True
                else:
                    outage = False


def reapply_snapshot(target):
    """What `enable` can put back on a new server (#674), for its desk-layout.log line."""
    try:
        windows = fleet_rows.split(tm("list-windows", "-t", target, "-F", "#{window_name}"))
    except subprocess.CalledProcessError:
        windows = []
    try:
        key = "swap-route" in prefix_key(SWAP_KEY)
    except subprocess.CalledProcessError:
        key = False
    return {"layout options": option(target, ENABLED) == "1",
            "status line": option(target, "status-right") == STATUS_OPTIONS["status-right"],
            "burn pane": bool(burn_panes(target)[1]),
            HIDDEN_ROUTE: HIDDEN_ROUTE in windows,
            "prefix " + SWAP_KEY: key}


def reapply_line(before, after):
    why = os.environ.get("FLEET_DESK_LAYOUT_WHY") or "fleet desks layout enable"
    back = [name for name, on in after.items() if on and not before[name]]
    if not back:
        return f"enable ({why}): already on, nothing reapplied"
    return f"enable ({why}): reapplied " + ", ".join(back)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "disable", "show", "hide", "refresh", "watch", "place",
                                           "swap-route", "saved", "divider"))
    parser.add_argument("value", nargs="?")
    parser.add_argument("index", nargs="?", type=int)
    args = parser.parse_args()
    desk = args.value if args.action in ("show", "hide") else None
    if (args.action in ("show", "hide") and (desk not in OPTIONAL or args.index is not None)
            or args.action == "divider" and (args.value not in ("status", "on", "off", "reset", "ensure")
                                             or args.index is not None)
            or args.action in ("place", "watch") and (not args.value or args.index is None)
            or args.action in ("disable", "enable", "refresh", "swap-route", "saved") and args.value):
        parser.error("unexpected arguments for " + args.action)
    session = os.environ.get("FLEET_TMUX_SESSION", "fleet")
    state = owner.state_dir()
    if args.action == "saved":  # reads files only, never tmux (#674)
        print("%s\t%s" % saved())
        return 0
    if args.action == "divider" and args.value == "status":  # a file read too (#1233)
        print(divider.status())
        return 0
    try:
        try:
            logging.basicConfig(filename=os.path.join(state, "desk-layout.log"),
                                format="%(asctime)s %(message)s")
        except OSError:
            # Diagnostics are best effort. A bad log path must not stop layout.
            logging.disable(logging.CRITICAL)
        if args.action == "watch":
            watch(args.value, state, args.index)
            return 0
        target = fmt("=" + session + ":", "#{session_id}")
        if not target.startswith("$"):
            raise ValueError(f"no tmux session {session}")
        with open(os.path.join(state, "desk-layout.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            enabled = option(target, ENABLED) == "1"
            before = reapply_snapshot(target) if args.action == "enable" else None
            if args.action == "enable":
                install(target)
            elif args.action == "disable":
                disable(target)
                divider.ensure(target)
                return 0
            elif args.action == "divider":
                divider_cli(target, args.value, enabled)
                return 0
            elif args.action == "place":
                place(target, args.value, args.index)
                return 0
            elif not enabled:
                raise ValueError("adaptive desk layout is off; fleet desks layout enable turns it on")
            ensure_watcher(target)
            divider.ensure(target)
            if args.action == "swap-route":
                write_state("on")
                route_in = swap_route(target)
                if route_in is None:  # #657: deskA is zoomed; the swap waits for the unzoom (or was cancelled)
                    pending = option(target, SWAP_PENDING) == "1"
                    print(ZOOM_DEFERRED if pending else "deferred: deskA is zoomed; the pending swap is cancelled")
                    return 0
                reconcile(target, "refresh", None)
                print("deskA: " + ("ROUTE" if route_in else "burn pane") +
                      f" ({'burn pane' if route_in else 'ROUTE'} in its own window; prefix {SWAP_KEY} swaps back)")
                return 0
            write_state("on")  # also backfills a fleet whose layout was on before the file existed
            resolve_burn(target)
            result = reconcile(target, args.action, desk)
            if result == "zoomed" and args.action == "refresh":
                print(ZOOM_DEFERRED)
            drop_burn(target)
            if before is not None:
                note(reapply_line(before, reapply_snapshot(target)))
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        message = (getattr(err, "stderr", None) or str(err)).strip()
        if args.action == "watch":
            note(message)
        else:
            print("FAIL desk layout: " + message, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
