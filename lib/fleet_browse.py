#!/usr/bin/env python3
"""fleet browse: tab-lease bookkeeping, lease cleanup, the browser-relaunch lock and foreground jobs (issue #84).

  fleet browse claim <targetId|lease-token> [--lane NAME] [--note TEXT]
        record that lane NAME (default $FLEET_NAME) holds a tab. Advisory bookkeeping, never a gate: the lease
        itself comes from cdp-toolkit's claim_page in the lane's own MCP server (label: the lane name); the
        `cdp` CLI refuses claim_page, so this command records it and checks the lease file, and never mints one
  fleet browse release <targetId|lease-token|--all> [--lane NAME]
        drop the record and give the cdp-toolkit lease back with release_page (only while its record still
        carries the token's nonce). Reserved and previously reserved tabs are left open
  fleet browse leases [--json]       leases per lane: fleet records plus cdp-toolkit leases labelled with a lane name;
                                     a stale one is marked (stale: expired) or (stale: target-gone)
  fleet browse sweep [--quiet]       a parked, stopped or forgotten lane loses its leases (fleet tick and park run it);
                                     their tabs go on the reap list. Unreserved lease release may close a tab
  fleet browse reap [--dry-run]      BROWSE's job: close leftover agent tabs, by target id. Only a tab whose cdp-toolkit
                                     record says a server opened it and it was not kept, that is still in the tab group
                                     it was put in, whose opener is gone, with no live lease or live lane, and not on
                                     screen (#391). Needs CDP_TAB_GROUPS=1 where the tabs are opened. Refuses when
                                     FLEET_CDP_URL and cdp-toolkit's settings name different browsers (#379)
  fleet browse tabs reserve TARGET   reserve a toolkit-created tab for $FLEET_NAME; print its reservation id
  fleet browse tabs list [--json]    list reservations for $FLEET_NAME
  fleet browse tabs reopen ID        reopen an owned parked tab in the background, or return its existing target
  fleet browse tabs release ID       release an owned reservation
  fleet browse tabs reset ID --confirmed-absent
        clear an unconfirmed creation after verifying the tab is absent; retain the saved address
  fleet browse tabs sweep            reconcile idle reservations (also runs on the human-readable fleet tick)
  fleet browse relaunch [--ttl S] [--wait S]
        the debug port is down: one lane relaunches (FLEET_BROWSER_RELAUNCH, a shell command), every other lane
        that arrives meanwhile waits for the port instead of relaunching too. A lock older than --ttl is taken over
  fleet browse fg [--wait S] [--ttl S] -- CMD [ARGS...]
        run a foreground job (activate, print, window capture) one at a time; the front tab from before the job
        is activated again afterwards. The front tab is the one whose page is visible (focused first), not the
        first entry of /json/list, which lists a tab an agent just opened in the background first (#111)
  fleet browse wake-tab --target ID (-- CMD [ARGS...] | --hold SECS)
        a hidden tab this lane opened works by itself: quiet first (focus emulation, held while CMD runs, nothing
        moves on the screen). Only when the page still says hidden it comes to the front, after a pause in typing and for
        at most 5 s, and then the human's tab and app are put back. CMD runs once at most, and not at all when no way
        worked: exit 75 and the failed step. A tab that is not this lane's is refused (77). --hold is the quiet way only,
        for work through MCP tools: run it in the background, wait for its OK line, work, then stop it.
        More: lib/fleet_cdp_wake.py
  fleet browse topics [--dry-run]    sort the human's own ungrouped tabs into tab groups by topic (#392). Only when someone
                                     runs it, and it never closes a tab. Topics: tab-topics.json (docs/tab-topics.example.json),
                                     first match on title or URL wins. Tabs that are grouped, pinned, an agent's or leased stay
                                     put, and a tab stays in its window. cdp-toolkit's group tools install a small helper
                                     extension that stays in the browser profile; --dry-run needs it too
  fleet browse port                  exit 0 when the debug port answers

Env: FLEET_STATE, FLEET_CDP_URL (default: cdp-toolkit's default endpoint from CDP_ENDPOINTS_FILE, CDP_ENDPOINTS or
CDP_BASE, else http://127.0.0.1:9222), CDP_ARTIFACT_DIR (/tmp/cdp-toolkit, cdp-toolkit's lease and
origin records), FLEET_CDP_CLI (a command that stands in for `fleet-cdp-toolkit cli`; tests), FLEET_BROWSER_RELAUNCH,
FLEET_BROWSE_IDLE_SECS (1800 s), FLEET_BROWSE_LOCK_TTL (120 s), FLEET_BROWSE_WAIT (60 s), FLEET_BROWSE_WAKE_SECS (wake-tab's time in front; default and most 5), FLEET_BROWSE_WAKE_IDLE_WAIT (how long it waits for a pause in typing; default and most 30), FLEET_BROWSE_FRONT_PROBE (probe only the first N tabs for the front one; default all), FLEET_NOW (a fixed clock for the sweep), FLEET_TMUX_SOCKET,
FLEET_CONFIG_DIR (${XDG_CONFIG_HOME:-~/.config}/fleet, where tab-topics.json lives).
"""
import base64
import concurrent.futures
import contextlib
import fcntl
import json
import math
import os
import re
import select
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.environ.get("FLEET_STATE") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")
BDIR = os.path.join(STATE, "browse")
LEDGER = os.path.join(BDIR, "leases.json")
REAP = os.path.join(BDIR, "reap.jsonl")
SWEPT = os.path.join(BDIR, "swept.json")  # lane:target:nonce of dead-holder leases already handed to the reap list
RESERVATIONS = os.path.join(BDIR, "tab-reservations.json")
MISSING_TICK_GAP = 60
SWEEP_INSPECT_TIMEOUT = float(os.environ["FLEET_BROWSE_SWEEP_INSPECT_TIMEOUT"]) \
    if os.environ.get("FLEET_BROWSE_SWEEP_INSPECT_TIMEOUT") else 5  # tests shorten it: FLEET_BROWSE_SWEEP_INSPECT_TIMEOUT (issue #611)
SWEEP_CLOSE_TIMEOUT = float(os.environ["FLEET_BROWSE_SWEEP_CLOSE_TIMEOUT"]) \
    if os.environ.get("FLEET_BROWSE_SWEEP_CLOSE_TIMEOUT") else 8  # tests shorten it: FLEET_BROWSE_SWEEP_CLOSE_TIMEOUT (issue #611)
TOKEN_RE = re.compile(r"^(chrome@[A-Za-z0-9_]+|chrome|firefox):(.+):([0-9a-f]{24})$")
GONE_STATUS = ("parked", "done", "archived")


def toolkit_url():
    """The browser cdp-toolkit's own settings name as its default endpoint (its src/endpoints.ts), or None when they name
    none (it then uses port 9222). ValueError when the settings can't be read."""
    eps, name = {}, "default"
    for e in filter(None, (x.strip() for x in os.environ.get("CDP_ENDPOINTS", "").split(","))):
        k, eq, v = e.partition("=")
        if not eq:
            raise ValueError("CDP_ENDPOINTS: '%s' is not name=url" % e)
        eps[k.strip()] = v.strip()
    path = os.environ.get("CDP_ENDPOINTS_FILE")
    if path:
        try:
            with open(path) as f:
                d = json.load(f)
            name = d.get("default", name)
            eps.update((k, v["base"]) for k, v in d.get("endpoints", {}).items())
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise ValueError("CDP_ENDPOINTS_FILE: %s" % (e or type(e).__name__))
    if os.environ.get("CDP_BASE"):
        eps["default"] = os.environ["CDP_BASE"]
    if name not in eps:
        if name != "default":
            raise ValueError("CDP_ENDPOINTS_FILE: default endpoint '%s' is not defined" % name)
        return None
    return str(eps[name]).split("?")[0].rstrip("/")  # ?mode=read is cdp-toolkit's own suffix


def cdp_url():
    """The one browser the kit reads and closes in (#379): FLEET_CDP_URL, else cdp-toolkit's default endpoint, else 9222."""
    u = os.environ.get("FLEET_CDP_URL")
    if not u:
        try:
            u = toolkit_url()
        except ValueError:  # reap refuses on this; the read-only callers fall back
            u = None
    return (u or "http://127.0.0.1:9222").rstrip("/")


def close_env():
    """The environment for close_page, so that it acts on cdp_url(), the browser reap listed. ValueError when cdp-toolkit's
    own settings name another one: the queue's tabs may live there, and reap would call them closed (#379)."""
    url, tk = cdp_url(), toolkit_url()
    env = dict(os.environ, CDP_BROWSER="chrome")
    if tk is None:
        env["CDP_BASE"] = url
    elif tk != url:
        raise ValueError("FLEET_CDP_URL is %s but cdp-toolkit's settings (CDP_BASE, CDP_ENDPOINTS, CDP_ENDPOINTS_FILE) "
                         "name %s; make them agree" % (url, tk))
    return env


def art_dir():
    return os.environ.get("CDP_ARTIFACT_DIR", "/tmp/cdp-toolkit")


def safe_id(i):
    return re.sub(r"[^A-Za-z0-9._-]", "_", i)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def say(*a):
    print(*a, flush=True)


def die(msg, rc=1):
    print("FAIL " + msg, file=sys.stderr)
    sys.exit(rc)


# ------------------------------------------------------------------ state
def load_json(path, default):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def save_ledger(d):
    os.makedirs(BDIR, exist_ok=True)
    tmp = "%s.%d.tmp" % (LEDGER, os.getpid())
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, LEDGER)


def roster():
    return load_json(os.path.join(STATE, "roster.json"), {})


def gone_lanes(names, r=None):
    """name -> why, for lanes that are parked, done, archived, stopped (pane dead, or another lane's now: issue #388)
    or not in the roster at all. A pane tmux can't answer for is not called gone."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import fleet_pane_owner as po
    r = roster() if r is None else r
    snap = po.snapshot()
    out = {}
    for n in names:
        e = r.get(n)
        if not isinstance(e, dict):
            out[n] = "not in the roster"
        elif e.get("status") in GONE_STATUS:
            out[n] = e["status"]
        elif po.state(n, e.get("pane"), snap, state_path=STATE, no_dead=True) not in po.ALIVE:
            out[n] = "stopped (pane %s dead)" % (e.get("pane") or "-")
    return out


# ------------------------------------------------------------------ cdp-toolkit records
def parse_token(s):
    m = TOKEN_RE.match(s or "")
    return (m.group(1), m.group(2), m.group(3)) if m else None


def read_record(kind, backend, target):
    p = os.path.join(art_dir(), "%s-%s-%s.json" % (kind, backend, safe_id(target)))
    rec = load_json(p, {})
    return rec or None


def cdp_leases():
    """Every cdp-toolkit lease record (lease-<backend>-<id>.json), parsed; unparseable files are skipped."""
    out = []
    d = art_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for fn in sorted(names):
        m = re.match(r"^lease-(chrome@[A-Za-z0-9_]+|chrome|firefox)-(.+)\.json$", fn)
        if not m:
            continue
        rec = load_json(os.path.join(d, fn), {})
        if isinstance(rec.get("nonce"), str) and isinstance(rec.get("pid"), int):
            rec.setdefault("backend", m.group(1))
            rec.setdefault("targetId", m.group(2))
            out.append(rec)
    return out


def cdp_origins():
    out = []
    d = art_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for fn in sorted(names):
        m = re.match(r"^origin-(chrome@[A-Za-z0-9_]+|chrome|firefox)-(.+)\.json$", fn)
        if m:
            rec = load_json(os.path.join(d, fn), {})
            rec.setdefault("backend", m.group(1))
            rec.setdefault("targetId", m.group(2))
            out.append(rec)
    return out


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def lease_stale(rec, live=None):
    """Why a cdp-toolkit lease is held by nobody: 'dead-pid', 'expired' or 'target-gone', else None (cdp-toolkit's
    staleReason, #377). A live pid alone proves nothing: one shared server holds every lane's leases. `live`: ids from
    targets(), hidden tabs included; None (port down) skips target-gone. Not read from list_leases, which before
    cdp-toolkit 3.11.2 called another process's hidden tab target-gone. Only the default browser's leases (backend
    chrome) are checked against `live`."""
    if not pid_alive(rec.get("pid")):
        return "dead-pid"
    used, ttl = rec.get("lastUsedAt"), rec.get("ttlMs")
    if isinstance(used, (int, float)) and isinstance(ttl, (int, float)) and time.time() * 1000 - used > ttl:
        return "expired"
    if live is not None and rec.get("backend", "chrome") == "chrome" and rec.get("targetId") not in live:
        return "target-gone"
    return None


def cdp_cli():
    """The cdp CLI at the kit's one pin (bin/fleet-cdp-toolkit, issue #79); FLEET_CDP_CLI stands in for tests."""
    o = os.environ.get("FLEET_CDP_CLI")
    if o:
        return shlex.split(o)
    return [os.path.join(HERE, "..", "bin", "fleet-cdp-toolkit"), "cli"]


def toolkit_env(env):
    env = dict(os.environ if env is None else env, CDP_CLOSE_ON_EXIT="0")
    env.pop("CDP_REQUIRE_LEASE", None)
    return env


def run_cdp(*args, env=None, timeout=120):
    try:
        p = subprocess.run(cdp_cli() + list(args), env=toolkit_env(env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=timeout)
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


RELEASE_BUSY = "not released: browse state is busy; retry the command"


def release_token(token):
    """Give a lease back through cdp-toolkit's release_page, only while the record still holds this token's nonce.
    A reserved tab waits for a running sweep: released without Fleet's note, its lane could never use it again.
    Returns (released, why)."""
    t = parse_token(token)
    if not t:
        return False, "not a lease token"
    rec = read_record("lease", t[0], t[1])
    if not rec:
        return False, "no lease record (already released or reclaimed)"
    if rec.get("nonce") != t[2]:
        return False, "the lease was reclaimed by '%s'; that holder keeps it" % rec.get("label", "?")
    args = ("release_page", "--lease", token)
    if os.environ.get("FLEET_BROWSE_KEEP_TABS") == "1":  # the move to 1.0 closes desks, never a tab
        args += ("--close", "false")
        rc, out = run_cdp(*args)
    elif t[0].split("@", 1)[0] != "chrome":
        rc, out = run_cdp(*args)
    else:
        reserved = any(row["target"] == t[1] for row in advisory_tab_records().values())
        try:
            with tab_lock("operations", timeout=30 if reserved else 0.35):
                protect = protected_target(t[1])
                origin = tab_origin(t[1]) if protect else None
                rc, out = run_cdp(*args, *(("--close", "false") if protect else ()))
                if rc == 0 and origin:
                    record_kept_release(t[1], origin)
        except BlockingIOError:
            if reserved:
                return False, RELEASE_BUSY
            rc, out = run_cdp(*args, "--close", "false")
    if rc != 0:
        return False, "release_page failed: %s" % (out.splitlines()[-1] if out else "rc %d" % rc)
    return True, "released"


# ------------------------------------------------------------------ CDP HTTP
def http(path, timeout=1.5, method="GET"):
    req = urllib.request.Request(cdp_url() + path, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def port_up():
    try:
        http("/json/version", timeout=1.0)
        return True
    except Exception:
        return False


def targets():
    """Every target by id, or None when the port does not answer. A hidden tab (cdp-toolkit's CDP_HIDDEN_TABS=always,
    or =1 before 3.12.0) is listed as type "other", and so are some of the browser's own targets: ask whether a known id is open, never close by type."""
    try:
        d = json.loads(http("/json/list"))
    except Exception:
        return None
    if not isinstance(d, list) or any(
        not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"]
        or not isinstance(t.get("type"), str) or not t["type"]
        or not isinstance(t.get("url"), str) for t in d
    ):
        return None
    by_id = {t["id"]: t for t in d}
    return by_id if len(by_id) == len(d) else None


def pages():
    d = targets()
    return None if d is None else [t for t in d.values() if t.get("type") == "page"]


class CdpError(OSError):
    """The browser answered a CDP call with an error."""


class Cdp:
    """One CDP websocket (just enough RFC 6455, stdlib only). Not thread safe: one connection, one user."""

    def __init__(self, ws_url, timeout=1.5):
        u = urllib.parse.urlsplit(ws_url)
        self.timeout, self.n = timeout, 0
        self.s = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        try:
            self.s.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode()
            self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                            % (u.path + ("?" + u.query if u.query else ""), u.netloc, key)).encode())
            head = b""
            while b"\r\n\r\n" not in head:
                c = self.s.recv(1)
                if not c:
                    raise OSError("websocket closed during handshake")
                head += c
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                raise OSError("websocket refused")
        except BaseException:
            self.s.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.s.close()

    def _recv(self, n):
        b = b""
        while len(b) < n:
            c = self.s.recv(n - len(b))
            if not c:
                raise OSError("websocket closed")
            b += c
        return b

    def call(self, method, params=None, timeout=None):
        """The call's result object. CdpError when the browser refuses it, OSError when the connection is gone."""
        self.s.settimeout(timeout or self.timeout)
        self.n += 1
        data = json.dumps({"id": self.n, "method": method, "params": params or {}}).encode()
        n = len(data)
        hdr = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
                               if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
        mask = os.urandom(4)
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        msg = b""
        while True:
            b0, b1 = self._recv(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv(8))[0]
            m = self._recv(4) if b1 & 0x80 else None
            payload = self._recv(n)
            if m:
                payload = bytes(b ^ m[i % 4] for i, b in enumerate(payload))
            if b0 & 0x0F == 8:
                raise OSError("websocket closed by the browser")
            if b0 & 0x0F in (9, 10):
                continue
            msg += payload
            if b0 & 0x80:
                r = json.loads(msg.decode("utf-8", "replace"))
                msg = b""
                if r.get("id") == self.n:
                    if r.get("error"):
                        raise CdpError("%s: %s" % (method, (r["error"] or {}).get("message") or "refused"))
                    return r.get("result") or {}


def page_eval(ws_url, expr, timeout=1.5):
    """One Runtime.evaluate over a page's own websocket, value or an exception (None when the browser refuses it)."""
    with Cdp(ws_url, timeout) as c:
        try:
            return (c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}).get("result")
                    or {}).get("value")
        except CdpError:
            return None


def pid_start(pid):
    """When this process started, so a reused pid is not taken for it. None when it can't be read."""
    import fleet_acp_host
    try:
        return fleet_acp_host.proc_start(pid)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def awake_marker(target, pid):
    return os.path.join(BDIR, "awake", safe_id(target), "%d.json" % pid)


def held_awake(target):
    """True while a `fleet browse wake-tab` holds this tab awake: it reads visible and focused, also when the human does
    not see it. A marker whose holder died counts for nothing."""
    d = os.path.dirname(awake_marker(target, 0))
    try:
        names = os.listdir(d)
    except OSError:
        return False
    for name in names:
        try:
            with open(os.path.join(d, name)) as f:
                row = json.load(f)
            if pid_alive(row["pid"]) and row.get("start") in (None, pid_start(row["pid"])):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def front_tab(pg):
    """The tab the human sees before a foreground job (#111). /json/list lists a tab an agent just opened in the
    background FIRST, so pages()[0] is not the front tab, and any number of them can be ahead of it (#387). Ask every
    page (FLEET_BROWSE_FRONT_PROBE=N: the first N) whether its document is visible and focused: in list order the first
    focused visible page wins, else the first visible one (another window, or the browser is not frontmost), else
    pages()[0] as before. 16 at a time, and none is asked after 10 s: a page that does not answer costs 1.5 s.
    A tab that wake-tab holds awake always reads visible, so it counts only when no other tab is visible."""
    held = [t for t in pg if held_awake(t.get("id") or "")]
    pg = [t for t in pg if t not in held]
    try:
        pg_asked = pg[:max(int(os.environ.get("FLEET_BROWSE_FRONT_PROBE") or len(pg)), 0)]
    except ValueError:
        pg_asked = pg
    end = time.monotonic() + 10

    def ask(t):
        u = t.get("webSocketDebuggerUrl")
        if not u or time.monotonic() > end:
            return None
        try:
            return page_eval(u, "[document.visibilityState, document.hasFocus()]")
        except Exception:
            return None
    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        answers = list(ex.map(ask, pg_asked))
    visible = None
    for t, v in zip(pg_asked, answers):
        if isinstance(v, list) and v and v[0] == "visible":
            if len(v) > 1 and v[1] is True:
                return t.get("id")
            visible = visible or t.get("id")
    return visible or next((t.get("id") for t in held + pg), None)


# ------------------------------------------------------------------ claim / release / leases
def lane_arg(a):
    lane = None
    if "--lane" in a:
        i = a.index("--lane")
        if i + 1 >= len(a):
            die("--lane needs a name", 2)
        lane = a[i + 1]
        del a[i:i + 2]
    lane = lane or os.environ.get("FLEET_NAME")
    if not lane:
        die("no lane: pass --lane NAME or set FLEET_NAME", 2)
    return lane


def cmd_claim(a):
    lane = lane_arg(a)
    note = ""
    if "--note" in a:
        i = a.index("--note")
        note = a[i + 1] if i + 1 < len(a) else ""
        del a[i:i + 2]
    if len(a) != 1:
        die("usage: fleet browse claim <targetId|lease-token> [--lane NAME] [--note TEXT]", 2)
    arg = a[0]
    t = parse_token(arg)
    backend, target, token = (t[0], t[1], arg) if t else ("chrome", arg, None)
    try:
        with tab_lock():
            if backend.split("@", 1)[0] == "chrome":
                for row in advisory_tab_records().values():
                    if row["target"] != target:
                        continue
                    if row["lane"] != lane:
                        die("target is reserved by another lane")
                    entry = roster().get(lane, {})
                    if not owns_lane(row, entry):
                        die("target is reserved by another lane")
            record_claim(lane, backend, target, token, note)
    except BlockingIOError:
        die("tab reservations are busy; retry the command")
    except (OSError, ValueError, KeyError) as e:
        die(str(e))


def record_claim(lane, backend, target, token, note):
    led = load_json(LEDGER, {})
    for other, rows in led.items():
        if other != lane and any(x.get("target") == target for x in rows):
            say("WARN %s already has %s on record; recorded for %s too (advisory, nothing is blocked)" % (other, target, lane))
    rows = [x for x in led.get(lane, []) if x.get("target") != target]
    rows.append({"target": target, "backend": backend, "lease": token, "at": now_iso(), "note": note})
    led[lane] = rows
    save_ledger(led)
    rec = read_record("lease", backend, target)
    if token and rec and rec.get("nonce") == parse_token(token)[2]:
        held = "cdp-toolkit lease held by '%s'" % rec.get("label", "?")
    elif token and rec:
        held = "WARN the cdp-toolkit lease now belongs to '%s', not this token" % rec.get("label", "?")
    elif rec:
        held = "cdp-toolkit lease held by '%s' (no token on record)" % rec.get("label", "?")
    else:
        held = "no cdp-toolkit lease on it (claim it with claim_page, label %s, for a real lease)" % lane
    say("OK %s claims %s; %s" % (lane, target, held))


def cmd_release(a):
    lane = lane_arg(a)
    if len(a) != 1:
        die("usage: fleet browse release <targetId|lease-token|--all> [--lane NAME]", 2)
    led = load_json(LEDGER, {})
    rows = led.get(lane, [])
    if a[0] == "--all":
        drop, keep = rows, []
    else:
        t = parse_token(a[0])
        target = t[1] if t else a[0]
        drop = [x for x in rows if x.get("target") == target] or [{"target": target, "lease": a[0] if t else None}]
        keep = [x for x in rows if x.get("target") != target]
    if keep:
        led[lane] = keep
    else:
        led.pop(lane, None)
    save_ledger(led)
    busy = False
    for x in drop:
        why = "no lease token on record"
        if x.get("lease"):
            _, why = release_token(x["lease"])
        if why == RELEASE_BUSY:
            busy = True
            if x in rows:  # still held: put it back, in the ledger as it is now
                led = load_json(LEDGER, {})
                led.setdefault(lane, []).append(x)
                save_ledger(led)
            say("WARN %s %s" % (x.get("target"), why))
            continue
        say("OK %s released %s (%s)" % (lane, x.get("target"), why))
    if busy:
        sys.exit(1)


def lease_table(r=None):
    """lane -> {'fleet': [targets], 'cdp': [targets], 'stale': {target: why}}, plus '?' for cdp leases whose label is
    no roster lane. 'stale' names the entries of 'cdp' that nobody really holds any more (#377)."""
    r = roster() if r is None else r
    led = load_json(LEDGER, {})
    out = {}
    for lane, rows in led.items():
        out[lane] = {"fleet": [x.get("target") for x in rows], "cdp": [], "stale": {}}
    recs = cdp_leases()
    live = targets() if recs else None
    for rec in recs:
        why = lease_stale(rec, live)
        if why == "dead-pid":
            continue  # dead holder: stale by cdp-toolkit's dead-pid rule, held by nobody
        lab = rec.get("label") or ""
        key = lab if lab in r or lab in led else "?"
        row = out.setdefault(key, {"fleet": [], "cdp": [], "stale": {}})
        row["cdp"].append(rec.get("targetId"))
        if why:
            row["stale"][rec.get("targetId")] = why
    return out


def leases_summary(r=None):
    """'leases: A 2 (1 stale), B 1, unlabelled 3' for fleet tick (a tab counted once per lane), or 'leases: none'."""
    tab = lease_table(r)

    def stale(lane):
        return " (%d stale)" % len(tab[lane]["stale"]) if tab[lane]["stale"] else ""
    parts = []
    for lane in sorted(k for k in tab if k != "?"):
        n = len(set(tab[lane]["fleet"]) | set(tab[lane]["cdp"]))
        if n:
            parts.append("%s %d%s" % (lane, n, stale(lane)))
    if tab.get("?", {}).get("cdp"):
        parts.append("unlabelled %d%s" % (len(tab["?"]["cdp"]), stale("?")))
    return "leases: " + (", ".join(parts) if parts else "none")


def cmd_leases(a):
    tab = lease_table()
    if "--json" in a:
        print(json.dumps(tab, indent=1, sort_keys=True))
        return
    if not tab:
        say("(no leases)")
        return
    for lane in sorted(tab):
        st = tab[lane]["stale"]
        cdp = ["%s(stale: %s)" % (t, st[t]) if t in st else t for t in tab[lane]["cdp"]]
        say("%s fleet=%s cdp=%s" % (lane, ",".join(tab[lane]["fleet"]) or "-", ",".join(cdp) or "-"))


# ------------------------------------------------------------------ sweep / reap
def append_reap(rows):
    if not rows:
        return
    os.makedirs(BDIR, exist_ok=True)
    with tab_lock("reap", timeout=None), open(REAP, "a") as f:
        for x in rows:
            f.write(json.dumps(x, sort_keys=True) + "\n")


def load_reap():
    try:
        with open(REAP) as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []
    if any(not isinstance(row, dict) or not isinstance(row.get("target"), str) or not row["target"]
           or not isinstance(row.get("lane"), (str, type(None)))
           or ("releasedReservation" in row and not isinstance(row["releasedReservation"], bool))
           for row in rows):
        raise ValueError("invalid queue row")
    return rows


def reservation_targets(rows, live=None):
    held = {row["target"] for row in rows if row["target"]}
    pending = {row["marker"] for row in rows if row["state"] == "opening" and row.get("createSent", True)}
    if pending:
        live = targets() if live is None else live
        if live is None:
            raise RuntimeError("browser targets are unavailable")
        held.update(target for target, tab in live.items() if tab.get("url") in pending)
    return held


def protected_target(target):
    try:
        return (target in reservation_targets(tab_records().values())
                or any(row["target"] == target and row.get("releasedReservation") for row in load_reap()))
    except (OSError, RuntimeError, ValueError):
        return True


def sweep_leases(only=None, quiet=False):
    """A parked, stopped or forgotten lane loses its leases: its fleet records move to the reap list and each
    recorded cdp-toolkit lease is given back while its holder lives. A tab released from a reservation is left
    open, and its recorded lease is released even when its holder has died.
    `only`: sweep just this lane (fleet park NAME). Returns the lines it printed."""
    led = load_json(LEDGER, {})
    recs = cdp_leases()
    reserved = {row["target"] for row in advisory_tab_records().values()}
    names = set(led) | set(rec.get("label") or "" for rec in recs)
    names.discard("")
    r = roster()
    if only:
        names = set([only]) & names
        gone = (gone_lanes([only], r) or {only: "parked or stopped"}) if names else {}
    else:
        # a cdp lease whose label is not a roster lane is not ours to judge: only roster lanes and ledger lanes
        names = set(n for n in names if n in led or n in r)
        gone = gone_lanes(sorted(names), r)
    lines, reap = [], []
    present = set("%s:%s:%s" % (rec.get("label"), rec.get("targetId"), rec.get("nonce")) for rec in recs)
    swept = set(load_json(SWEPT, [])) & present  # forget leases cdp-toolkit has since dropped or reclaimed
    for lane, why in sorted(gone.items()):
        n_rel = 0
        targets = []
        retained = []
        for x in led.pop(lane, []):
            if x["target"] in reserved and x.get("backend", "chrome").split("@", 1)[0] == "chrome":
                retained.append(x)
                continue
            targets.append(x.get("target"))
            if x.get("lease"):
                rec = read_record("lease", parse_token(x["lease"])[0], x.get("target")) if parse_token(x["lease"]) else None
                if rec and (pid_alive(rec.get("pid"))
                            or (x.get("backend", "chrome").split("@", 1)[0] == "chrome"
                                and protected_target(x["target"]))):
                    ok, _ = release_token(x["lease"])
                    n_rel += ok
        if retained:
            led[lane] = retained
        for rec in recs:  # a lease labelled with the lane: its holder died with the lane (dead-pid stale); reap its tab
            key = "%s:%s:%s" % (lane, rec.get("targetId"), rec.get("nonce"))
            if (rec.get("label") == lane and not pid_alive(rec.get("pid")) and key not in swept
                    and not (rec.get("backend") == "chrome" and rec.get("targetId") in reserved)):
                targets.append(rec.get("targetId"))
                swept.add(key)
        targets = sorted(set(t for t in targets if t))
        if not targets:
            continue
        for t in targets:
            reap.append({"lane": lane, "target": t, "why": why, "at": now_iso()})
        lines.append("browse: %s (%s) lost %d lease(s): %s; BROWSE reaps its agent tabs (fleet browse reap)"
                     % (lane, why, len(targets), " ".join(targets)))
    if gone:
        save_ledger(led)
        append_reap(reap)
    if gone or os.path.exists(SWEPT):
        os.makedirs(BDIR, exist_ok=True)
        with open(SWEPT, "w") as f:
            json.dump(sorted(swept), f)
    if not quiet:
        for ln in lines:
            say(ln)
    return lines


def sweep(only=None, quiet=False, *, tick=False, goal_state=None):
    lines = sweep_tabs(only=only, quiet=quiet, tick=tick, goal_state=goal_state)
    return lines + sweep_leases(only, quiet)


def cmd_sweep(a):
    only = None
    if "--lane" in a:
        i = a.index("--lane")
        only = a[i + 1] if i + 1 < len(a) else die("--lane needs a name", 2)
    if only:
        sweep_tabs(only=only, quiet="--quiet" in a)
    sweep_leases(only=only, quiet="--quiet" in a)


def opener_gone(org, r):
    """Is whoever opened this tab gone? A label that is a roster lane: that lane (one shared server outlives its lanes, and
    a lane outlives a server that died). Any other label: the process that wrote the record. No pid: unknown, so no."""
    lab = org.get("label")
    if lab in r:
        return lab in gone_lanes([lab], r)
    return isinstance(org.get("pid"), int) and not pid_alive(org["pid"])


NEVER_GROUPED = "never in a tab group, so nothing proves it is a leftover"  # counted in reap's last line


def not_leftover(org):
    """Why a tab's record does not prove it is a leftover, or None when it does (#391). cdp-toolkit writes openedBy, kept and
    group; a missing or odd value is unknown, and unknown stays open."""
    if org.get("kept") is True:
        return "kept on purpose (%s)" % org.get("keptWhy", "?")
    if org.get("openedBy") == "cli":  # a CLI call's pid is always dead, so it proves nothing
        return "a server did not open it"
    if not isinstance(org.get("group"), str) or not org["group"]:
        return NEVER_GROUPED
    if org.get("openedBy") != "server":
        return "its record does not say a server opened it"
    if org.get("kept") is not False:
        return "its record does not say whether it was kept on purpose"
    return None


def grouped_now(env):
    """targetId -> the title of the tab group it is in right now. RuntimeError when the browser does not say."""
    try:
        return {t["targetId"]: g.get("title") for w in cdp_json(env, "list_tab_groups")["windows"]
                for g in w["groups"] for t in g["tabs"] if t.get("targetId")}
    except (KeyError, TypeError, AttributeError) as e:
        raise RuntimeError("list_tab_groups: unexpected answer (%r)" % e)


def in_view(target):
    """Is this tab on screen? A page that does not answer counts as on screen: closing is what can't be undone."""
    try:
        return page_eval(target["webSocketDebuggerUrl"], "[document.visibilityState]")[0] != "hidden"
    except Exception:
        return True


SAFE_CLOSE = (3, 15, 0)


def unsafe_close(env, timeout=120):
    """Why this cdp-toolkit must not close a tab for Fleet, or None. Asked before any close: 3.13.0 ignores ifUntouched and
    closes the tab anyway, and 3.15.0 is the first release that keeps a tab showing the result of a form."""
    try:
        info = private_cdp_json(env, None, timeout=timeout)
    except RuntimeError as e:
        return str(e)
    version = info.get("version") if isinstance(info, dict) and info.get("name") == "cdp-toolkit" else None
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        return "cdp-toolkit did not say which release it is"
    if tuple(map(int, version.split("."))) < SAFE_CLOSE:
        return "cdp-toolkit %s can't close a tab safely; it takes %d.%d.%d or later" % ((version,) + SAFE_CLOSE)
    return None


def close_untouched(env, target, call=None, timeout=120):
    """(closed, kept, why): cdp-toolkit checks the page again inside the close. kept means it left the tab open on purpose."""
    call = call or cdp_json
    try:
        doc = call(env, "inspect_page_close_state", timeout=timeout, target=target).get("documentId")
        if not isinstance(doc, str) or not doc:
            return False, True, "its page could not be inspected"
        reply = call(env, "close_page", timeout=timeout, target=target, ifUntouched=doc)
        why = reply.get("reason")
        return (reply.get("success") is True, reply.get("status") == "kept",
                why if isinstance(why, str) and why else "the browser did not close it")
    except (RuntimeError, AttributeError) as e:
        return False, False, str(e)


def cmd_reap(a):
    """Closes proven leftovers only (#391): the record says a server opened the tab and it was not kept, the tab is still in
    the group it was put in, its opener is gone, no live lease or live lane holds it, and it is not on screen. cdp-toolkit
    then closes it only if nothing in the page can be lost (#451)."""
    try:
        # The same operations lock covers the handoff from reservations to the queue.
        with tab_lock("operations"), tab_lock("reap"):
            reap_tabs("--dry-run" in a)
    except BlockingIOError:
        die("refusing to reap: browse state is busy; retry the command")


def reap_tabs(dry):
    try:
        queued = load_reap()
    except (OSError, ValueError):
        die("refusing to reap: damaged or unreadable reap queue; nothing closed, queue kept")
    try:
        env = close_env()
    except ValueError as e:
        die("refusing to reap: %s. nothing closed, queue kept" % e)
    live = targets()  # hidden tabs too (#377): one that is not a "page" is still open
    if live is None:
        die("the debug port at %s does not answer; fleet browse relaunch first" % cdp_url())
    # tabs nobody queued: a gone lane's that it never claimed, and open ones whose server died (#391)
    r = roster()
    for o in cdp_origins():
        lab = o.get("label")
        if (lab in r or (o["backend"] == "chrome" and o["targetId"] in live)) and opener_gone(o, r):
            queued.append({"lane": lab, "target": o["targetId"], "why": "opener gone"})
    try:
        reservations = tab_records()
    except (OSError, ValueError, KeyError, RuntimeError) as e:
        die("could not verify tab reservations: %s" % e)
    reserved = reservation_targets(reservations.values(), live)
    protected = {q["target"] for q in queued if q.get("target") and q.get("releasedReservation")}
    seen, keep, ready, closed, kept, never = set(), [], [], 0, 0, 0
    for q in queued:
        t = q.get("target")
        if not t or t in seen:
            continue
        seen.add(t)
        if t in protected:
            q["releasedReservation"] = True
        if t in reserved:
            say("kept %s (%s): has a fleet reservation" % (t, q.get("lane")))
            keep.append(q)
            kept += 1
            continue
        if t in protected:
            # A retired reservation lacks the live safety proof required for a destructive reap.
            say("kept %s (%s): released reservation has no safe close proof" % (t, q.get("lane")))
            keep.append(q)
            kept += 1
            continue
        if t not in live:
            say("gone %s (%s): the tab is already closed" % (t, q.get("lane")))
            continue
        org = read_record("origin", "chrome", t)
        if not org:
            say("kept %s (%s): no agent origin record, never closed" % (t, q.get("lane")))
            kept += 1
            continue
        lease = read_record("lease", "chrome", t)
        if lease and not lease_stale(lease):
            say("kept %s (%s): live lease held by '%s'; retried once it is released or expires"
                % (t, q.get("lane"), lease.get("label", "?")))
            keep.append(q)
            continue
        names = sorted(set(n for n in (q.get("lane"), (lease or {}).get("label")) if n in r))
        back = [n for n in names if n not in gone_lanes(names, r)]
        if back:  # reopened, or claimed by a live lane since: an idle lease expires while its lane still works
            say("kept %s (%s): lane %s is live" % (t, q.get("lane"), back[0]))
            keep.append(q)
            continue
        why = not_leftover(org)
        if why:
            say("kept %s (%s): %s" % (t, q.get("lane"), why))
            kept += 1
            never += why == NEVER_GROUPED
            continue
        if not opener_gone(org, r):
            say("kept %s (%s): its opener is still running" % (t, q.get("lane")))
            keep.append(q)
            continue
        ready.append((q, t, org["group"]))
    unsafe = unsafe_close(env) if ready else None
    if unsafe:
        die("refusing to reap: %s. nothing closed, queue kept" % unsafe)
    # only with a candidate: list_tab_groups installs cdp-toolkit's helper extension in a browser that lacks it
    try:
        now_in = grouped_now(env) if ready else {}
    except RuntimeError as e:
        die("could not read the tab groups: %s. nothing closed, queue kept" % e)
    for q, t, group in ready:
        if now_in.get(t) != group:
            say("kept %s (%s): no longer in its group '%s'" % (t, q.get("lane"), group))
            kept += 1
            continue
        if in_view(live[t]):
            say("kept %s (%s): someone may be looking at it" % (t, q.get("lane")))
            keep.append(q)
            continue
        if dry:
            say("would close %s (%s, group '%s') if nothing in it can be lost" % (t, q.get("lane"), group))
            keep.append(q)
            continue
        # No token: cdp-toolkit refuses one for a stale lease, and without one it still refuses a lease taken since
        done, left_open, why = close_untouched(env, t)
        if done:
            closed += 1
            say("closed %s (%s, group '%s')" % (t, q.get("lane"), group))
        else:
            keep.append(q)
            kept += left_open
            say("%s %s (%s): %s" % ("kept" if left_open else "WARN could not close", t, q.get("lane"), why))
    if not dry:
        os.makedirs(BDIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=BDIR)
        try:
            with os.fdopen(fd, "w") as f:
                for q in keep:
                    f.write(json.dumps(q, sort_keys=True) + "\n")
            os.replace(tmp, REAP)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    say("OK reap: closed %d, kept %d (%d never in a tab group), %d left to retry" % (closed, kept, never, len(keep)))


# ------------------------------------------------------------------ topics (#392)
GROUP_COLORS = ("grey", "blue", "red", "yellow", "green", "pink", "purple", "cyan", "orange")
# cdp-toolkit's tab-group helper extension (its HELPER_EXTENSION_ID, fixed by the manifest key)
GROUP_HELPER = "worker:chrome-extension://fnoambimeopboidifdmagpjfihclpilo/"


def topics_path():
    d = os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "fleet")
    return os.path.join(d, "tab-topics.json")


def load_topics(p):
    """[(title, regex, color or None)]. ValueError says what is wrong with the file."""
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    rows = cfg.get("topics") if isinstance(cfg, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError('needs {"topics": [{"title": ..., "match": ...}]}')
    out = []
    for i, x in enumerate(rows, 1):
        if not isinstance(x, dict) or not all(isinstance(x.get(k), str) and x[k].strip() for k in ("title", "match")):
            raise ValueError("topic %d needs a title and a match, both text" % i)
        if x.get("color") is not None and x["color"] not in GROUP_COLORS:
            raise ValueError("topic %d: color must be one of %s" % (i, ", ".join(GROUP_COLORS)))
        try:
            out.append((x["title"], re.compile(x["match"], re.I), x.get("color")))
        except re.error as e:
            raise ValueError("topic %d: match is not a regex: %s" % (i, e))
    return out


def cdp_json(env, tool, *, timeout=120, **args):
    """One cdp-toolkit call, its stdout parsed (notes go to stderr). RuntimeError when it fails or prints no JSON."""
    try:
        p = subprocess.run(cdp_cli() + [tool, "--json", json.dumps(args)], env=toolkit_env(env), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(str(e))
    if p.returncode != 0:
        raise RuntimeError(((p.stderr.strip() or p.stdout.strip()).splitlines() or ["rc %d" % p.returncode])[-1])
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise RuntimeError("%s printed no JSON" % tool)


class ToolkitNotDispatched(RuntimeError):
    """The toolkit could not make a browser call."""


class ToolkitRefused(RuntimeError):
    """An authoritative pre-creation rejection."""


def creation_refused(message):
    """Recognize failures on the pin's cap and pre-command WebSocket handshake paths."""
    if not isinstance(message, str):
        return False
    return (message.startswith(("Error: agent-tab cap reached", "Error: hidden-tab cap reached"))
            or bool(re.fullmatch(r"Error: WebSocket connection to 'wss?://[^'\n]+/devtools/browser/[^'\n]+'"
                                 r" failed: Expected 101 status code", message)))


def private_cdp_json(env, tool, *, timeout, before_send=None, **args):
    """Keep tab addresses and page expressions in stdio, including on errors. tool=None only asks who the server is."""
    override = os.environ.get("FLEET_CDP_CLI")
    command = (shlex.split(override) if override else
               [os.path.join(HERE, "..", "bin", "fleet-cdp-toolkit"), "mcp"])
    env = dict(toolkit_env(env), CDP_HIDDEN_TABS="never")
    deadline = time.monotonic() + timeout
    pending = b""
    dispatched = False
    try:
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            def send(method, params, request_id=None):
                msg = dict(jsonrpc="2.0", method=method, params=params)
                if request_id is not None:
                    msg["id"] = request_id
                child.stdin.write(json.dumps(msg).encode() + b"\n")
                child.stdin.flush()

            def receive(request_id):
                nonlocal pending
                while True:
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        msg = json.loads(line)
                        if not isinstance(msg, dict):
                            raise ValueError
                        if msg.get("id") == request_id:
                            result = msg.get("result")
                            if not isinstance(result, dict):
                                raise ValueError
                            return result
                    left = deadline - time.monotonic()
                    if left <= 0 or not select.select([child.stdout], [], [], left)[0]:
                        raise TimeoutError
                    data = os.read(child.stdout.fileno(), 65536)
                    if not data:
                        raise EOFError
                    pending += data

            try:
                send("initialize", dict(protocolVersion="2024-11-05", capabilities={},
                                        clientInfo=dict(name="fleet-browse", version="1")), 1)
                hello = receive(1)
                if not hello.get("protocolVersion"):
                    raise ValueError
                if tool is None:
                    return hello.get("serverInfo")
                send("notifications/initialized", {})
                if tool == "new_page":
                    # Check connectivity inside the toolkit before dispatching a mutating call.
                    send("tools/call", dict(name="list_pages", arguments={}), 2)
                    preflight = receive(2)
                    if preflight.get("isError"):
                        raise ValueError
                    listing = json.loads(preflight["content"][0]["text"])
                    if not isinstance(listing, dict) or not isinstance(listing.get("pages"), list):
                        raise ValueError
                if before_send:
                    before_send()
                dispatched = True
                send("tools/call", dict(name=tool, arguments=args), 3)
                result = receive(3)
                if result.get("isError"):
                    message = result["content"][0]["text"]
                    if tool == "new_page" and creation_refused(message):
                        raise ToolkitRefused("toolkit refused to create a tab")
                    raise ValueError
                return json.loads(result["content"][0]["text"])
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        child.kill()
    except (EOFError, OSError, ValueError, KeyError, IndexError, TypeError) as e:
        error = RuntimeError if dispatched else ToolkitNotDispatched
        what = ("did not answer in time" if isinstance(e, TimeoutError) else
                "could not be started" if isinstance(e, (FileNotFoundError, PermissionError)) else
                "stopped before it answered" if isinstance(e, (EOFError, BrokenPipeError)) else
                "could not be confirmed")
        raise error("%s %s" % ("toolkit " + tool if tool else "cdp-toolkit", what)) from None


def cmd_topics(a):
    if [x for x in a if x != "--dry-run"]:
        die("usage: fleet browse topics [--dry-run]", 2)
    p = topics_path()
    if not os.path.exists(p):
        say("no topics: write %s first (docs/tab-topics.example.json shows the format). nothing moved" % p)
        return
    try:
        topics = load_topics(p)
    except (OSError, ValueError) as e:
        die("%s: %s. nothing moved" % (p, e))
    try:
        env = close_env()
    except ValueError as e:
        die("refusing to sort: %s. nothing moved" % e)
    try:
        wins = cdp_json(env, "list_tab_groups", includeUngrouped=True)["windows"]  # installs the helper when it is missing
        # the rows don't say which tabs are pinned, and grouping a pinned tab unpins it
        pinned = cdp_json(env, "evaluate_script", target=GROUP_HELPER,
                          expression="chrome.tabs.query({pinned: true}).then((t) => t.map((x) => x.id))")
        if not isinstance(pinned, list):
            raise RuntimeError("no list of pinned tabs")
    except (RuntimeError, KeyError, TypeError) as e:
        die("could not read the tabs and which are pinned: %s. nothing moved" % e)
    # an agent's: it has an origin record, or a lease someone still holds
    agents = set(o.get("targetId") for o in cdp_origins()) | set(x["targetId"] for x in cdp_leases() if not lease_stale(x))
    moved = stay = failed = 0
    for w in wins:
        pick = {}
        for tab in w.get("ungroupedTabs") or []:
            t = tab.get("targetId")
            hit = None
            if t and t not in agents and tab["tabId"] not in pinned:
                hit = next((x for x in topics if x[1].search(tab.get("title") or "") or x[1].search(tab.get("url") or "")), None)
            if hit:
                pick.setdefault(hit[0], (hit[2], []))[1].append(tab)
            else:
                stay += 1
        for title, (color, tabs) in pick.items():
            args = {"tabIds": [x["tabId"] for x in tabs]}
            have = next((g for g in w.get("groups") or [] if g.get("title") == title), None)
            if have:
                args["groupId"] = have["groupId"]
            else:
                args["title"] = title
                if color:
                    args["color"] = color
            if "--dry-run" in a:
                say("would group %d tab(s) in '%s' (window %s)" % (len(tabs), title, w.get("windowId")))
                for x in tabs:
                    say("  %s" % (x.get("title") or x.get("url")))
                continue
            try:
                cdp_json(env, "group_tabs", **args)
            except RuntimeError as e:
                failed += len(tabs)
                say("WARN could not group %d tab(s) in '%s': %s" % (len(tabs), title, e))
                continue
            moved += len(tabs)
            say("grouped %d tab(s) in '%s' (window %s)" % (len(tabs), title, w.get("windowId")))
    if failed:
        die("topics: grouped %d, left %d alone, %d not grouped; run it again" % (moved, stay, failed))
    say("OK topics: grouped %d, left %d alone, closed none" % (moved, stay))


# ------------------------------------------------------------------ tab reservations
@contextlib.contextmanager
def tab_lock(kind="claim", timeout=0.35):
    os.makedirs(BDIR, exist_ok=True)
    with open(RESERVATIONS + "." + kind + ".lock", "a") as lock:
        if timeout is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
            return
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)
        yield


def valid_tab_record(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(k), str) and row[k] for k in ("endpoint", "lane", "instance", "label"))
            and all(isinstance(row.get(k), (str, type(None))) for k in ("session", "laneId"))
            and isinstance(row.get("lastUsed"), (int, float)) and math.isfinite(row["lastUsed"])
            and isinstance(row.get("createdAt"), (int, float)) and math.isfinite(row["createdAt"])
            and isinstance(row.get("url"), str)
            and isinstance(row.get("checkedAt", 0), (int, float))
            and all(k not in row or isinstance(row[k], str)
                    for k in ("reason", "documentAddress", "observer", "used"))
            and row.get("state") in ("open", "parked", "opening", "loading")
            and "target" in row
            and (isinstance(row["target"], str) and bool(row["target"]) if row["state"] in ("open", "loading")
                 else row["target"] is None)
            and (row["state"] not in ("opening", "loading") or isinstance(row.get("marker"), str)))


def tab_records(*, strict=True):
    try:
        with open(RESERVATIONS) as f:
            rows = json.load(f)
    except FileNotFoundError:
        return {}
    except RecursionError as exc:
        raise ValueError("invalid tab reservation ledger") from exc
    if not isinstance(rows, dict):
        raise ValueError("invalid tab reservation ledger")
    if any(not valid_tab_record(row) for row in rows.values()):
        if strict:
            raise ValueError("invalid tab reservation ledger")
        print("WARN browse tabs: incomplete reservation retained", file=sys.stderr)
    return rows


def advisory_tab_records():
    try:
        rows = tab_records(strict=False)
        return {key: row for key, row in rows.items() if valid_tab_record(row)}
    except (OSError, ValueError):
        print("WARN browse tabs: could not read reservations", file=sys.stderr)
        return {}


def save_tabs(rows):
    # mkstemp gives the ledger mode 0600. Addresses can contain private data.
    fd, tmp = tempfile.mkstemp(dir=BDIR)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rows, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, RESERVATIONS)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def tab_clock():
    return env_secs("FLEET_NOW", time.time())


def browser_instance():
    """The browser WebSocket's /devtools/browser/<id> path changes across restarts."""
    try:
        ws = json.loads(http("/json/version"))["webSocketDebuggerUrl"]
        path = urllib.parse.urlsplit(ws).path
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        path = ""
    if not path.startswith("/devtools/browser/") or not path[len("/devtools/browser/"):]:
        raise RuntimeError("browser instance is unavailable")
    return path


def restorable_url(url):
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlsplit(url)
    return url == "about:blank" or (parsed.scheme in ("https", "http") and bool(parsed.netloc))


def tab_origin(target, *, allow_released=False):
    org = read_record("origin", "chrome", target)
    if (isinstance(org, dict) and org.get("backend") == "chrome" and org.get("targetId") == target
            and org.get("openedBy") in ("cli", "server")
            and (org.get("kept") is False or (allow_released and org.get("kept") is True
                                             and org.get("keptWhy") == "released"))
            and isinstance(org.get("label"), str) and isinstance(org.get("createdAt"), (int, float))):
        return org
    return None


def reservation_origin(row, *, allow_released=False):
    org = tab_origin(row["target"], allow_released=allow_released and row.get("releasedByFleet") is True)
    if org and org["createdAt"] == row["createdAt"] and org["label"] == row["label"]:
        return org
    return None


def record_kept_release(target, previous_origin):
    """Remember Fleet's own no-close release while an existing reservation still proves ownership."""
    try:
        current_origin = tab_origin(target, allow_released=True)
        if not current_origin or current_origin["kept"] is not True:
            return
        rows = tab_records(strict=False)
        instance = browser_instance()
        changed = False
        for row in rows.values():
            if (valid_tab_record(row) and row["target"] == target and row["instance"] == instance
                    and row["label"] == previous_origin["label"] == current_origin["label"]
                    and row["createdAt"] == previous_origin["createdAt"] == current_origin["createdAt"]):
                row["releasedByFleet"] = True
                changed = True
        if changed:
            save_tabs(rows)
    except (OSError, ValueError, RuntimeError):
        # The release is already done. With no matching proof a kept tab remains off limits.
        pass


def tab_lease(target):
    # Unlike read_record, propagate malformed/unreadable files. They may be in use.
    path = os.path.join(art_dir(), "lease-chrome-%s.json" % safe_id(target))
    try:
        with open(path) as f:
            lease = json.load(f)
    except FileNotFoundError:
        return None
    if (not isinstance(lease, dict) or not isinstance(lease.get("label"), str)
            or not isinstance(lease.get("pid"), int)
            or not all(isinstance(lease.get(k), (int, float)) and math.isfinite(lease[k])
                       for k in ("lastUsedAt", "ttlMs"))):
        raise ValueError("invalid tab lease record")
    return lease


def reservation_target(row, live=None):
    if row["target"] or row["state"] != "opening" or not row.get("createSent", True):
        return row["target"]
    if row["endpoint"] != cdp_url():
        raise RuntimeError("unconfirmed reservation is for a different browser endpoint")
    if live is None:
        live = targets()
    if live is None:
        raise RuntimeError("browser targets are unavailable")
    matched = [target for target, tab in live.items() if tab["url"] == row["marker"]]
    if len(matched) > 1:
        raise RuntimeError("previous reopen matched multiple browser targets")
    return matched[0] if matched else None


def released_target(row):
    return dict(lane=row["lane"], target=row["target"], why="reservation released",
                at=now_iso(), releasedReservation=True)


def owns_lane(row, entry):
    identity = entry.get("laneId")
    if row.get("laneId"):
        return row["laneId"] == identity
    # An old reservation can follow only the exact session the new identity
    # continued. A fresh, unrelated launch publishes no legacy session.
    legacy = entry.get("legacyLaneSession") if identity else entry.get("session_id")
    return bool(legacy and row.get("session") == legacy)


def prune_tabs(rows, only, goal_state):
    from fleet_mesh import lane_parking

    # An unreadable roster cannot prove a lane gone.
    with open(os.path.join(STATE, "roster.json")) as f:
        r = json.load(f)
    if not isinstance(r, dict):
        raise ValueError("invalid roster")
    changed = False
    states = {}
    released, reap = [], []
    for key, row in list(rows.items()):
        if not valid_tab_record(row):
            continue
        lane = row["lane"]
        if only is not None and lane != only:
            continue
        entry = r.get(lane, {})
        if not isinstance(entry, dict):
            continue
        try:
            if lane_parking(lane):
                continue
        except ValueError:
            continue  # A malformed lane name must not obstruct other reservations.
        identity = entry.get("laneId")
        owns = owns_lane(row, entry)
        # An unstamped roster row cannot prove ownership changed. A matching
        # legacy session can be upgraded as soon as the roster has an identity.
        unrelated = bool(identity and not owns and (row.get("laneId") or not entry.get("legacyLaneSession")))
        if identity and owns and not row.get("laneId"):
            row["laneId"] = identity
            changed = True
        ended = lane not in r or entry.get("status") in ("done", "archived") or unrelated
        if not ended:
            if lane not in states:
                states[lane] = goal_state(entry)[0] if goal_state else entry.get("goalState")
            ended = states[lane] in ("achieved", "cleared")
        if not ended:
            continue
        try:
            target = reservation_target(row)
        except RuntimeError:
            continue
        if target:
            reap.append(released_target(dict(row, target=target)))
        del rows[key]
        released.append("browse: released tab reservation %s from %s" % (key, lane))
    if released:
        append_reap(reap)
    if released or changed:
        save_tabs(rows)
    return released


def park_tab(row, tab, idle, env):
    """None once cdp-toolkit closed the tab, else why it stays open. Fleet runs nothing in the page: that would count as use."""
    if row.get("used"):
        return row["used"]
    org = tab_origin(row["target"])
    if not org or org["createdAt"] != row["createdAt"] or org["label"] != row["label"]:
        return "tab origin changed or unavailable"
    if tab.get("url") != row["url"]:
        row["used"] = "tab navigated outside its reservation"
        return row["used"]
    lease = tab_lease(row["target"])
    if lease:
        row["lastUsed"] = max(row["lastUsed"], lease["lastUsedAt"] / 1000)
    if lease and not lease_stale(lease):
        return "toolkit lease is still live"
    now = tab_clock()
    if now - row["lastUsed"] < idle:
        return "within idle timeout"
    # Most tabs were used and stay open. Ask again only after another idle period, not on every tick.
    if now - row.get("triedAt", 0) < idle:
        return row.get("reason") or "kept at the last try"
    row["triedAt"] = now
    unsafe = unsafe_close(env, timeout=SWEEP_INSPECT_TIMEOUT)
    if unsafe:
        return unsafe
    done, _, why = close_untouched(env, row["target"], call=private_cdp_json, timeout=SWEEP_CLOSE_TIMEOUT)
    if not done:
        return why
    live = targets()
    return None if live is not None and row["target"] not in live else "browser did not confirm target disappeared"


def sweep_tabs(only=None, quiet=False, *, tick=False, goal_state=None):
    if not os.path.exists(RESERVATIONS):
        return []
    try:
        with tab_lock("operations"):
            rows = tab_records(strict=False)
            if not rows:
                return []
            lines = prune_tabs(rows, only, goal_state)
            active = [(key, row) for key, row in rows.items() if valid_tab_record(row) and row["state"] in ("open", "loading")
                      and row["endpoint"] == cdp_url()]
            if active and only is None:
                # An unavailable browser leaves its reservations intact.
                try:
                    lines.extend(park_idle_tabs(rows, active, tick))
                except (OSError, ValueError, RuntimeError) as e:
                    lines.append("WARN browse tabs: %s" % e)
    except BlockingIOError:
        return []
    except (OSError, ValueError, KeyError) as e:
        lines = ["WARN browse tabs: %s" % e]
    if not quiet:
        for line in lines:
            say(line)
    return lines


def targets_on_instance(instance):
    live = targets()
    if live is None or browser_instance() != instance:
        raise RuntimeError("browser targets are unavailable")
    return live


def target_disappeared(row, instance, live, *, tick=False):
    if row["instance"] != instance or row["target"] in live:
        row.pop("missingOnTickAt", None)
        return row["instance"] != instance
    if tick:
        now = tab_clock()
        previous = row.get("missingOnTickAt")
        if isinstance(previous, (int, float)):
            return now - previous >= MISSING_TICK_GAP
        row["missingOnTickAt"] = now
    return False


def park_idle_tabs(rows, active, tick):
    idle = env_secs("FLEET_BROWSE_IDLE_SECS", 1800)
    if not math.isfinite(idle) or idle < 0:
        raise ValueError("FLEET_BROWSE_IDLE_SECS must be a nonnegative number")
    env = close_env()
    instance = browser_instance()
    live = targets_on_instance(instance)
    lines, deadline = [], time.monotonic() + 5
    for key, row in sorted(active, key=lambda pair: pair[1].get("checkedAt", 0)):
        if time.monotonic() >= deadline:
            break
        row["checkedAt"] = time.time()
        target = row["target"]
        reason = None
        disappeared = target_disappeared(row, instance, live, tick=tick)
        if not disappeared:
            if target not in live:
                reason = "waiting for a second browser listing on a tick at least 60 seconds later"
            elif row["state"] == "loading":
                continue  # Only reopen can reconcile a pending navigation.
            else:
                try:
                    reason = park_tab(row, live[target], idle, env)
                except (OSError, TypeError, ValueError, RuntimeError):
                    # The close result can be lost as the renderer exits. A later scan reconciles it.
                    reason = "browser or lease state could not be verified"
        if reason:
            row["reason"] = reason
        else:
            if disappeared and (row["instance"] == instance or target in live):
                append_reap([released_target(row)])
            row.update(state="parked", target=None)
            for field in ("reason", "triedAt", "missingSince", "missingOnSweepAt", "missingOnTickAt", "releasedByFleet", "navigateSent", "createSent", "marker"):
                row.pop(field, None)
            save_tabs(rows)
            lines.append("browse: parked tab reservation %s for %s" % (key, row["lane"]))
    save_tabs(rows)
    return lines


def reserve_tab(rows, lane, entry, target):
    identity, session = entry.get("laneId"), entry.get("session_id")
    if not any(isinstance(value, str) and value for value in (identity, session)):
        raise ValueError("cannot reserve a tab without the lane identity or session id")
    close_env()  # refuses a browser that Fleet can't park in
    instance = browser_instance()
    tab = (targets() or {}).get(target)
    org = tab_origin(target)
    lease = tab_lease(target)
    if not tab or not restorable_url(tab.get("url")):
        raise ValueError("target is not a restorable, agent-created tab")
    if lease and lease.get("label") != lane and not lease_stale(lease):
        raise ValueError("target is leased by another lane")
    for key, row in rows.items():
        if not valid_tab_record(row):
            if isinstance(row, dict) and row.get("target") == target:
                raise ValueError("target has an incomplete reservation")
            continue
        if row["target"] == target:
            if row["lane"] != lane or not owns_lane(row, entry):
                raise ValueError("target is reserved by another lane")
            if row["instance"] != instance or not reservation_origin(row, allow_released=True):
                raise ValueError("the reserved target's origin could not be verified")
            row.update(lastUsed=tab_clock(), reason=row.get("used") or "within idle timeout")
            save_tabs(rows)
            return key
    if not org:
        raise ValueError("target is not a restorable, agent-created tab")
    if org["label"] != lane and (not lease or lease_stale(lease)):
        raise ValueError("target does not belong to this lane")
    key = uuid.uuid4().hex
    rows[key] = dict(lane=lane, laneId=identity, session=session, endpoint=cdp_url(), instance=instance,
                     target=target, url=tab["url"], label=org["label"], createdAt=org["createdAt"],
                     lastUsed=tab_clock(), state="open", reason="within idle timeout")
    with tab_lock():
        claims = load_json(LEDGER, {})
        if any(other != lane and any(claim.get("backend") == "chrome" and claim.get("target") == target
                                     for claim in records)
               for other, records in claims.items()):
            raise ValueError("target is recorded as claimed by another lane")
        save_tabs(rows)
    return key


def own_tab(lane, target):
    """Refuse (ValueError) unless an agent opened this tab and it is this lane's: reserve_tab's rule. The cdp-toolkit
    record says a server or the CLI opened it and it was not shown to the human; its label is the lane, or the lane
    holds a live lease on it (claim_page with label: the lane), or the lane reserved it. A live lease, a reservation or
    a claim of another lane always refuses. The lease a server takes by itself (CDP_REQUIRE_LEASE) carries no name, only
    pid-N: on a tab that same server opened with this lane's label it is the lane's."""
    org, lease = tab_origin(target), tab_lease(target)
    if lease and lease_stale(lease):
        lease = None
    if lease and lease["label"] != lane:
        own_server = org and org["label"] == lane and lease["label"] == "pid-%s" % org.get("pid")
        if not own_server:
            raise ValueError("it is leased by %s; if that is your own cdp-toolkit, open the tab with new_page and label %s"
                             % (lease["label"], lane) if lease["label"].startswith("pid-") else
                             "it is leased by %s" % lease["label"])
    reserved, entry = False, roster().get(lane)
    entry = entry if isinstance(entry, dict) else {}
    for row in tab_records(strict=False).values():
        if isinstance(row, dict) and row.get("target") == target:
            if row.get("lane") != lane or not owns_lane(row, entry):
                raise ValueError("it is reserved by another lane")
            reserved = valid_tab_record(row) and reservation_origin(row, allow_released=True) is not None
    for other, claims in load_json(LEDGER, {}).items():
        if other != lane and any(c.get("backend") == "chrome" and c.get("target") == target for c in claims):
            raise ValueError("it is recorded as claimed by %s" % other)
    if not org and not reserved:
        raise ValueError("cdp-toolkit has no record that an agent opened it (or it was shown to the human)")
    if not reserved and org["label"] != lane and not lease:
        raise ValueError("its label is %r, not this lane; if you opened it, run cdp-toolkit's claim_page on it with "
                         "label %s and try again" % (org["label"], lane))


def hand_over_tab(token, holder, lane, asked, job):
    """Issue #483: the tab that `holder` opened for a browser job becomes a reservation of `lane`, and its lease is given
    back with the tab left open. Returns the reservation id. asked: {"laneId", "session"} of the lane at request time.
    The reservation is written first, so a kill at any point leaves one owner; running it again finishes the release.
    ValueError or RuntimeError: refused, nothing changed, or the release failed and the text says so."""
    parts = parse_token(token)
    if not parts or parts[0] != "chrome":
        raise ValueError("not a lease token of the default browser")
    target = parts[1]
    with tab_lock("operations"):
        rows = tab_records(strict=False)
        mine = [key for key, row in rows.items() if valid_tab_record(row) and row["target"] == target
                and row.get("job") == job and row["lane"] == lane]
        lease = tab_lease(target)
        if mine and (not lease or lease["label"] != holder):
            return mine[0]
        if not lease or lease.get("nonce") != parts[2] or lease["label"] != holder or lease_stale(lease):
            raise ValueError("%s does not hold this tab with that lease" % holder)
        if not mine:
            entry = roster().get(lane)
            if not isinstance(entry, dict) or entry.get("status") in ("done", "archived") or not owns_lane(asked, entry):
                raise ValueError("the lane that asked is gone, so the tab stays with %s" % holder)
            org, tab = tab_origin(target), (targets() or {}).get(target)
            if not org or org["label"] != holder or not tab or not restorable_url(tab["url"]):
                raise ValueError("not an open web page that %s opened itself" % holder)
            if any(isinstance(row, dict) and row.get("target") == target for row in rows.values()):
                raise ValueError("target already has a reservation")
            key, why = uuid.uuid4().hex, "used by a browser job"
            # `used`: the job worked in this page, so it is never parked by itself. releasedByFleet: the release below.
            rows[key] = dict(lane=lane, laneId=asked.get("laneId"), session=asked.get("session"), endpoint=cdp_url(),
                             instance=browser_instance(), target=target, url=tab["url"], label=org["label"],
                             createdAt=org["createdAt"], lastUsed=tab_clock(), state="open", used=why, reason=why, job=job,
                             releasedByFleet=True)
            with tab_lock():
                claims = load_json(LEDGER, {})
                held = {n for n, rs in claims.items() if any(c.get("target") == target for c in rs)}
                if held - {holder, lane}:
                    raise ValueError("target is recorded as claimed by another lane")
                save_tabs(rows)
                if holder in held:
                    claims[holder] = [c for c in claims[holder] if c.get("target") != target]
                    save_ledger({n: rs for n, rs in claims.items() if rs})
            mine = [key]
        rc, out = run_cdp("release_page", "--lease", token, "--close", "false")
        if rc != 0:
            raise RuntimeError("the tab is reserved for %s, but its lease was not given back: run the command again (%s)"
                               % (lane, out.splitlines()[-1] if out else "rc %d" % rc))
    return mine[0]


def reopen_tab(rows, row):
    if row["endpoint"] != cdp_url():
        raise ValueError("reservation is for a different browser endpoint")
    env = close_env()
    instance = browser_instance()
    live = targets_on_instance(instance)
    if row["target"] and not target_disappeared(row, instance, live):
        if row["target"] not in live:
            row["reason"] = "waiting for a second browser listing on a tick at least 60 seconds later"
            save_tabs(rows)
            raise RuntimeError(row["reason"])
        if row["state"] == "open":
            if not reservation_origin(row, allow_released=True):
                raise RuntimeError("the open reservation's origin could not be verified")
            row.update(lastUsed=tab_clock(), reason=row.get("used") or "within idle timeout")
            save_tabs(rows)
            return row["target"]

    if (row["state"] not in ("opening", "loading") or row["instance"] != instance
            or (row["state"] == "loading" and row["target"] not in live)):
        if row["target"] and (row["instance"] == instance or row["target"] in live):
            append_reap([released_target(row)])
        row.update(state="opening", instance=instance, target=None,
                   marker="about:blank#fleet-" + uuid.uuid4().hex, createSent=False)
        for field in ("used", "triedAt", "missingSince", "missingOnSweepAt", "missingOnTickAt", "releasedByFleet", "navigateSent"):
            row.pop(field, None)
        save_tabs(rows)
    if row["state"] == "opening":
        marker = row["marker"]
        candidates = [target for target, tab in live.items() if tab.get("url") == marker]
        if len(candidates) > 1:
            raise RuntimeError("previous reopen matched multiple browser targets")
        if not candidates:
            if row.get("createSent", True):
                raise RuntimeError("previous reopen is unconfirmed; retry checks for its tab. "
                                   "Once absence is confirmed, run fleet browse tabs reset ID --confirmed-absent")
            def record_dispatch():
                row["createSent"] = True
                save_tabs(rows)

            try:
                opened = private_cdp_json(env, "new_page", timeout=10, before_send=record_dispatch,
                                          label=row["label"], url=marker, focus=False)
            except ToolkitRefused:
                row["createSent"] = False
                save_tabs(rows)
                raise
            target = opened.get("targetId") if isinstance(opened, dict) else None
        else:
            target = candidates[0]
        org = tab_origin(target) if isinstance(target, str) else None
        if not org or org["label"] != row["label"]:
            raise RuntimeError("reopened tab provenance could not be confirmed")
        row.update(state="loading", target=target, createdAt=org["createdAt"])
        save_tabs(rows)

    target = row["target"]
    if not reservation_origin(row):
        raise RuntimeError("reopened tab provenance could not be confirmed")
    live = targets_on_instance(instance)
    if target not in live:
        raise RuntimeError("reopened tab is unavailable")
    if row.get("used"):
        raise RuntimeError(row["used"])
    recovered = row.get("navigateSent") is True and live[target]["url"] == row["url"]
    if not recovered and live[target]["url"] != row["marker"]:
        row.update(used="reopen navigation could not be verified; tab left open",
                   reason="reopen navigation could not be verified; tab left open")
        save_tabs(rows)
        raise RuntimeError(row["reason"])
    current = live[target]["url"]
    if not recovered:
        def record_navigation():
            row["navigateSent"] = True
            save_tabs(rows)

        reply = private_cdp_json(env, "navigate_page", timeout=9, before_send=record_navigation,
                                 target=target, url=row["url"], waitUntil="load", timeoutMs=6000)
        live = targets_on_instance(instance)
        current = live.get(target, {}).get("url")
        # The pin reports the requested address even when Chromium followed a redirect.
        if (not isinstance(reply, dict) or reply.get("url") not in (row["url"], current)
                or not restorable_url(current) or current == row["marker"]):
            raise RuntimeError("reopen navigation could not be verified; tab left open")
    row.update(state="open", lastUsed=tab_clock(), reason="within idle timeout")
    for key in ("marker", "createSent", "navigateSent", "used", "documentAddress", "observer"):
        row.pop(key, None)
    if recovered:
        row.update(used="recovered navigation; use could not be verified",
                   reason="recovered navigation; use could not be verified")
        save_tabs(rows)
        return target
    if current != row["url"]:
        row.update(used="reopen landed at a different address; tab left open",
                   reason="reopen landed at a different address; tab left open")
        save_tabs(rows)
        return target
    save_tabs(rows)
    return target


def reset_reopen(rows, row):
    if row["state"] != "opening" or not row.get("createSent", True):
        raise ValueError("reservation has no unconfirmed creation to reset")
    instance = browser_instance()
    live = targets_on_instance(instance)
    if row["instance"] == instance and reservation_target(row, live):
        raise ValueError("the previous reopen's tab exists; use fleet browse tabs reopen ID")
    # Keep the marker so the next reopen checks for a late arrival before retrying.
    row.update(createSent=False, reason="previous creation cleared after confirming absence")
    save_tabs(rows)


def cmd_tabs(a):
    usage = "usage: fleet browse tabs reserve TARGET | list [--json] | reopen ID | release ID | reset ID --confirmed-absent | sweep"
    if a in ([], ["--help"], ["-h"]):
        say(usage)
        return
    if a == ["sweep"]:
        sweep_tabs()
        return
    reset = len(a) == 3 and a[0] == "reset" and a[2] == "--confirmed-absent"
    if not reset and a not in (["list"], ["list", "--json"]) and (len(a) != 2 or a[0] not in ("reserve", "reopen", "release")):
        die(usage, 2)
    lane = os.environ.get("FLEET_NAME")
    listing = a[0] == "list"
    try:
        with contextlib.nullcontext() if listing else tab_lock("operations"):
            entry = roster().get(lane)
            if not lane or not isinstance(entry, dict) or entry.get("status") in GONE_STATUS or entry.get("browseStopped") is True:
                die("tab reservations require a roster lane in FLEET_NAME with live status")
            rows = tab_records(strict=False)
            if listing:
                owned = {key: row for key, row in rows.items()
                         if valid_tab_record(row) and row["lane"] == lane and owns_lane(row, entry)}
                if a[1:] == ["--json"]:
                    say(json.dumps({key: {k: v for k, v in row.items() if k in ("lane", "target", "label", "state", "lastUsed", "reason")}
                                    for key, row in owned.items()}, sort_keys=True))
                else:
                    for key, row in owned.items():
                        say("%s %s %s %s%s" % (key, row["state"], row["label"], row["target"] or "-",
                                               " (" + row["reason"] + ")" if row.get("reason") else ""))
                return
            if a[0] == "reserve":
                say(reserve_tab(rows, lane, entry, a[1]))
                return
            owned = {key: row for key, row in rows.items()
                     if valid_tab_record(row) and row["lane"] == lane and owns_lane(row, entry)}
            if a[1] not in owned:
                die("no tab reservation owned by this lane with that id")
            if a[0] == "reopen":
                say(reopen_tab(rows, owned[a[1]]))
            elif reset:
                reset_reopen(rows, owned[a[1]])
                say("OK cleared unconfirmed tab creation; saved address retained")
            else:
                row = owned[a[1]]
                target = reservation_target(row)
                if target:
                    append_reap([released_target(dict(row, target=target))])
                del rows[a[1]]
                save_tabs(rows)
                say("OK released tab reservation %s" % a[1])
    except BlockingIOError:
        die("tab reservations are busy; retry the command")
    except (OSError, ValueError, KeyError, RuntimeError) as e:
        die(str(e))


# ------------------------------------------------------------------ locks
def opt(a, flag, default):
    if flag in a:
        i = a.index(flag)
        try:
            v = float(a[i + 1])
        except (IndexError, ValueError):
            die("%s needs a number of seconds" % flag, 2)
        del a[i:i + 2]
        return v
    return default


def env_secs(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


class Lock:
    """mkdir lock with an owner file and a TTL. A lock older than its TTL is taken over by renaming it aside first
    (rename is atomic, so of two waiters only one moves the stale lock and only one mkdir can win after it)."""

    def __init__(self, name, ttl):
        self.path = os.path.join(BDIR, name + ".lock")
        self.ttl = ttl
        self.me = "%s pid %d on %s" % (os.environ.get("FLEET_NAME") or "?", os.getpid(), socket.gethostname())

    def _place(self):
        """Build the lock dir with its owner file aside, then rename it into place: a reader never sees a lock
        without an owner, and rename onto a lock that holds an owner file fails, so only one taker wins."""
        tmp = "%s.new.%d.%d" % (self.path, os.getpid(), int(time.time() * 1e6))
        os.mkdir(tmp)
        with open(os.path.join(tmp, "owner"), "w") as f:
            f.write("%s\n%f\n" % (self.me, time.time()))
        try:
            os.rename(tmp, self.path)
            return True
        except OSError:
            subprocess.run(["rm", "-rf", tmp], check=False)
            return False

    def try_take(self):
        os.makedirs(BDIR, exist_ok=True)
        if not os.path.isdir(self.path) and self._place():
            return True
        if not self.stale():
            return False
        aside = "%s.stale.%d.%d" % (self.path, os.getpid(), int(time.time() * 1e6))
        try:
            os.rename(self.path, aside)
        except OSError:
            return False  # another waiter moved it first
        subprocess.run(["rm", "-rf", aside], check=False)
        return self._place()

    def stale(self):
        try:
            with open(os.path.join(self.path, "owner")) as f:
                at = float(f.read().split("\n")[1])
        except (OSError, ValueError, IndexError):
            try:
                at = os.stat(self.path).st_mtime
            except OSError:
                return False
        return time.time() - at > self.ttl

    def holder(self):
        try:
            with open(os.path.join(self.path, "owner")) as f:
                return f.readline().strip()
        except OSError:
            return "?"

    def release(self):
        subprocess.run(["rm", "-rf", self.path], check=False)


def wait_port(secs):
    end = time.time() + secs
    while time.time() < end:
        if port_up():
            return True
        time.sleep(0.25)
    return port_up()


def cmd_relaunch(a):
    ttl = opt(a, "--ttl", env_secs("FLEET_BROWSE_LOCK_TTL", 120))
    wait = opt(a, "--wait", env_secs("FLEET_BROWSE_WAIT", 60))
    if port_up():
        say("OK port up at %s; nothing to relaunch" % cdp_url())
        return
    cmd = os.environ.get("FLEET_BROWSER_RELAUNCH")
    lock = Lock("relaunch", ttl)
    end = time.time() + wait
    while True:
        if lock.try_take():
            try:
                if port_up():  # the lane before us relaunched and let go just now: no second relaunch
                    say("OK port up at %s; another lane relaunched it" % cdp_url())
                    return
                if not cmd:
                    die("the debug port at %s is down and FLEET_BROWSER_RELAUNCH is not set" % cdp_url())
                say("relaunching the browser (this lane holds the relaunch lock)")
                subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.DEVNULL, start_new_session=True)
                if wait_port(max(1.0, end - time.time())):
                    say("OK relaunched; port up at %s" % cdp_url())
                    return
                die("relaunched, but the port at %s did not come up within %gs" % (cdp_url(), wait))
            finally:
                lock.release()
        who = lock.holder()
        say("waiting: %s is relaunching the browser" % who)
        while time.time() < end and os.path.isdir(lock.path) and not lock.stale():
            if port_up():
                say("OK port up at %s after %s's relaunch" % (cdp_url(), who))
                return
            time.sleep(0.25)
        if port_up():
            say("OK port up at %s after %s's relaunch" % (cdp_url(), who))
            return
        if time.time() >= end:
            die("the port at %s is still down after %gs (relaunch lock: %s)" % (cdp_url(), wait, lock.holder()))
        # the lock went away (or went stale) with the port still down: try for it ourselves


FG_USAGE = "usage: fleet browse fg [--wait S] [--ttl S] -- CMD [ARGS...]"


def cmd_fg(a):
    ttl = opt(a, "--ttl", env_secs("FLEET_BROWSE_LOCK_TTL", 120))
    wait = opt(a, "--wait", env_secs("FLEET_BROWSE_WAIT", 60))
    if a[:1] and a[0] in ("-h", "--help"):  # #112: --help used to run as the job's command (FileNotFoundError)
        print(FG_USAGE)
        print("  run CMD as the one foreground browser job; the front tab from before it is activated again after")
        return 0
    if "--" in a:
        a = a[a.index("--") + 1:]
    if not a:
        die(FG_USAGE, 2)
    lock = Lock("fg", ttl)
    end = time.time() + wait
    while not lock.try_take():
        if time.time() >= end:
            die("another foreground job holds the browser (%s) after %gs" % (lock.holder(), wait))
        time.sleep(0.2)
    try:
        front = front_tab(pages() or [])
        try:
            rc = subprocess.run(a).returncode
        except OSError as e:  # #112: a command that is not there (or not runnable) is a FAIL line, not a traceback
            print("FAIL cannot run %s: %s" % (a[0], e.strerror or e), file=sys.stderr)
            rc = 127 if isinstance(e, FileNotFoundError) else 126
        if front:
            try:
                http("/json/activate/" + front)
                say("OK foreground job done (rc %d); front tab %s restored" % (rc, front))
            except Exception as e:
                say("WARN foreground job done (rc %d); could not restore front tab %s: %s" % (rc, front, e))
        else:
            say("OK foreground job done (rc %d); no front tab to restore" % rc)
    finally:
        lock.release()
    sys.exit(rc)


def cmd_wake_tab(a):
    import fleet_cdp_wake  # it imports this module; bound late
    sys.exit(fleet_cdp_wake.main(a))


def cmd_port(a):
    if port_up():
        say("OK port up at %s" % cdp_url())
        return
    say("DOWN port at %s does not answer (fleet browse relaunch)" % cdp_url())
    sys.exit(1)


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0 if argv else 2
    cmds = {"claim": cmd_claim, "release": cmd_release, "leases": cmd_leases, "sweep": cmd_sweep,
            "reap": cmd_reap, "relaunch": cmd_relaunch, "fg": cmd_fg, "topics": cmd_topics,
            "port": cmd_port, "tabs": cmd_tabs, "wake-tab": cmd_wake_tab}
    f = cmds.get(argv[0])
    if not f:
        die("unknown verb %s (claim|release|leases|sweep|reap|relaunch|fg|wake-tab|topics|port|tabs)" % argv[0], 2)
    f(list(argv[1:]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
