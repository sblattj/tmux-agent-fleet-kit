#!/usr/bin/env python3
"""fleet relay server: the store-and-forward HTTP relay fleets reach outbound only (issue #93).

  python3 lib/fleet_relay_server.py --data DIR [--port 8080] [--bind 127.0.0.1] [--admin-token-file PATH] [--ttl 604800]
                                    [--rename-grace 604800]

Python 3.9+ stdlib only (sqlite3 + http.server). The same file is the relay a host can run (any box both fleets reach over
HTTPS, behind a TLS proxy) and the relay the tests run on loopback; deploy/relay/cloudflare holds a Worker that speaks
the same protocol. It runs on the relay host only: a fleet never
runs it and never opens a listening socket; each fleet's relay agent (lib/fleet_relay_agent.py) reaches it outbound.

Wire protocol v1 (all JSON; every route but /v1/health needs `Authorization: Bearer <token>`):
  GET  /v1/health                       {"ok":true}
  POST /v1/send   {v,id,from,to,ts,eph,nonce,ct}   -> {"ok":true,"id"} (+ "dup":true when id was seen in the TTL)
       401 bad token, 413 body > 64 KiB, 400 malformed, 403 from != the token's fleet, 404 unknown recipient
  GET  /v1/recv?after=C&wait=S          the token's fleet's unacked messages with cursor > C, oldest first, max 100;
                                        held open up to S (cap 25) seconds when none -> {"messages":[..],"cursor"}
  POST /v1/ack    {"cursor":C}          drops this fleet's messages with cursor <= C
  GET  /v1/roster                       admitted fleets {name, pub, admitted_at} + live aliases {name, alias_of, until}
  POST /v1/rename {new[,grace_s]}       rename the token's fleet OLD -> NEW (issue #722)
                                        -> {"ok":true,"old","new","grace_until"}; 409 NEW taken, 400 bad name/grace_s
  POST /v1/admin/fleets {name,pub,token_sha256}   admit or update a fleet (admin token); 409 for a live alias
  POST /v1/admin/fleets/<OLD>/rename {new[,grace_s]}   the same rename by the admin token; 404 unknown OLD
  DELETE /v1/admin/fleets/<name>        revoke a fleet and its aliases (admin token)

Rename (#722): the fleet keeps its token, pub and queued mail (same cursors) under NEW. For grace_s seconds (default and
max --rename-grace, 7 days; 0 = no alias) OLD stays an alias: a send to OLD is stored for NEW with the envelope
unchanged (its header is sealed, so `to` stays OLD), and /v1/recv adds `from_now: NEW` to a message whose `from` is a
live alias. After the grace the alias is dropped: a send to OLD is 404 and the name is free again. A repeat of a
finished rename answers ok with the same old/new and grace_until while the alias lives (400 after, or with grace_s 0). A->B->C leaves A and B aliases of C; renaming back
into your own alias drops it.

The relay sees ciphertext only (eph/nonce/ct are sealed by the sending fleet for the receiving fleet), stores only the
SHA-256 of each token, never logs a body, and drops unacked messages after the TTL (default 7 days).
The admin token is read from --admin-token-file, or from RELAY_ADMIN_TOKEN (popped from the environment at start,
for hosts that inject secrets as env, e.g. a container platform); it never goes on argv.
On start it prints `PORT <n>` then `READY` on stdout once it accepts requests (port 0 picks a free port).
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import socketserver
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

BODY_LIMIT = 65536
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MESSAGE_ID = re.compile(r"[0-9a-f]{32}")
TOKEN_HASH = re.compile(r"[0-9a-f]{64}")
DEFAULT_RENAME_GRACE = 604800
ENVELOPE_FIELDS = ("v", "id", "from", "to", "ts", "eph", "nonce", "ct")


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def base64_size(value):
    if not isinstance(value, str):
        return -1
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return -1
    # validate=True can accept extra padding or a trailing newline in some versions.
    padded = base64.b64encode(raw).decode("ascii")
    if value.count("=") != padded.count("=") or len(value) != len(padded):
        return -1
    return len(raw)


def reject_constant(_):
    raise ValueError("Invalid JSON constant")


class Relay:
    def __init__(self, data_dir, ttl, admin_token, rename_grace=DEFAULT_RENAME_GRACE):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl
        self.rename_grace = rename_grace
        self.admin_hash = digest(admin_token)
        self.changed = threading.Condition()
        self.db = sqlite3.connect(data_dir / "relay.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA temp_store = MEMORY")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS fleets (
                name TEXT PRIMARY KEY,
                pub TEXT NOT NULL,
                token_sha256 TEXT UNIQUE NOT NULL,
                admitted_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                cursor TEXT UNIQUE,
                recipient TEXT NOT NULL REFERENCES fleets(name) ON DELETE CASCADE,
                envelope TEXT NOT NULL,
                expires REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS messages_recipient_cursor
                ON messages(recipient, cursor);
            CREATE INDEX IF NOT EXISTS messages_expiry ON messages(expires);
            CREATE TABLE IF NOT EXISTS accepted (
                id TEXT PRIMARY KEY,
                expires REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS accepted_expiry ON accepted(expires);
            CREATE TABLE IF NOT EXISTS aliases (
                name TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                expires REAL NOT NULL,
                created REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS aliases_target ON aliases(target);
        """)

    def fleet(self, token_hash):
        if token_hash is not None and not hmac.compare_digest(token_hash, self.admin_hash):
            row = self.db.execute(
                "SELECT name FROM fleets WHERE token_sha256 = ?", (token_hash,)
            ).fetchone()
            if row is not None:
                return row[0]
        raise RequestError(401, "Unauthorized")

    def require_admin(self, token_hash):
        if token_hash is None or not hmac.compare_digest(token_hash, self.admin_hash):
            raise RequestError(401, "Unauthorized")

    def is_fleet(self, name):
        return self.db.execute("SELECT 1 FROM fleets WHERE name = ?", (name,)).fetchone() is not None

    def alias(self, name, now=None):
        """The live alias row (target, expires) for a former name, or None (expired rows are dropped lazily)."""
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("DELETE FROM aliases WHERE expires <= ?", (now,))
        return self.db.execute("SELECT target, expires FROM aliases WHERE name = ?", (name,)).fetchone()

    def rename(self, old, obj):
        new, grace = obj.get("new"), obj.get("grace_s", self.rename_grace)
        if not matches(NAME, new):
            raise RequestError(400, "Invalid name")
        if type(grace) is not int or not 0 <= grace <= self.rename_grace:
            raise RequestError(400, "Invalid grace_s")
        now = time.time()
        if not self.is_fleet(old):
            # A repeat of an admin rename that already moved OLD answers like the first one did.
            row = self.alias(old, now) if matches(NAME, old) else None
            if row is not None and row[0] == new:
                return {"ok": True, "old": old, "new": new, "grace_until": int(row[1])}
            raise RequestError(404, "Unknown fleet")
        if new == old:
            # A repeat after success: the token is already NEW; answer with the rename that got it there.
            row = self.db.execute(
                "SELECT name, expires FROM aliases WHERE target = ? AND expires > ? ORDER BY created DESC LIMIT 1",
                (new, now)).fetchone()
            if row is None:
                raise RequestError(400, "Same name")
            return {"ok": True, "old": row[0], "new": new, "grace_until": int(row[1])}
        if self.is_fleet(new):
            raise RequestError(409, "Name taken")
        row = self.alias(new, now)
        if row is not None and row[0] != old:
            raise RequestError(409, "Name taken")
        with self.db:
            self.db.execute("DELETE FROM aliases WHERE name = ?", (new,))
            # messages.recipient references fleets(name) with no ON UPDATE action: defer the check to COMMIT,
            # when both tables name NEW.
            self.db.execute("PRAGMA defer_foreign_keys = ON")
            self.db.execute("UPDATE fleets SET name = ? WHERE name = ?", (new, old))
            self.db.execute("UPDATE messages SET recipient = ? WHERE recipient = ?", (new, old))
            self.db.execute("UPDATE aliases SET target = ? WHERE target = ?", (new, old))
            if grace:
                self.db.execute("INSERT INTO aliases VALUES (?, ?, ?, ?)", (old, new, now + grace, now))
        self.changed.notify_all()
        return {"ok": True, "old": old, "new": new, "grace_until": int(now + grace)}

    def admit(self, obj):
        name, pub, token_hash = (obj.get(field) for field in ("name", "pub", "token_sha256"))
        if not matches(NAME, name) or base64_size(pub) != 32 or not matches(TOKEN_HASH, token_hash):
            raise RequestError(400, "Invalid fleet")
        if hmac.compare_digest(token_hash, self.admin_hash):
            raise RequestError(400, "Token already assigned")
        if self.alias(name) is not None:
            raise RequestError(409, "Name reserved by a renamed fleet")
        try:
            with self.db:
                self.db.execute("""
                    INSERT INTO fleets VALUES (?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        pub = excluded.pub, token_sha256 = excluded.token_sha256
                """, (name, pub, token_hash, int(time.time())))
        except sqlite3.IntegrityError:
            raise RequestError(400, "Token already assigned") from None
        self.changed.notify_all()
        return {"ok": True}

    def revoke(self, name):
        with self.db:
            result = self.db.execute("DELETE FROM fleets WHERE name = ?", (name,))
            self.db.execute("DELETE FROM aliases WHERE target = ?", (name,))
        if not result.rowcount:
            raise RequestError(404, "Unknown fleet")
        self.changed.notify_all()
        return {"ok": True}

    def roster(self):
        now = time.time()
        rows = self.db.execute("SELECT name, pub, admitted_at FROM fleets ORDER BY name").fetchall()
        aliases = self.db.execute(
            "SELECT name, target, expires FROM aliases WHERE expires > ? ORDER BY name", (now,)).fetchall()
        return {"fleets": [
            {"name": name, "pub": pub, "admitted_at": admitted_at}
            for name, pub, admitted_at in rows
        ], "aliases": [
            {"name": name, "alias_of": target, "until": int(expires)} for name, target, expires in aliases
        ]}

    def send(self, sender, obj):
        if (type(obj.get("v")) is not int or obj["v"] != 1
                or not matches(MESSAGE_ID, obj.get("id"))
                or type(obj.get("ts")) is not int
                or not isinstance(obj.get("from"), str) or not isinstance(obj.get("to"), str)
                or base64_size(obj.get("eph")) != 32 or base64_size(obj.get("nonce")) != 12
                or base64_size(obj.get("ct")) < 16):
            raise RequestError(400, "Invalid envelope")
        if obj["from"] != sender:
            raise RequestError(403, "Sender does not match bearer")
        # Admitted names are ASCII. Checking the pattern also avoids passing
        # arbitrary Unicode strings to SQLite's text binding.
        recipient = obj["to"]
        if not matches(NAME, recipient):
            raise RequestError(404, "Unknown recipient")
        if not self.is_fleet(recipient):
            # A former name in its grace period: store for the fleet it became, envelope unchanged.
            row = self.alias(recipient)
            if row is None:
                raise RequestError(404, "Unknown recipient")
            recipient = row[0]

        msg_id = obj["id"]
        now = time.time()
        expires = now + self.ttl
        result = {"ok": True, "id": msg_id}
        with self.db:
            self.db.execute("DELETE FROM accepted WHERE expires <= ?", (now,))
            self.db.execute("DELETE FROM messages WHERE expires <= ?", (now,))
            inserted = self.db.execute("INSERT OR IGNORE INTO accepted VALUES (?, ?)", (msg_id, expires))
            if not inserted.rowcount:
                return {**result, "dup": True}
            envelope = json.dumps({field: obj[field] for field in ENVELOPE_FIELDS}, separators=(",", ":"))
            inserted = self.db.execute(
                "INSERT INTO messages(recipient, envelope, expires) VALUES (?, ?, ?)",
                (recipient, envelope, expires),
            )
            self.db.execute(
                "UPDATE messages SET cursor = ? WHERE seq = ?",
                (f"{inserted.lastrowid:020d}", inserted.lastrowid),
            )
        self.changed.notify_all()
        return result

    def receive(self, token_hash, after, wait):
        deadline = time.monotonic() + wait
        while True:
            recipient = self.fleet(token_hash)
            rows = self.db.execute("""
                SELECT cursor, envelope FROM messages
                WHERE recipient = ? AND cursor > CAST(? AS TEXT) AND expires > ?
                ORDER BY cursor LIMIT 100
            """, (recipient, after.encode("utf-8", "surrogatepass"), time.time())).fetchall()
            if rows:
                now = time.time()
                messages = []
                for cursor, envelope in rows:
                    msg = dict(json.loads(envelope), cursor=cursor)
                    renamed = self.db.execute(
                        "SELECT target FROM aliases WHERE name = ? AND expires > ?", (msg.get("from"), now)
                    ).fetchone()
                    if renamed is not None:
                        msg["from_now"] = renamed[0]
                    messages.append(msg)
                return {"messages": messages, "cursor": rows[-1][0]}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"messages": [], "cursor": after}
            self.changed.wait(remaining)

    def ack(self, recipient, obj):
        cursor = obj.get("cursor")
        if not isinstance(cursor, str):
            raise RequestError(400, "Invalid cursor")
        with self.db:
            self.db.execute(
                "DELETE FROM messages WHERE recipient = ? AND cursor <= CAST(? AS TEXT)",
                (recipient, cursor.encode("utf-8", "surrogatepass")),
            )
        return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    # Close each request so an early error can leave the request body unread.
    timeout = 10

    def log_message(self, fmt, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(code, {"error": "Invalid HTTP request" if code < 500 else "HTTP error"})

    def respond(self, status, obj):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_chunked(self):
        body = bytearray()
        while True:
            line = self.rfile.readline(8192)
            size = line.split(b";", 1)[0].strip()
            if not line.endswith(b"\r\n") or not re.fullmatch(rb"[0-9a-fA-F]+", size):
                raise RequestError(400, "Invalid chunk")
            length = int(size, 16)
            if len(body) + length > BODY_LIMIT:
                raise RequestError(413, "Body too large")
            if length == 0:
                # Consume optional trailers through the final blank line.
                for _ in range(100):
                    trailer = self.rfile.readline(8192)
                    if trailer == b"\r\n":
                        return body
                    if not trailer.endswith(b"\r\n"):
                        break
                raise RequestError(400, "Invalid chunk trailers")
            chunk = self.rfile.read(length + 2)
            if len(chunk) != length + 2 or not chunk.endswith(b"\r\n"):
                raise RequestError(400, "Invalid chunk")
            body.extend(chunk[:-2])

    def read_json(self):
        encoding = self.headers.get("Transfer-Encoding")
        lengths = self.headers.get_all("Content-Length", [])
        if encoding:
            if encoding.lower() != "chunked" or lengths:
                raise RequestError(400, "Invalid body framing")
            raw = self.read_chunked()
        else:
            length = lengths[0] if len(lengths) == 1 else ""
            if not re.fullmatch(r"[0-9]+", length):
                raise RequestError(400, "Invalid content length")
            digits = length.lstrip("0")
            if len(digits) > 5 or int(digits or "0") > BODY_LIMIT:
                raise RequestError(413, "Body too large")
            size = int(digits or "0")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise RequestError(400, "Incomplete body")
        try:
            obj = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
        except (ValueError, RecursionError):
            raise RequestError(400, "Invalid JSON body") from None
        if not isinstance(obj, dict):
            raise RequestError(400, "Expected a JSON object")
        return obj

    def route(self):
        url = urlsplit(self.path)
        method = self.command
        if (method, url.path) == ("GET", "/v1/health"):
            return {"ok": True}
        admit = (method, url.path) == ("POST", "/v1/admin/fleets")
        revoke = method == "DELETE" and re.fullmatch(r"/v1/admin/fleets/([^/]+)", url.path)
        admin_rename = method == "POST" and re.fullmatch(r"/v1/admin/fleets/([^/]+)/rename", url.path)
        route = (method, url.path)
        fleet_routes = {
            ("POST", "/v1/send"), ("GET", "/v1/recv"), ("POST", "/v1/ack"), ("GET", "/v1/roster"),
            ("POST", "/v1/rename"),
        }
        if not (admit or revoke or admin_rename or route in fleet_routes):
            raise RequestError(404, "Unknown route")

        relay = self.server.relay
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        # HTTP headers are parsed as ISO-8859-1. Decode the bearer bytes as
        # UTF-8 before hashing so admission and wire authentication agree.
        try:
            token = token.encode("latin-1").decode("utf-8")
        except UnicodeError:
            token = ""
        token_hash = digest(token) if scheme.lower() == "bearer" and token else None

        if admit or revoke or admin_rename:
            relay.require_admin(token_hash)
            if admin_rename:
                obj = self.read_json()
                with relay.changed:
                    return relay.rename(admin_rename[1], obj)
            if admit:
                obj = self.read_json()
                with relay.changed:
                    return relay.admit(obj)
            with relay.changed:
                return relay.revoke(revoke[1])

        # Authorize before reading any body, and recheck once the body has
        # arrived so a concurrent rotation or revocation takes effect.
        with relay.changed:
            relay.fleet(token_hash)
        if method == "POST":
            obj = self.read_json()
            with relay.changed:
                fleet = relay.fleet(token_hash)
                if url.path == "/v1/send":
                    return relay.send(fleet, obj)
                if url.path == "/v1/rename":
                    return relay.rename(fleet, obj)
                return relay.ack(fleet, obj)
        with relay.changed:
            if url.path == "/v1/roster":
                relay.fleet(token_hash)
                return relay.roster()
            query = parse_qs(url.query, keep_blank_values=True)
            after = query.get("after", [""])[0]
            wait = query.get("wait", ["0"])[0]
            if not re.fullmatch(r"[0-9]+", wait):
                raise RequestError(400, "Invalid wait")
            digits = wait.lstrip("0")
            seconds = 25 if len(digits) > 2 else min(int(digits or "0"), 25)
            return relay.receive(token_hash, after, seconds)

    def dispatch(self):
        try:
            try:
                result = self.route()
            except RequestError as exc:
                self.respond(exc.status, {"error": str(exc)})
            except Exception:
                # Never log exception details derived from a request.
                self.log_error("Relay request failed")
                self.respond(500, {"error": "Internal relay error"})
            else:
                self.respond(200, result)
        except OSError:
            # A disconnected client can retry the original envelope.
            pass

    do_GET = do_POST = do_DELETE = do_HEAD = do_PUT = do_PATCH = do_OPTIONS = dispatch
    do_TRACE = do_CONNECT = dispatch


def _admin_token(path):
    if path:
        st = os.stat(path)
        if st.st_mode & 0o077:
            raise SystemExit("admin token file must not be readable by group or others (chmod 600)")
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
        os.environ.pop("RELAY_ADMIN_TOKEN", None)
    else:
        token = os.environ.pop("RELAY_ADMIN_TOKEN", "").strip()
    if not token:
        raise SystemExit("an admin token is required: --admin-token-file PATH (or RELAY_ADMIN_TOKEN on a container host)")
    return token


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # http.server.HTTPServer.server_bind calls socket.getfqdn(host), a reverse DNS lookup that took 35 s per
        # start on GitHub's macOS runners (#366, the same trap as #218). The name is only used in logs, so keep
        # the address.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="fleet_relay_server.py", description="fleet-to-fleet store-and-forward relay")
    ap.add_argument("--data", default=os.environ.get("RELAY_DATA_DIR"), help="state dir (relay.sqlite3 lives here)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    ap.add_argument("--bind", default=os.environ.get("RELAY_BIND", "127.0.0.1"))
    ap.add_argument("--admin-token-file", default=os.environ.get("RELAY_ADMIN_TOKEN_FILE"))
    ap.add_argument("--ttl", type=int, default=int(os.environ.get("RELAY_TTL_SECONDS", "604800")))
    ap.add_argument("--rename-grace", type=int,
                    default=int(os.environ.get("RELAY_RENAME_GRACE_SECONDS", str(DEFAULT_RENAME_GRACE))),
                    help="seconds a renamed fleet's old name stays an alias (default and max per rename; 7 days)")
    a = ap.parse_args(argv)
    os.umask(0o077)
    if not a.data:
        raise SystemExit("--data DIR (or RELAY_DATA_DIR) is required")
    if a.ttl <= 0:
        raise SystemExit("--ttl must be positive")
    if a.rename_grace < 0:
        raise SystemExit("--rename-grace must not be negative")
    relay = Relay(Path(a.data), a.ttl, _admin_token(a.admin_token_file), a.rename_grace)
    with Server((a.bind, a.port), Handler) as server:
        server.relay = relay
        print("PORT %d" % server.server_address[1], flush=True)
        print("READY", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
