"""An in-process fake of the fleet relay (issue #93) for the tests: no listening socket, no thread.

It keeps the semantics of the relay wire protocol (INTERFACES.md, "Fleet-to-fleet relay"): bearer tokens stored as
SHA-256 only and mapped to a fleet, send with dup detection by id, recv per recipient with an increasing string
cursor, ack deleting up to a cursor, and the 401 / 403 / 404 / 400 checks. FakeClient(relay, token) is the client
object fleet_relay.pump_once() drives, the same shape as the HTTP client the relay agent uses.

Hooks make the failure cases possible: duplicate() redelivers a queued message, reorder() swaps the queue, tamper()
flips a ciphertext byte, `down` refuses every call (a relay nobody reaches), and `drop` (a set of 1-based send
numbers) answers ok to those sends but never queues them, a body lost on the wire. Like both real relays, a body
over BODY_LIMIT (64 KiB, as JSON) is refused with 413, and `largest` keeps the biggest body size taken.

rename() is POST /v1/rename (#722): the token's fleet takes NEW, its queue moves with it, and OLD stays an alias of
NEW until grace_until (to=OLD is stored for NEW unchanged, recv adds an unsealed "from_now" for a sender's live alias,
from=OLD gets 403, to=OLD after grace gets 404). `clock` is the fake's time, so a test steps past the grace.
`no_rename` makes it answer 404 like a relay that predates #722.
"""
import base64
import hashlib
import json
import os
import re
import sys
import time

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
        self.aliases = {}      # OLD -> [NEW, grace_until]
        self.pubs = {}         # fleet -> pub (b64), for roster()
        self.grace_max = 604800
        self.clock = None      # None: real time
        self.no_rename = False
        self.renames = []      # (old, new) taken

    def now(self):
        return int(self.clock if self.clock is not None else time.time())

    def _alias(self, name):
        a = self.aliases.get(name)
        return a[0] if a and a[1] > self.now() else None

    def admit(self, fleet, token, pub=None):
        if self._alias(fleet):
            raise RelayHTTPError(409, "name is a live alias")
        self.tokens[digest(token)] = fleet
        if pub is not None:
            self.pubs[fleet] = pub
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
        to = body.get("to")
        if to not in self.queues:
            to = self._alias(to)
            if not to:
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
        self.queues[to].append([self._cursor(), dict(body)])
        return {"ok": True, "id": body["id"]}

    def rename(self, token, body):
        """POST /v1/rename {"new", "grace_s"?} -> {ok, old, new, grace_until}; re-runnable once the token is NEW."""
        fleet = self._who(token)
        if self.no_rename:
            raise RelayHTTPError(404, "not found")
        new, grace = body.get("new"), body.get("grace_s", self.grace_max)
        if not isinstance(new, str) or not re.match(r"^[a-z0-9][a-z0-9-]{0,31}$", new) \
                or type(grace) is not int or not 0 <= grace <= self.grace_max:
            raise RelayHTTPError(400, "bad request")
        for old, (to, until) in self.aliases.items():  # a repeat answers ok only while the alias lives
            if to == fleet == new and (old, new) in self.renames and until > self.now():
                return {"ok": True, "old": old, "new": new, "grace_until": until}
        if new == fleet:
            raise RelayHTTPError(400, "same name")
        if new in self.queues or (self._alias(new) and self._alias(new) != fleet):
            raise RelayHTTPError(409, "taken")
        until = self.now() + grace
        self.aliases.pop(new, None)  # renaming back to your own live alias drops it
        for old, a in self.aliases.items():
            if a[0] == fleet:
                a[0] = new  # a chain: an older name follows to the newest
        if grace:
            self.aliases[fleet] = [new, until]
        self.queues[new] = self.queues.pop(fleet)
        if fleet in self.pubs:
            self.pubs[new] = self.pubs.pop(fleet)
        self.tokens[digest(token)] = new
        self.renames.append((fleet, new))
        return {"ok": True, "old": fleet, "new": new, "grace_until": until}

    def roster(self, token):
        self._who(token)
        return {"fleets": [{"name": n, "pub": self.pubs.get(n)} for n in sorted(self.queues)],
                "aliases": [{"name": o, "alias_of": a[0], "until": a[1]} for o, a in sorted(self.aliases.items())
                            if a[1] > self.now()]}

    def recv(self, token, after="", wait=0):
        fleet = self._who(token)
        msgs = [dict(b, cursor=c) for c, b in self.queues[fleet] if c > (after or "")][:100]
        for m in msgs:
            if self._alias(m.get("from")):
                m["from_now"] = self._alias(m["from"])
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

    def roster(self):
        return self.relay.roster(self._token)

    def rename(self, new, grace_s=None):
        return self.relay.rename(self._token, {"new": new} if grace_s is None else {"new": new, "grace_s": grace_s})
