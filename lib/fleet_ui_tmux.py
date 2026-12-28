#!/usr/bin/env python3
"""fleet ui tmux: try the Fleet UI layout A (three columns) as a tmux layout on its own server (issue #959).

  fleet ui tmux [--socket NAME] [--session NAME] [--no-attach] [--dry-run]   open the layout (default socket fleet-ui-try)
  fleet ui tmux --stop [--socket NAME]                                       end only that socket's tmux server
  fleet ui tmux panel NAME [--interval SECS] [--once]                        one panel's refresh loop (what each pane runs)

Layout A: the left column holds the calls waiting with their recs (fleet decisions lr) over the lanes by state
(fleet lane-view), with the standing desks (fleet desk-view) on top; the large centre is the DECIDE chat (fleet decisions chat --follow), read only; the right column
holds token totals for 1h, 24h, 3d and 7d (fleet burn), outbox drafts with a rec each (fleet outbox ll), recent
decisions (fleet decisions recent) and relay messages in and out (fleet relay messages). Each pane's border shows the
real fleet command behind it.

Read only toward the fleet: every panel runs a read-only verb of this checkout's own bin/fleet, nothing in the layout
types into a fleet pane, and answers and sends stay typed in the DECIDE pane. Every tmux call names the try socket
(-L NAME); the fleet's own socket is refused. Tokens only, never money.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

DEFAULT_SOCKET = "fleet-ui-try"
DEFAULT_SESSION = "fleet-ui"
READ_ONLY_NOTE = "read only: answer in the DECIDE pane"
SEND_NOTE = "type send N in DECIDE to send"
BANNER = "fleet: launch and manage"

# name: (border label, the fleet args it runs, json?, refresh seconds)
PANELS = {
    "calls": ("fleet decisions lr", ["decisions", "lr"], False, 5),
    "lanes": ("fleet lane-view", ["lane-view", "--json"], True, 10),
    "chat": ("fleet decisions chat --follow", ["decisions", "chat", "--follow", "--interval", "2"], True, 0),
    "burn": ("fleet burn", ["burn", "--json"], True, 60),
    "outbox": ("fleet outbox ll", ["outbox", "ll", "--json"], True, 30),
    "recent": ("fleet decisions recent", ["decisions", "recent"], False, 30),
    "relay": ("fleet relay messages", ["relay", "messages", "--json"], True, 30),
}
TITLES = {
    "calls": "fleet decisions lr | waiting on you",
    "lanes": "fleet lane-view | desk-view over lanes by state",
    "chat": "fleet decisions chat --follow | %s" % READ_ONLY_NOTE,
    "burn": "fleet burn | tokens 1h 24h 3d 7d",
    "outbox": "fleet outbox ll | drafts by topic",
    "recent": "fleet decisions recent | decisions",
    "relay": "fleet relay messages | wire in and out",
}


def fleet_bin():
    return os.environ.get("FLEET_UI_TMUX_BIN") or os.path.join(ROOT, "bin", "fleet")


def human(n):
    if n >= 999.5e6:
        return "%.2fB" % (n / 1e9)
    return "%.1fM" % (n / 1e6) if n >= 999500 else "%dk" % round(n / 1e3) if n >= 1000 else str(n)


def clip(s, width):
    s = s.replace("\t", " ")
    return s if len(s) <= width else s[:max(0, width - 1)] + "\u2026"


def check_output_text(text):
    """A verb this kit lacks prints the usage banner: show that as an error, never as a panel's data."""
    if text.lstrip().startswith(BANNER):
        return "ERROR: this fleet has no such verb (an older kit on PATH?)"
    return text


# ---- renderers: data in, lines out, each line at most width ----

def render_burn(data, width):
    t = (data or {}).get("totals") or {}
    out = []
    for key, label in (("h1", "1h"), ("h24", "24h"), ("d3", "3d"), ("d7", "7d")):
        d = t.get(key)
        if not d:
            out.append(clip("%-4s %8s" % (label, "-"), width))
            continue
        total = sum(int(d.get(k) or 0) for k in ("in", "cacheWrite", "cacheRead", "out"))
        out.append(clip("%-4s %8s  out %s" % (label, human(total), human(int(d.get("out") or 0))), width))
    out.append(clip("tokens: in + cache + out", width))
    return out


def render_lanes(rows, width):
    order = {"working": 0, "waiting": 1, "idle": 2, "parked": 3}
    glyph = {"working": "\u25cf", "waiting": "\u25d0", "idle": "\u25cb", "parked": "-"}
    rows = sorted(rows or [], key=lambda r: (order.get(r.get("state"), 4), r.get("name") or ""))
    out = []
    for r in rows:
        st = r.get("state") or "?"
        task = r.get("task") or ""
        out.append(clip("%s %-22s %-8s %s" % (glyph.get(st, "?"), clip(r.get("name") or "", 22), st, task), width))
    return out or ["no lanes"]


def render_desks(rows, width):
    """Issue #995: the desks in desk-view's own order (one that should be up and is not comes first), "!" and its
    reason on an unhealthy one."""
    out = []
    for r in rows or []:
        bad, state = r.get("healthy") is False, r.get("state") or "?"
        if state == "live" and r.get("activity") not in (None, "unknown"):
            state = r["activity"]
        text = r.get("reason") if bad or r.get("state") != "live" else r.get("task")
        out.append(clip("%s %-8s %-8s %s" % ("!" if bad else " ", r.get("name") or "", state, text or ""), width))
    return out or ["no desks"]


def desk_lines(width):
    """The DESKS block over the lanes; a desk-view that fails says so and never hides the lanes."""
    text, err = run_fleet(["desk-view", "--json"])
    try:
        rows = textwrap.wrap(err, width) if err else render_desks(json.loads(text), width)
    except ValueError:
        rows = ["ERROR: not JSON from fleet desk-view"]
    return [clip(x, width) for x in ["DESKS"] + rows + ["LANES"]]


def render_outbox(rows, width):
    groups = {}
    snoozed = 0
    for r in rows or []:
        if r.get("snoozedUntil") and not r.get("held"):
            snoozed += 1
            continue
        groups.setdefault(r.get("topic") or "(no topic)", []).append(r)
    out = [clip("%d snoozed" % snoozed, width)] if snoozed else []
    for topic, items in groups.items():
        out.append(clip(topic, width))
        for r in items:
            rec = (r.get("rec") or "").split(":")[0].strip() or "-"
            out.append(clip("  %-5s \u2192 %s" % (rec, r.get("chat") or r.get("id") or ""), width))  # rec first: never clipped
    if not groups or any(not r.get("held") for items in groups.values() for r in items):
        out.append(clip(SEND_NOTE, width))
    return out


def render_relay(data, width):
    out = []
    for m in (data or {}).get("messages") or []:
        arrow = "\u2193" if m.get("dir") == "in" else "\u2191"
        at = (m.get("at") or "")[11:16]
        out.append(clip("%s %s %s %s" % (arrow, m.get("peer") or "?", at, m.get("line") or ""), width))
    return out or ["no relay messages"]


class ChatView:
    """Cards from `fleet decisions chat --follow` (NDJSON): upserted by id, cursor lines skipped."""

    def __init__(self, desk="DECIDE"):
        self.desk = desk
        self.cards = {}

    def feed(self, line):
        try:
            c = json.loads(line)
        except ValueError:
            return False
        if not isinstance(c, dict) or c.get("type") == "cursor":
            return c.get("type") == "cursor" if isinstance(c, dict) else False
        if c.get("id") is None:
            return False
        c.pop("patch", None)
        self.cards[c["id"]] = c
        return False

    def render(self, width):
        import fleet_decide_chat
        cards = sorted(self.cards.values(), key=lambda c: c.get("at") or "")
        out = []
        for c in cards:
            text = fleet_decide_chat.plain(c, self.desk)
            for para in text.split("\n"):
                out.extend(textwrap.wrap(para, width, subsequent_indent="  ") or [""])
            out.append("")
        return [clip(x, width) for x in out]


# ---- the panel loop ----

def run_fleet(args):
    try:
        # issue #1052: a panel redraws on a timer, so what it lists is never counted as shown to the human
        p = subprocess.run([fleet_bin()] + args, capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, FLEET_NOT_SHOWN="1"))
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "ERROR: %s" % e
    text = check_output_text(p.stdout)
    if text.startswith("ERROR"):
        return None, text
    if p.returncode != 0:
        return None, "ERROR: exit %d: %s" % (p.returncode, (p.stderr or p.stdout).strip()[:300])
    return text, None


def panel_lines(name, width, height):
    return (desk_lines(width) if name == "lanes" else []) + fleet_lines(name, width, height)


def fleet_lines(name, width, height):
    label, args, is_json, _ = PANELS[name]
    if name == "calls":
        args = args + ["--width", str(width)]
    if name == "recent":
        args = args + ["--width", str(width), "--limit", str(max(1, height))]
    if name == "relay":
        args = args + ["--limit", str(max(1, height))]
    text, err = run_fleet(args)
    if err:
        return [clip(x, width) for x in textwrap.wrap(err, width)]
    if not is_json:
        lines = [clip(x, width) for x in text.splitlines()]
        if name == "calls":
            lines.append(clip("answer in the DECIDE pane, e.g. 12a", width))
        return lines
    try:
        data = json.loads(text)
    except ValueError:
        return ["ERROR: not JSON from %s" % label]
    return {"lanes": render_lanes, "burn": render_burn, "outbox": render_outbox, "relay": render_relay}[name](
        data, width)


def paint(label, lines, width, height, stream=None):
    """Each row placed with a cursor move and cleared to the end, never a newline at the last row: the pane never
    scrolls, so the header and the newest rows stay on screen."""
    stream = stream or sys.stdout
    head = clip("%s  %s" % (label, time.strftime("%H:%M:%S")), width)
    rows = ["\033[2m" + head + "\033[0m"] + [clip(x, width) for x in lines[:max(0, height - 1)]]
    out = ["\033[H"] + ["\033[%d;1H%s\033[K" % (i + 1, r) for i, r in enumerate(rows)] + ["\033[J"]
    try:
        stream.write("".join(out))
        stream.flush()
    except BrokenPipeError:
        sys.exit(0)


def size():
    s = shutil.get_terminal_size((80, 24))
    return max(20, s.columns), max(3, s.lines)


def chat_loop(once):
    label = PANELS["chat"][0]
    view = ChatView()
    args = list(PANELS["chat"][1]) + (["--polls", "1"] if once else [])
    p = subprocess.Popen([fleet_bin()] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    first = True
    for line in p.stdout:
        if first and line.startswith(BANNER):
            paint(label, [check_output_text(line)], *size())
            p.wait()
            return 1
        first = False
        if view.feed(line):
            w, h = size()
            lines = view.render(w)
            lines = lines[-(h - 2):] if h > 2 else []
            paint(label, lines + [clip(READ_ONLY_NOTE, w)], w, h)
    return p.wait()


def panel_main(argv):
    ap = argparse.ArgumentParser(prog="fleet ui tmux panel")
    ap.add_argument("name", choices=sorted(PANELS))
    ap.add_argument("--interval", type=float)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.name == "chat":
            return chat_loop(a.once)
        label, _, _, every = PANELS[a.name]
        every = a.interval or every
        while True:
            w, h = size()
            paint(label, panel_lines(a.name, w, h - 1), w, h)
            if a.once:
                return 0
            time.sleep(max(1.0, every))
    except KeyboardInterrupt:
        return 0


# ---- the layout ----

def fleet_sockets():
    names = {"fleet", "default"}
    for k in ("FLEET_TMUX_SOCKET", "FLEET_UI_FLEET_SOCKET"):
        if os.environ.get(k):
            names.add(os.path.basename(os.environ[k]))
    return names


def check_socket(sock):
    if not sock or not re.match(r"^[A-Za-z0-9_.-]+$", sock):
        return "refused: socket %r is not a plain name" % sock
    if sock in fleet_sockets():
        return "refused: %s is the fleet's own tmux server; the try UI runs only on its own socket" % sock
    return None


def pane_cmd(name):
    every = PANELS[name][3]
    argv = [fleet_bin(), "ui", "tmux", "panel", name] + (["--interval", str(every)] if every else [])
    return shlex.join(argv)


def plan(session):
    """The tmux steps, socket left out. A step with a 'pane' key creates that pane and prints its id."""
    env = ["-e", "FLEET_STATE=%s" % os.environ.get("FLEET_STATE", "")] if os.environ.get("FLEET_STATE") else []
    pid = ["-P", "-F", "#{pane_id}"]
    steps = [
        {"pane": "chat", "argv": ["new-session", "-d", "-s", session, "-n", "layout-a", "-x", "240", "-y", "60"]
         + env + pid + [pane_cmd("chat")]},
        {"argv": ["set-option", "-t", session, "remain-on-exit", "on"]},
        {"argv": ["set-option", "-t", session, "pane-border-status", "top"]},
        {"argv": ["set-option", "-t", session, "pane-border-format", " #{pane_title} "]},
        {"argv": ["set-option", "-t", session, "status-left", " fleet ui try, %s " % READ_ONLY_NOTE]},
        {"argv": ["set-option", "-t", session, "status-left-length", "60"]},
        {"pane": "calls", "argv": ["split-window", "-h", "-b", "-l", "25%", "-t", "{chat}"] + env + pid
         + [pane_cmd("calls")]},
        {"pane": "lanes", "argv": ["split-window", "-v", "-l", "50%", "-t", "{calls}"] + env + pid
         + [pane_cmd("lanes")]},
        {"pane": "burn", "argv": ["split-window", "-h", "-l", "37%", "-t", "{chat}"] + env + pid
         + [pane_cmd("burn")]},
        {"pane": "outbox", "argv": ["split-window", "-v", "-l", "82%", "-t", "{burn}"] + env + pid
         + [pane_cmd("outbox")]},
        {"pane": "recent", "argv": ["split-window", "-v", "-l", "60%", "-t", "{outbox}"] + env + pid
         + [pane_cmd("recent")]},
        {"pane": "relay", "argv": ["split-window", "-v", "-l", "50%", "-t", "{recent}"] + env + pid
         + [pane_cmd("relay")]},
    ]
    for name in ("calls", "lanes", "chat", "burn", "outbox", "recent", "relay"):
        steps.append({"argv": ["select-pane", "-t", "{%s}" % name, "-T", TITLES[name]]})
    steps.append({"argv": ["select-pane", "-t", "{chat}"]})
    return steps


def fill(argv, ids):
    return [re.sub(r"\{(\w+)\}", lambda m: ids.get(m.group(1), m.group(0)), x) if x.startswith("{") else x
            for x in argv]


def tmux(sock, argv, **kw):
    return subprocess.run(["tmux", "-L", sock] + argv, text=True, **kw)


def open_layout(sock, session, attach, dry):
    steps = plan(session)
    if dry:
        for s in steps:
            print(shlex.join(["tmux", "-L", sock] + s["argv"]))
        print("# then: tmux -L %s attach -t %s" % (sock, session))
        return 0
    if tmux(sock, ["has-session", "-t", session], capture_output=True).returncode == 0:
        print("fleet ui tmux: session %s is already up on -L %s; attach: tmux -L %s attach -t %s"
              % (session, sock, sock, session))
    else:
        ids = {}
        for s in steps:
            p = tmux(sock, fill(s["argv"], ids), capture_output=True)
            if p.returncode != 0:
                sys.stderr.write("FAIL tmux %s: %s\n" % (" ".join(s["argv"][:1]), (p.stderr or "").strip()))
                return 1
            if s.get("pane"):
                ids[s["pane"]] = (p.stdout or "").strip().splitlines()[-1] if p.stdout.strip() else ""
        print("fleet ui tmux: opened on -L %s (session %s), %s" % (sock, session, READ_ONLY_NOTE))
    if attach and sys.stdout.isatty() and not os.environ.get("TMUX"):
        os.execvp("tmux", ["tmux", "-L", sock, "attach", "-t", session])
    print("attach: tmux -L %s attach -t %s   stop: fleet ui tmux --stop" % (sock, session))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["panel"]:
        return panel_main(argv[1:])
    ap = argparse.ArgumentParser(prog="fleet ui tmux", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--session", default=DEFAULT_SESSION)
    ap.add_argument("--no-attach", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stop", action="store_true")
    a = ap.parse_args(argv)
    why = check_socket(a.socket)
    if why:
        sys.stderr.write("fleet ui tmux: %s\n" % why)
        return 2
    if not re.match(r"^[A-Za-z0-9_.-]+$", a.session):
        sys.stderr.write("fleet ui tmux: refused: session %r is not a plain name\n" % a.session)
        return 2
    if a.stop:
        if a.dry_run:
            print(shlex.join(["tmux", "-L", a.socket, "kill-server"]))
            return 0
        tmux(a.socket, ["kill-server"], capture_output=True)
        print("fleet ui tmux: stopped the -L %s server" % a.socket)
        return 0
    return open_layout(a.socket, a.session, not a.no_attach, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
