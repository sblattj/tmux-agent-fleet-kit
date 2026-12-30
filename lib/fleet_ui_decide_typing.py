#!/usr/bin/env python3
"""Typing into the decisions desk from the fleet UI page: off by default (docs/ui/api-v1.md, "Input").

  fleet ui decide-typing status    is it on? Anyone may ask
  fleet ui decide-typing on|off    only you, in a normal terminal of your own

Off (the default, and also when the setting is missing or can't be read): the page types nothing into DECIDE's pane, and
says so. An answer to a call on the page still goes in: a letter, or your own words for that call.
On: the page's message box reaches DECIDE too. Single keys, tabs, the word send (alone or with a number) and a line that
starts with ! stay in DECIDE's own terminal. While it is on, DECIDE can't see which ordinary messages came from the page;
a send line is asked again when the page may have left text in the box. DECIDE gets one line when you change this. A
running page reads it at each request, so nothing restarts.

What this does not do: a program running as you can edit the setting's file itself. And typing into another lane from
the page works as before, on or off.

The page's gate is fleet_ui_input's _Gate; this module answers what it asks:
  is_on(state)             the setting, $FLEET_STATE/ui-decide-typing.json; only {"on": true} is on
  is_decides(ctx, name, pane)   is this DECIDE's pane, or can't that be told?
  record(state, ...)       one line in $FLEET_STATE/ui-decide-typed.jsonl (0600) before the page types; returns its id
  done(state, id, left)    one more line after it; left: some of the text may still stand in the box
  check_send(state)        used by the desk's queue when a send line comes in: ValueError when the page may have
                           left text in the box since the last time it asked
Python 3.9+ stdlib only."""
import json
import os
import re
import sys
import time
import uuid

import fleet_pane_owner

FILE = "ui-decide-typing.json"
LOG = "ui-decide-typed.jsonl"
USAGE = "usage: fleet ui decide-typing on|off|status\n"
TERMINAL = "Type it in DECIDE's own terminal."
OFF = "Typing into DECIDE from this page is off, so nothing was typed. " + TERMINAL
UNSURE = "Typing into %s from this page is off: its pane is DECIDE's, or that can't be told. Nothing was typed. Type it in its own terminal."
ROLE = re.compile(r"\bFLEET_ROLE=([^\s;]*)")
KEEP_TEXT = 2000  # characters of one line of the record
TYPING = 120  # seconds the page may need to type one message


# ---------------------------------------------------------------- the setting

def is_on(state):
    try:
        with open(os.path.join(state, FILE), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and data.get("on") is True


def off(ctx, name):
    """The sentence for the page when typing into the lane `name` is off."""
    return OFF if str(name).casefold() in ("decide", ctx.mesh.desk_name().casefold()) else UNSURE % name


# ---------------------------------------------------------------- whose pane is it?

def _role(row):
    """The row's role in small letters, or None when it says none."""
    role = row.get("role")
    return role.strip().lower() or None if isinstance(role, str) else None


def _script_role(path):
    """The role a lane's launch script gives it; None when the script can't be read or names none."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            found = [r.strip("'\"").lower() for r in ROLE.findall(f.read())]
    except OSError:
        return None
    return "decide" if "decide" in found else next((r for r in found if r), None)


def _window(ctx, pane):
    """{pane id: start command} of the other panes that get the same keys as this one (tmux synchronize-panes); {} when
    it has none, None when tmux can't say."""
    from fleet_ui_input import _tmux
    ok, out = _tmux(ctx, "display-message", "-p", "-t", pane, "#{pane_synchronized}")
    if not ok or out.strip() not in ("0", "1"):
        return None
    if out.strip() == "0":
        return {}
    ok, out = _tmux(ctx, "list-panes", "-t", pane, "-F", "#{pane_id}\t#{pane_start_command}")
    others = {}
    for line in out.splitlines() if ok else ():
        pid, tab, start = line.partition("\t")
        if not tab or not re.fullmatch(r"%[0-9]+", pid):
            return None
        others[pid] = start
    if pane not in others:
        return None
    others.pop(pane)
    return others


def is_decides(ctx, name, pane):
    """True when keys typed into `pane`, lane `name`'s, reach DECIDE, and also when that can't be told."""
    try:
        with open(ctx.path("roster.json"), encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError, RecursionError):
        return True
    own = rows.get(name) if isinstance(rows, dict) else None
    if not isinstance(own, dict):
        return True
    names = {"decide", ctx.mesh.desk_name().casefold()}
    script = _script_role(ctx.path("launch", name + ".sh"))
    if script == "decide" or not (_role(own) or script):
        return True
    if {str(name).casefold(), str(own.get("name")).casefold()} & names or _role(own) == "decide":
        return True
    others = _window(ctx, pane)
    if others is None:
        return True
    for key, row in rows.items():  # a parked desk's old pane id may be another lane's by now
        if isinstance(row, dict) and row is not own and row.get("status") == "live" and row.get("pane") in {pane, *others}:
            if _role(row) in (None, "decide") or {str(key).casefold(), str(row.get("name")).casefold()} & names:
                return True
    for start in others.values():
        path = fleet_pane_owner.launch_script(start)
        if path is None or path and _script_role(path) in (None, "decide"):
            return True
    return False


# ---------------------------------------------------------------- what the page typed while it was on

def _append(state, row):
    import fleet_mesh
    row = dict({"at": fleet_mesh.now()}, **row)
    fd = os.open(os.path.join(state, LOG), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")  # ASCII, so any text can be stored


def record(state, pane, how, text, submit):
    """how: "input" (the message box), "keys" or "answer". Returns the id for done(). OSError when it can't be written."""
    mark = uuid.uuid4().hex
    _append(state, {"from": "page", "id": mark, "t": time.time(), "how": how, "pane": pane, "submit": bool(submit),
                    "text": text[:KEEP_TEXT]})
    return mark


def done(state, mark, left):
    """The typing `mark` is over. Until then it counts as going on, so a hub that stopped half way is noticed."""
    _append(state, {"done": mark, "left": bool(left)})


def _loose(state):
    """(loose, busy). loose: the page left text in DECIDE's box, or may have, since check_send last asked. busy: it may
    be typing right now."""
    try:
        with open(os.path.join(state, LOG), encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except FileNotFoundError:
        return False, False
    loose, going = False, {}
    for line in filter(None, lines):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            row = None
        if not isinstance(row, dict):
            loose = True
        elif row.get("asked") is True:
            loose, going = False, {}
        elif row.get("done"):
            going.pop(str(row["done"]), None)
            loose = loose or row.get("left") is not False
        else:
            going[str(row.get("id"))] = row.get("t")
    now = time.time()
    return loose or bool(going), any(isinstance(t, (int, float)) and 0 <= now - t < TYPING for t in going.values())


def check_send(state):
    """A send line arrived at the desk. ValueError, once (and while the page is typing), when part of it may have come from the page."""
    try:
        loose, busy = _loose(state)
        if not loose:
            return
        if not busy:  # else what it is typing could still be left there after this question
            _append(state, {"asked": True})
    except OSError as e:
        raise ValueError("What the fleet UI page typed here can't be read or noted (%s: %s), so it can't be told who typed this "
                         "line. Nothing was approved. Move that file away, then ask for the line again."
                         % (LOG, e.strerror or e))
    raise ValueError("The fleet UI page may have left text in this pane's input since the last send, so this line may not be "
                     "all the human's own. Nothing was approved. Show the card again and ask them to type send NUMBER here, in "
                     "DECIDE's own terminal.%s" % (" The page may still be typing: if this comes again, wait two minutes first."
                                                   if busy else ""))


# ---------------------------------------------------------------- the command

def _say(state):
    if is_on(state):
        return "on: the fleet UI page can type into DECIDE. Turn it off: fleet ui decide-typing off"
    return "off: the fleet UI page can't type into DECIDE; answers to calls still go in. Turn it on: fleet ui decide-typing on"


def _own_terminal():
    """PermissionError unless this is the human's own shell in a normal terminal."""
    import fleet_caller
    import fleet_ui
    fleet_ui.human_only("change decide-typing")
    if fleet_caller.tools_caller() != ("human", "terminal"):
        raise PermissionError("this runs in a lane or in a pane of the fleet")
    if not sys.stdin.isatty():
        raise PermissionError("its input is not a terminal")


def main(argv):
    import fleet_mesh as mesh
    if argv in (["-h"], ["--help"]):
        sys.stdout.write(USAGE + "\n" + __doc__.split("\n\n  fleet ui", 1)[0].split("(")[0].strip() + ".\n\n"
                         + "  fleet ui" + __doc__.split("\n\n  fleet ui", 1)[1].split("\nThe page's gate", 1)[0])
        return 0
    if len(argv) != 1 or argv[0] not in ("on", "off", "status"):
        sys.stderr.write(USAGE)
        return 2
    state, want = mesh.state_dir(), argv[0] == "on"
    if argv[0] == "status":
        print(_say(state))
        return 0
    try:
        _own_terminal()
    except PermissionError as e:
        sys.stderr.write("FAIL only you can change this, in a normal terminal window outside the fleet: %s\n" % e)
        return 4
    was = is_on(state)
    try:
        mesh._atomic_write(os.path.join(state, FILE), json.dumps({"on": want}) + "\n", private=True)
    except OSError as e:
        sys.stderr.write("FAIL can't write %s (%s). It is still %s\n" % (FILE, e.strerror or e, "on" if was else "off"))
        return 1
    print("OK " + _say(state))
    if was != want:
        try:
            mesh.deliver("fleet", mesh.desk_name(), "[fleet ui] decide-typing is now %s: the page %s type into this desk. "
                         "Nothing to do." % (argv[0], "can" if want else "can no longer"))
        except Exception as e:
            sys.stderr.write("WARN DECIDE was not told: %s: %s\n" % (type(e).__name__, e))
    return 0
