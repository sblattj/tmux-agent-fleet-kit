#!/usr/bin/env python3
"""fleet relay server: the store-and-forward HTTP relay fleets reach outbound only (issue #93).

  python3 lib/fleet_relay_server.py --data DIR [--port 8080] [--bind 127.0.0.1] [--admin-token-file PATH] [--ttl 604800]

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
  GET  /v1/roster                       admitted fleets {name, pub, admitted_at}
  POST /v1/admin/fleets {name,pub,token_sha256}   admit or update a fleet (admin token)
  DELETE /v1/admin/fleets/<name>        revoke a fleet (admin token)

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

BODY_LIMIT = 65536
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MESSAGE_ID = re.compile(r"[0-9a-f]{32}")
TOKEN_HASH = re.compile(r"[0-9a-f]{64}")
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
    def __init__(self, data_dir, ttl, admin_token):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl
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

    def admit(self, obj):
        name, pub, token_hash = (obj.get(field) for field in ("name", "pub", "token_sha256"))
        if not matches(NAME, name) or base64_size(pub) != 32 or not matches(TOKEN_HASH, token_hash):
            raise RequestError(400, "Invalid fleet")
        if hmac.compare_digest(token_hash, self.admin_hash):
            raise RequestError(400, "Token already assigned")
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
        if not result.rowcount:
            raise RequestError(404, "Unknown fleet")
        self.changed.notify_all()
        return {"ok": True}

    def roster(self):
        rows = self.db.execute("SELECT name, pub, admitted_at FROM fleets ORDER BY name")
        return {"fleets": [
            {"name": name, "pub": pub, "admitted_at": admitted_at}
            for name, pub, admitted_at in rows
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
        if not matches(NAME, recipient) or not self.db.execute(
            "SELECT 1 FROM fleets WHERE name = ?", (recipient,)
        ).fetchone():
            raise RequestError(404, "Unknown recipient")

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
                return {
                    "messages": [dict(json.loads(envelope), cursor=cursor) for cursor, envelope in rows],
                    "cursor": rows[-1][0],
                }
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
        route = (method, url.path)
        fleet_routes = {
            ("POST", "/v1/send"), ("GET", "/v1/recv"), ("POST", "/v1/ack"), ("GET", "/v1/roster"),
        }
        if not (admit or revoke or route in fleet_routes):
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

        if admit or revoke:
            relay.require_admin(token_hash)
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
    a = ap.parse_args(argv)
    os.umask(0o077)
    if not a.data:
        raise SystemExit("--data DIR (or RELAY_DATA_DIR) is required")
    if a.ttl <= 0:
        raise SystemExit("--ttl must be positive")
    relay = Relay(Path(a.data), a.ttl, _admin_token(a.admin_token_file))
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
