"""An in-process fake of the fleet relay (issue #93) for the tests: no listening socket, no thread.

It keeps the semantics of the relay wire protocol (INTERFACES.md, "Fleet-to-fleet relay"): bearer tokens stored as
SHA-256 only and mapped to a fleet, send with dup detection by id, recv per recipient with an increasing string
cursor, ack deleting up to a cursor, and the 401 / 403 / 404 / 400 checks. FakeClient(relay, token) is the client
object fleet_relay.pump_once() drives, the same shape as the HTTP client the relay agent uses.

Hooks make the failure cases possible: duplicate() redelivers a queued message, reorder() swaps the queue, tamper()
flips a ciphertext byte, `down` refuses every call (a relay nobody reaches), and `drop` (a set of 1-based send
numbers) answers ok to those sends but never queues them, a body lost on the wire. Like both real relays, a body
over BODY_LIMIT (64 KiB, as JSON) is refused with 413, and `largest` keeps the biggest body size taken.
"""
import base64
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

from fleet_relay import RelayHTTPError  # noqa: E402

ID = re.compile(r"^[0-9a-f]{32}$")
BODY_LIMIT = 65536  # lib/fleet_relay_server.py BODY_LIMIT, deploy/relay/cloudflare MAX_BODY


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class FakeRelay(object):
    def __init__(self):
        self.tokens = {}       # sha256(token) -> fleet
        self.queues = {}       # fleet -> [[cursor, body]]
        self.accepted = set()  # ids taken (dup detection)
        self.counter = 0
        self.sent = []         # every body accepted, as the relay saw it (for the "ciphertext only" check)
        self.down = False
        self.drop = set()      # 1-based send numbers to lose on the wire (answered ok, never queued)
        self.sends = 0         # sends that passed the checks, counting dropped ones
        self.dropped = []      # ids lost on the wire
        self.largest = 0

    def admit(self, fleet, token):
        self.tokens[digest(token)] = fleet
        self.queues.setdefault(fleet, [])

    def _who(self, token):
        if self.down:
            raise RelayHTTPError(503, "relay down")
        fleet = self.tokens.get(digest(token or ""))
        if not fleet:
            raise RelayHTTPError(401, "bad token")
        return fleet

    def _cursor(self):
        self.counter += 1
        return "%020d" % self.counter

    def send(self, token, body):
        fleet = self._who(token)
        size = len(json.dumps(body, separators=(",", ":")).encode("utf-8"))
        if size > BODY_LIMIT:
            raise RelayHTTPError(413, "body too large")
        if not isinstance(body, dict) or body.get("v") != 1 or not ID.match(str(body.get("id"))) \
                or type(body.get("ts")) is not int:
            raise RelayHTTPError(400, "malformed")
        if body.get("from") != fleet:
            raise RelayHTTPError(403, "from does not match the token")
        if body.get("to") not in self.queues:
            raise RelayHTTPError(404, "unknown fleet")
        if body["id"] in self.accepted:
            return {"ok": True, "id": body["id"], "dup": True}
        self.sends += 1
        self.largest = max(self.largest, size)
        self.accepted.add(body["id"])
        if self.sends in self.drop:
            self.dropped.append(body["id"])
            return {"ok": True, "id": body["id"]}
        self.sent.append(dict(body))
        self.queues[body["to"]].append([self._cursor(), dict(body)])
        return {"ok": True, "id": body["id"]}

    def recv(self, token, after="", wait=0):
        fleet = self._who(token)
        msgs = [dict(b, cursor=c) for c, b in self.queues[fleet] if c > (after or "")][:100]
        return {"messages": msgs, "cursor": msgs[-1]["cursor"] if msgs else (after or "")}

    def ack(self, token, cursor):
        fleet = self._who(token)
        self.queues[fleet] = [[c, b] for c, b in self.queues[fleet] if c > cursor]
        return {"ok": True}

    # ---- hooks
    def duplicate(self, fleet, index=0):
        """Redeliver queued message `index` again, under a new cursor (an at-least-once relay)."""
        _, body = self.queues[fleet][index]
        self.queues[fleet].append([self._cursor(), dict(body)])

    def reorder(self, fleet):
        """Reverse the queue order, keeping the cursors increasing."""
        cursors = [c for c, _ in self.queues[fleet]]
        bodies = [b for _, b in self.queues[fleet]][::-1]
        self.queues[fleet] = [[c, b] for c, b in zip(cursors, bodies)]

    def tamper(self, fleet, index=0):
        """Flip one byte of a queued message's ciphertext."""
        body = self.queues[fleet][index][1]
        raw = bytearray(base64.b64decode(body["ct"]))
        raw[0] ^= 0x01
        body["ct"] = base64.b64encode(bytes(raw)).decode("ascii")


class FakeClient(object):
    """The client pump_once() drives: send / recv / ack with this fleet's token, like the HTTP client."""

    def __init__(self, relay, token):
        self.relay = relay
        self._token = token

    def send(self, body):
        return self.relay.send(self._token, body)

    def recv(self, after, wait=0):
        return self.relay.recv(self._token, after, wait)

    def ack(self, cursor):
        return self.relay.ack(self._token, cursor)
