#!/usr/bin/env python3
"""fleet relay: the relay agent that carries NAME@FLEET messages between fleets over an outbound-only relay (#93).

  fleet relay init --name FLEET --endpoint URL      (once per fleet: key, token, relay.json; prints pub and token_sha256)
  fleet relay start [--wait 25] [--bound 30d] [--parent LANE]
  fleet relay ls | status | stop
  fleet relay admit --admin-token-file PATH [--name FLEET --pub B64 --token-sha256 HEX|--token-file PATH]
                                                     (relay operator, once per fleet)
  fleet relay revoke FLEET --admin-token-file PATH

Python 3.9+ stdlib only. The relay (lib/fleet_relay_server.py) runs on some host both fleets reach over HTTPS; neither
fleet opens a listening socket. The local half (relay.json, the outbox, sealing, receive, dedup, order, RELAY-ACK
lines) lives in lib/fleet_relay.py; this file is the transport: an HTTP client for the relay's wire protocol and the
detached loop that calls fleet_relay.pump_once(cfg, client) until stopped.

`start` checks relay.json and the token file, then launches `_run` detached under the side-run supervisor (`fleet side
run --host relay --model <self fleet>`), so it outlives the pane that started it and shows in `fleet side ls`. One agent
per fleet ($FLEET_STATE/relay/agent/lock). Each pump pushes the outbox from its saved byte offset (saved after each
accepted send), long-polls GET /v1/recv (up to --wait seconds), hands each message to receive() and saves the recv
cursor only after receive() returned, so a stop or crash at any point resumes without loss; a resend is a relay `dup`
and a redelivery is dropped by relay/seen.

A network failure is one failed pump: the agent backs off (1 s doubling to 30 s) and retries; status `stalled (N)` after
3 in a row. A 401 from the relay (token revoked or wrong) stops the agent with status `auth refused`: the token is read
once at start. The token is never in argv, env, the log, status or `fleet side ls`; the log shows scheme://host only.
"""
import argparse
import base64
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402

STALL_AFTER = 3
BACKOFF_MAX = 30.0
DEFAULT_WAIT = 25
HTTP_SLACK = 10  # seconds of read timeout on top of a held recv


class AgentError(Exception):
    pass


class Unreachable(Exception):
    """A network failure talking to the relay; the message never holds the URL or a header."""


class Stop(BaseException):  # not an Exception, so no handler inside pump_once can swallow a stop
    def __init__(self, code=0):
        super().__init__(code)
        self.code = code


def _core():
    import fleet_relay
    return fleet_relay


def _version():
    try:
        with open(os.path.join(os.path.dirname(HERE), "VERSION")) as f:
            return f.read().strip() or "0"
    except OSError:
        return "0"


def agent_dir():
    return os.path.join(mesh.state_dir(), "relay", "agent")


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_atomic(path, text, mode=0o600):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def read_secret_file(path, what="token"):
    """One line from a regular file owned by this user, mode exactly 600 (the fleet feed rule)."""
    p = os.path.abspath(os.path.expanduser(path))
    try:
        st = os.stat(p)
    except OSError as e:
        raise AgentError("cannot read %s file %s: %s" % (what, p, e.strerror or e))
    if not stat.S_ISREG(st.st_mode):
        raise AgentError("%s file %s is not a regular file" % (what, p))
    if st.st_uid != os.getuid():
        raise AgentError("%s file %s is not owned by you" % (what, p))
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise AgentError("%s file %s is mode %o, refused: run chmod 600 on it" % (what, p, stat.S_IMODE(st.st_mode)))
    with open(p) as f:
        v = f.read().strip()
    if not v or any(c.isspace() for c in v):
        raise AgentError("%s file %s must hold one value on one line" % (what, p))
    return v


# ---------------------------------------------------------------- HTTP client

def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_endpoint(url):
    """https://host[:port][/base], or http:// on loopback only (tests, a local relay). No credentials, query or
    fragment in the URL: the token comes from its file."""
    u = urllib.parse.urlsplit(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise AgentError("bad relay endpoint (want https://host[:port][/path])")
    if u.username or u.password or u.query or u.fragment:
        raise AgentError("relay endpoint must not carry credentials, a query or a fragment")
    if u.scheme == "http" and not _is_loopback(u.hostname):
        raise AgentError("relay endpoint must be https:// (plain http only on loopback)")
    return url.rstrip("/")


def safe_url(url):
    u = urllib.parse.urlsplit(url or "")
    host = u.hostname or ""
    if ":" in host:
        host = "[%s]" % host
    if u.port:
        host += ":%d" % u.port
    return "%s://%s%s" % (u.scheme, host, u.path)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # a redirect would carry the bearer to another host
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class HttpRelayClient:
    """send/recv/ack/roster for relay wire protocol v1. A non-200 raises fleet_relay.RelayHTTPError(status); a
    network failure raises Unreachable. The token lives in this object only."""

    def __init__(self, endpoint, token, timeout=15.0, http_error=None):
        self.base = check_endpoint(endpoint)
        self._token = token
        self.timeout = timeout
        self._http_error = http_error

    def __repr__(self):
        return "HttpRelayClient(%s)" % safe_url(self.base)

    def _err(self, status):
        cls = self._http_error or _core().RelayHTTPError
        return cls(status)

    def _call(self, method, path, body=None, timeout=None, token=None):
        data = None
        headers = {"Authorization": "Bearer " + (token or self._token), "Accept": "application/json",
                   "User-Agent": "tafk-relay/" + _version()}  # some edges refuse urllib's default agent
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raise self._err(e.code) from None
        except (socket.timeout, TimeoutError):
            raise Unreachable("timed out") from None
        except urllib.error.URLError as e:
            reason = e.reason
            raise Unreachable("unreachable (%s)" % (getattr(reason, "strerror", None) or type(reason).__name__)) \
                from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise Unreachable("read failed (%s)" % type(e).__name__) from None
        if status != 200:
            raise self._err(status)
        try:
            out = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise Unreachable("relay answered non-JSON") from None
        if not isinstance(out, dict):
            raise Unreachable("relay answered non-object JSON")
        return out

    def send(self, body):
        return self._call("POST", "/v1/send", body)

    def recv(self, after, wait):
        q = {"wait": str(int(max(0, wait)))}
        if after:
            q["after"] = after
        out = self._call("GET", "/v1/recv?" + urllib.parse.urlencode(q), timeout=self.timeout + max(0, wait))
        if not isinstance(out.get("messages"), list) or not isinstance(out.get("cursor"), str):
            raise Unreachable("relay recv answer has no messages/cursor")
        return out

    def ack(self, cursor):
        return self._call("POST", "/v1/ack", {"cursor": cursor})

    def roster(self):
        return self._call("GET", "/v1/roster")

    def admin_admit(self, admin_token, name, pub, token_sha256):
        return self._call("POST", "/v1/admin/fleets", {"name": name, "pub": pub, "token_sha256": token_sha256},
                          token=admin_token)

    def admin_revoke(self, admin_token, name):
        return self._call("DELETE", "/v1/admin/fleets/" + urllib.parse.quote(name, safe=""), token=admin_token)


# ---------------------------------------------------------------- the loop

class _held:
    """Hold stop signals while one pump's local writes and saved positions happen, so a stop never splits them."""
    SIGS = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}

    def __enter__(self):
        self.old = signal.pthread_sigmask(signal.SIG_BLOCK, self.SIGS)

    def __exit__(self, *a):
        signal.pthread_sigmask(signal.SIG_SETMASK, self.old)


class _StoppableRecv:
    """The client pump_once sees: every call runs with stop signals held (the caller holds them for the whole
    pump), except the long-poll recv itself, where a stop may land; nothing was written for that recv yet, so the
    next start resumes from the saved cursor."""

    def __init__(self, client):
        self.client = client

    def send(self, body):
        return self.client.send(body)

    def ack(self, cursor):
        return self.client.ack(cursor)

    def recv(self, after, wait):
        old = signal.pthread_sigmask(signal.SIG_UNBLOCK, _held.SIGS)
        try:
            return self.client.recv(after, wait)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


class Agent:
    def __init__(self, d, cfg, client, wait=DEFAULT_WAIT, sleep=time.sleep):
        self.d, self.cfg, self.wait, self.sleep = d, cfg, wait, sleep
        self.client = _StoppableRecv(client)
        self.status = None
        self.fails = 0

    def say(self, msg):
        print("%s relay %s" % (_now_iso(), msg), flush=True)

    def set_status(self, s):
        if s != self.status:
            self.status = s
            _write_atomic(os.path.join(self.d, "status"), s + "\n")
            self.say("status: %s" % s)

    def pump(self, wait):
        core = _core()
        with _held():
            stats = core.pump_once(self.cfg, self.client, wait=wait)
        rerr = (stats or {}).get("recv_error")
        if rerr is not None:  # pump_once swallows a recv refusal (nothing was written); the agent still acts on it
            raise core.RelayHTTPError(rerr)
        return stats

    def run(self):
        core = _core()
        backoff = 1.0
        while True:
            try:
                self.pump(self.wait)
            except Unreachable as e:
                self.fails += 1
                self.set_status("stalled (%d: %s)" % (self.fails, e) if self.fails >= STALL_AFTER else "ok")
                if self.fails < STALL_AFTER:
                    self.say("pump failed: %s" % e)
                self.sleep(backoff)
                backoff = min(BACKOFF_MAX, backoff * 2)
                continue
            except core.RelayHTTPError as e:
                code = getattr(e, "status", None)
                if code == 401:
                    self.set_status("auth refused")
                    raise Stop(3)
                self.fails += 1
                self.set_status("stalled (%d: relay HTTP %s)" % (self.fails, code))
                self.sleep(backoff)
                backoff = min(BACKOFF_MAX, backoff * 2)
                continue
            self.fails = 0
            backoff = 1.0
            self.set_status("ok")


def _on_signal(signum, _frame):
    raise Stop(0)


def run_main(argv):
    ap = argparse.ArgumentParser(prog="fleet_relay_agent.py _run")
    ap.add_argument("--wait", type=int, default=DEFAULT_WAIT)
    a = ap.parse_args(argv)
    d = agent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    lockf = open(os.path.join(d, "lock"), "a")
    try:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("FAIL the relay agent is already running", flush=True)
        return 1
    core = _core()
    try:
        cfg = core.load_config()
        token = core.relay_token(cfg)
        client = HttpRelayClient(cfg["relay"]["endpoint"], token)
    except (core.RelayError, AgentError) as e:
        print("FAIL %s" % e, flush=True)
        return 2
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, _on_signal)
    agent = Agent(d, cfg, client, wait=a.wait)
    code = 0
    try:
        agent.say("started: fleet %s via %s" % (cfg["self"]["name"], safe_url(client.base)))
        agent.run()
    except Stop as e:
        code = e.code
    except Exception as e:  # a crash is one scrubbed line, never a traceback that could hold a header
        code = 1
        agent.say("crashed: %s" % type(e).__name__)
    finally:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        try:
            if agent.status != "auth refused":
                agent.set_status("stopped")
        except OSError:
            pass
        agent.say("stopped")
    return code


# ---------------------------------------------------------------- CLI

def _side():
    import fleet_side
    return fleet_side


def _lock_busy(d):
    p = os.path.join(d, "lock")
    if not os.path.exists(p):
        return False
    with open(p, "a") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return False


def _row(d):
    s = _read_json(os.path.join(d, "side.json"), {}) or {}
    if not s.get("id"):
        return None
    r = _side().get(s["id"])
    if r is None or (s.get("nonce") and r.get("nonce") != s.get("nonce")):
        return None
    return r


def _alive(r):
    return bool(r) and r.get("status") == "running" and _side().pid_alive(r.get("pid"))


def _status_of(d):
    try:
        with open(os.path.join(d, "status")) as f:
            return f.read().strip() or "-"
    except OSError:
        return "-"


def _load():
    core = _core()
    try:
        cfg = core.load_config()
        core.relay_token(cfg)  # refuse a bad token file now; the agent reads it again itself
        check_endpoint(cfg["relay"]["endpoint"])
    except core.RelayError as e:
        raise AgentError(str(e))
    return cfg


def cmd_start(argv):
    ap = argparse.ArgumentParser(prog="fleet relay start")
    ap.add_argument("--wait", type=int, default=DEFAULT_WAIT, help="long-poll seconds per recv (relay caps at 25)")
    ap.add_argument("--bound", default="30d")
    ap.add_argument("--parent")
    a = ap.parse_args(argv)
    if not 0 <= a.wait <= 25:
        raise AgentError("--wait must be 0..25")
    cfg = _load()
    d = agent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    if _lock_busy(d) or _alive(_row(d)):
        raise AgentError("the relay agent is already running (fleet relay stop)")
    try:
        os.unlink(os.path.join(d, "status"))
    except OSError:
        pass
    cmd = [sys.executable, os.path.abspath(__file__), "_run", "--wait", str(a.wait)]
    side_cmd = [sys.executable, os.path.join(HERE, "fleet_side.py"), "run", "--host", "relay",
                "--model", cfg["self"]["name"], "--bound", a.bound, "--log", os.path.join(d, "log")]
    if a.parent:
        side_cmd += ["--parent", a.parent]
    r = subprocess.run(side_cmd + ["--"] + cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise AgentError((r.stderr.strip() or r.stdout.strip() or "fleet side run failed").replace("FAIL ", "", 1))
    parts = r.stdout.split()
    sid = parts[0] if parts else "?"
    kv = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    row = _side().get(sid) or {}
    _write_atomic(os.path.join(d, "side.json"), json.dumps({"id": sid, "nonce": row.get("nonce")}) + "\n")
    print("OK relay agent %s %s pid=%s via %s" % (cfg["self"]["name"], sid, kv.get("pid", "?"),
                                                  safe_url(cfg["relay"]["endpoint"])))
    print("log=%s" % os.path.join(d, "log"))


def cmd_ls(argv):
    argparse.ArgumentParser(prog="fleet relay ls").parse_args(argv)
    d = agent_dir()
    r = _row(d)
    if r is None and not os.path.exists(os.path.join(d, "side.json")):
        print("no relay agent")
        return
    print("%-8s %-5s %s" % ((r or {}).get("id") or "-", "alive" if _alive(r) else "dead", _status_of(d)))


def cmd_status(argv):
    argparse.ArgumentParser(prog="fleet relay status").parse_args(argv)
    d = agent_dir()
    r = _row(d)
    core = _core()
    try:
        cfg = core.load_config()
        where = "fleet %s via %s, peers: %s" % (cfg["self"]["name"], safe_url(cfg["relay"]["endpoint"]),
                                                ", ".join(sorted(cfg.get("peers") or {})) or "none")
    except core.RelayError as e:
        where = "relay.json: %s" % e
    print("relay agent: %s, status %s" % ("alive" if _alive(r) else "dead", _status_of(d)))
    print("side run %s pid=%s" % ((r or {}).get("id") or "-", (r or {}).get("pid") or "-"))
    print(where)
    print("log %s" % os.path.join(d, "log"))


def cmd_stop(argv):
    argparse.ArgumentParser(prog="fleet relay stop").parse_args(argv)
    d = agent_dir()
    r = _row(d)
    if not _alive(r):
        print("OK the relay agent is not running")
        return
    try:
        os.killpg(int(r["pid"]), signal.SIGTERM)  # the child leads its own session (fleet side run)
    except OSError:
        os.kill(int(r["pid"]), signal.SIGTERM)
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if (_side().get(r["id"]) or {}).get("endedAt"):
            break
        time.sleep(0.1)
    print("OK stopped the relay agent (%s)" % r["id"])


def _admin_client(cfg, endpoint):
    return HttpRelayClient(endpoint or cfg["relay"]["endpoint"], "-")


def self_pub(cfg):
    """This fleet's X25519 public key (base64), for the relay's admin roster."""
    core = _core()
    return core.public_key(core.relay_key(cfg))


def _new_secret_file(path, value):
    """Create PATH (0600, refusing to overwrite) holding one line; the value never reaches stdout."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")


def cmd_init(argv):
    """Set this fleet up for the relay: key and token files (0600) under $FLEET_STATE/relay/secrets/ and a relay.json
    with no peers yet. Refuses to touch an existing relay.json. Prints the public key and the token's SHA-256, the two
    values the relay admin and the peer fleets need; never the private key or the token."""
    import hashlib
    import secrets as _secrets
    core = _core()
    ap = argparse.ArgumentParser(prog="fleet relay init")
    ap.add_argument("--name", required=True, help="this fleet's name ([a-z0-9][a-z0-9-]{0,31})")
    ap.add_argument("--endpoint", required=True, help="relay URL (https; http only on loopback)")
    a = ap.parse_args(argv)
    if not core.FLEET_NAME.match(a.name):
        raise AgentError("bad fleet name %r: [a-z0-9][a-z0-9-]{0,31}" % a.name)
    check_endpoint(a.endpoint)
    cfg_path = core.config_path()
    if os.path.exists(cfg_path):
        raise AgentError("%s already exists; edit it by hand (or move it away first)" % cfg_path)
    sd = core.relay_dir("secrets")
    os.makedirs(sd, mode=0o700, exist_ok=True)
    os.chmod(sd, 0o700)
    key_file, token_file = os.path.join(sd, "key"), os.path.join(sd, "token")
    for f in (key_file, token_file):
        if os.path.exists(f):
            raise AgentError("%s already exists; refusing to replace a key or token" % f)
    priv, pub = core.keygen()
    token = _secrets.token_urlsafe(32)
    _new_secret_file(key_file, priv)
    _new_secret_file(token_file, token)
    cfg = {"self": {"name": a.name, "key_file": key_file},
           "relay": {"kind": "http", "endpoint": a.endpoint, "token_file": token_file}, "peers": {}}
    _write_atomic(cfg_path, json.dumps(cfg, indent=2) + "\n")
    print("OK relay.json written: %s" % cfg_path)
    print("name=%s" % a.name)
    print("pub=%s" % pub)
    print("token_sha256=%s" % hashlib.sha256(token.encode()).hexdigest())
    print("next: the relay admin runs `fleet relay admit --name %s --pub <pub> --token-sha256 <sha>` (or you do, "
          "holding the admin token file); add each peer under \"peers\" in relay.json; then `fleet relay start`"
          % a.name)
    return 0


def cmd_admit(argv):
    ap = argparse.ArgumentParser(prog="fleet relay admit")
    ap.add_argument("--admin-token-file", required=True)
    ap.add_argument("--name", help="fleet to admit (default: this fleet)")
    ap.add_argument("--pub", help="its X25519 public key, base64 (default: this fleet's, from its key_file)")
    ap.add_argument("--token-file", help="its relay token file (default: this fleet's); only its SHA-256 is sent")
    ap.add_argument("--token-sha256", help="the SHA-256 (hex) of its token, as `fleet relay init` printed it")
    ap.add_argument("--endpoint", help="relay URL (default: relay.json's)")
    a = ap.parse_args(argv)
    core = _core()
    try:
        cfg = core.load_config()
    except core.RelayError as e:
        if not (a.endpoint and a.name and a.pub and (a.token_file or a.token_sha256)):
            raise AgentError(str(e))
        cfg = {"relay": {"endpoint": a.endpoint}, "self": {}}
    admin = read_secret_file(a.admin_token_file, "admin token")
    name = a.name or cfg["self"].get("name")
    if a.pub:
        pub = a.pub
    elif not a.name or a.name == cfg["self"].get("name"):
        pub = self_pub(cfg)
    else:
        raise AgentError("--pub is required to admit another fleet")
    if a.token_sha256:
        digest = a.token_sha256.strip().lower()
        if not re.match(r"^[0-9a-f]{64}$", digest):
            raise AgentError("--token-sha256 must be 64 hex digits")
    elif a.token_file:
        digest = hashlib.sha256(read_secret_file(a.token_file, "token").encode()).hexdigest()
    elif not a.name or a.name == cfg["self"].get("name"):
        digest = hashlib.sha256(core.relay_token(cfg).encode()).hexdigest()
    else:
        raise AgentError("--token-sha256 (or --token-file) is required to admit another fleet")
    try:
        if len(base64.b64decode(pub, validate=True)) != 32:
            raise ValueError
    except ValueError:
        raise AgentError("--pub must be base64 of 32 bytes")
    try:
        _admin_client(cfg, a.endpoint).admin_admit(admin, name, pub, digest)
    except core.RelayHTTPError as e:
        raise AgentError("relay refused the admit (HTTP %s)" % getattr(e, "status", "?"))
    except Unreachable as e:
        raise AgentError("relay %s" % e)
    print("OK admitted %s on %s" % (name, safe_url(a.endpoint or cfg["relay"]["endpoint"])))


def cmd_revoke(argv):
    ap = argparse.ArgumentParser(prog="fleet relay revoke")
    ap.add_argument("name")
    ap.add_argument("--admin-token-file", required=True)
    ap.add_argument("--endpoint")
    a = ap.parse_args(argv)
    core = _core()
    cfg = {"relay": {"endpoint": a.endpoint}} if a.endpoint else core.load_config()
    admin = read_secret_file(a.admin_token_file, "admin token")
    try:
        _admin_client(cfg, a.endpoint).admin_revoke(admin, a.name)
    except core.RelayHTTPError as e:
        raise AgentError("relay refused the revoke (HTTP %s)" % getattr(e, "status", "?"))
    except Unreachable as e:
        raise AgentError("relay %s" % e)
    print("OK revoked %s" % a.name)


COMMANDS = {"init": cmd_init, "start": cmd_start, "ls": cmd_ls, "stop": cmd_stop, "status": cmd_status,
            "admit": cmd_admit, "revoke": cmd_revoke}
USAGE = ("usage: fleet relay init --name N --endpoint URL | start [--wait S] [--bound 30d] | ls | status | stop | "
         "admit --admin-token-file F [--name N --pub B64 --token-sha256 HEX|--token-file F] | "
         "revoke NAME --admin-token-file F | pub | check\n")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_run"]:
        return run_main(argv[1:])
    if not argv or argv[0] not in COMMANDS:
        core_main = getattr(_core(), "main", None) if argv else None
        if core_main is not None:  # fleet_relay's own subcommands (keys, config), if it has any
            return core_main(argv)
        sys.stderr.write(USAGE)
        return 2
    core = _core()
    try:
        COMMANDS[argv[0]](argv[1:])
    except (AgentError, core.RelayError) as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
