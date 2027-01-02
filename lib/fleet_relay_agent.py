#!/usr/bin/env python3
"""fleet relay: the relay agent that carries NAME@FLEET messages between fleets over an outbound-only relay (#93).

  every command below takes --relay LABEL          (a second, third ... relay: own endpoint, key, token, peers, agent;
                                                     `default` is the first one; without it, start, stop, restart, tick,
                                                     ls, status, check and type cover every relay; #888)
  fleet relay join --name FLEET --endpoint URL [--peer FLEET=PUB[:LANES]]... [--admin-token-file F] [--cloudflare]
                   [--no-tools] [--start]           (one command: tools, init, peers, admit or request, check, start)
  fleet relay init --name FLEET --endpoint URL      (once per fleet: key, token, relay.json; prints pub and token_sha256)
  fleet relay start [--wait 25] [--bound 12h] [--parent LANE]
  fleet relay ls | status | stop
  fleet relay messages [--json] [--limit N] [--since DUR]
                                                     (recent messages in and out, newest first: time, in/out, peer,
                                                     lanes, status, one line; every relay unless --relay; #954)
  fleet relay restart [--dry-run] [--wait S]       (stop the running agent, wait for it to exit, start it again with
                                                     the same bound and parent; ROUTE or the human; #519)
  fleet relay tick                                  (what `fleet tick` runs: restart a dead agent, backed off; #339;
                                                     and one still running the code from before a kit update; #381)
  fleet relay admit --admin-token-file PATH [--name FLEET --pub B64 --token-sha256 HEX|--token-file PATH]
                                                     (relay operator, once per fleet)
  fleet relay revoke FLEET --admin-token-file PATH
  fleet relay peer FLEET [--files on|off] [--type personal|company]
                                                     (show a peer, or accept/refuse its file transfers, or record whether
                                                     it is a personal or company fleet; no relay call)
  fleet relay peer FLEET --allow LANE,LANE | --disallow LANE,LANE | --allow-default
                                                     (add lanes to or drop lanes from the local lanes a peer may reach, or
                                                     go back to the default list; checked, atomic, ROUTE or the human; #519)
  fleet relay peer FLEET --remove                   (take a peer away: key, lanes, account claims, what is queued for
                                                     it; received files and history stay; ROUTE or the human)
  fleet relay type [personal|company]               (show or record whether this fleet is personal or company; unset
                                                     counts as company; #577)

Python 3.9+ stdlib only. The relay (lib/fleet_relay_server.py) runs on some host both fleets reach over HTTPS; neither
fleet opens a listening socket. The local half (relay.json, the outbox, sealing, receive, dedup, order, RELAY-ACK
lines) lives in lib/fleet_relay.py; this file is the transport: an HTTP client for the relay's wire protocol and the
detached loop that calls fleet_relay.pump_once(cfg, client) until stopped.

`start` checks relay.json and the token file, then launches `_run` detached under the side-run supervisor (`fleet side
run --host relay --model <self fleet>`), so it outlives the pane that started it and shows in `fleet side ls`. One agent
per relay ($FLEET_STATE/relay/agent/lock, or relays/LABEL/relay/agent/lock for a further relay). Each pump pushes the outbox from its saved byte offset (saved after each
accepted send), long-polls GET /v1/recv (up to --wait seconds), hands each message to receive() and saves the recv
cursor only after receive() returned, so a stop or crash at any point resumes without loss; a resend is a relay `dup`
and a redelivery is dropped by relay/seen.

A network failure is one failed pump: the agent backs off (1 s doubling to 30 s) and retries; status `stalled (N)` after
3 in a row. A 401 from the relay (token revoked or wrong) stops the agent with status `auth refused`: the token is read
once at start. The token is never in argv, env, the log, status or `fleet side ls`; the log shows scheme://host only.

relay.json is reread when its mtime, size or inode changes: before each pump and again when a long poll returns, so
peers (files, allow, pub, a new peer) take effect without a restart and the log says `relay.json reloaded`. A file that
no longer loads keeps the last good config (one log line). self and relay settings keep their start values (#589),
except self.type (#577).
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
import ssl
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
from fleet_kit_code import kit_fingerprint  # noqa: E402

STALL_AFTER = 3
BACKOFF_MAX = 30.0
BACKOFF_START = float(os.environ["FLEET_RELAY_AGENT_BACKOFF_START"]) \
    if os.environ.get("FLEET_RELAY_AGENT_BACKOFF_START") else 1.0  # first retry wait, doubling to BACKOFF_MAX; tests shorten it: FLEET_RELAY_AGENT_BACKOFF_START (issue #611)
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


VERSION = _version()  # read once: a process that outlives a kit update keeps naming the version it loaded (#381)


def agent_dir():
    return _core().relay_dir("agent")


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_atomic(path, text, mode=0o600):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    os.fchmod(fd, mode)  # a stale temp file from a crash keeps its own mode through O_CREAT (#519)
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


def _default_relay_opener():
    # Apple's LibreSSL default trust loader ignores SSL_CERT_FILE and SSL_CERT_DIR.
    # Pass the paths explicitly so the requested trust store gets the normal verification policy.
    if (sys.platform != "darwin" or not ssl.OPENSSL_VERSION.startswith("LibreSSL ")
            or not {"SSL_CERT_FILE", "SSL_CERT_DIR"}.intersection(os.environ)):
        return _OPENER
    paths = ssl.get_default_verify_paths()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.verify_flags = ssl.create_default_context().verify_flags
    # OpenSSL's default-path loader ignores missing or unreadable sources and
    # still uses the other source. Never replace a failed override with system roots.
    # get_default_verify_paths() treats a directory list as a single path.
    # OpenSSL treats SSL_CERT_DIR as a list on Unix.
    directories = os.environ.get("SSL_CERT_DIR", paths.openssl_capath).split(os.pathsep)
    for name, path in [("cafile", paths.cafile)] + [("capath", directory) for directory in directories]:
        if path:
            try:
                ctx.load_verify_locations(**{name: path})
            except OSError:
                pass
    return urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ctx))


def trust_ca_context(path):
    """The one dedicated TLS context for relay.trust_ca_file (#356): it trusts only that one CA and clears
    VERIFY_X509_STRICT (Python 3.13+ sets it, and OpenSSL then refuses a slightly malformed root such as a
    TLS-intercepting proxy's). Hostname, expiry and chain checks stay on; verification is never off. A file holding
    anything but exactly one certificate is refused, so a bundle can never relax the check for many CAs."""
    try:
        with open(path) as f:
            pem = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise AgentError("trust_ca_file %s is unreadable (%s)" % (path, type(e).__name__))
    n = pem.count("-----BEGIN CERTIFICATE-----")
    if n != 1:
        raise AgentError("trust_ca_file %s must hold exactly one PEM certificate (found %d)" % (path, n))
    try:
        ctx = ssl.create_default_context(cafile=path)  # cafile given: no system roots are loaded
    except (ssl.SSLError, OSError) as e:
        raise AgentError("trust_ca_file %s is not a usable CA certificate (%s)" % (path, type(e).__name__))
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _cert_verify_failed(e):
    return isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError)


REASON_READ_MAX = 4096
REASON_MAX = 200


def relay_error_reason(raw):
    """The relay's own `error` text from a non-200 JSON body (`{"ok":false,"error":"..."}`), as one printable line of
    at most REASON_MAX characters, or "" (no body, not JSON, no string `error`, an edge's HTML page). #919: a quota
    503 says why, so the log and status can too."""
    if not raw:
        return ""
    try:
        obj = json.loads(raw[:REASON_READ_MAX].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    err = obj.get("error") if isinstance(obj, dict) else None
    if not isinstance(err, str):
        return ""
    line = re.sub(r"\s+", " ", "".join(c if c.isprintable() else " " for c in err)).strip()
    return line[:REASON_MAX]


class HttpRelayClient:
    """send/recv/ack/roster for relay wire protocol v1. A non-200 raises fleet_relay.RelayHTTPError(status); a
    network failure raises Unreachable. The token lives in this object only."""

    def __init__(self, endpoint, token, timeout=15.0, http_error=None, trust_ca_file=None):
        self.base = check_endpoint(endpoint)
        self._token = token
        self.timeout = timeout
        self._http_error = http_error
        # The default strict context first; only a certificate verification failure retries on the one trusted CA's
        # relaxed context (#356). The one that worked is tried first next time.
        self._openers = [_default_relay_opener()]
        if trust_ca_file:
            self._openers.append(urllib.request.build_opener(
                _NoRedirect, urllib.request.HTTPSHandler(context=trust_ca_context(trust_ca_file))))
        self._pref = 0

    def __repr__(self):
        return "HttpRelayClient(%s)" % safe_url(self.base)

    def _err(self, status, raw=b""):
        cls = self._http_error or _core().RelayHTTPError
        detail = relay_error_reason(raw)
        if not detail:
            return cls(status)
        try:
            return cls(status, detail)
        except TypeError:  # an error class that takes the status only
            return cls(status)

    def _call(self, method, path, body=None, timeout=None, token=None):
        data = None
        headers = {"Authorization": "Bearer " + (token or self._token), "Accept": "application/json",
                   "User-Agent": "tafk-relay/" + VERSION}  # some edges refuse urllib's default agent
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        order = self._openers[self._pref:] + self._openers[:self._pref]
        try:
            for i, opener in enumerate(order):
                req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
                try:
                    with opener.open(req, timeout=timeout or self.timeout) as r:
                        raw = r.read()
                        status = r.status
                except urllib.error.URLError as e:
                    if i + 1 < len(order) and not isinstance(e, urllib.error.HTTPError) and _cert_verify_failed(e):
                        continue  # the handshake failed before any request byte went out: try the other context
                    raise
                self._pref = self._openers.index(opener)
                break
        except urllib.error.HTTPError as e:
            try:
                body = e.read(REASON_READ_MAX)
            except Exception:  # a body cut short or unreadable: the status alone still says what failed
                body = b""
            finally:
                e.close()
            raise self._err(e.code, body) from None
        except (socket.timeout, TimeoutError):
            raise Unreachable("timed out") from None
        except urllib.error.URLError as e:
            reason = e.reason
            raise Unreachable("unreachable (%s)" % (getattr(reason, "strerror", None) or type(reason).__name__)) \
                from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise Unreachable("read failed (%s)" % type(e).__name__) from None
        if status != 200:
            raise self._err(status, raw)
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

    def rename(self, new, grace_s=None):
        """POST /v1/rename (#722): rename the fleet this token belongs to; {ok, old, new, grace_until}."""
        body = {"new": new}
        if grace_s is not None:
            body["grace_s"] = int(grace_s)
        return self._call("POST", "/v1/rename", body)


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
    def __init__(self, d, cfg, client, wait=DEFAULT_WAIT, sleep=time.sleep, cfg_sig=None):
        self.d, self.cfg, self.wait, self.sleep = d, cfg, wait, sleep
        self.client = _StoppableRecv(client)
        from fleet_accounts import Publisher
        self.accounts = Publisher()
        self.status = None
        self.fails = 0
        self.sender_retries = {}
        self.cfg_sig = _cfg_sig() if cfg_sig is None else cfg_sig  # run_main takes it before the load

    def reload_config(self):
        """The config for this pump: relay.json is reread when its mtime, size or inode changed since the last read,
        so a hand edit (say peers.X.files) takes effect without a restart (#589). A file that no longer loads keeps
        the last good config and logs one line; self and relay settings (key, endpoint, token) keep their start
        values, since the client was built from them. self.type is policy and is taken at once (#577)."""
        sig = _cfg_sig()
        if sig == self.cfg_sig:
            return self.cfg
        self.cfg_sig = sig
        core = _core()
        try:
            new = core.load_config()
        except (core.RelayError, ValueError) as e:  # ValueError: a bad lane name in peers.X.allow
            self.say("relay.json changed but does not load (%s); keeping the last good config" % e)
            return self.cfg
        except Exception as e:  # anything else a hand edit can cause must not stop the agent either
            self.say("relay.json changed but does not load (%s); keeping the last good config" % type(e).__name__)
            return self.cfg
        note = ""
        # self.type is taken at once (#577): it is policy, not the key, name or endpoint the client was built from
        if dict(new["self"], type=None) != dict(self.cfg["self"], type=None) or new["relay"] != self.cfg["relay"]:
            new = dict(new, self=dict(self.cfg["self"], type=new["self"]["type"]), relay=self.cfg["relay"])
            note = "; self and relay changes need fleet relay stop, then fleet relay start"
        self.cfg = new
        self.say("relay.json reloaded: peers %s%s" % (", ".join(
            "%s(files %s)" % (f, "on" if p["files"] else "off") for f, p in new["peers"].items()) or "none", note))
        return new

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
            self.accounts.observe_policy(self.reload_config())
            stats = core.pump_once(self.cfg, self.client, wait=wait, sender_retries=self.sender_retries,
                                   reload=self.reload_config)
        rerr = (stats or {}).get("recv_error")
        if rerr is not None:  # pump_once swallows a recv refusal (nothing was written); the agent still acts on it
            raise core.RelayHTTPError(rerr, (stats or {}).get("recv_error_detail") or "")
        self.accounts.publish(self.cfg, self.client)
        return stats

    def run(self):
        core = _core()
        backoff = BACKOFF_START
        first = True
        while True:
            try:
                # the first pump of a start does not long-poll, so `ok` shows once the relay answered, not after the
                # first idle wait (up to 25s, #366); every pump after it long-polls as usual
                self.pump(0 if first else self.wait)
                first = False
            except Unreachable as e:
                self.fails += 1
                self.set_status("stalled (%d: %s)" % (self.fails, e) if self.fails >= STALL_AFTER else "ok")
                if self.fails < STALL_AFTER:
                    self.say("pump failed: %s" % e)
                self.sleep(backoff)
                backoff = min(BACKOFF_MAX, backoff * 2)
                continue
            except (core.RelayReceiveError, OSError) as e:
                self.fails += 1
                detail = str(e) if isinstance(e, core.RelayReceiveError) else "local relay state (%s)" % type(e).__name__
                self.set_status("stalled (%d: %s)" % (self.fails, detail))
                self.sleep(backoff)
                backoff = min(BACKOFF_MAX, backoff * 2)
                continue
            except core.RelayHTTPError as e:
                code = getattr(e, "status", None)
                if code == 401:
                    self.set_status("auth refused")
                    raise Stop(3)
                self.fails += 1
                why = getattr(e, "detail", "") or ""
                self.set_status("stalled (%d: relay HTTP %s%s)" % (self.fails, code, ": " + why if why else ""))
                self.sleep(backoff)
                backoff = min(BACKOFF_MAX, backoff * 2)
                continue
            self.fails = 0
            backoff = BACKOFF_START
            self.set_status("ok")


def _cfg_sig():
    """What says relay.json changed: (mtime_ns, size, inode), or None when it is missing or unreadable."""
    try:
        st = os.stat(_core().config_path())
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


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
        sig = _cfg_sig()  # before the load, so an edit landing between the two is reread on the first pump
        cfg = core.load_config()
        token = core.relay_token(cfg)
        client = HttpRelayClient(cfg["relay"]["endpoint"], token, trust_ca_file=cfg["relay"].get("trust_ca_file"))
    except (core.RelayError, AgentError) as e:
        print("FAIL %s" % e, flush=True)
        return 2
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, _on_signal)
    agent = Agent(d, cfg, client, wait=a.wait, cfg_sig=sig)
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
    return (bool(r) and r.get("status") == "running" and _side().pid_alive(r.get("pid"))
            and _side().whose(r) is not False)  # issue #494: the pid can be another process by now


def _old_code(d, r):
    """(started with, installed) when the running agent has other code than the kit on disk, else None (#381). An
    agent started by a kit that recorded no code is old. The lock must be held too: after a reboot the row's pid can
    belong to another process."""
    if not _alive(r) or not _lock_busy(d):
        return None
    had, disk = (_read_json(os.path.join(d, "side.json"), {}) or {}).get("code"), kit_fingerprint()
    return None if had == disk else (had or "not recorded, so from an older kit", disk)


class _change:
    """relay/agent/change.lock: one start, stop or tick restart at a time, so a `fleet relay stop` during a tick
    restart acts on its outcome. wait=0: self.ok is False when another holds it; else wait up to that long, then go on
    without it (a stuck holder never blocks a stop)."""

    def __init__(self, d, wait=45.0):
        self.f, self.wait, self.ok = open(os.path.join(d, "change.lock"), "a"), wait, False

    def __enter__(self):
        end = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.ok = True
                return self
            except OSError:
                if time.monotonic() >= end:
                    return self
                time.sleep(0.1)

    def __exit__(self, *a):
        self.f.close()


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
    ap.add_argument("--bound", default="12h", help="side-run bound (the side supervisor caps it at 12h)")
    ap.add_argument("--parent")
    a = ap.parse_args(argv)
    if not 0 <= a.wait <= 25:
        raise AgentError("--wait must be 0..25")
    _load()  # refuse a bad config before anything is written
    _rename_guard()
    d = agent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    with _change(d):
        if _alive(_row(d)) or _lock_busy(d):  # row first: see _check_running on probing the lock
            _check_running(d)  # #1030: a healthy one is what was asked for; anything else raises
            return
        _start(a.wait, a.bound, a.parent)
        for n in (HOLD, RESTARTS):  # a start by hand lifts the stop hold and the tick's give-up (#339)
            try:
                os.unlink(os.path.join(d, n))
            except OSError:
                pass


def _settings(cfg):
    """A digest of what an agent takes at its start and never rereads (see reload_config): self but its type, and
    relay."""
    used = [{k: v for k, v in cfg["self"].items() if k != "type"}, cfg["relay"]]
    return hashlib.sha256(json.dumps(used, sort_keys=True, default=str).encode()).hexdigest()


def _start_wait():
    """Seconds `start` waits for an agent it did not launch to take its lock and write a status."""
    try:
        return float(os.environ.get("FLEET_RELAY_START_WAIT_S") or 15)
    except ValueError:
        return 15.0


def _check_running(d):
    """`start` found an agent (#1030): print OK when it is healthy, else raise. No reason here may say "already
    running": _aside and fleet-desks-restart read that phrase as nothing to do."""
    r = _row(d)
    if os.path.exists(os.path.join(d, HOLD)):
        raise AgentError("the relay agent is being held down (fleet relay stop) but has not ended; run fleet relay "
                         "stop again, then fleet relay start")
    if not _alive(r):
        raise AgentError("a process holds the relay agent's lock but it has no side run; end it (ps shows "
                         "fleet_relay_agent.py _run), then run fleet relay start")
    name = "%s pid=%s" % (r["id"], r["pid"])
    if _side().whose(r) is not True:
        raise AgentError("can't confirm that %s is the relay agent; look at it with ps" % name)
    had = (_read_json(os.path.join(d, "side.json"), {}) or {}).get("settings")
    if had and had != _settings(_load()):  # none recorded: an older kit's agent, which tick replaces (#381)
        raise AgentError("the relay agent (%s) was started with other self or relay settings than relay.json has "
                         "now; run fleet relay restart" % name)
    ended = "the relay agent (%s) ended while this start looked at it; see %s" % (name, os.path.join(d, "log"))
    end = time.monotonic() + _start_wait()
    # a start just before this one may still be coming up. Wait on its status file, not its lock: _lock_busy takes
    # the lock for a moment, and an agent that reaches for it just then gives up (run_main)
    while True:
        status = _status_of(d)
        if status != "-" or time.monotonic() >= end:
            break
        if not _alive(_row(d)):
            raise AgentError(ended)
        time.sleep(0.1)
    if not _lock_busy(d):
        if not _alive(_row(d)):
            raise AgentError(ended)
        raise AgentError("side run %s is up but no agent in it took the lock; run fleet relay stop, then fleet relay "
                         "start" % name)
    if status not in ("ok", "-"):
        raise AgentError("the relay agent (%s) is up but its status is %s; see %s"
                         % (name, status, os.path.join(d, "log")))
    print("OK the relay agent is already running (%s %s)" % (_core().ref(_load()["self"]["name"]), name))


def _start(wait, bound, parent):
    """Launch `_run` under the side-run supervisor; prints the OK lines. Returns (side id, pid)."""
    cfg = _load()
    d = agent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    if _lock_busy(d) or _alive(_row(d)):
        raise AgentError("the relay agent is already running (fleet relay stop)")
    try:
        os.unlink(os.path.join(d, "status"))
    except OSError:
        pass
    cmd = [sys.executable, os.path.abspath(__file__), "_run", "--wait", str(wait)]
    if _core().relay_label():
        cmd += ["--relay", _core().relay_label()]
    name = _core().ref(cfg["self"]["name"])
    side_cmd = [sys.executable, os.path.join(HERE, "fleet_side.py"), "run", "--host", "relay",
                "--model", name, "--bound", str(bound), "--log", os.path.join(d, "log")]
    if parent:
        side_cmd += ["--parent", parent]
    code = kit_fingerprint()  # before the launch: never newer than what the agent loads
    settings = _settings(cfg)
    r = subprocess.run(side_cmd + ["--"] + cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise AgentError((r.stderr.strip() or r.stdout.strip() or "fleet side run failed").replace("FAIL ", "", 1))
    parts = r.stdout.split()
    sid = parts[0] if parts else "?"
    kv = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    row = _side().get(sid) or {}
    _write_atomic(os.path.join(d, "side.json"), json.dumps({"id": sid, "nonce": row.get("nonce"),
                                                                "code": code, "wait": wait,
                                                                "settings": settings}) + "\n")
    print("OK relay agent %s %s pid=%s via %s" % (name, sid, kv.get("pid", "?"),
                                                  safe_url(cfg["relay"]["endpoint"])))
    print("log=%s" % os.path.join(d, "log"))
    return sid, kv.get("pid", "?")


def cmd_ls(argv):
    argparse.ArgumentParser(prog="fleet relay ls").parse_args(argv)
    d = agent_dir()
    r = _row(d)
    if r is None and not os.path.exists(os.path.join(d, "side.json")):
        print("no relay agent")
        return
    print("%-8s %-5s %s%s" % ((r or {}).get("id") or "-", "alive" if _alive(r) else "dead", _status_of(d),
                              "  relay=%s" % _core().shown() if _many() else ""))


def cmd_status(argv):
    argparse.ArgumentParser(prog="fleet relay status").parse_args(argv)
    d = agent_dir()
    r = _row(d)
    core = _core()
    try:
        cfg = core.load_config()
        where = "fleet %s (%s) via %s, peers: %s" % (
            cfg["self"]["name"], core.type_label(cfg["self"]["type"]), safe_url(cfg["relay"]["endpoint"]),
            ", ".join("%s (%s)" % (f, core.type_label(p["type"])) for f, p in sorted(cfg["peers"].items())) or "none")
    except core.RelayError as e:
        where = "relay.json: %s" % e
    old = _old_code(d, r)
    print("relay agent: %s, status %s%s" % ("alive" if _alive(r) else "dead", _status_of(d),
                                            ", OLD CODE" if old else ""))
    if old:
        # issue #654: say who runs the tick and when the next one does not restart it (_tick_locked, _stop_old)
        print("WARN the running agent has old code (started with: %s; installed: %s): ROUTE's next fleet tick or the schedule's "
              "tick-hooks job (every 2 minutes) restarts it, or a later one inside the restart back-off or while the agent finishes a round (a tick that can't load the "
              "new code or confirm the pid says so; --no-hooks skips it), or run fleet relay stop, then fleet relay start" % old)
    print("side run %s pid=%s" % ((r or {}).get("id") or "-", (r or {}).get("pid") or "-"))
    print(where)
    for ln in _reach_lines():
        print(ln)
    for ln in rename_status_lines():  # a pending or finished rename of this fleet, and peers that renamed (#722)
        print(ln)
    print("log %s" % os.path.join(d, "log"))


def _reach_lines():
    """One status line per peer: whether it can send files here and which local lanes it reaches."""
    core = _core()
    try:
        peers = core.load_config()["peers"]
    except core.RelayError:
        return []
    return ["peer %s: files=%s allow=%s" % (
        name, "on" if p["files"] else "off", "every desk and lane (the default)"
        if isinstance(p["allow"], core.DefaultAllow) else ",".join(p["allow"]) or "none")
        for name, p in sorted(peers.items())]


_SINCE = re.compile(r"^(\d+)([smhd])$")


def _since_arg(value):
    m = _SINCE.match(value or "")
    if not m:
        raise argparse.ArgumentTypeError("--since takes a number and s, m, h or d (30m, 24h, 7d), not %r" % value)
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def cmd_messages(argv, labels=None):
    """Recent relay messages in and out, newest first (#954). labels: the relays to cover (every relay when --relay
    is not given); None is the current relay only."""
    ap = argparse.ArgumentParser(prog="fleet relay messages",
                                 description="Recent relay messages in and out, newest first: time, in/out, peer, "
                                             "lanes, status, one line. Reads relay/outbox.jsonl, relay/acked.jsonl and "
                                             "relay/seen/*.jsonl; never writes.")
    ap.add_argument("--json", action="store_true", help='print {"messages": [...]}')
    ap.add_argument("--limit", type=int, default=50, help="at most N rows (default 50; 0 = all)")
    ap.add_argument("--since", type=_since_arg, metavar="DUR", help="only rows newer than DUR ago (30m, 24h, 7d)")
    a = ap.parse_args(argv)
    if a.limit < 0:
        ap.error("--limit must be 0 or more")
    core = _core()
    since = time.time() - a.since if a.since is not None else None
    rows = []
    for label in (labels if labels is not None else [core.relay_label()]):
        with core.on_relay(label):
            rows.extend(core.messages(since))
    rows.sort(key=lambda r: r["at"] or "", reverse=True)  # stable: each relay's own order holds within one second
    if a.limit:
        rows = rows[:a.limit]
    if a.json:
        print(json.dumps({"messages": rows}, indent=1))
        return 0
    if not rows:
        print("no relay messages")
        return 0
    many = len({r["relay"] for r in rows}) > 1 or _many()
    for r in rows:
        print("%-20s %-3s %-12s %s -> %s  %-9s %s%s" % (
            r["at"] or "-", r["dir"], r["peer"] or "-", r["from_lane"] or "?", r["to_lane"] or "?", r["status"],
            r["line"], "  relay=%s" % r["relay"] if many else ""))
    return 0


def cmd_stop(argv):
    argparse.ArgumentParser(prog="fleet relay stop").parse_args(argv)
    d = agent_dir()
    if not os.path.isdir(d):
        print("OK the relay agent is not running")
        return
    # hold it down first: `fleet tick` never restarts a stopped agent until the next start (#339), and a tick that is
    # restarting it right now sees the hold before it starts the new one (#381)
    _write_atomic(os.path.join(d, HOLD), _now_iso() + "\n")
    with _change(d):
        _write_atomic(os.path.join(d, HOLD), _now_iso() + "\n")  # again: a `start` we waited for removed it
        r = _row(d)
        if not _alive(r):
            print("OK the relay agent is not running")
            return
        if _side().whose(r) is not True:
            raise AgentError("can't confirm that pid %s is still the relay agent, so it was left alone; look at it with ps" % r["pid"])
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


def _role_guard(verb):
    """Only the human (no FLEET_ROLE) or ROUTE changes who a peer reaches or restarts the agent (#519), as bin/fleet's
    role_guard does for lane lifecycle."""
    role = os.environ.get("FLEET_ROLE") or ""
    if role not in ("", "route"):
        raise AgentError("role %s can't %s; ask ROUTE (ROUTE or the human only)" % (role, verb))


MORE_REACH = "give a peer more reach"  # what _role_guard names for every command that widens


def _peer_gains(peer, files, kind, forward):
    """Whether `relay peer` with these values gives this peer (its raw relay.json entry) more than it has now: files
    turned on, marked personal (that lifts the automatic-forwarding gate), or more automatic forwarding taken."""
    core = _core()
    if files == "on" and peer.get("files", True) is not True:
        return True
    if kind == "personal" and peer.get("type") != "personal":
        return True
    if forward is None:
        return False
    on, only, _ = core._auto_forward_setting(peer)
    rank = ("off", core.CALENDAR_ONLY, "on").index
    return rank(forward) > rank(core.auto_forward_label({"auto_forward": on, "auto_forward_only": only}))


def _calendar_past_list(self_type, peer):
    """Whether a peer's calendar notice reaches INBOX although its list does not name INBOX: the calendar-only setting
    lets that one notice past (fleet_relay.calendar_only), so entering it gives the peer something."""
    core = _core()
    on, only, _ = core._auto_forward_setting(peer)
    cfg = {"self": {"type": self_type}, "peers": {"p": dict(peer, auto_forward=on, auto_forward_only=only)}}
    allow = peer.get("allow")
    return core.calendar_only(cfg, "p") and isinstance(allow, list) and core.CALENDAR_LANE not in allow


def _join_gains(doc, peers):
    """Whether `relay join --peer` gives any of `peers` more than relay.json `doc` (None: not written yet) gives it now:
    a new peer, another key, or a lane its list does not have (on the default list: one that list does not have)."""
    have = doc.get("peers") if isinstance(doc, dict) else None
    have = have if isinstance(have, dict) else {}
    for fleet, peer in peers.items():
        prev = have.get(fleet)
        if not isinstance(prev, dict) or prev.get("pub") != peer["pub"]:
            return True
        if "allow" in peer:
            now = prev["allow"] if "allow" in prev else _core().default_allow()
            if isinstance(now, list) and any(lane not in now for lane in peer["allow"]):  # else load_config refuses it
                return True
    return False


def cmd_restart(argv):
    """fleet relay restart [--dry-run] [--wait S]: stop the running agent, wait for it to exit, then start it again
    with the same bound, parent and long-poll wait (#519). relay.json edits need no restart (#589); this is for a
    self or relay setting, or a stuck agent. Refuses, and stops nothing, when the agent is not running (a `fleet
    relay stop` hold stays), when relay.json or the token file would not load, or while a rename is half done."""
    ap = argparse.ArgumentParser(prog="fleet relay restart")
    ap.add_argument("--dry-run", action="store_true", help="say what it would stop and start; change nothing")
    ap.add_argument("--wait", type=int, help="long-poll seconds for the new agent (default: the old agent's)")
    a = ap.parse_args(argv)
    _role_guard("restart the relay agent")
    if a.wait is not None and not 0 <= a.wait <= 25:
        raise AgentError("--wait must be 0..25")
    _load()  # a config that would not start never costs the running agent
    _rename_guard()
    d = agent_dir()
    if not os.path.isdir(d):
        raise AgentError("the relay agent is not running; start it with fleet relay start")
    with _change(d) as lock:
        if not lock.ok:
            raise AgentError("another relay start, stop or tick restart is still running; nothing was stopped, try "
                             "again in a minute")
        r = _row(d)
        if not _alive(r):
            raise AgentError("the relay agent is not running; start it with fleet relay start")
        if os.path.exists(os.path.join(d, HOLD)):
            raise AgentError("the relay agent is being stopped (fleet relay stop); start it with fleet relay start")
        if _side().whose(r) is not True:
            raise AgentError("can't confirm that pid %s is still the relay agent, so it was left alone; look at it "
                             "with ps" % r["pid"])
        side = _read_json(os.path.join(d, "side.json"), {}) or {}
        wait = a.wait if a.wait is not None else side.get("wait")
        if not isinstance(wait, int) or not 0 <= wait <= 25:
            wait = DEFAULT_WAIT
        bound = r.get("boundSec") or "12h"
        parent = _restart_parent(r)
        limit = _stop_wait()
        if a.dry_run:
            print("DRY-RUN would stop the relay agent %s pid=%s, wait up to %ds for it to exit, then start it again "
                  "(wait=%s bound=%ss parent=%s)" % (r["id"], r["pid"], limit, wait, bound, parent or "-"))
            return
        try:
            os.kill(int(r["pid"]), signal.SIGTERM)  # the agent alone, as _stop_old: a lane reopen it started goes on
        except ProcessLookupError:
            pass
        end = time.monotonic() + limit
        while _lock_busy(d) or _alive(_row(d)):
            if time.monotonic() >= end:
                raise AgentError("the old relay agent (%s pid=%s) did not exit within %ds, so no new one was started; "
                                 "fleet relay status shows it, and fleet tick starts one once it is gone"
                                 % (r["id"], r["pid"], limit))
            time.sleep(0.1)
        sid, pid = _start(wait, bound, parent)
        try:
            os.unlink(os.path.join(d, RESTARTS))  # a restart by hand lifts the tick's give-up, as a start does
        except OSError:
            pass
        print("OK restarted the relay agent (%s -> %s pid=%s)" % (r["id"], sid, pid))


def _admin_client(cfg, endpoint, trust_ca_file=None):
    return HttpRelayClient(endpoint or cfg["relay"]["endpoint"], "-",
                           trust_ca_file=trust_ca_file or cfg["relay"].get("trust_ca_file"))


def _trust_arg(ap):
    ap.add_argument("--trust-ca-file", metavar="PEM",
                    help="one CA certificate (PEM) to trust with the strict X.509 check relaxed for it only, e.g. a "
                         "TLS-intercepting proxy's root; saved as relay.trust_ca_file (#356)")


def _checked_trust(path):
    """--trust-ca-file as an absolute path, checked (exactly one usable CA) before anything is written."""
    if not path:
        return None
    path = os.path.abspath(os.path.expanduser(path))
    trust_ca_context(path)
    return path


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
    core = _core()
    ap = argparse.ArgumentParser(prog="fleet relay init")
    ap.add_argument("--name", required=True, help="this fleet's name ([a-z0-9][a-z0-9-]{0,31})")
    ap.add_argument("--endpoint", required=True, help="relay URL (https; http only on loopback)")
    _trust_arg(ap)
    a = ap.parse_args(argv)
    if not core.FLEET_NAME.fullmatch(a.name):
        raise AgentError("bad fleet name %r: [a-z0-9][a-z0-9-]{0,31}" % a.name)
    check_endpoint(a.endpoint)
    trust = _checked_trust(a.trust_ca_file)
    cfg_path = core.config_path()
    with _config_lock():  # two inits at once: the second finds the first one's relay.json (#519)
        if os.path.exists(cfg_path):
            raise AgentError("%s already exists; edit it by hand (or move it away first)%s" % (cfg_path, _another()))
        pub, digest = _init_files(a.name, a.endpoint, trust)
    print("OK relay.json written: %s" % cfg_path)
    print("name=%s" % a.name)
    print("pub=%s" % pub)
    print("token_sha256=%s" % digest)
    print("next: the relay admin runs `fleet relay admit --name %s --pub <pub> --token-sha256 <sha>` (or you do, "
          "holding the admin token file); add each peer under \"peers\" in relay.json; then `fleet relay start`"
          % a.name)
    return 0


def _init_files(name, endpoint, trust_ca_file=None):
    """Key and token files plus a relay.json with no peers; returns (pub, token sha256)."""
    import secrets as _secrets
    core = _core()
    cfg_path = core.config_path()
    _refuse_same_relay(endpoint)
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
    cfg = {"self": {"name": name, "key_file": key_file},
           "relay": {"kind": "http", "endpoint": endpoint, "token_file": token_file}, "peers": {}}
    if trust_ca_file:
        cfg["relay"]["trust_ca_file"] = trust_ca_file
    kind = _type_elsewhere()
    if kind:  # a personal fleet must not be open to automatic forwarding on a new relay because nobody set its type
        cfg["self"]["type"] = kind
    _replace_config(cfg_path, cfg)
    if kind:
        print("NOTE this fleet is %s on its other relay, so it is on this one too; fleet relay type changes it" % kind)
    return pub, hashlib.sha256(token.encode()).hexdigest()


def _other_configs():
    """(label, raw relay.json) of every relay but the current one; an unreadable one is skipped."""
    core = _core()
    here, out = core.relay_label(), []
    for label in core.relays():
        if label != here:
            with core.on_relay(label):
                doc = _read_json(core.config_path())
            if isinstance(doc, dict):
                out.append((label, doc))
    return out


def _refuse_same_relay(endpoint):
    """Two labels for one relay would be two agents reading one mailbox, so the endpoint must be new."""
    core = _core()
    want = check_endpoint(endpoint)
    for label, doc in _other_configs():
        theirs = (doc.get("relay") or {}).get("endpoint") if isinstance(doc.get("relay"), dict) else None
        if core.same_endpoint(theirs, want):
            raise AgentError("this fleet is already on that relay (its label here is %s); nothing was written"
                             % core.shown(label))


def _type_elsewhere():
    """For a further relay: personal when any other relay here says so, else the type another one has, else None."""
    if not _core().relay_label():
        return None
    kinds = [doc["self"].get("type") for _, doc in _other_configs() if isinstance(doc.get("self"), dict)]
    return next((k for k in _core().FLEET_TYPES if k == "personal" and k in kinds),
                next((k for k in kinds if k in _core().FLEET_TYPES), None))


def _another():
    """The end of a refusal to join again: how to join a second relay."""
    return "" if _core().relay_label() else "; to join another relay as well, add --relay LABEL"


def cmd_admit(argv):
    ap = argparse.ArgumentParser(prog="fleet relay admit")
    ap.add_argument("--admin-token-file", required=True)
    ap.add_argument("--name", help="fleet to admit (default: this fleet)")
    ap.add_argument("--pub", help="its X25519 public key, base64 (default: this fleet's, from its key_file)")
    ap.add_argument("--token-file", help="its relay token file (default: this fleet's); only its SHA-256 is sent")
    ap.add_argument("--token-sha256", help="the SHA-256 (hex) of its token, as `fleet relay init` printed it")
    ap.add_argument("--endpoint", help="relay URL (default: relay.json's)")
    _trust_arg(ap)
    a = ap.parse_args(argv)
    trust = _checked_trust(a.trust_ca_file)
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
        _admin_client(cfg, a.endpoint, trust).admin_admit(admin, name, pub, digest)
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
    _trust_arg(ap)
    a = ap.parse_args(argv)
    trust = _checked_trust(a.trust_ca_file)
    core = _core()
    cfg = {"relay": {"endpoint": a.endpoint}} if a.endpoint else core.load_config()
    admin = read_secret_file(a.admin_token_file, "admin token")
    try:
        _admin_client(cfg, a.endpoint, trust).admin_revoke(admin, a.name)
    except core.RelayHTTPError as e:
        raise AgentError("relay refused the revoke (HTTP %s)" % getattr(e, "status", "?"))
    except Unreachable as e:
        raise AgentError("relay %s" % e)
    print("OK revoked %s" % a.name)


# ---------------------------------------------------------------- join: one-command onboarding

CF_DIR = os.path.join(os.path.dirname(HERE), "deploy", "relay", "cloudflare")
_CF_ENV_DROP = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL", "CLOUDFLARE_ACCOUNT_ID")


def _cf_env():
    """The environment for wrangler and cloudflared: no Cloudflare credentials from the shell (they win over a login and
    may belong to another account), no wrangler metrics."""
    env = {k: v for k, v in os.environ.items() if k not in _CF_ENV_DROP}
    env["WRANGLER_SEND_METRICS"] = "false"
    return env


def _wrangler_pin():
    try:
        with open(os.path.join(CF_DIR, "package.json")) as f:
            return json.load(f)["devDependencies"]["wrangler"]
    except (OSError, ValueError, KeyError):
        return "latest"


def _run_quiet(cmd, timeout):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=_cf_env(),
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__
    return r.returncode, (r.stdout + r.stderr).strip()


def _tool_version(tool):
    code, out = _run_quiet([tool, "--version"], 60)
    if code != 0:
        return None
    m = re.search(r"\d+\.\d+(?:\.\d+)?", out)
    return m.group(0) if m else "?"


def _install_cmd(tool):
    import shutil
    if tool == "cloudflared":
        return ["brew", "install", "cloudflared"] if shutil.which("brew") else None
    pin = _wrangler_pin()
    if shutil.which("bun"):
        return ["bun", "add", "-g", "wrangler@%s" % pin]
    if shutil.which("npm"):
        return ["npm", "install", "-g", "wrangler@%s" % pin]
    return None


def _step(results, name, state, detail):
    results.append((name, state))
    print("STEP %-10s %-7s %s" % (name, state, detail), flush=True)


def _auth_ask(what, why):
    """Hand a sign-in to the AUTH desk (`fleet auth ask`); never a login here. Returns True when AUTH took it."""
    fb = mesh.fleet_bin()
    try:
        r = subprocess.run([fb, "auth", "ask", "--what", what, "--why", why], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60, env=dict(os.environ, FLEET_AUTH_AUTO="1"))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _join_tools(results, install):
    import shutil
    for tool in ("cloudflared", "wrangler"):
        v = _tool_version(tool) if shutil.which(tool) else None
        if v:
            _step(results, tool, "ok", "%s %s" % (tool, v))
            continue
        cmd = _install_cmd(tool) if install else None
        if not install:
            _step(results, tool, "skipped", "%s not found (--no-tools)" % tool)
            continue
        if cmd is None:
            _step(results, tool, "todo", "%s not found and no brew/bun/npm to install it with" % tool)
            continue
        code, out = _run_quiet(cmd, 900)
        v = _tool_version(tool) if code == 0 and shutil.which(tool) else None
        if v:
            _step(results, tool, "done", "installed %s %s (%s)" % (tool, v, " ".join(cmd)))
        else:
            _step(results, tool, "todo", "`%s` failed (exit %s); install %s by hand" % (" ".join(cmd), code, tool))


def _join_logins(results):
    """Whoever deploys or manages the relay needs Cloudflare sign-ins; a fleet that only joins does not."""
    import shutil
    if shutil.which("wrangler"):
        code, out = _run_quiet(["wrangler", "whoami"], 120)
        if code == 0 and "not authenticated" not in out.lower() and "you are logged in" in out.lower():
            _step(results, "wrangler-login", "ok", "wrangler is signed in (check the account with `wrangler whoami`)")
        elif _auth_ask("wrangler login (Cloudflare) for the fleet relay", "fleet relay join --cloudflare"):
            _step(results, "wrangler-login", "todo", "handed to AUTH (fleet auth ask); no login was started here")
        else:
            _step(results, "wrangler-login", "todo", "run `wrangler login` yourself (no AUTH desk took it)")
    if shutil.which("cloudflared"):
        cert = os.path.join(os.path.expanduser("~"), ".cloudflared", "cert.pem")
        if os.path.exists(cert):
            _step(results, "cloudflared-login", "ok", "cloudflared has an origin cert")
        elif _auth_ask("cloudflared tunnel login (Cloudflare) for the fleet relay", "fleet relay join --cloudflare"):
            _step(results, "cloudflared-login", "todo", "handed to AUTH (fleet auth ask); no login was started here")
        else:
            _step(results, "cloudflared-login", "todo", "run `cloudflared tunnel login` yourself (no AUTH desk took it)")


def _parse_peer(spec):
    core = _core()
    m = re.match(r"^([a-z0-9][a-z0-9-]{0,31})=([A-Za-z0-9+/=]+)(?::([A-Za-z0-9._,-]+))?$", spec)
    if not m:
        raise AgentError("bad --peer %r: want FLEET=PUB[:LANE,LANE]" % spec)
    try:
        if len(base64.b64decode(m.group(2), validate=True)) != 32:
            raise ValueError
    except ValueError:
        raise AgentError("--peer %s: the public key must be base64 of 32 bytes" % m.group(1))
    peer = {"pub": m.group(2)}
    if m.group(3):
        peer["allow"] = [x for x in m.group(3).split(",") if x]
    del core
    return m.group(1), peer


def cmd_join(argv):
    """One command to put this fleet on a relay: tools, (optional) Cloudflare sign-ins via AUTH, init or reuse, peers,
    admission, a roster check and (optional) start. Safe to rerun; prints one STEP line per step."""
    core = _core()
    ap = argparse.ArgumentParser(prog="fleet relay join")
    ap.add_argument("--name", required=True, help="this fleet's name ([a-z0-9][a-z0-9-]{0,31})")
    ap.add_argument("--endpoint", required=True, help="the relay URL the relay admin gave you")
    ap.add_argument("--peer", action="append", default=[], metavar="FLEET=PUB[:LANE,LANE]",
                    help="a peer fleet and its public key (and the local lanes it may reach). A new peer with no lanes: "
                         "every desk plus every roster lane on the first relay; none on a further one, where its files "
                         "are off too")
    ap.add_argument("--admin-token-file", help="the relay admin token file, if you are the admin: admit right away")
    ap.add_argument("--no-tools", action="store_true", help="do not check or install cloudflared and wrangler")
    ap.add_argument("--cloudflare", action="store_true",
                    help="also check the Cloudflare sign-ins (for whoever deploys or runs the relay); a missing one "
                         "is handed to AUTH, never logged in here")
    ap.add_argument("--start", action="store_true", help="start the relay agent once admitted")
    ap.add_argument("--wait", type=int, default=DEFAULT_WAIT,
                    help="only with --start: the agent's long-poll seconds per recv, 0..25, as fleet relay start --wait")
    _trust_arg(ap)
    a = ap.parse_args(argv)
    if not core.FLEET_NAME.fullmatch(a.name):
        raise AgentError("bad fleet name %r: [a-z0-9][a-z0-9-]{0,31}" % a.name)
    if not 0 <= a.wait <= 25:  # before any step writes a file, as relay start checks it
        raise AgentError("--wait must be 0..25")
    endpoint = check_endpoint(a.endpoint)
    trust = _checked_trust(a.trust_ca_file)
    peers = dict(_parse_peer(p) for p in a.peer)
    if peers and _join_gains(_read_json(core.config_path()), peers):
        _role_guard(MORE_REACH)  # before any step writes a file
    results = []

    if a.no_tools:
        _step(results, "tools", "skipped", "--no-tools: cloudflared and wrangler not checked")
    else:
        _join_tools(results, install=True)
    if a.cloudflare:
        _join_logins(results)

    cfg_path = core.config_path()
    with _config_lock():
        if os.path.exists(cfg_path):
            cfg = core.load_config()
            if cfg["self"]["name"] != a.name or cfg["relay"]["endpoint"].rstrip("/") != endpoint:
                raise AgentError("%s is set up for fleet %s on %s; refusing to change it (move it away to start over)%s"
                                 % (cfg_path, cfg["self"]["name"], safe_url(cfg["relay"]["endpoint"]), _another()))
            pub = self_pub(cfg)
            digest = hashlib.sha256(core.relay_token(cfg).encode()).hexdigest()
            _step(results, "init", "ok", "reusing %s (fleet %s)" % (cfg_path, a.name))
        else:
            pub, digest = _init_files(a.name, endpoint, trust)
            _step(results, "init", "done", "wrote %s, key and token (0600) under %s" % (cfg_path, core.relay_dir("secrets")))

    if trust:
        with _config_lock():
            with open(cfg_path) as f:
                doc = json.load(f)
            if not isinstance(doc.get("relay"), dict):
                doc["relay"] = {}
            if doc["relay"].get("trust_ca_file") != trust:
                doc["relay"]["trust_ca_file"] = trust
                _replace_config(cfg_path, doc)
                _step(results, "trust", "done", "relay.trust_ca_file set (strict X.509 relaxed for that one CA only)")
    if peers:
        import fleet_accounts
        try:
            fleet_accounts.exclusions(core.load_config())
        except (OSError, ValueError, RecursionError) as error:
            raise AgentError("cannot read or save account claim exclusions; check private state") from error
        with _config_lock():  # read to write under the lock every relay.json writer takes (#519)
            with open(cfg_path) as f:
                doc = json.load(f)
            if not isinstance(doc.get("peers"), dict):
                doc["peers"] = {}  # a list, null or other non-object counts as empty, as load_config reads it (#336)
            if _join_gains(doc, peers):  # again under the lock: a peer may have gone since the first look
                _role_guard(MORE_REACH)
            joined, closed = {}, []
            for fleet, peer in peers.items():
                prev = doc["peers"].get(fleet)
                if not isinstance(prev, dict):
                    prev = {}
                    if core.relay_label():  # a further relay may hold someone else's fleet: only what was named opens
                        peer["files"] = False
                        peer.setdefault("allow", [])
                        closed.append(fleet)
                # set by `fleet relay peer`; a join rerun keeps them (#362, #577, #993)
                for kept in ("files", "type", "auto_forward", "auto_forward_only"):
                    if kept in prev:
                        peer[kept] = prev[kept]
                if "allow" not in peer and "allow" in prev:  # FLEET=PUB with no lane list keeps the list (#519)
                    peer["allow"] = prev["allow"]
                key = base64.b64decode(peer["pub"], validate=True)
                policy = prev.get("account_claims")
                if policy is True and base64.b64decode(prev["pub"], validate=True) != key:
                    policy = None
                joined[fleet] = {"account_claims": policy, "pub": key}
            try:
                excluded_names, excluded_keys = fleet_accounts.exclusions({"peers": joined})
            except (OSError, ValueError, RecursionError) as error:
                raise AgentError("cannot save account claim exclusions; check private state") from error
            for fleet, peer in peers.items():
                record = joined[fleet]
                if record["account_claims"] is True:
                    peer["account_claims"] = True
                elif fleet in excluded_names or record["pub"].hex() in excluded_keys:
                    peer["account_claims"] = False
                    _step(results, "account-claims", "ok", "kept peer %s excluded from account claims" % fleet)
                doc["peers"][fleet] = peer
            _replace_config(cfg_path, doc)
        _step(results, "peers", "done", "set %s" % ", ".join(sorted(peers)))
        for fleet in closed:
            lanes, change = peers[fleet]["allow"], "fleet relay peer %s --relay %s" % (fleet, core.shown())
            _step(results, "reach", "ok", "new peer %s reaches %s and can't send files; %s with %s --allow LANE,LANE, "
                  "turn its files on with %s --files on" % (fleet, ", ".join(lanes) or "no local lane yet",
                                                            "add more" if lanes else "add lanes", change, change))
    cfg = core.load_config()
    _step(results, "check", "ok", "relay.json OK: peers %s" % (", ".join(cfg["peers"]) or "none yet"))

    admit_line = ("fleet relay admit --admin-token-file <admin token file> --name %s --pub %s --token-sha256 %s"
                  % (a.name, pub, digest))
    if a.admin_token_file:
        cmd_admit(["--admin-token-file", a.admin_token_file])
        _step(results, "admit", "done", "admitted %s" % a.name)
    client = HttpRelayClient(endpoint, core.relay_token(cfg), trust_ca_file=cfg["relay"].get("trust_ca_file"))
    try:
        listed = [f.get("name") for f in (client.roster() or {}).get("fleets", [])]
        admitted = a.name in listed
    except core.RelayHTTPError as e:
        admitted = False
        if getattr(e, "status", None) != 401:
            _step(results, "relay", "todo", "the relay answered HTTP %s" % getattr(e, "status", "?"))
    except Unreachable as e:
        admitted = None
        _step(results, "relay", "todo", "relay %s" % e)
    if admitted:
        _step(results, "registered", "ok", "%s is on the relay's roster at %s" % (a.name, safe_url(endpoint)))
    else:
        req = core.relay_dir("join-request.txt")
        _write_atomic(req, admit_line + "\n", mode=0o644)
        _step(results, "registered", "todo", "not admitted yet: send the relay admin the line in %s "
              "(public key and token SHA-256 only, no secret), then rerun this command" % req)
        print(admit_line)

    if a.start and admitted:
        if _lock_busy(agent_dir()) or _alive(_row(agent_dir())):
            _step(results, "start", "ok", "the relay agent is already running")
        else:
            cmd_start(["--wait", str(a.wait)])
            _step(results, "start", "done", "relay agent started (fleet relay status)")
    elif a.start:
        _step(results, "start", "todo", "start once admitted: fleet relay start")
    print("name=%s" % a.name)
    print("pub=%s" % pub)
    print("token_sha256=%s" % digest)
    todo = [n for n, st in results if st == "todo"]
    if todo:
        print("JOIN INCOMPLETE: %d to do (%s); rerun `fleet relay join` with the same flags after" % (len(todo), ", ".join(todo)))
    else:
        print("OK joined %s on %s" % (a.name, safe_url(endpoint)))
    return 0


def cmd_peer(argv):
    """fleet relay peer FLEET [--files on|off] [--type personal|company] [--auto-forward on|off|calendar]: show a
    peer's settings, turn its file transfers on or off (#362), record whether it is a personal or company fleet, or, on
    a personal fleet, take or refuse its automatic forwarding (#577) or take its calendar alone (#993). Records account
    exclusions and changes only peers.<fleet>.files, .type, .auto_forward and .auto_forward_only in relay.json. Reads no
    secret and calls no relay."""
    from fleet_accounts import record_exclusions_for_inspection
    core = _core()
    ap = argparse.ArgumentParser(prog="fleet relay peer")
    ap.add_argument("fleet", help="a peer fleet already in relay.json")
    ap.add_argument("--files", choices=("on", "off"), help="accept (on, the default) or refuse (off) its file transfers")
    ap.add_argument("--renamed-to", metavar="NEW", help="re-key this peer as NEW by hand, when its rename notice can't "
                    "reach this fleet (#722); keeps allow, files and account_claims")
    ap.add_argument("--type", choices=core.FLEET_TYPES, help="record it as a personal or company fleet (unset: company)")
    ap.add_argument("--auto-forward", choices=("on", "off", core.CALENDAR_ONLY), dest="auto_forward",
                    help="on a personal fleet: take (on) or refuse (off, the default) automatic forwarding from this "
                    "company peer: live call transcripts, routed mail and chat, the calendar forward (#577). calendar: "
                    "take the calendar forward alone, checked record by record, with INBOX on the allow list or not; "
                    "all the rest is refused as with off (#993)")
    edit = ap.add_mutually_exclusive_group()
    edit.add_argument("--allow", metavar="LANE[,LANE]", help="add local lanes this peer may reach to its allow list "
                      "(names already there are kept once); a peer on the default list is refused: give it a list "
                      "first with fleet relay join --peer FLEET=PUB:LANE,LANE (#519)")
    edit.add_argument("--disallow", metavar="LANE[,LANE]", help="drop lanes from this peer's allow list; every name "
                      "must be on it. The last one out leaves an empty list: the peer reaches no lane (#519)")
    edit.add_argument("--allow-default", action="store_true", dest="allow_default",
                      help="go back to the default allow list: every desk plus every roster lane, read live (#519)")
    ap.add_argument("--remove", action="store_true", help="take this peer away: its key, lanes, account claims and "
                    "what is still queued for it. Received files and history stay. Asks nothing; ROUTE or the human")
    a = ap.parse_args(argv)
    if not core.FLEET_NAME.fullmatch(a.fleet):
        raise AgentError("bad fleet name %r: [a-z0-9][a-z0-9-]{0,31}" % a.fleet)
    if a.remove:
        _role_guard("remove a peer")
        if any(v is not None and v is not False for k, v in vars(a).items() if k not in ("fleet", "remove")):
            raise AgentError("--remove can't be combined with another setting; nothing was changed")
        return _remove_peer(a.fleet)
    allow_edit = a.allow is not None or a.disallow is not None or a.allow_default
    if allow_edit:
        _role_guard("change a peer's allow list")
        if a.renamed_to is not None:  # the rename writes relay.json first; a later refusal could not undo it
            raise AgentError("--renamed-to can't be combined with --allow, --disallow or --allow-default; run them "
                             "one after the other")
    if a.renamed_to is not None:  # settings kept by peer name would then apply to this peer
        _role_guard(MORE_REACH)
    listed = a.allow if a.allow is not None else a.disallow
    names = _lane_list(listed) if listed is not None else None  # checked before anything is read or written
    cfg = core.load_config()  # refuses a broken relay.json before anything is written
    if a.renamed_to is not None:
        if not core.FLEET_NAME.fullmatch(a.renamed_to):
            raise AgentError("bad fleet name %r: [a-z0-9][a-z0-9-]{0,31}" % a.renamed_to)
        print("OK %s" % core.rename_peer(a.fleet, a.renamed_to, via="fleet relay peer --renamed-to"))
        a.fleet = a.renamed_to
        cfg = core.load_config()  # a running agent rereads relay.json on its next pump (#589)
    if a.fleet not in cfg["peers"]:
        raise AgentError("no peer %s in relay.json (peers: %s); add it with fleet relay join --peer %s=PUB"
                         % (a.fleet, ", ".join(cfg["peers"]) or "none", a.fleet))
    if allow_edit:
        with _config_lock():
            cfg_path = core.config_path()
            with open(cfg_path) as f:
                doc = json.load(f)
            peer = (doc.get("peers") or {}).get(a.fleet)
            if not isinstance(peer, dict):
                raise AgentError("peer %s left relay.json while this edit waited; nothing was written" % a.fleet)
            changed = _edit_allow(peer, a.fleet, names if a.allow is not None else None,
                                  names if a.disallow is not None else None, a.allow_default)
            if changed:
                _replace_config(cfg_path, doc)
        cfg = core.load_config()  # a running agent rereads relay.json on its next pump (#589); no restart
    if a.files is not None or a.type is not None or a.auto_forward is not None:
        with _config_lock():  # read to write under the lock every relay.json writer takes (#519)
            cfg_path = core.config_path()
            with open(cfg_path) as f:
                doc = json.load(f)
            peer = (doc.get("peers") or {}).get(a.fleet)
            if not isinstance(peer, dict):
                raise AgentError("peer %s left relay.json while this edit waited; nothing was written" % a.fleet)
            self_type = (doc.get("self") or {}).get("type")
            gains = _peer_gains(peer, a.files, a.type, a.auto_forward)
            past = _calendar_past_list(self_type, peer)
            if a.files is not None:
                peer["files"] = a.files == "on"
            if a.type is not None:
                peer["type"] = a.type
            if a.auto_forward is not None:
                peer.pop("auto_forward", None)
                peer.pop("auto_forward_only", None)
                if a.auto_forward == core.CALENDAR_ONLY:  # its own key: see fleet_relay._auto_forward_setting
                    peer["auto_forward_only"] = core.CALENDAR_ONLY
                else:
                    peer["auto_forward"] = a.auto_forward == "on"
            if gains or (not past and _calendar_past_list(self_type, peer)):
                _role_guard(MORE_REACH)
            _replace_config(cfg_path, doc)
        cfg = core.load_config()  # a running agent rereads relay.json on its next pump (#589); no restart
    record_exclusions_for_inspection(cfg)
    p = cfg["peers"][a.fleet]
    print("peer %s: files=%s allow=%s type=%s auto_forward=%s" % (
        a.fleet, "on" if p["files"] else "off", ",".join(p["allow"]) or "none", core.type_label(p["type"]),
        core.auto_forward_label(p)))
    for line in core.auto_forward_unknown({"peers": {a.fleet: p}}):
        print("NOTE %s" % line)
    if p["auto_forward_only"] and not core.calendar_only(cfg, a.fleet):
        print("NOTE auto_forward=calendar limits nothing here: it is for a personal fleet's company peer, and this is "
              "%s and %s; see fleet relay type" % (core.type_label(cfg["self"].get("type")), core.type_label(p["type"])))
    refusal = core.auto_forward_refusal(cfg, a.fleet)
    if refusal:
        print("NOTE %s" % refusal)
    if allow_edit and not p["allow"]:
        print("NOTE peer %s now reaches no local lane; fleet relay peer %s --allow LANE or --allow-default opens it "
              "again" % (a.fleet, a.fleet))
    return 0


def _remove_peer(fleet):
    core = _core()
    got = core.remove_peer(fleet)

    def some(n, what):
        return "%d %s%s" % (n, what, "" if n == 1 else "s")

    print("OK removed peer %s%s: its key, lanes, settings and account claims are gone" % (
        fleet, " (and its older names %s)" % ", ".join(got["names"]) if got["names"] else ""))
    print("not sent any more: %s, %s; each sender is told" % (some(got["messages"], "message"),
                                                              some(got["transfers"], "file transfer")))
    if got["held"]:
        print("dropped: %s from it that still waited for an earlier one or for storage" % some(got["held"], "item"))
    if got["calls"] or got["items"]:
        print("back with this fleet's INBOX: %s, %s that waited for it" % (some(got["calls"], "live call"),
                                                                           some(got["items"], "mail or chat item")))
    if got["left"]:
        print("WARN %s could not be taken back now; run the same command again" % some(got["left"], "waiting item"))
    print("kept: the files it sent, inbox lines and message history. Anything it sends from now on is dropped")
    print("STILL TO DO by the relay's admin: %s is on the relay until it is revoked there, which ends its access for "
          "every fleet on it: fleet relay revoke %s%s --admin-token-file F" % (
              fleet, fleet, " --relay %s" % core.shown() if _many() else ""))
    print("to add it again, its key must be given again: fleet relay join --peer %s=PUB:LANE,LANE" % fleet)
    return 0


def _lane_list(value):
    """LANE[,LANE] as a list: names checked as lane names, order kept, repeats dropped, at least one."""
    import fleet_mesh as mesh
    out = []
    for n in (x.strip() for x in value.split(",")):
        if not n:
            continue
        try:
            mesh._check_name(n)
        except ValueError:
            raise AgentError("bad lane name %r: letters, digits, '.', '_' and '-' only" % n)
        if n not in out:
            out.append(n)
    if not out:
        raise AgentError("no lane names in %r: want LANE[,LANE]" % value)
    return out


def _edit_allow(peer, fleet, add, drop, default):
    """Apply one allow-list edit to the raw peer object; True when it changed. Refuses (AgentError) before any write."""
    if default:
        return peer.pop("allow", None) is not None
    if "allow" not in peer:
        raise AgentError("peer %s uses the default allow list (every desk plus every roster lane, read live); an "
                         "explicit list would narrow it to the names given, so nothing was changed. Set a list with "
                         "fleet relay join --peer %s=PUB:LANE,LANE, then add or drop names here" % (fleet, fleet))
    cur = list(peer["allow"])
    if add is not None:
        new = cur + [n for n in add if n not in cur]
    else:
        missing = [n for n in drop if n not in cur]
        if missing:
            raise AgentError("not on peer %s's allow list: %s (it has: %s); nothing was changed"
                             % (fleet, ", ".join(missing), ", ".join(cur) or "none"))
        new = [n for n in cur if n not in drop]
    if new == cur:
        return False
    peer["allow"] = new
    return True


def _config_lock():
    """relay/lock/config: every relay.json writer (init, join, peer, type, rename) holds it from its read to its
    write, so two edits never lose one (#519)."""
    return _core().config_lock()


def _replace_config(cfg_path, doc):
    """fleet_relay.replace_config: temp file (mode 600), checked with load_config, then moved into place; a refusal
    leaves relay.json as it was."""
    core = _core()
    try:
        core.replace_config(doc, cfg_path)
    except core.RelayError as e:
        raise AgentError("the edit would not load (%s); relay.json was left as it was" % e)


def cmd_type(argv):
    """fleet relay type [personal|company]: show, or record in relay.json self.type, whether this fleet is a personal
    or a company fleet (#577). Unset counts as company, the stricter one. Changes nothing else; calls no relay."""
    core = _core()
    ap = argparse.ArgumentParser(prog="fleet relay type")
    ap.add_argument("type", nargs="?", choices=core.FLEET_TYPES, help="record this fleet as personal or company")
    a = ap.parse_args(argv)
    cfg = core.load_config()  # refuses a broken relay.json before anything is written
    if a.type is not None:
        with _config_lock():  # read to write under the lock every relay.json writer takes (#519)
            cfg_path = core.config_path()
            with open(cfg_path) as f:
                doc = json.load(f)
            was = doc["self"].get("type")
            peers = doc.get("peers") if isinstance(doc.get("peers"), dict) else {}
            if (was == "personal" and a.type != "personal") or any(  # a company fleet gates no peer's auto forwarding
                    isinstance(p, dict) and not _calendar_past_list(was, p) and _calendar_past_list(a.type, p)
                    for p in peers.values()):
                _role_guard(MORE_REACH)
            doc["self"]["type"] = a.type
            _replace_config(cfg_path, doc)
        cfg = core.load_config()  # a running agent takes self.type on its next pump, like a peer setting (#589)
    print("fleet %s: type=%s" % (cfg["self"]["name"], core.type_label(cfg["self"]["type"])))
    return 0


# ---------------------------------------------------------------- rename this fleet (#722)

def _rename_pending(j):
    return bool(j) and not (j.get("steps") or {}).get("done")


def _rename_guard():
    """Refuse a plain start while a rename is half done: the agent would run with a name the relay no longer has."""
    j = _core().read_rename_journal()
    if _rename_pending(j):
        raise AgentError("a relay rename %s -> %s is half done; finish it with fleet relay rename %s %s --apply"
                         % (j["old"], j["new"], j["old"], j["new"]))


def _rename_client(cfg):
    """The client that calls /v1/rename: this fleet's own token, read from its file and kept in the object only."""
    return HttpRelayClient(cfg["relay"]["endpoint"], _core().relay_token(cfg),
                           trust_ca_file=cfg["relay"].get("trust_ca_file"))


class RenameRefused(AgentError):
    """The relay refused the rename for sure: nothing was renamed there, so the run can be undone locally."""


def _renamed_already(client, new, pub):
    """True when the relay roster lists NEW with this fleet's own public key (an earlier run's rename went through),
    False when it does not, None when the roster can't be read."""
    try:
        fleets = (client.roster() or {}).get("fleets") or []
    except Exception:  # noqa: BLE001  unreadable: the caller can't tell either way
        return None
    return any(isinstance(f, dict) and f.get("name") == new and f.get("pub") == pub for f in fleets)


def _rename_server(cfg, old, new, grace):
    """POST /v1/rename; a refusal names the reason and leaves everything local as it was. A repeat after the relay's
    alias ended answers 400 (same name): then NEW listed in /v1/roster with this fleet's own pub means it is done."""
    core = _core()
    client = _rename_client(cfg)
    try:
        return client.rename(new, grace)
    except Unreachable as e:
        raise AgentError("the relay did not answer (%s); run this again to finish the rename" % e)
    except core.RelayHTTPError as e:
        if e.status == 400:
            done = _renamed_already(client, new, core.public_key(core.relay_key(cfg)))
            if done:
                return {"ok": True, "old": old, "new": new, "grace_until": None}
            if done is None:
                raise AgentError("the relay answered 400 and its roster could not be read, so it is unclear whether "
                                 "an earlier run renamed this fleet; run this again")
        if e.status not in (400, 401, 403, 404, 409):
            raise AgentError("relay rename failed: the relay answered HTTP %s; run this again" % e.status)
        why = {404: "the relay is too old to rename a fleet; update the relay first",
               409: "the name %s is taken at the relay (a fleet or another fleet's alias)" % new,
               400: "the relay refused the request (bad name or grace)", 401: "the relay refused this fleet's token",
               403: "the relay refused this fleet's token"}.get(e.status, "the relay answered HTTP %s" % e.status)
        raise RenameRefused("relay rename refused: %s (HTTP %s)" % (why, e.status))


def _rename_plan(cfg, j, old, new, grace, running, sid):
    """The lines a dry run prints and --apply follows, each marked done or to do."""
    steps = (j or {}).get("steps") or {}
    mark = lambda k: "done" if steps.get(k) else "todo"  # noqa: E731
    if steps.get("stopped") or running:
        out = ["1 %s stop the relay agent (side %s) while the name changes" % (mark("stopped"), sid or "-")]
    else:
        out = ["1 skip the relay agent is not running"]
    out.append("2 %s relay %s: POST /v1/rename {\"new\": \"%s\"%s} with this fleet's own token" % (
        mark("server"), safe_url(cfg["relay"]["endpoint"]), new, ", \"grace_s\": %d" % grace if grace is not None else ""))
    out.append("3 %s relay.json: self.name %s -> %s; self.previous_names += %s until the relay drops the alias" % (
        mark("config"), old, new, old))
    peers = sorted(cfg["peers"])
    if not peers:
        out.append("4 skip no peers to notify")
    for p in peers:
        nid = ((j or {}).get("notices") or {}).get(p)
        ack = ((j or {}).get("acked") or {}).get(p) or {}
        state = ("acked %s" % ack["status"]) if ack.get("status") else ("queued %s" % nid if nid else "todo")
        out.append("4 %s notice to peer %s: sealed rename %s -> %s; its agent re-keys peers.%s as %s keeping allow, "
                   "files and account_claims" % (state, p, old, new, old, new))
    if (j or {}).get("agent_was_running") or running:
        out.append("5 %s start the relay agent as %s" % (mark("done"), new))
    else:
        out.append("5 skip the relay agent is not running; the notices go out when it starts (fleet relay start)")
    return out


def cmd_rename(argv):
    """fleet relay rename OLD NEW [--apply] [--grace SECONDS]: rename this fleet at the relay, in relay.json and at
    every peer. Dry run by default (reads only); --apply is safe to run again after a failure or crash."""
    core = _core()
    ap = argparse.ArgumentParser(prog="fleet relay rename")
    ap.add_argument("old", help="this fleet's current name")
    ap.add_argument("new", help="the new name")
    ap.add_argument("--apply", action="store_true", help="do it (default: print the plan and change nothing)")
    ap.add_argument("--grace", type=int, help="seconds the relay keeps OLD as an alias (default: the relay's maximum)")
    a = ap.parse_args(argv)
    old, new = a.old, a.new
    for n in (old, new):
        if not core.FLEET_NAME.fullmatch(n):
            raise AgentError("bad fleet name %r: [a-z0-9][a-z0-9-]{0,31}" % n)
    if old == new:
        raise AgentError("OLD and NEW are the same name")
    if a.grace is not None and a.grace < 0:
        raise AgentError("--grace must be 0 or more seconds")
    cfg = core.load_config()
    j = core.read_rename_journal()
    resuming = bool(j) and (j["old"], j["new"]) == (old, new)
    if j and not resuming and _rename_pending(j):
        raise AgentError("another rename %s -> %s is half done; finish it first: fleet relay rename %s %s --apply"
                         % (j["old"], j["new"], j["old"], j["new"]))
    me = cfg["self"]["name"]
    if me == new and not resuming:
        raise AgentError("this fleet is already %s (no rename journal for %s -> %s)" % (new, old, new))
    if me not in (old, new):
        raise AgentError("this fleet is %s, not %s" % (me, old))
    if new in cfg["peers"]:
        raise AgentError("%s is a peer fleet's name in relay.json" % new)
    d = agent_dir()
    r = _row(d)
    running = _alive(r)
    plan = _rename_plan(cfg, j if resuming else None, old, new, a.grace, running, (r or {}).get("id"))
    if not a.apply:
        print("DRY RUN fleet relay rename %s %s: nothing is changed; run again with --apply" % (old, new))
        for ln in plan:
            print("  " + ln)
        return 0
    if not resuming:
        j = {"old": old, "new": new, "started": _now_iso(), "steps": {}, "notices": {}, "acked": {},
             "agent_was_running": running, "parent": (r or {}).get("parent"), "bound": (r or {}).get("boundSec")}
        core.write_rename_journal(j)
    steps = j["steps"]
    if running and not j.get("agent_was_running"):
        j["agent_was_running"] = True
        core.write_rename_journal(j)
    if running:  # stop first: an agent sealing as OLD after the relay renamed would get every send refused (403)
        cmd_stop([])
        steps["stopped"] = _now_iso()
        core.write_rename_journal(j)
    end = time.monotonic() + _stop_wait()
    while _lock_busy(d) or _alive(_row(d)):  # the old agent ends its round first; nothing is renamed while it runs
        if time.monotonic() >= end:
            raise AgentError("the relay agent is still finishing a round; run this again in a minute")
        time.sleep(0.1)
    if not steps.get("server"):
        try:
            out = _rename_server(cfg, old, new, a.grace)
        except RenameRefused as e:  # nothing renamed at the relay: undo this run (journal, stopped agent) and say why
            os.unlink(core.rename_journal_path())
            if j.get("agent_was_running"):
                _rename_restart(d, j, r)
            raise AgentError("%s; nothing changed, the fleet is still %s" % (e, old))
        if out.get("old") != old or out.get("new") != new:
            raise AgentError("the relay renamed %s -> %s, not %s -> %s; nothing local changed" % (
                out.get("old"), out.get("new"), old, new))
        until = out.get("grace_until")
        j["grace_until"] = until if type(until) is int and until >= 0 else None
        steps["server"] = _now_iso()
        core.write_rename_journal(j)
        print("OK relay renamed %s -> %s (alias %s kept until %s)" % (old, new, old, _iso(j["grace_until"])))
    if not steps.get("config"):
        with _config_lock():
            path = core.config_path()
            with open(path) as f:
                doc = json.load(f)
            me_doc = doc["self"]
            prev = [p for p in me_doc.get("previous_names") or [] if isinstance(p, dict) and p.get("name") not in (old, new)]
            prev.append({"name": old, "until": j.get("grace_until")})
            me_doc["name"], me_doc["previous_names"] = new, prev
            _replace_config(path, doc)
            cfg = core.load_config()
        steps["config"] = _now_iso()
        core.write_rename_journal(j)
        print("OK relay.json self.name %s -> %s" % (old, new))
    cfg = core.load_config()
    pub = core.public_key(core.relay_key(cfg))
    for p in sorted(cfg["peers"]):
        ack = (j["acked"].get(p) or {}).get("status")
        if j["notices"].get(p) and (not steps.get("done") or ack == "delivered"):
            continue  # queued on this run's first pass; a run after the rename is done resends to the unacked ones
        j["notices"][p] = core.queue_rename_notice(cfg, p, old, new, j.get("grace_until"), pub)
        j["acked"].pop(p, None)
        core.write_rename_journal(j)
        print("OK queued the rename notice for peer %s (id %s)" % (p, j["notices"][p]))
    if not steps.get("done"):
        steps["notices"] = _now_iso()
        steps["done"] = _now_iso()
        core.write_rename_journal(j)
    if j.get("agent_was_running"):
        _rename_restart(d, j, r)
    elif not j.get("agent_was_running"):
        print("NOTE the relay agent was not running: the notices go out when it starts (fleet relay start)")
    print("OK fleet is now %s; peers re-key when their agents take the notice (fleet relay status shows the receipts)"
          % new)
    return 0


def _rename_restart(d, j, r):
    """Start the agent this rename stopped, under the name relay.json has now, and lift the stop hold."""
    if _alive(_row(d)):
        return
    os.makedirs(d, mode=0o700, exist_ok=True)
    with _change(d):
        _start(DEFAULT_WAIT, j.get("bound") or "12h", j.get("parent") or _restart_parent(r))
        for n in (HOLD, RESTARTS):
            try:
                os.unlink(os.path.join(d, n))
            except OSError:
                pass


def _iso(epoch):
    if type(epoch) is not int:
        return "-"
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def rename_status_lines():
    """fleet relay status lines for a rename: this fleet's own (journal, previous names) and its renamed peers."""
    core = _core()
    out = []
    try:
        j = core.read_rename_journal()
    except core.RelayError as e:
        return ["WARN %s" % e]
    if j:
        removed = core.removed_peers()
        peers = sorted(p for p, notice in j["notices"].items() if removed.get(p, {}).get("notice") != notice)
        acked = [p for p in peers if (j["acked"].get(p) or {}).get("status") == "delivered"]
        refused = ["%s (%s)" % (p, core.one_line(j["acked"][p].get("detail") or "refused", core.DETAIL_CAP)) for p in peers
                   if (j["acked"].get(p) or {}).get("status") == "refused"]
        if _rename_pending(j):
            left = [k for k in ("server", "config", "notices") if not j["steps"].get(k)]
            out.append("rename %s -> %s: PENDING (left: %s); finish with fleet relay rename %s %s --apply" % (
                j["old"], j["new"], ", ".join(left), j["old"], j["new"]))
        elif len(acked) < len(peers):
            out.append("rename %s -> %s: done here; peers re-keyed %d/%d (waiting: %s)%s" % (
                j["old"], j["new"], len(acked), len(peers),
                ", ".join(p for p in peers if p not in acked) or "none",
                "; refused: %s" % "; ".join(refused) if refused else ""))
        else:
            out.append("rename %s -> %s: done; every peer re-keyed (%d)" % (j["old"], j["new"], len(peers)))
    try:
        cfg = core.load_config()
    except core.RelayError:
        return out
    for p in cfg["self"].get("previous_names") or []:
        out.append("previous name %s: the relay keeps it as an alias until %s%s" % (
            p["name"], _iso(p.get("until")), "" if core._live(p) else " (ended)"))
    for o, rec in sorted((cfg.get("renamed_peers") or {}).items()):
        out.append("peer %s renamed itself %s (%s -> %s)" % (core.resolve_peer(cfg, o), _iso(rec.get("at")), o,
                                                              rec["new"]))
    return out


# ---------------------------------------------------------------- tick restart (#339)

HOLD = "hold"            # written by `fleet relay stop`, cleared by `fleet relay start`
RESTARTS = "restarts.json"  # {"n": restarts in a row that found the agent dead again, "at": epoch of the last}
RESTART_BASE_SEC = 60
RESTART_MAX_SEC = 3600
RESTART_GIVE_UP = 6


def _restart_wait(n):
    """Seconds to wait after the n-th failed restart in a row: 1m, 2m, 4m ... up to 1h."""
    return 0 if n <= 0 else min(RESTART_MAX_SEC, RESTART_BASE_SEC * 2 ** (n - 1))


def _restart_parent(r):
    """The lane the restarted agent is a side run of: the old parent while it is live in the roster, else ROUTE."""
    import fleet_mesh
    roster = fleet_mesh.load_roster()
    old = (r or {}).get("parent")
    if old and (roster.get(old) or {}).get("status") == "live":
        return old
    for n in (os.environ.get("FLEET_ROUTE"), "ROUTE", old):
        if n and n in roster:
            return n
    return None


def _stop_wait():
    """Seconds a tick waits for the old agent to finish its round; under fleet tick's 60 s for the whole relay step."""
    try:
        return float(os.environ.get("FLEET_RELAY_STOP_WAIT_S") or 30)
    except ValueError:
        return 30.0


def _stop_old(d, r, now):
    """The running agent has old code (#381): check that the new code could start, then end the old agent between two
    pump rounds. Returns (stopped, lines). SIGTERM to the agent alone, not its group (a lane reopen it started goes
    on), and never SIGKILL: the agent holds the signal while it writes, and its offsets, cursor and file transfers are
    on disk, so the new one goes on from there."""
    doc = _read_json(os.path.join(d, RESTARTS), {}) or {}
    if now - float(doc.get("at") or 0) < _restart_wait(int(doc.get("n") or 0)):
        return False, []
    disk = kit_fingerprint()
    try:
        _load()
        _core()._files()
        if not _restart_parent(r) and os.environ.get("FLEET_NAME") not in mesh.load_roster():
            raise AgentError("no lane in the roster to run it under")
    except Exception as e:  # a half-written module can raise anything; the running agent is better than none
        return False, ["WARN relay agent has old code, and the updated one could not start (%s: %s); the old one keeps "
                       "running" % (type(e).__name__, str(e)[:200])]
    if kit_fingerprint() != disk:  # still being written (a pull in progress): the next tick looks again
        return False, []
    mine = _side().whose(r)
    if mine is None:
        return False, ["WARN relay agent has old code, and pid %s can't be confirmed as the agent, so it was left alone; look at "
                       "it with ps" % r["pid"]]
    try:
        if mine:
            os.kill(int(r["pid"]), signal.SIGTERM)
    except ProcessLookupError:
        pass
    end = time.monotonic() + _stop_wait()
    while _lock_busy(d) or _alive(_row(d)):
        if time.monotonic() >= end:
            return False, ["RELAY the relay agent has old code and is still finishing a round; a later tick starts the "
                           "updated one"]
        time.sleep(0.1)
    return True, []


def tick_lines(now=None):
    """`fleet tick`'s relay restart: lines to print, [] when there is nothing to say. Restarts only an agent started
    before (relay/agent/side.json), never one held by `fleet relay stop` or stopped with `auth refused`.

    Dead (#339): backs off. A restart counts as failed when the next tick finds the agent dead again; attempts wait
    1m, 2m, 4m ... up to 1h; after 6 failed in a row it gives up with a WARN until `fleet relay start`.
    Alive with old code (#381): one restart per kit update (_stop_old), counted as the first attempt of that back-off.
    Writes nothing without relay.json."""
    if not os.path.isfile(os.path.join(_core().home(), "relay.json")):
        return []
    d = agent_dir()
    if not os.path.isfile(os.path.join(d, "side.json")) or os.path.exists(os.path.join(d, HOLD)):
        return []
    with _change(d, wait=0) as c:
        return _tick_locked(d, time.time() if now is None else now) if c.ok else []


def _tick_locked(d, now):
    rpath = os.path.join(d, RESTARTS)
    r = _row(d)
    updated = False
    if _alive(r) or _lock_busy(d):
        if _old_code(d, r):
            updated, lines = _stop_old(d, r, now)
            if not updated:
                return lines
        if os.path.exists(rpath):
            os.unlink(rpath)  # alive again: the failure count starts over
        if not updated:
            return []
    if os.path.exists(os.path.join(d, HOLD)):  # a `fleet relay stop` came while the old agent was ending
        return []
    if _status_of(d) == "auth refused":
        return ["WARN relay agent stopped: the relay refused its token (auth refused); fix the token, then "
                "run fleet relay start"]
    try:
        _rename_guard()
    except (AgentError, _core().RelayError) as e:
        return ["WARN relay agent not restarted: %s" % e]
    doc = _read_json(rpath, {}) or {}
    n, at = int(doc.get("n") or 0), float(doc.get("at") or 0)
    if n >= RESTART_GIVE_UP:
        return ["WARN relay agent down: gave up after %d restarts in a row; see %s, then run fleet relay start"
                % (n, os.path.join(d, "log"))]
    if now - at < _restart_wait(n):
        return []
    bound = (r or {}).get("boundSec") or "12h"
    _write_atomic(rpath, json.dumps({"n": n + 1, "at": now}) + "\n")
    import contextlib
    import io
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            sid, pid = _start(DEFAULT_WAIT, bound, _restart_parent(r))
    except (AgentError, _core().RelayError) as e:
        return ["WARN relay agent restart failed (%d of %d): %s" % (n + 1, RESTART_GIVE_UP, e)]
    why = " on the updated kit code" if updated else ""
    return ["RELAY restarted the relay agent%s (side %s pid=%s)" % (why, sid, pid)]


def cmd_tick(argv):
    argparse.ArgumentParser(prog="fleet relay tick").parse_args(argv)
    for ln in tick_lines():
        print(ln)


# ---------------------------------------------------------------- which relay a command is for (#888)

ASIDE = ("start", "stop", "restart", "tick")       # without --relay: every relay, each in its own process
LOOK = ("status", "ls", "check")                   # without --relay: every relay, one after the other
ONE = ("rename", "pub", "admit", "revoke")         # with several relays these must name one
EACH_WAIT_S = 120
TICK_WAIT_S = 45  # under the 60 s `fleet tick` gives this command


def _labels():
    """The relays this box has: the joined ones, and any whose agent ran before its relay.json was moved away."""
    core = _core()
    have = core.relays()
    try:
        found = sorted(os.listdir(core.relays_root()))
    except OSError:
        found = []
    for label in [""] + [n for n in found if core.FLEET_NAME.fullmatch(n) and n != core.DEFAULT_RELAY]:
        with core.on_relay(label):
            if label not in have and os.path.exists(os.path.join(agent_dir(), "side.json")):
                have.append(label)
    return sorted(have)


def _many():
    """True when anything but the plain single relay is here: output then names the relay."""
    return _labels() not in ([], [""])


_HINT = re.compile(r"\bfleet relay (join|start|stop|status|restart|peer|rename|type|tick)(?![\w-])(?!(?: [a-z0-9-]+)? --relay)")


def hint(text):
    """With more than the first relay here, name the current relay in a line for the human: `fleet relay start` gets
    its --relay, `relay agent` its label. `fleet relay admit` lines go to the relay's admin and stay as they are."""
    if not _many():
        return text
    label = _core().shown()
    text = _HINT.sub(lambda m: "%s --relay %s" % (m.group(0), label), text)
    return re.sub(r"(?<!OK )\brelay agent\b(?! \()", "relay agent (%s)" % label, text)


class _Hints:
    """stdout, with hint() applied to what is written."""

    def __init__(self, out):
        self.out = out

    def write(self, text):
        return self.out.write(hint(text))

    def __getattr__(self, name):
        return getattr(self.out, name)


def _on(label, fn, argv):
    """Run one command on one relay; its errors name that relay."""
    core = _core()
    with core.on_relay(label):
        try:
            return fn(argv) or 0
        except (AgentError, core.RelayError, ValueError) as e:
            raise AgentError(hint(str(e)))


def _take_relay(argv):
    """(argv without --relay LABEL, LABEL or None)."""
    out, label, it = [], None, iter(argv)
    for a in it:
        if a == "--relay":
            label = next(it, "")
        elif a.startswith("--relay="):
            label = a[len("--relay="):]
        else:
            out.append(a)
    return out, label


def _aside(verb, argv, labels):
    """The same command for each relay at once, each in a process of its own, so a relay that is down, stuck or badly
    configured never holds up another. Prints each one's lines; 1 when one failed."""
    core = _core()
    runs = [(label, subprocess.Popen([sys.executable, os.path.abspath(__file__), verb, "--relay", core.shown(label)] + argv,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            for label in labels]
    wait = TICK_WAIT_S if verb == "tick" else EACH_WAIT_S
    failed, idle, end = 0, 0, time.monotonic() + wait
    for label, p in runs:
        try:
            out, err = p.communicate(timeout=max(1, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            out, err = "", "FAIL relay %s: no answer within %ds\n" % (core.shown(label), wait)
        if p.returncode and ("already running" in err or "is not running" in err):
            idle += 1  # nothing to do for this one; a failure only when that is so for all
            out, err = out + err.replace("FAIL ", "NOTE ", 1), ""
        elif p.returncode:
            failed += 1
        sys.stdout.write(out)
        sys.stdout.flush()
        sys.stderr.write(err)
    return 1 if failed or idle == len(runs) else 0


def _look(verb, argv, labels):
    code = 0
    for label in labels:
        try:
            if verb == "check":
                _on(label, _core().main, [verb] + argv)
            else:
                _on(label, COMMANDS[verb], argv)
        except Exception as e:  # whatever is wrong with one relay, the others are still shown
            sys.stderr.write("FAIL relay %s: %s\n" % (_core().shown(label), e))
            code = 1
    return code


def _peer_relay(argv):
    """(label, argv) for `fleet relay peer FLEET[:LABEL] ...` without --relay: the one relay that has the peer."""
    ap = argparse.ArgumentParser(prog="fleet relay peer", add_help=False)
    ap.add_argument("fleet", nargs="?")
    for o in ("--files", "--renamed-to", "--type", "--auto-forward", "--allow", "--disallow"):
        ap.add_argument(o)
    ap.add_argument("--allow-default", action="store_true")
    ap.add_argument("--remove", action="store_true")
    target = ap.parse_known_args(argv)[0].fleet
    if not target:
        return None, argv
    core = _core()
    fleet, sep, label = target.partition(":")
    if sep:
        argv = [fleet if x == target else x for x in argv]
    return core.pick_relay(fleet, core.check_label(label) if sep else None), argv


def _dispatch(verb, argv, named):
    """Run `verb` on the relay(s) it is for. `named` is the --relay value, or None."""
    core = _core()
    labels = _labels()
    fn = COMMANDS.get(verb) or (lambda a: core.main([verb] + a))
    if named is not None:
        label = core.check_label(named)
        if label and label not in labels and verb not in ("init", "join"):
            raise AgentError("no relay %s here (relays: %s); join it with fleet relay join --relay %s"
                             % (label, ", ".join(core.shown(x) for x in labels) or "none", label))
        return _on(label, fn, argv)
    if verb in ("init", "join"):
        return _on("", fn, argv)
    if verb == "messages":  # one merged list over every relay, newest first (#954)
        return cmd_messages(argv, labels or [""])
    if len(labels) < 2:
        if verb == "peer":
            label, argv = _peer_relay(argv)
            return _on(labels[0] if label is None and labels else label or "", fn, argv)
        return _on(labels[0] if labels else "", fn, argv)
    if verb == "peer":
        label, argv = _peer_relay(argv)
        return _on(label or "", fn, argv)
    if verb in ASIDE:
        return _aside(verb, argv, labels)
    if verb in LOOK or (verb == "type" and not argv):
        return _look(verb, argv, labels)
    raise AgentError("this fleet is on %d relays (%s); say which one: fleet relay %s --relay LABEL ..."
                     % (len(labels), ", ".join(core.shown(x) for x in labels), verb))


COMMANDS = {"init": cmd_init, "join": cmd_join, "start": cmd_start, "ls": cmd_ls, "stop": cmd_stop, "status": cmd_status,
            "admit": cmd_admit, "revoke": cmd_revoke, "peer": cmd_peer, "restart": cmd_restart, "tick": cmd_tick, "rename": cmd_rename, "type": cmd_type,
            "messages": cmd_messages}
USAGE = ("usage: fleet relay COMMAND [--relay LABEL] ...   (LABEL: a further relay; `default` is the first one)\n"
         "  join --name N --endpoint URL [--peer F=PUB[:LANES]] [--admin-token-file F] [--cloudflare] "
         "[--no-tools] [--start] [--trust-ca-file PEM] | init --name N --endpoint URL [--trust-ca-file PEM] | start [--wait S] [--bound 12h] | restart [--dry-run] [--wait S] | ls | status | stop | tick | "
         "messages [--json] [--limit N] [--since DUR] | "
         "admit --admin-token-file F [--name N --pub B64 --token-sha256 HEX|--token-file F] [--trust-ca-file PEM] | "
         "revoke NAME --admin-token-file F [--trust-ca-file PEM] | peer FLEET [--files on|off] [--renamed-to NEW] [--type personal|company] [--auto-forward on|off|calendar] [--allow LANE,LANE | --disallow LANE,LANE | --allow-default | --remove] | "
         "type [personal|company] | rename OLD NEW [--apply] [--grace S] | send PEER[:LABEL]|NAME@PEER[:LABEL] TEXT|- [--from NAME] |\n"
         "  send-file [LANE@]FLEET[:LABEL] PATH... [--from LANE] [--wait S] | pub | check | account-owner < ACCOUNT\n")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    named = None
    if argv[:1] and argv[0] not in ("send", "send-file", "account-owner"):
        argv, named = _take_relay(argv)
    if argv[:1] == ["_run"]:
        if named is not None:
            _core().use_relay(_core().check_label(named))
        return run_main(argv[1:])
    if argv[:1] == ["account-owner"]:
        from fleet_accounts import cli
        return cli(argv[1:])
    if argv[:1] == ["send-file"]:  # chunked file transfer to LANE@FLEET (#335); the running agent carries it
        _core()
        import fleet_relay_file
        return fleet_relay_file.cli(argv[1:])
    core = _core()
    if not argv or argv[0] not in COMMANDS and argv[0] not in ("pub", "check"):
        if argv[:1] in (["-h"], ["--help"], ["help"]):
            sys.stdout.write(USAGE)
            return 0
        if argv[:1] == ["send"]:  # fleet_relay's own
            try:
                return core.main(argv)
            except (core.RelayError, ValueError) as e:
                sys.stderr.write("FAIL %s\n" % e)
                return 1
        sys.stderr.write(USAGE)
        return 2
    plain, sys.stdout = sys.stdout, _Hints(sys.stdout)
    try:
        return _dispatch(argv[0], argv[1:], named)
    except (AgentError, core.RelayError) as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    except ValueError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    finally:
        sys.stdout = plain


if __name__ == "__main__":
    sys.exit(main())
