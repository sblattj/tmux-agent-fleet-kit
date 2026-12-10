"""Would stopping a desk close browser tabs? (issue #505)

A cdp-toolkit server closes the tabs it opened when it ends, and it ends with its desk's pane. `refusal` says so before the
pane is stopped. It only reads: the process table, the toolkit's tab records and the browser's tab list.

A record is origin-<backend>-<tab id>.json in the server's CDP_ARTIFACT_DIR, with the `pid` of the server that opened the tab
and `kept`, which is true once the tab may stay open. It can outlive its tab, so the browser has the last word. A tab counts
also while another process holds it or a person has moved it: the server would leave it open now, but maybe not a moment later.
"""
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request

import fleet_name_holder as procs

DEFAULT_DIR, DEFAULT_BASE = "/tmp/cdp-toolkit", "http://127.0.0.1:9222"
OFF = ("0", "false", "no", "off")
SHELLS = ("sh", "bash", "zsh", "dash", "fish")
NPM = re.compile(r"(npm exec|npx) ")  # the process title npm exec and npx write over their own argv, hiding their environment
RECORD = re.compile(r"origin-(firefox(?=-)|chrome(?:@.+)?(?=-[^-]+$))-(.+)\.json")  # an endpoint's name may have hyphens


class CantTell(Exception):
    pass


def tree(top, up=None):
    """The pids of TOP and everything below it."""
    up = procs.ppid_table() if up is None else up
    if top not in up:
        raise CantTell("its pane's process was not found")
    found, grew = {top}, True
    while grew:
        more = {pid for pid, parent in up.items() if parent in found} - found
        found, grew = found | more, bool(more)
    return found


def names_server(args):
    return bool(args and args[0]) and any("cdp-toolkit" in a for a in args[0])


def settings(pid, below=()):
    """PID's environment as a dict, or None when it can't be read. BELOW are the pids under PID."""
    args = procs.procargs(pid)
    if args and args[1]:
        return dict(kv.split("=", 1) for kv in args[1] if "=" in kv)
    # a shell that starts the server names it too, and macOS hides a system shell's environment
    if names_server(args) and os.path.basename(args[0][0]).lstrip("-") not in SHELLS:
        # npm exec and npx only start the server, which is a process of its own below them and is read on its own
        if NPM.match(args[0][0] + " ") and any(names_server(kid) and kid[1] for kid in map(procs.procargs, below)):
            return None
        raise CantTell("the settings of its cdp-toolkit server can't be read")
    return None


def read_record(path):
    """The record, {} when it is gone, None when it can't be read. A second look, because it may be being written."""
    for wait in (0.2, 0):
        try:
            with open(path, encoding="utf-8") as f:
                found = json.load(f)
            if isinstance(found, dict) and isinstance(found.get("pid"), int):
                return found
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            pass
        time.sleep(wait)
    return None


def records(folder):
    """[(backend, tab id, record or None)]"""
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return []
    except OSError:
        raise CantTell("cdp-toolkit's tab records can't be read") from None
    hits = [(RECORD.fullmatch(name), name) for name in names]
    return [(hit.group(1), hit.group(2), read_record(os.path.join(folder, name))) for hit, name in hits if hit]


def browsers(env):
    """{endpoint name: address} of a server with this environment, as cdp-toolkit's src/endpoints.ts reads it."""
    found = {}
    try:
        for part in filter(None, map(str.strip, env.get("CDP_ENDPOINTS", "").split(","))):
            name, address = part.split("=", 1)
            found[name.strip()] = address.strip()
        default = "default"
        if env.get("CDP_ENDPOINTS_FILE"):
            with open(env["CDP_ENDPOINTS_FILE"], encoding="utf-8") as f:
                data = json.load(f)
            found.update({name: entry["base"] for name, entry in data.get("endpoints", {}).items()})
            default = data.get("default", default)
        if "CDP_BASE" in env:
            found["default"] = env["CDP_BASE"]
        elif default not in found:
            found["default"] = DEFAULT_BASE
        return {name: address.split("?")[0].rstrip("/") for name, address in found.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise CantTell("the browser addresses of its cdp-toolkit server can't be read") from None


def tab_ids(address):
    """The ids of the tabs open in the browser at ADDRESS. None are when nothing listens there."""
    try:
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct.open(address + "/json/list", timeout=5) as reply:
            return {tab["id"] for tab in json.load(reply)}
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return set()
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        pass
    raise CantTell("the browser gave no usable answer")


def open_tabs(pane_pid):
    """The ids of the open tabs that would close with the pane whose process is PANE_PID. Raises CantTell."""
    if not str(pane_pid or "").strip().isdigit():
        raise CantTell("its pane's process was not found")
    up = procs.ppid_table()
    pids = tree(int(pane_pid), up)
    envs = {pid: settings(pid, tree(pid, up) - {pid}) for pid in pids}
    folders = {os.environ.get("CDP_ARTIFACT_DIR", DEFAULT_DIR): []}  # for a process whose own setting is hidden
    for env in filter(None, envs.values()):
        folders.setdefault(env.get("CDP_ARTIFACT_DIR", DEFAULT_DIR), []).append(env)
    asked, found = {}, set()

    def is_open(tab, env, backend="chrome"):
        known = browsers(env)
        if backend == "firefox" or ("@" in backend and backend.split("@", 1)[1] not in known):
            raise CantTell("one of its tabs is in a browser that can't be asked")
        for address in known.values():
            if address not in asked:
                asked[address] = tab_ids(address)
        return any(tab in asked[address] for address in known.values())

    for folder, users in folders.items():
        if not os.path.isabs(folder):
            raise CantTell("cdp-toolkit's tab records can't be found")
        for backend, tab, record in records(folder):
            if record is None:
                if any(is_open(tab, env) for env in {json.dumps(browsers(e), sort_keys=True): e for e in users}.values()):
                    raise CantTell("the record of an open tab can't be read")
                continue
            if record.get("pid") not in pids or record.get("kept") is True or record.get("openedBy") == "cli":
                continue
            env = envs[record["pid"]]
            if env is None:
                raise CantTell("the settings of its cdp-toolkit server can't be read")
            if env.get("CDP_CLOSE_ON_EXIT", "").strip().lower() not in OFF and is_open(tab, env, backend):
                found.add(tab)
    return sorted(found)


def refusal(desk, pane_pid):
    """Why DESK must not be stopped now, or None. The caller adds what to run again."""
    step = "call claim_page on each tab it opened, then release_page with that lease and close:false"
    try:
        tabs = open_tabs(pane_pid)
    except CantTell as e:
        return f"can't tell whether stopping {desk} would close browser tabs ({e}); in {desk}, {step}, or close the tabs"
    if not tabs:
        return None
    many = "1 open browser tab" if len(tabs) == 1 else f"{len(tabs)} open browser tabs"
    return f"stopping {desk} would close {many} ({', '.join(tabs)}); in {desk}, {step}, or close what it no longer needs"
