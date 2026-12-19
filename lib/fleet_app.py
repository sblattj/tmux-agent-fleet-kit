#!/usr/bin/env python3
"""fleet app: the text side of the Fleet UI app in ui/src-tauri (Tauri 2), which took over Fleet Desk (#124).

The app bundles no client and forks none of the desk pages. It opens the hub's /app/ page (lib/fleet_ui.py), runs
these verbs for its notifications and its Desks menu, and points its window at the live 127.0.0.1 page, so every
app action has a pane command (Q698: the UI is a superset of the pane, the pane keeps the full text).
Every desk is a tab of the one `fleet ui serve` hub (lib/fleet_ui.py, Q700): one address, one token.

  fleet app urls [--json]          each desk tab: its hub URL (token included) and whether the hub answers
  fleet app serve [--json]         start the hub when it is not answering, then print what urls prints
  fleet app notify [--json] [--dry-run]
                                   new DECIDE calls and new lessons waiting, each one once (deduped in
                                   $FLEET_STATE/app-notified.json, so a restart or a second front end never re-fires)
  fleet app tunnel [HOST]          the one ssh -L command that brings the hub (every desk tab) to a phone, and the URLs
  fleet app build                  build the unsigned local Fleet UI app: the same steps as `fleet ui build`
  fleet app open                   open the built app (in the background); fails when it is not built

The app commands are for the operator shell. The desk URLs carry the hub token. Python 3.9+ stdlib only.
"""
import argparse
import datetime
import fcntl
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_mesh as mesh  # noqa: E402
import fleet_ui  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "ui", "src-tauri")

# One row per entry the app's Desks menu can have (Cmd/Ctrl+Alt+<key>, on Windows Ctrl+Shift+<key>; Cmd/Ctrl+0..9
# belong to the Fleet UI's own tabs), in menu order. listed_desks() leaves out the ones this fleet no longer has.
# `tab` is the hub tab that shows it (a desk inside
# another page, like Lesson, shares its tab); `pane` is the same thing in the pane. `cmd`: the app's menu item opens
# the Fleet UI's main screen instead (#985); the desk's page stays at its address, for browsers and the phone.
DESKS = [
    {"name": "decisions", "title": "Decisions", "server": "ui", "tab": "decide", "anchor": "", "key": "1",
     "pane": "fleet decisions tui", "cmd": True},
    {"name": "learn", "title": "Learn", "server": "ui", "tab": "learn", "anchor": "", "key": "2",
     "pane": "fleet learn lessons; fleet learn quiz"},
    {"name": "lesson", "title": "Lesson", "server": "ui", "tab": "learn", "anchor": "#lesson", "key": "3",
     "pane": "fleet learn lesson"},
    {"name": "watch", "title": "Watch", "server": "ui", "tab": "watch", "anchor": "", "key": "4",
     "pane": "fleet watch status"},
    {"name": "route", "title": "Route", "server": "ui", "tab": "route", "anchor": "", "key": "5",
     "pane": "fleet ls"},
]
# The one server, the hub (lib/fleet_ui.py): the file it writes its URL to, its default port, how the pane starts it.
SERVERS = {
    "ui": {"urlfile": "ui.url", "port": 7343, "argv": ["ui", "serve"]},
}
# Q698 for the app: every app action and the pane verb that does the same.
APP_ACTIONS = {
    "View menu Fleet UI (Cmd-0), the window at start": "fleet ui (the hub's /app/ page in a browser)",
    "Desks menu": "fleet app urls, then the desk's own pane command",
    "start the hub when it is not answering": "fleet app serve (or fleet ui serve)",
    "native notification": "fleet app notify",
    "phone tunnel": "fleet app tunnel",
}
# Every #[tauri::command] in ui/src-tauri/src/main.rs and the `fleet app` verb it runs (test_app.py checks main.rs
# against this, so an app-only command can't slip in). None: the hub page is remote and gets no IPC.
COMMANDS = {}
# The `fleet ui` verbs main.rs runs (lib/fleet_ui.py) to find or start the hub.
UI_VERBS = ("url", "serve", "build")  # the app runs `fleet ui build --client` when the page is not built (#922)
VERBS = ("urls", "serve", "notify", "tunnel", "build", "open")
SEEN_FILE = "app-notified.json"
MAX_BURST = 4  # more new items than this in one poll become one summary notification
PROBE_TIMEOUT = 1.5
START_WAIT = 8.0


class NotHuman(PermissionError):
    pass


def human_only(verb):
    if not mesh.human_caller():
        caller = os.environ.get("FLEET_ROLE") or os.environ.get("FLEET_NAME") or "side run"
        raise NotHuman("role %s can't %s: the Fleet UI app and its URLs are the human's" % (caller, verb))


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _state(name):
    return os.path.join(mesh.state_dir(), name)


# ---------------------------------------------------------------- urls / serve

def read_url(server):
    try:
        with open(_state(SERVERS[server]["urlfile"])) as f:
            u = f.read().strip()
    except OSError:
        return None
    return u if u.startswith("http://127.0.0.1:") or u.startswith("http://[::1]:") else None


def port_of(url):
    try:
        return urllib.parse.urlsplit(url).port
    except ValueError:
        return None


def configured_port(server):
    """The port `fleet app serve` starts the hub on: $FLEET_STATE/app.json {"ports": {"ui": N}}, else 7343."""
    try:
        with open(_state("app.json")) as f:
            p = (json.load(f).get("ports") or {}).get(server)
        if p:
            return int(p)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return SERVERS[server]["port"]


def tab_url(base, tab, anchor=""):
    """http://127.0.0.1:P/?t=X -> http://127.0.0.1:P/<tab>/?t=X<anchor>"""
    u = urllib.parse.urlsplit(base)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, "/%s/" % tab, u.query, "")) + anchor


def alive(url):
    """The hub answers 200 on its ROUTE tab with this URL's token (a stale file from a dead hub, or another server
    that took the port, does not)."""
    if not url:
        return False
    try:
        with urllib.request.urlopen(tab_url(url.split("#")[0], "route"), timeout=PROBE_TIMEOUT) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def listed_desks():
    """The DESKS this fleet has (#984): a tab of a desk that 1.0 retired is out, unless the fleet still runs it
    (fleet_desks_retired.gone: the retired record, then the roster)."""
    import fleet_roles
    gone = fleet_roles.gone_roles()
    return [d for d in DESKS if d["tab"] not in gone]


def desks():
    up = {s: read_url(s) for s in SERVERS}
    ok = {s: alive(u) for s, u in up.items()}
    out = []
    for d in listed_desks():
        u = up[d["server"]]
        out.append({"name": d["name"], "title": d["title"], "key": d["key"], "pane": d["pane"],
                    "server": d["server"], "url": tab_url(u, d["tab"], d["anchor"]) if u else None,
                    "alive": ok[d["server"]], "cmd": bool(d.get("cmd"))})
    return out


def serve(wait=START_WAIT):
    """Start the hub when it is not answering, detached, its output in $FLEET_STATE/app-ui.log."""
    human_only("start the desk servers")
    fleet = os.path.join(ROOT, "bin", "fleet")
    started = []
    for s, spec in SERVERS.items():
        if alive(read_url(s)):
            continue
        with open(_state("app-%s.log" % s), "a") as log:
            subprocess.Popen([fleet] + spec["argv"] + ["--port", str(configured_port(s))],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True)
        started.append(s)
    deadline = time.time() + wait
    while started and time.time() < deadline:
        started = [s for s in started if not alive(read_url(s))]
        if started:
            time.sleep(0.25)
    return desks()


# ---------------------------------------------------------------- notify

def _load_seen(f):
    try:
        f.seek(0)
        data = json.loads(f.read() or "{}")
        return data.get("seen") or {} if isinstance(data, dict) else {}
    except ValueError:
        return {}


def open_calls():
    import fleet_decisions as fd
    cards, _ = fd.open_cards(include_snoozed=False)
    return cards


def waiting_lessons():
    import fleet_learn_lesson as les
    return les.lessons()


def lessons_wanted():
    """Lessons are off by default: their notifications wait until the human turns lessons, or LEARN auto, on."""
    import fleet_auto
    return not fleet_auto.lessons_off() or fleet_auto.is_on("learn")


def _decisions_notifies_itself():
    """The hub's DECIDE tab (like `fleet decisions serve` before it) already notifies new calls when
    decisions-ui.json sets notifyCommand; the app then stays quiet on calls (still marking them) so a call never
    fires twice."""
    try:
        import fleet_decisions as fd
        cfg = fd.load_config()
    except Exception:
        return False
    return bool(cfg.get("notifyCommand")) and cfg.get("notify", True) and alive(read_url("ui"))


def candidates():
    """Every item that may notify now: [(id, title, body)]. A source that fails is skipped, never fatal."""
    out = []
    try:
        for c in open_calls():
            q = (c.get("question") or "").strip().split("\n")[0]
            out.append(("call:%s" % c["id"], "DECIDE: %s from %s" % (c["id"], c.get("from") or "?"), q[:200]))
    except Exception as e:
        mesh.log("fleet app notify: calls skipped: %s" % e)
    try:
        for t in waiting_lessons() if lessons_wanted() else ():
            manual = t.get("stack") == "manual"  # a topic can wait on both stacks; the auto id stays as it was
            out.append(("lessons:%s%s" % ("manual:" if manual else "", t["topic"]),
                        "LEARN: %slesson waiting on %s" % ("manual " if manual else "", t["topic"]), list(t["lids"])))
    except Exception as e:
        mesh.log("fleet app notify: lessons skipped: %s" % e)
    return out


def notify(dry_run=False):
    """The new items since the last call, each once: [{id, title, body}]. Calls key on the call id; lessons key on
    each lesson id (a topic notifies again only when it gets a lesson not notified before)."""
    human_only("take Fleet UI notifications")
    path = _state(SEEN_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd_ = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd_, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        seen = _load_seen(f)
        quiet_calls = _decisions_notifies_itself()
        notes, mark = [], []
        has_lesson = any(d["name"] == "lesson" for d in listed_desks())  # #984: no "Open Lesson" without the menu item
        for cid, title, body in candidates():
            if cid.startswith("lessons:"):
                new = [l for l in body if "lesson:%s" % l not in seen]
                if not new:
                    continue
                mark += ["lesson:%s" % l for l in new]
                notes.append({"id": "%s:%s" % (cid, new[0]), "title": title,
                              "body": "%d new lesson row(s). %s: fleet learn lesson --topic %s"
                                      % (len(new), "Open Lesson, or in the pane" if has_lesson else "In the pane",
                                         cid.split(":", 1)[1])})
            elif cid not in seen:
                mark.append(cid)
                if not quiet_calls:
                    notes.append({"id": cid, "title": title, "body": body})
        if len(notes) > MAX_BURST:
            calls = len([n for n in notes if n["id"].startswith("call:")])
            notes = [{"id": "summary:%s" % _now(), "title": "Fleet UI",
                      "body": "%d new call(s) for DECIDE, %d topic(s) with lessons waiting" % (
                          calls, len(notes) - calls)}]
        if mark and not dry_run:
            at = _now()
            for m in mark:
                seen[m] = at
            f.seek(0)
            f.truncate()
            f.write(json.dumps({"seen": seen}, indent=1, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
    return notes


# ---------------------------------------------------------------- tunnel / build / open

def tunnel(host="<user>@<mac>"):
    """The one command for the phone, one -L for the hub. Same port on both ends, bound to 127.0.0.1 on both ends:
    the hub checks the Host header against 127.0.0.1:<its port>, and nothing listens beyond loopback."""
    human_only("print the desk URLs")
    ports = []
    for s in SERVERS:
        p = port_of(read_url(s) or "") or configured_port(s)
        ports.append((s, p))
    fwd = " ".join("-L 127.0.0.1:%d:127.0.0.1:%d" % (p, p) for _, p in ports)
    lines = ["ssh -N %s %s" % (fwd, host), "", "then open on the phone (tokens change when a server restarts):"]
    for d in desks():
        lines.append("  %-9s %s" % (d["title"], d["url"] or "(not running: fleet app serve)"))
    return "\n".join(lines)


def app_path():
    """The built app: the path `fleet ui` opens (fleet_ui.app_path, target dir outside the repo), or None."""
    return fleet_ui.app_path()


def build():
    """The unsigned local app, built exactly as `fleet ui build` builds it (bun install, bun run build, tauri build
    in ui/, CARGO_TARGET_DIR defaulting to ~/.cache/fleet-ui/target)."""
    try:
        return fleet_ui.build_ui()
    except ValueError as e:
        raise RuntimeError(str(e))


def open_app():
    human_only("open the Fleet UI app")
    p = app_path()
    if not p:
        raise RuntimeError("the Fleet UI app is not built yet: fleet app build (or fleet ui build)")
    opener = os.environ.get("FLEET_OPEN_CMD") or ("open -g" if sys.platform == "darwin" else "")
    argv = (shlex.split(opener) + [p]) if (p.endswith(".app") and opener) else [p]
    subprocess.Popen(argv, env=fleet_ui.native_app_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    print("OK opened %s" % p)
    return 0


# ---------------------------------------------------------------- cli

def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    p = argparse.ArgumentParser(prog="fleet app", description="the Fleet UI app (ui/src-tauri), from the pane")
    sub = p.add_subparsers(dest="verb")
    for v in ("urls", "serve"):
        sub.add_parser(v).add_argument("--json", action="store_true")
    n = sub.add_parser("notify")
    n.add_argument("--json", action="store_true")
    n.add_argument("--dry-run", action="store_true")
    sub.add_parser("tunnel").add_argument("host", nargs="?", default="<user>@<mac>")
    sub.add_parser("build")
    sub.add_parser("open")
    a = p.parse_args(argv)
    if not a.verb:
        p.print_help()
        return 2
    try:
        if a.verb in ("urls", "serve"):
            if a.verb == "urls":
                human_only("print the desk URLs")
            rows = serve() if a.verb == "serve" else desks()
            if a.json:
                print(json.dumps(rows))
            else:
                for d in rows:
                    print("%-9s %-4s %s   pane: %s" % (d["title"], "up" if d["alive"] else "down",
                                                      d["url"] or "-", d["pane"]))
        elif a.verb == "notify":
            notes = notify(dry_run=a.dry_run)
            if a.json:
                print(json.dumps(notes))
            else:
                for x in notes:
                    print("%s  %s" % (x["title"], x["body"]))
        elif a.verb == "tunnel":
            print(tunnel(a.host))
        elif a.verb == "build":
            human_only("build the Fleet UI app")
            return build()
        elif a.verb == "open":
            return open_app()
    except PermissionError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 4
    except RuntimeError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
