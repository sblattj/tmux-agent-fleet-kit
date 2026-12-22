#!/usr/bin/env python3
"""fleet relay core (issue #93): peer_send to NAME@FLEET, a lane in another fleet on another host.

Python 3.9+ stdlib only. Neither fleet opens a listening socket: both reach one store-and-forward relay outbound.
This module is the part that does not depend on the relay backend:

  - relay.json ($FLEET_STATE/relay.json, or $FLEET_RELAY_CONFIG): this fleet's name and X25519 key file, the relay's
    kind, endpoint and token file, and the peer fleets (public key, allowlist of local lanes that may receive).
  - send(): deliver() hands it any `to` with an `@`. It appends a sealed-later item to relay/outbox.jsonl with a
    message id and a per-pair sequence number. The result says "relayed", never "delivered".
  - receive(): opens one wire envelope from the relay. A message goes to the local deliver() (so a parked lane
    reopens), once per id (relay/seen), in send order per peer (relay/held); an ack becomes a RELAY-ACK line in the
    original sender's inbox.
  - pump_once(): one push + pull round over any client with send/recv/ack (INTERFACES.md, "Fleet-to-fleet relay").
    The relay agent (a side run) loops it; the tests drive it over an in-process fake relay.

A fleet may join more than one relay (#888). The first keeps relay.json and relay/ exactly as above, and its label is
`default`. Each further relay is a directory of its own, $FLEET_STATE/relays/LABEL/, with the same relay.json and
relay/ inside: own endpoint, key, token, peers, outbox, sequence numbers, files and account claims. One relay is
current at a time (on_relay, or use_relay for a whole process), and every path below follows it, so nothing read or
written for one relay can come from the other. A label is local: it is never sealed, sent or acked.

Keys and tokens are read from files by path only (regular file, owned by you, mode 0600); they never go on argv, in
env, in logs or in an inbox. Crypto: fleet_seal (X25519 + HKDF-SHA256 + ChaCha20-Poly1305, pure stdlib).
"""
import base64
import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_desks_retired  # noqa: E402
import fleet_inbox_text  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_seal  # noqa: E402

FLEET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
DEFAULT_GAP_S = 600          # how long a gap in a peer's sequence holds later messages before they go anyway
STATUSES = ("delivered", "queued", "refused")
DETAIL_CAP = 300
RETRY_MAX_ITEMS = 128         # per peer, including texts waiting behind another text to the same lane
RETRY_EXPIRE_S = 6 * 3600


def _retry_max_delay():
    """The longest wait between two storage retries: 300 s, or FLEET_RELAY_STORAGE_RETRY_MAX_S when that is a positive
    number (a test shortens it; a bad value keeps 300)."""
    try:
        v = float(os.environ.get("FLEET_RELAY_STORAGE_RETRY_MAX_S", ""))
    except ValueError:
        return 300
    return v if math.isfinite(v) and v > 0 else 300


RETRY_MAX_DELAY_S = _retry_max_delay()
HEADER = fleet_seal.HEADER_FIELDS
MAX_SEQUENCE = (1 << 63) - 1
# Both the SQLite relay and the Cloudflare relay use 20 decimal digits.
RECV_POSITION = re.compile(rb"[0-9]{20}")


class RelayError(ValueError):
    """relay.json, a key file or a token file is missing or wrong."""


class RelayConfigError(RelayError):
    """relay.json can't be used. The text can name local paths and another relay, so it never goes to a peer."""


class RelayReceiveError(Exception):
    """Local receive state could not be recorded. The agent must back off before retrying."""


class LocalStateError(OSError):
    """A local state operation failed. The incoming item may still be valid."""


class DeliveryStorageError(Exception):
    """A single mailbox could not store a message."""


class RelayHTTPError(Exception):
    """A relay client call failed with an HTTP status (401 bad token, 403, 404 unknown fleet, 413, 400)."""

    def __init__(self, status, detail=""):
        Exception.__init__(self, "relay HTTP %s %s" % (status, detail))
        self.status = status
        self.detail = detail


# ---------------------------------------------------------------- which relay (#888)

DEFAULT_RELAY = "default"     # what the first relay ($FLEET_STATE/relay.json) is called; inside the code it is ""
_process_relay = ""           # a relay agent serves one relay; its threads see this, not a context variable
_current_relay = contextvars.ContextVar("fleet_relay", default=None)


def relay_label():
    """The current relay: "" for the first one ($FLEET_STATE/relay.json), else a label under relays/."""
    cur = _current_relay.get()
    return _process_relay if cur is None else cur


def check_label(value):
    """A relay label as given by a human, as the code keeps it ("" for `default`). ValueError for a bad one."""
    if not isinstance(value, str) or not FLEET_NAME.fullmatch(value):
        raise ValueError("invalid relay label %r: use lowercase letters, digits and dashes (32 at most)" % (value,))
    return "" if value == DEFAULT_RELAY else value


def shown(label=None):
    """The label a human types for a relay."""
    return (relay_label() if label is None else label) or DEFAULT_RELAY


@contextlib.contextmanager
def on_relay(label):
    """Make `label` the current relay inside the block."""
    token = _current_relay.set(label)
    try:
        yield
    finally:
        _current_relay.reset(token)


def use_relay(label):
    """Make `label` this whole process's relay: the relay agent and the files, calls and threads it starts."""
    global _process_relay
    _process_relay = label


def relays_root():
    return os.path.join(mesh.state_dir(), "relays")


def home():
    """Where the current relay keeps relay.json and relay/: $FLEET_STATE, or $FLEET_STATE/relays/LABEL."""
    label = relay_label()
    return os.path.join(relays_root(), label) if label else mesh.state_dir()


def relays():
    """The relays this fleet has joined, the first one ("") before the labelled ones."""
    out = []
    with on_relay(""):
        if os.path.lexists(config_path()):
            out.append("")
    try:
        names = sorted(os.listdir(relays_root()))
    except OSError:
        names = []
    return out + [n for n in names if FLEET_NAME.fullmatch(n) and n != DEFAULT_RELAY
                  and os.path.lexists(os.path.join(relays_root(), n, "relay.json"))]


def ref(fleet, label=None):
    """How this box stores a peer: FLEET on the first relay, FLEET:LABEL on a further one. Local only, never sent."""
    label = relay_label() if label is None else label
    return "%s:%s" % (fleet, label) if label else fleet


def split_ref(value):
    """(fleet, label) of a stored ref; ValueError for a bad one. `FLEET:default` is the first relay too."""
    fleet, sep, label = value.partition(":") if isinstance(value, str) else ("", "", "")
    if not FLEET_NAME.fullmatch(fleet):
        raise ValueError("invalid fleet %r" % (value,))
    return fleet, check_label(label) if sep else ""


def is_ref(value):
    try:
        return ref(*split_ref(value)) == value
    except ValueError:
        return False


def exact(stored):
    """The typed form of a stored ref that always names its relay: FLEET:default, FLEET:LABEL."""
    fleet, label = split_ref(stored)
    return "%s:%s" % (fleet, shown(label))


def on_ref(stored):
    """on_relay for the relay of a stored ref."""
    return on_relay(split_ref(stored)[1])


def log(text):
    """mesh.log on one line, with the relay named when it isn't the first one."""
    text = fleet_inbox_text.name(text)
    label = relay_label()
    if label and text.startswith("relay"):
        head, sep, rest = text.partition(":")
        text = "%s %s%s%s" % (head, label, sep, rest)
    mesh.log(text)


# ---------------------------------------------------------------- paths

def config_path():
    """The current relay's relay.json. $FLEET_RELAY_CONFIG moves the first relay's only."""
    moved = os.environ.get("FLEET_RELAY_CONFIG") if not relay_label() else None
    return moved or os.path.join(home(), "relay.json")


def relay_dir(*parts):
    return os.path.join(home(), "relay", *parts)


def outbox_path():
    return relay_dir("outbox.jsonl")


class _Lock(object):
    """An exclusive flock on relay/lock/<name>."""

    def __init__(self, name):
        self.path = relay_dir("lock", name)

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "a")
        fcntl.flock(self.f.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        self.f.close()


# ---------------------------------------------------------------- config and secrets

def _secret_file(path, what):
    """The one-line content of a key or token file. Same rule as fleet feed --token-file: a regular file you own,
    mode 0600 (no group or other bits). The error names the path, never the content."""
    if not isinstance(path, str) or not path:
        raise RelayError("relay.json: %s is required (a file path)" % what)
    p = os.path.expanduser(path)
    try:
        st = os.stat(p)
    except OSError as e:
        raise RelayError("cannot read %s %s: %s" % (what, p, e.strerror or e))
    if not stat.S_ISREG(st.st_mode):
        raise RelayError("%s %s is not a regular file" % (what, p))
    if st.st_uid != os.getuid():
        raise RelayError("%s %s is not owned by you" % (what, p))
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise RelayError("%s %s is mode %o, refused: run chmod 600 %s" % (what, p, stat.S_IMODE(st.st_mode), p))
    try:
        with open(p) as f:
            lines = [ln.strip() for ln in f.read().split("\n") if ln.strip()]
    except OSError as e:
        raise RelayError("cannot read %s %s: %s" % (what, p, e.strerror or e))
    if len(lines) != 1:
        raise RelayError("%s %s must hold one value on one line" % (what, p))
    return lines[0]


def _b64_32(value, what):
    try:
        return fleet_seal.b64_decode(value, 32)
    except (ValueError, TypeError):
        raise RelayError("%s must be base64 of 32 bytes" % what)


DOOR = "ROUTE"  # the lane a message to a peer fleet reaches when no lane is named (issue #340)


def _desk_names():
    try:
        import fleet_roles
        names = list(fleet_roles.DESKS)
    except Exception:  # never let a roles problem widen the allowlist
        names = []
    for n in (mesh.orch_name(), mesh.desk_name()):
        if n not in names:
            names.append(n)
    return names


def _live_default():
    """Every desk plus every lane on the roster right now. A roster read error falls back to the desks only."""
    names = _desk_names()
    try:
        roster = mesh.load_roster()
        lanes = [n for n in roster if isinstance(n, str)] if isinstance(roster, dict) else []
    except Exception:
        lanes = []
    return names + [n for n in lanes if n not in names]


class DefaultAllow(list):
    """The allowlist of a peer with no `allow` key (issue #340): every desk plus every roster lane, read each time a
    name is checked, since the relay agent loads relay.json once at start and a lane launched later must count.
    `lane in allow` and iteration see the live list; an explicit `allow` stays a plain list and narrows it."""

    def __init__(self):
        list.__init__(self, _desk_names())

    def __contains__(self, lane):
        return lane in _live_default()

    def __iter__(self):
        return iter(_live_default())

    def __len__(self):
        return len(_live_default())

    def __repr__(self):
        return "DefaultAllow(%r)" % _live_default()


def default_allow():
    """The default allowlist of local lanes a peer fleet may reach: every desk plus every roster lane (live)."""
    return DefaultAllow()


def allowed(cfg, fleet, lane):
    """True when peer `fleet` may reach local `lane`."""
    peer = cfg["peers"].get(fleet)
    return bool(peer) and lane in peer["allow"]


FLEET_TYPES = ("personal", "company")


def fleet_type(value):
    """The type a fleet is treated as (#577): its recorded type, else company, the stricter one."""
    return value if value in FLEET_TYPES else "company"


def type_label(value):
    """How a recorded type shows: personal, company, or `company (unset)` when nothing is recorded."""
    return value if value in FLEET_TYPES else "company (unset)"


COMPANY_TAG = "[company fleet] "


def inbound_tag(cfg, fleet):
    """The prefix for a message from peer `fleet` (#577): a personal fleet tags what comes from a company or unset
    peer, so the reader sees it before acting on it. Every other pairing gets no tag."""
    peer = cfg["peers"].get(fleet) or {}
    if cfg["self"].get("type") == "personal" and fleet_type(peer.get("type")) == "company":
        return COMPANY_TAG
    return ""


CAL_EVENT_NOTICE = "CAL-EVENT "  # the calendar forward's relay message (#651, fleet_calendar_forward.py)
CALENDAR_ONLY = "calendar"  # peers.FLEET.auto_forward_only: the one value it knows (#993)
CALENDAR_LANE = "INBOX"
_CALENDAR_NOTICE = re.compile(r"CAL-EVENT ([0-9a-f]{32}) cal-events\.jsonl from ([a-z0-9][a-z0-9-]{0,31}): "
                              r"([0-9]{1,4}) records \(([0-9]{1,4}) upsert, ([0-9]{1,4}) cancel\)")


def _auto_forward_setting(p):
    """(auto_forward, auto_forward_only, unknown) of a raw peer entry (#577, #993). An `auto_forward` key wins over
    `auto_forward_only`. A value this kit does not know reads as off, and `unknown` names its key: never an error,
    since a running agent that can't load relay.json keeps its last good copy, which may say on. `calendar` has a key of
    its own for the same reason: a kit before #993 refuses to load `"auto_forward": "calendar"` but ignores this key."""
    if "auto_forward" in p:
        known = isinstance(p["auto_forward"], bool)
        return known and p["auto_forward"], None, None if known else "auto_forward"
    only = p.get("auto_forward_only")
    if only == CALENDAR_ONLY:
        return False, CALENDAR_ONLY, None
    return False, None, "auto_forward_only" if "auto_forward_only" in p else None


def auto_forward_label(peer):
    """on, off or calendar, as `fleet relay peer --auto-forward` takes it."""
    return "on" if peer["auto_forward"] else peer["auto_forward_only"] or "off"


def auto_forward_unknown(cfg):
    """One line per peer whose auto-forward setting this kit does not know and so reads as off."""
    return ["relay.json peers.%s.%s has a value this kit does not know: it reads as off; set it with: fleet relay peer "
            "%s --auto-forward on|off|calendar" % (fleet, p["auto_forward_unknown"], fleet)
            for fleet, p in cfg["peers"].items() if p.get("auto_forward_unknown")]


def _auto_forward_gated(cfg, fleet):
    """Whether the gate is for this pair at all: a personal fleet and its company or unset peer (#577)."""
    peer = cfg["peers"].get(fleet) or {}
    return cfg["self"].get("type") == "personal" and fleet_type(peer.get("type")) == "company"


def calendar_only(cfg, fleet):
    """Whether this fleet takes peer `fleet`'s calendar forward and no other automatic forwarding (#993)."""
    peer = cfg["peers"].get(fleet) or {}
    return (_auto_forward_gated(cfg, fleet) and peer.get("auto_forward") is not True
            and peer.get("auto_forward_only") == CALENDAR_ONLY)


def _calendar_notice(cfg, fleet, lane, text):
    """The transfer id when `text` is the calendar forward's notice to INBOX, in its exact form and naming the fleet
    the envelope is from, and this fleet takes `fleet`'s calendar alone (#993). Else None."""
    m = _CALENDAR_NOTICE.fullmatch(text) if lane == CALENDAR_LANE and calendar_only(cfg, fleet) else None
    if not m or m.group(2) != fleet:
        return None
    n, ups, cancels = (int(g) for g in m.groups()[2:])
    return m.group(1) if 1 <= n <= _files().CAL_EVENTS_MAX_LINES and n == ups + cancels else None


def auto_forward_refusal(cfg, fleet):
    """Why this fleet refuses automatic forwarding from peer `fleet`, or None (#577, Q1101 a). Automatic forwarding is
    what a box sends with no lane writing it: live call transcripts and mail or chat from account routing (#495) and
    the calendar forward (#651). A personal fleet takes none of it from a company or unset peer unless its own
    relay.json turns it on for that peer (peers.FLEET.auto_forward, default off). Every other pairing passes, and so
    does every ordinary message (tagged, see inbound_tag). With the calendar alone turned on (calendar_only) this
    still refuses; the calendar forward's file and notice are let past it where they are checked. Every sender looks
    for `takes no automatic forwarding` (fleet_calendar_forward.AUTO_FORWARD_REFUSED)."""
    if not _auto_forward_gated(cfg, fleet) or cfg["peers"].get(fleet, {}).get("auto_forward") is True:
        return None
    if calendar_only(cfg, fleet):
        return ("personal fleet %s takes no automatic forwarding from company fleet %s but its calendar; its human can "
                "turn the rest on with: fleet relay peer %s --auto-forward on" % (cfg["self"]["name"], fleet, fleet))
    return ("personal fleet %s takes no automatic forwarding from company fleet %s; its human can turn it on with: "
            "fleet relay peer %s --auto-forward on, or only its calendar with: --auto-forward calendar" % (
                cfg["self"]["name"], fleet, fleet))


def _check_type(value, where):
    if value is not None and value not in FLEET_TYPES:
        raise RelayError("relay.json %s.type must be personal or company (got %r)" % (where, value))
    return value


def load_config(path=None):
    """Parse and check relay.json. Returns a dict; raises RelayConfigError, whatever is wrong with the file. Reads no key
    or token (relay_key, relay_token)."""
    try:
        return _load_config(path or config_path())
    except RelayConfigError:
        raise
    except ValueError as e:
        raise RelayConfigError(str(e)) from e
    except (TypeError, AttributeError, KeyError, RecursionError) as e:
        raise RelayConfigError("relay config %s has a value of the wrong type (%s)" % (path or config_path(), e)) from e


def _load_config(path):
    try:
        with open(path) as f:
            doc = json.load(f)
    except FileNotFoundError:
        raise RelayError("no relay config (%s): this fleet has no peer fleets" % path)
    except (OSError, ValueError) as e:
        raise RelayError("relay config %s is unreadable: %s" % (path, e))
    if not isinstance(doc, dict):
        raise RelayError("relay config %s must be a JSON object" % path)
    me = doc.get("self") if isinstance(doc.get("self"), dict) else {}
    name = me.get("name")
    if not isinstance(name, str) or not FLEET_NAME.fullmatch(name):
        raise RelayError("relay.json self.name must match %s" % FLEET_NAME.pattern)
    if not isinstance(me.get("key_file"), str) or not me.get("key_file"):
        raise RelayError("relay.json self.key_file is required (a file path)")
    relay = doc.get("relay") if isinstance(doc.get("relay"), dict) else {}
    if not isinstance(relay.get("kind"), str) or not relay.get("kind"):
        raise RelayError("relay.json relay.kind is required")
    peers = {}
    raw = doc.get("peers") if isinstance(doc.get("peers"), dict) else {}
    for fleet, p in sorted(raw.items()):
        if not FLEET_NAME.fullmatch(fleet) or fleet == name:
            raise RelayError("relay.json peers: bad fleet name %r" % fleet)
        if not isinstance(p, dict):
            raise RelayError("relay.json peers.%s must be an object" % fleet)
        if "allow" in p:
            allow = p["allow"]
            if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
                raise RelayError("relay.json peers.%s.allow must be a list of lane names" % fleet)
            for a in allow:
                mesh._check_name(a)
            allow = list(allow)
        else:
            allow = default_allow()
        files = p.get("files", True)
        if not isinstance(files, bool):
            raise RelayError("relay.json peers.%s.files must be true or false" % fleet)
        account_claims = p.get("account_claims")
        if "account_claims" in p and not isinstance(account_claims, bool):
            raise RelayError("relay.json peers.%s.account_claims must be true or false" % fleet)
        auto_forward, auto_forward_only, unknown = _auto_forward_setting(p)
        peers[fleet] = {"account_claims": account_claims, "pub": _b64_32(p.get("pub"), "relay.json peers.%s.pub" % fleet), "allow": allow,
                        "files": files, "type": _check_type(p.get("type"), "peers.%s" % fleet),
                        "auto_forward": auto_forward, "auto_forward_only": auto_forward_only,
                        "auto_forward_unknown": unknown}
    trust = relay.get("trust_ca_file")
    if trust is not None and (not isinstance(trust, str) or not trust):
        raise RelayError("relay.json relay.trust_ca_file must be a CA certificate file path")
    files_dir = me.get("files_dir")
    if files_dir is not None and (not isinstance(files_dir, str) or not files_dir):
        raise RelayError("relay.json self.files_dir must be a directory path")
    if path == config_path():
        if relay_label():
            _check_apart(me, relay, files_dir)
        elif len(relays()) > 1:
            _check_own_secrets(me, relay)
    account_claims = me.get("account_claims", False)
    if not isinstance(account_claims, bool):
        raise RelayError("relay.json self.account_claims must be true or false")
    previous = []
    for rec in me.get("previous_names") or []:  # names this fleet had before a rename (#722)
        if (not isinstance(rec, dict) or not isinstance(rec.get("name"), str) or not FLEET_NAME.fullmatch(rec["name"])
                or rec["name"] == name or not _opt_int(rec.get("until"))):
            raise RelayError("relay.json self.previous_names must be a list of {name, until}")
        previous.append({"name": rec["name"], "until": rec.get("until")})
    renamed = {}
    raw_renamed = doc.get("renamed_peers") if doc.get("renamed_peers") is not None else {}
    if not isinstance(raw_renamed, dict):
        raise RelayError("relay.json renamed_peers must be an object")
    for old, rec in sorted(raw_renamed.items()):  # peers that renamed themselves: OLD -> NEW (#722)
        if (not FLEET_NAME.fullmatch(old) or old in peers or old == name or not isinstance(rec, dict)
                or not isinstance(rec.get("new"), str) or not FLEET_NAME.fullmatch(rec["new"]) or rec["new"] == old
                or not _opt_int(rec.get("until")) or not _opt_int(rec.get("at"))):
            raise RelayError("relay.json renamed_peers.%s must be {new, at, until} for a name no peer has" % old)
        renamed[old] = {"new": rec["new"], "at": rec.get("at"), "until": rec.get("until")}
    return {"self": {"name": name, "key_file": me["key_file"], "files_dir": files_dir,
                     "account_claims": account_claims, "previous_names": previous,
                     "type": _check_type(me.get("type"), "self")},
            "relay": {"kind": relay["kind"], "endpoint": relay.get("endpoint"), "token_file": relay.get("token_file"),
                      "trust_ca_file": trust},
            "peers": peers, "renamed_peers": renamed}


def drop_root(files_dir):
    """Where the current relay's peers' files land: self.files_dir, else (first relay only) $FLEET_RELAY_DROP, else
    relay/files."""
    moved = os.environ.get("FLEET_RELAY_DROP") if not relay_label() else None
    return os.path.expanduser(files_dir or moved or relay_dir("files"))


def _same_secret(a, b):
    """The same file, or two files that hold the same value (a copied token is still one token)."""
    if not (isinstance(a, str) and isinstance(b, str) and a and b):
        return False
    try:
        a, b = (os.path.realpath(os.path.expanduser(p)) for p in (a, b))
        if a == b:
            return True
        with open(a, "rb") as one, open(b, "rb") as two:
            value = one.read(4096).strip()
            return bool(value) and value == two.read(4096).strip()
    except (OSError, ValueError):
        return False  # the one that can't be read is refused where it is used


def same_endpoint(a, b):
    """The same relay URL, whatever its case, a slash at the end or the scheme's own port."""
    def key(url):
        u = urllib.parse.urlsplit(url.strip().lower())
        return u.scheme, (u.hostname or "").rstrip("."), u.port or {"http": 80, "https": 443}.get(u.scheme), u.path.rstrip("/")
    try:
        return key(a) == key(b)
    except (AttributeError, TypeError, ValueError):  # not a URL: refused where it is used
        return False


def _folder(path):
    """A folder as compared with another one: lower case too, since most Macs take Drop and drop for one folder."""
    return os.path.realpath(path).lower()


def _under(path, folders):
    """True when `path`, or any link it goes through, is in one of `folders` ({(device, inode)}). Followed link by link,
    since a link in such a folder may lead out of it, and compared by identity, since one folder has many spellings."""
    def inside(at):
        while True:
            st = os.stat(at)
            if (st.st_dev, st.st_ino) in folders:
                return True
            if at == os.path.dirname(at):
                return False
            at = os.path.dirname(at)

    at, links = os.sep, 0  # at: the part walked so far, with no link left in it
    path = os.path.expanduser(path)
    try:
        if not os.path.isabs(path):  # only then: the working folder may be gone
            path = os.path.join(os.getcwd(), path)
        todo = path.split(os.sep)[::-1]
        while todo:
            part = todo.pop()
            if part == "..":
                at = os.path.dirname(at)
            elif part not in ("", "."):
                step = os.path.join(at, part)
                if not os.path.islink(step):
                    at = step
                    continue
                links += 1
                if inside(at):
                    return True
                if links > 64:
                    return False  # a loop: it can't be read either
                target = os.readlink(step)
                at = os.sep if os.path.isabs(target) else at
                todo += target.split(os.sep)[::-1]
        return inside(os.path.dirname(at))
    except (OSError, ValueError):
        return False  # no such path: refused where it is used


def _check_own_secrets(me, relay):
    """Refuse the first relay when its token or key is a file of a further one (#888): that token would go to the wrong
    relay. Anything else the two share stops the further one only (_check_apart)."""
    folders = {}
    for label in filter(None, relays()):
        try:
            st = os.stat(os.path.join(relays_root(), label))
        except OSError:
            continue
        folders[(st.st_dev, st.st_ino)] = label
    for where, name, path in (("relay", "token_file", relay.get("token_file")), ("self", "key_file", me["key_file"])):
        if isinstance(path, str) and path and _under(path, folders):
            raise RelayError("relay.json %s.%s of the first relay is a file of a further relay (under %s); each relay "
                             "needs its own" % (where, name, relays_root()))


def _check_apart(me, relay, files_dir):
    """Refuse a further relay that shares something with another one (#888): the token (it would be sent to both), the
    key (both could tell it is one fleet), the endpoint (two agents on one mailbox), or the folder its files land in
    (the same fleet name on both would share it). The first relay never stops for this (see _check_own_secrets). Two further
    ones that clash both stop: which of them is wrong can't be told, and a token must never reach the other's relay."""
    here, mine = relay_label(), _folder(drop_root(files_dir))
    for label in relays():
        if label == here:
            continue
        with on_relay(label):
            try:
                with open(config_path()) as f:
                    doc = json.load(f)
            except (OSError, ValueError, RecursionError):
                doc = {}
            doc = doc if isinstance(doc, dict) else {}
            their_me = doc.get("self") if isinstance(doc.get("self"), dict) else {}
            their_relay = doc.get("relay") if isinstance(doc.get("relay"), dict) else {}
            theirs = their_me.get("files_dir")
            try:
                other = _folder(drop_root(theirs if isinstance(theirs, str) else None))
            except ValueError:  # no folder at all (a NUL in it): that relay can't put a file there
                other = None
        if _same_secret(relay.get("token_file"), their_relay.get("token_file")):
            raise RelayError("relay.json relay.token_file is also relay %s's; each relay needs its own token"
                             % shown(label))
        if _same_secret(me.get("key_file"), their_me.get("key_file")):
            raise RelayError("relay.json self.key_file is also relay %s's; each relay needs its own key" % shown(label))
        if same_endpoint(relay.get("endpoint"), their_relay.get("endpoint")):
            raise RelayError("relay.json relay.endpoint is also relay %s's: that is one relay, not two" % shown(label))
        if other and os.path.commonpath([mine, other]) in (mine, other):
            raise RelayError("relay.json self.files_dir %s is also where relay %s puts its files; give each relay its "
                             "own directory" % (mine, shown(label)))


def _opt_int(v):
    """True for None or a non-negative int (an epoch second)."""
    return v is None or (type(v) is int and v >= 0)


def relay_key(cfg):
    """This fleet's X25519 private key (32 bytes), read from self.key_file."""
    return _b64_32(_secret_file(cfg["self"]["key_file"], "key file"), "key file content")


def relay_token(cfg):
    """This fleet's relay bearer token, read from relay.token_file. Only a relay client should call this."""
    return _secret_file(cfg["relay"].get("token_file"), "token file")


def public_key(private):
    return fleet_seal.b64_encode(fleet_seal.x25519(private, fleet_seal.BASE_POINT))


def _live(rec, now=None):
    until = rec.get("until")
    return until is None or (time.time() if now is None else now) < until


def _roster(cfg):
    """Peer fleet -> public key. A peer's old name stays in it while its relay alias lives (#722), so mail it sealed
    before its rename still opens; receive() files that mail under the peer's current name."""
    out = {f: p["pub"] for f, p in cfg["peers"].items()}
    for old, rec in (cfg.get("renamed_peers") or {}).items():
        cur = resolve_peer(cfg, old)
        if old not in out and cur in cfg["peers"] and _live(rec):
            out[old] = cfg["peers"][cur]["pub"]
    return out


def resolve_peer(cfg, fleet):
    """The current name of peer `fleet`: itself, or the NEW name its rename notice gave (#722), following a chain."""
    seen = set()
    renamed = cfg.get("renamed_peers") or {}
    while fleet not in cfg["peers"] and fleet in renamed and fleet not in seen:
        seen.add(fleet)
        fleet = renamed[fleet]["new"]
    return fleet


def my_names(cfg, now=None):
    """This fleet's name, plus the names it had before a rename while the relay still keeps them as aliases (#722)."""
    return [cfg["self"]["name"]] + [r["name"] for r in cfg["self"].get("previous_names") or [] if _live(r, now)]


# ---------------------------------------------------------------- addressing and the outbox

def split_address(to):
    """(lane, fleet) for NAME@FLEET; ValueError for anything else with an @. The lane keeps the local name rule."""
    if not isinstance(to, str) or to.count("@") != 1:
        raise ValueError("invalid address %r: use NAME or NAME@FLEET" % (to,))
    lane, fleet = to.split("@")
    mesh._check_name(lane)
    if not FLEET_NAME.fullmatch(fleet):
        raise ValueError("invalid fleet name %r in %r" % (fleet, to))
    return lane, fleet


def parse_address(to):
    """(lane, fleet, label) for NAME@FLEET or NAME@FLEET:LABEL; label is None when the address names no relay."""
    head, sep, label = to.rpartition(":") if isinstance(to, str) and ":" in to.rpartition("@")[2] else (to, "", "")
    lane, fleet = split_address(head)
    return lane, fleet, check_label(label) if sep else None


def peers_called(fleet):
    """([labels of the relays where `fleet` is a peer now or by an old name], [labels whose relay.json is bad])."""
    hits, broken = [], []
    for label in relays():
        with on_relay(label):
            try:
                cfg = load_config()
            except RelayError:
                broken.append(label)
                continue
            if resolve_peer(cfg, fleet) in cfg["peers"]:
                hits.append(label)
    return hits, broken


def pick_relay(fleet, label=None, lane=None):
    """The relay that reaches peer `fleet`. With one relay it is that one, whatever its peers. With several the name
    must fit exactly one: the same name on two relays is two fleets, so this refuses and says how to name one."""
    have = relays()
    at = "%s@" % lane if lane else ""
    if label is not None:
        if label and label not in have:
            raise ValueError("refused: this fleet has not joined a relay called %s (relays: %s); nothing was written"
                             % (shown(label), ", ".join(shown(x) for x in have) or "none"))
        return label
    if len(have) < 2:
        return have[0] if have else ""
    hits, broken = peers_called(fleet)
    if len(hits) == 1 and not broken:
        return hits[0]
    if broken:
        raise ValueError("refused: relay %s can't be read, so fleet %s may be on it too; name the relay (%s); nothing "
                         "was written" % (", ".join(shown(x) for x in broken), fleet,
                                          " or ".join("%s%s:%s" % (at, fleet, shown(x)) for x in hits or have)))
    if hits:
        raise ValueError("refused: %d relays have a peer called %s, and they are different fleets; name one: %s; "
                         "nothing was written" % (len(hits), fleet,
                                                  " or ".join("%s%s:%s" % (at, fleet, shown(x)) for x in hits)))
    raise ValueError("refused: unknown fleet %r (peers: %s); nothing was written, and a NAME@FLEET address never falls "
                     "back to a local lane" % (fleet, ", ".join(all_peers()) or "none"))


def typed_ref(value):
    """The stored ref of a fleet a person typed: FLEET, FLEET:default or FLEET:RELAY. Like an address, a bare name that
    is a peer on two relays is refused, never guessed; one that is a peer nowhere now reads as the first relay's."""
    fleet, label = split_ref(value)
    if ":" in value:
        return ref(fleet, label)
    hits = peers_called(fleet)[0] if len(relays()) > 1 else []
    return ref(fleet, pick_relay(fleet) if hits else "")


def all_peers():
    """Every peer on every readable relay, as typed: FLEET, or FLEET:RELAY when more than one relay is joined."""
    have, out = relays(), []
    for label in have:
        with on_relay(label):
            try:
                names = sorted(load_config()["peers"])
            except RelayError:
                continue
        out += ["%s:%s" % (n, shown(label)) if len(have) > 1 else n for n in names]
    return out


def sender_ref(fleet):
    """How a message from peer `fleet` on the current relay names its sender here. With more than one relay it always
    names the relay, so a reply to exactly that address reaches the fleet that wrote, whatever peers come and go."""
    return exact(ref(fleet)) if len(relays()) > 1 else ref(fleet)


def config_ref(value):
    """The stored ref of a fleet named in a config file: FLEET:RELAY, or a bare FLEET, which is the first relay's.
    ValueError for a bare name that a further relay knows too (a peer there, or this fleet's own name there): which one
    was meant is never guessed (#888)."""
    fleet, label = split_ref(value)
    if ":" in value:
        return ref(fleet, label)
    known = {}
    for at in relays() if len(relays()) > 1 else []:
        with on_relay(at):
            try:
                cfg = load_config()
            except RelayError:
                continue  # it stops its own relay only; a bare name is still the first relay's
        if fleet == cfg["self"]["name"]:
            known[at] = "self"
        elif resolve_peer(cfg, fleet) in cfg["peers"]:
            known[at] = "peer"
    if any(known) and ("" not in known or set(known.values()) != {"self"}):
        raise ValueError("%s is a name on relay %s; write %s" % (
            fleet, " and ".join(shown(x) for x in known),
            " or ".join("%s:%s" % (fleet, shown(x)) for x in dict.fromkeys(["", *known]))))
    return fleet


@contextlib.contextmanager
def publishing(cfg, fleet, before=None):
    """Serialize the last enqueue step with removal. Never hold this lock while copying files or waiting on a peer."""
    with _Lock("publish"):
        # Compare removal records as well as keys. Even a rejoin with the same key starts a new membership.
        if ((before is not None and before.get(fleet) != removed_peers().get(fleet))
                or (fleet in cfg["peers"] and fleet not in without_removed(cfg)["peers"])):
            raise RelayError("fleet %s was removed while queuing" % fleet)
        yield


def _append_item(item):
    mesh._append_line(outbox_path(), json.dumps(item, sort_keys=True))


def _valid_outbox_item(item):
    return (isinstance(item.get("id"), str) and fleet_seal.MESSAGE_ID.fullmatch(item["id"])
            and isinstance(item.get("to"), str) and FLEET_NAME.fullmatch(item["to"])
            and isinstance(item.get("kind"), str) and (item["kind"] != "msg" or _valid_msg(item)))


def read_items(offset=0, *, checkpoint=None):
    """Outbox items from byte offset on. Leave an unterminated row out of the send batch."""
    path = outbox_path()
    try:
        stream = open(path, "rb")
    except FileNotFoundError:
        if checkpoint is not None:
            _read_int(checkpoint, 0, valid=lambda value: value == 0)
        return []
    with stream as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_SH)
        if checkpoint is not None:
            size = f.seek(0, os.SEEK_END)

            def at_boundary(value):
                if not 0 <= value <= size:
                    return False
                if value == 0:
                    return True
                f.seek(value - 1)
                return f.read(1) == b"\n"

            offset = _read_int(checkpoint, 0, valid=at_boundary)
        f.seek(offset)
        data = f.read()
    out, pos = [], offset
    lines = data.split(b"\n")
    for raw in lines[:-1]:
        start, pos = pos, pos + len(raw) + 1
        if raw.strip():
            item = _state_row(path, raw, _valid_outbox_item, location=" at byte %d" % start)
            if item is not None:
                out.append((pos, item))
    if lines[-1]:
        _state_row(path, lines[-1], _valid_outbox_item, location=" at byte %d" % pos)
    return out


def _next_seq(fleet):
    path = relay_dir("seq", fleet)
    n = _read_int(path, 0)
    mesh._atomic_write(path, "%d\n" % (n + 1))
    return n + 1


def send(frm, to, text, *, stable_id=None):
    """deliver() for NAME@FLEET: refuse what can't go (no config, unknown fleet, a sender that isn't a local lane),
    else append the message to the outbox and say so. A stable ID returns the original result on repeat."""
    lane, fleet, label = parse_address(to)
    if not isinstance(frm, str) or "@" in frm or "/" in frm:
        raise ValueError("refused: only a local lane can send to another fleet (sender %r); nothing was written"
                         % (frm,))
    mesh._check_name(frm)
    import fleet_calendar  # calendar data never leaves this fleet (#596)
    why = fleet_calendar.refuses_text(text)
    if why:
        raise ValueError("refused: %s; nothing was written" % why)
    with on_relay(pick_relay(fleet, label, lane)):
        return _send_here(frm, lane, fleet, text, stable_id)


def _send_here(frm, lane, fleet, text, stable_id):
    """send() on the current relay."""
    before = removed_peers()
    try:
        cfg = load_config()
    except RelayError as e:
        raise ValueError("refused: %s@%s can't be reached: %s; nothing was written" % (lane, fleet, e))
    if resolve_peer(cfg, fleet) != fleet:  # the peer renamed itself (#722): its old name still reaches it
        log("relay: %s@%s goes to %s@%s (fleet %s renamed itself)" % (lane, fleet, lane, resolve_peer(cfg, fleet),
                                                                           fleet))
        fleet = resolve_peer(cfg, fleet)
    if fleet not in cfg["peers"]:
        raise ValueError("refused: unknown fleet %r (relay.json peers: %s); nothing was written, and a NAME@FLEET "
                         "address never falls back to a local lane" % (fleet, ", ".join(cfg["peers"]) or "none"))
    if stable_id is not None and (not isinstance(stable_id, str) or not re.fullmatch(r"[0-9a-f]{32}", stable_id)):
        raise ValueError("stable relay ID must be 32 lowercase hexadecimal characters")
    with _Lock("outbox"):
        existing = None
        if stable_id is not None:
            existing = next((it for _, it in read_items() if isinstance(it, dict) and it.get("id") == stable_id), None)
        if existing is None:
            seq = _next_seq(fleet)
            item = {"kind": "msg", "id": stable_id or secrets.token_hex(16), "from": cfg["self"]["name"], "to": fleet,
                    "from_lane": frm, "to_lane": lane, "seq": seq, "ts": int(time.time()), "sentAt": mesh.now(),
                    "text": text}  # sentAt (#776): `ts` is a header field, so seal() drops it from the body
            with publishing(cfg, fleet, before):
                _append_item(item)
        else:
            fields = ("kind", "from", "to", "from_lane", "to_lane", "text")
            if tuple(existing.get(k) for k in fields) != ("msg", cfg["self"]["name"], fleet, frm, lane, text):
                raise ValueError("relay ID %s is already associated with different content" % stable_id)
            item = existing
            seq = item["seq"]
        if stable_id is not None:
            with open(outbox_path(), "rb") as f:
                os.fsync(f.fileno())
    log("relay: queued %s -> %s@%s id %s seq %d" % (frm, lane, fleet, item["id"], seq))
    return "relayed %s@%s (id %s, seq %d), ack pending" % (lane, ref(fleet), item["id"], seq)


def send_to_peer(frm, target, text):
    """`fleet relay send TARGET TEXT`: TARGET is PEER (no lane named: that fleet's ROUTE, the default door) or
    NAME@PEER, either with :RELAY at the end to name the relay (#888). The sender fills in ROUTE, so a receiver from
    before #340 still takes it."""
    if not isinstance(target, str) or not target:
        raise ValueError("refused: a target is required (PEER or NAME@PEER); nothing was written")
    if "@" not in target:
        if not FLEET_NAME.fullmatch(target.partition(":")[0]):
            raise ValueError("invalid fleet name %r: use PEER or NAME@PEER" % (target,))
        target = "%s@%s" % (DOOR, target)
    return send(frm, target, text)


def seal(cfg, item, key=None):
    """The wire body for one outbox item: header {v,id,from,to,ts} in the clear, everything else sealed."""
    to = resolve_peer(cfg, item.get("to"))  # queued before the peer renamed itself (#722): it goes to the new name
    peer = cfg["peers"].get(to)
    if not peer:
        raise RelayError("outbox item %s is for unknown fleet %r" % (item.get("id"), item.get("to")))
    header = {"v": 1, "id": item["id"], "from": cfg["self"]["name"], "to": to, "ts": int(time.time())}
    inner = {k: v for k, v in item.items() if k not in HEADER}
    return fleet_seal.seal_item(key or relay_key(cfg), peer["pub"], header, inner)


# ---------------------------------------------------------------- receive

def _ack(cfg, fleet, of, status, detail, to_lane=None):
    with publishing(cfg, fleet):
        _append_item({"kind": "ack", "id": secrets.token_hex(16), "of": of, "from": cfg["self"]["name"], "to": fleet,
                      "to_lane": to_lane, "status": status, "detail": (detail or "")[:DETAIL_CAP],
                      "ts": int(time.time())})


def preserve_damage(path, raw, location=""):
    """Copy damaged bytes to a private store once, without changing ledger offsets."""
    relative = os.path.relpath(path, mesh.state_dir())
    digest = hashlib.sha256(os.fsencode(relative) + b"\0" + raw).hexdigest()
    archive = relay_dir("damaged", digest)
    try:
        with _Lock("damaged-state"):
            try:
                os.stat(archive)
            except FileNotFoundError:
                _files()._write_bytes(archive, raw)
                log("relay: preserved damaged relay state %s%s as damaged/%s" % (relative, location, digest))
    except OSError as exc:
        raise LocalStateError("could not preserve damaged relay state %s" % relative) from exc


def _state_row(path, raw, valid=None, *, location=""):
    try:
        row = json.loads(raw.decode("utf-8"))
        if not isinstance(row, dict) or (valid is not None and not valid(row)):
            raise ValueError("invalid ledger row")
    except (ValueError, RecursionError):
        preserve_damage(path, raw, location)
        return None
    return row


def state_rows(path, valid=None):
    """Skip preserved bad rows. A read error still leaves the item pending."""
    try:
        for line in mesh._read_lines(path, errors="surrogateescape"):
            row = _state_row(path, line.encode("utf-8", errors="surrogateescape"), valid)
            if row is not None:
                yield row
    except OSError as exc:
        raise LocalStateError("could not read or preserve ledger %s" % os.path.basename(path)) from exc


def _seen(fleet):
    path = relay_dir("seen", "%s.jsonl" % fleet)

    def valid(row):
        return (isinstance(row.get("id"), str) and type(row.get("seq")) is int
                and row.get("status") in STATUSES and isinstance(row.get("detail"), str))

    return {row["id"]: row for row in state_rows(path, valid)}


def _read_int(path, default, *, valid=None):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return default
    if raw.strip():
        try:
            value = int(raw)
        except ValueError:
            preserve_damage(path, raw)
        else:
            if valid is None or valid(value):
                return value
            preserve_damage(path, raw)
    return default


def _read_recv_position(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return ""
    value = raw.strip()
    if RECV_POSITION.fullmatch(value):
        return value.decode("ascii")
    if value:
        preserve_damage(path, raw)
    return ""


def _held_dir(fleet):
    return relay_dir("held", fleet)


def _held(fleet):
    try:
        names = os.listdir(_held_dir(fleet))
    except FileNotFoundError:
        return {}
    out = {}
    for n in names:
        if n.endswith(".json") and n[:-5].isdigit():
            out[int(n[:-5])] = os.path.join(_held_dir(fleet), n)
    return out


def _gap_bound():
    try:
        return float(os.environ.get("FLEET_RELAY_GAP_S", DEFAULT_GAP_S))
    except ValueError:
        return float(DEFAULT_GAP_S)


def peer_sent_at(inner):
    """The sender fleet's send time of a relayed message (#776), or None. It is peer data: only a strict UTC ISO string
    is kept, and a time ahead of this clock is clamped to now, so an age never reads negative."""
    ts = inner.get("sentAt")
    if not isinstance(ts, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", ts):
        return None
    try:
        when = mesh._parse_ts(ts)
    except Exception:  # noqa: BLE001 - peer data
        return None
    if not when:
        return None
    return mesh.now() if when > time.time() else ts


def _process(cfg, fleet, msg_id, inner, refusal=None):
    """Deliver one in-order message (or refuse it), record it as seen, then ack it. Caller holds the peer lock."""
    lane, from_lane, text = inner["to_lane"], inner["from_lane"], inner["text"]
    seen_path = relay_dir("seen", "%s.jsonl" % fleet)
    # Detect an inaccessible ledger before delivering or waking the lane.
    os.makedirs(os.path.dirname(seen_path), exist_ok=True)
    with open(seen_path, "a"):
        pass
    try:
        calendar = _calendar_notice(cfg, fleet, lane, text)  # past the allow list and the gate, nothing else is (#993)
        if refusal is not None:
            status, detail = "refused", refusal
        elif calendar and _files().refused_transfer(fleet, calendar):
            status, detail = "refused", _files().refused_transfer(fleet, calendar)
        elif not calendar and not allowed(cfg, fleet, lane):
            status = "refused"
            detail = "%s is not on fleet %s's allowlist for fleet %s" % (lane, cfg["self"]["name"], fleet)
        elif lane.upper() == _files().LIVE_INTAKE:
            status, detail = "refused", "LIVE-INTAKE accepts transcript files only"
        elif lane.upper() == _files().INBOX_INTAKE:
            status, detail = "refused", "INBOX-INTAKE takes mail and chat from account routing only"
        elif not calendar and text.startswith(CAL_EVENT_NOTICE) and auto_forward_refusal(cfg, fleet):
            status, detail = "refused", auto_forward_refusal(cfg, fleet)
        else:
            to = mesh.orch_name() if lane == DOOR else lane
            sender = "%s@%s" % (from_lane, sender_ref(fleet))
            detail = mesh.deliver(sender, to, inbound_tag(cfg, fleet) + text,
                                  message_id="relay-%s-%s" % (ref(fleet), msg_id), sent_at=peer_sent_at(inner))
            detail = detail.replace(sender, "%s@%s" % (from_lane, fleet))  # the ack must not name a relay (#888)
            status = "queued" if detail.startswith("queued") else "delivered"
    except OSError as exc:
        raise DeliveryStorageError() from exc
    except Exception as exc:
        raise DeliveryStorageError() from LocalStateError("local mailbox state (%s)" % type(exc).__name__)
    log("relay: %s %s from %s@%s to %s: %s" % (status, msg_id, from_lane, fleet, lane, detail))
    record = {"id": msg_id, "seq": inner["seq"], "status": status, "detail": detail[:DETAIL_CAP], "at": mesh.now(),
              "from_lane": from_lane, "to_lane": lane, "line": one_line(text)}  # lanes and line: fleet relay messages (#954)
    mesh._append_line(seen_path, json.dumps(record))
    _ack(cfg, fleet, msg_id, status, detail, from_lane)
    _advance(fleet, inner["seq"])
    return status, detail


LINE_CAP = 120  # one line of a message in `fleet relay messages` and in a relay/seen row (#954)


def one_line(text, cap=LINE_CAP):
    """A message as one line: every run of whitespace is one space, control characters are shown as escapes, clipped to
    cap characters with "..."."""
    line = fleet_inbox_text.name(" ".join(str(text or "").split()))
    return line if len(line) <= cap else line[:cap - 3].rstrip() + "..."


def _plain_rows(path):
    """Rows of a JSONL ledger for a read-only listing: a damaged row is skipped, nothing is written (no
    preserve_damage, unlike state_rows), and a missing file is no rows."""
    out = []
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return out
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _iso_ok(value):
    return isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value) is not None


def messages(since=None):
    """`fleet relay messages` on the current relay (#954): the messages this fleet sent (relay/outbox.jsonl, status from
    relay/acked.jsonl, `pending` until an ack) and received (relay/seen/<fleet>.jsonl), newest first. Each row:
    {at, dir: in|out, peer, relay, from_lane, to_lane, status, line, detail, id}. detail: what the delivery said, such as why
    a message was refused; null on a sent one. since: an epoch; older rows are left out.
    Read-only: no lock, and a damaged row is skipped, never preserved or rewritten."""
    status = {}
    for row in _plain_rows(relay_dir("acked.jsonl")):
        key = row.get("key")
        if isinstance(key, str) and " " in key:
            of, st = key.split(" ", 1)
            if st in STATUSES:
                status[of] = st
    rows, label = [], shown()
    for n, item in enumerate(_plain_rows(outbox_path())):
        if item.get("kind") != "msg" or not isinstance(item.get("id"), str):
            continue
        at = item.get("sentAt") if _iso_ok(item.get("sentAt")) else (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(item["ts"])) if type(item.get("ts")) is int else None)
        rows.append({"at": at, "dir": "out", "peer": item.get("to"), "relay": label, "from_lane": item.get("from_lane"),
                     "to_lane": item.get("to_lane"), "status": status.get(item["id"], "pending"),
                     "line": one_line(item.get("text")), "detail": None, "id": item["id"], "_n": n})
    try:
        names = sorted(os.listdir(relay_dir("seen")))
    except OSError:
        names = []
    for name in names:
        fleet = name[:-len(".jsonl")] if name.endswith(".jsonl") else None
        if not fleet or not FLEET_NAME.fullmatch(fleet):
            continue
        for n, row in enumerate(_plain_rows(relay_dir("seen", name))):
            if not isinstance(row.get("id"), str) or not _iso_ok(row.get("at")):
                continue
            line = row.get("line") if isinstance(row.get("line"), str) else one_line(row.get("detail"))
            rows.append({"at": row["at"], "dir": "in", "peer": fleet, "relay": label,
                         "from_lane": row.get("from_lane") if isinstance(row.get("from_lane"), str) else None,
                         "to_lane": row.get("to_lane") if isinstance(row.get("to_lane"), str) else None,
                         "status": row.get("status") if row.get("status") in STATUSES else "unknown",
                         "line": one_line(line),
                         "detail": one_line(row["detail"]) if isinstance(row.get("detail"), str) else None,
                         "id": row["id"], "_n": n})
    if since is not None:
        rows = [r for r in rows if r["at"] and mesh._parse_ts(r["at"]) >= since]
    rows.sort(key=lambda r: (r["at"] or "", r["_n"]), reverse=True)
    for r in rows:
        del r["_n"]
    return rows


def _advance(fleet, seq):
    path = relay_dir("next", fleet)
    if seq >= _read_int(path, 1):
        mesh._atomic_write(path, "%d\n" % (seq + 1))


def permanent_storage_error(exc):
    return not isinstance(exc, LocalStateError) and exc.errno in (errno.ENAMETOOLONG, errno.ELOOP)


def storage_backoff(record, now):
    failures = record.get("failures", 0) + 1
    record.update(failures=failures, retry_at=now + min(2 ** min(failures, 9), RETRY_MAX_DELAY_S))


def _retry_items(fleet):
    root = relay_dir("retry", fleet)
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return [], set()
    result = []
    unreadable = set()
    for name in sorted(names):
        if not name.endswith(".json") or not fleet_seal.MESSAGE_ID.fullmatch(name[:-5]):
            continue
        path = os.path.join(root, name)
        try:
            with open(path) as f:
                record = json.load(f)
            if (not isinstance(record, dict) or record.get("id") != name[:-5]
                    or not all(type(record.get(k)) in (int, float) and math.isfinite(record[k])
                               for k in ("first", "retry_at"))
                    or type(record.get("failures", 0)) is not int
                    or type(record.get("accepted", False)) is not bool
                    or ("message" in record and (not isinstance(record["message"], dict)
                                                  or not _valid_msg(record["message"])))
                    or ("message" not in record and (not isinstance(record.get("wire"), dict)
                                                      or record["wire"].get("id") != record["id"]
                                                      or record["wire"].get("from") != fleet
                                                      or type(record["wire"].get("ts")) is not int))):
                raise ValueError("invalid retry record")
        except OSError:
            unreadable.add(path)
            continue
        except (ValueError, OverflowError, RecursionError) as exc:
            try:
                os.replace(path, path + ".damaged")
            except OSError:
                pass
            log("relay: skipped damaged retry %s from %s (%s)" % (name[:-5], fleet, type(exc).__name__))
            continue
        result.append((path, record))
    return result, unreadable


def _retry_lane(inner):
    lane = inner["to_lane"]
    return mesh.live_name(mesh.orch_name() if lane == DOOR else lane)


def _defer(fleet, msg_id, items, *, inner=None, wire=None, error=None, receipt=False):
    path = relay_dir("retry", fleet, msg_id + ".json")
    records, unreadable = items
    if path in unreadable or any(existing == path for existing, _ in records):
        return True
    if not receipt and len(unreadable) + sum(not rec.get("receipt") for _, rec in records) >= RETRY_MAX_ITEMS:
        return False
    now = time.time()
    rec = {"id": msg_id, "first": now, "retry_at": now, "receipt": receipt}
    if inner is not None:
        rec["message"] = inner
    else:
        rec["wire"] = wire
    if error is not None:
        storage_backoff(rec, now)
    _files()._write_json(path, rec)
    if error is not None:
        log("relay: held %s from %s for storage retry (%s)" % (msg_id, fleet, type(error).__name__))
    return True


def _deliver_in_order(cfg, fleet, msg_id, inner):
    items = _retry_items(fleet)
    lane = _retry_lane(inner)
    error = None
    records, unreadable = items
    if not unreadable and not any("message" in rec and _retry_lane(rec["message"]) == lane for _, rec in records):
        try:
            return _process(cfg, fleet, msg_id, inner)
        except DeliveryStorageError as exc:
            error = exc.__cause__
            if permanent_storage_error(error):
                return _process(cfg, fleet, msg_id, inner, "local mailbox cannot be stored (%s)" % error.strerror)
    if not _defer(fleet, msg_id, items, inner=inner, error=error):
        return _process(cfg, fleet, msg_id, inner, "local storage retry queue is full")
    _advance(fleet, inner["seq"])
    return "held", "waiting for local mailbox storage"


def _flush_retries(cfg, key):
    try:
        fleets = os.listdir(relay_dir("retry"))
    except FileNotFoundError:
        return
    now = time.time()
    for fleet in sorted(fleets):
        if not FLEET_NAME.fullmatch(fleet):
            continue
        with _Lock("peer-%s" % fleet):
            blocked = set()
            items, unreadable = _retry_items(fleet)
            items.sort(key=lambda item: item[1].get("message", {}).get("seq", 0))
            for path, rec in items:
                msg_id = rec["id"]
                expired = not rec.get("receipt") and now - rec["first"] >= RETRY_EXPIRE_S
                if fleet not in cfg["peers"]:
                    if expired:
                        log("relay: dropped held %s from %s: storage retry expired after peer removal"
                                 % (msg_id, fleet))
                        os.unlink(path)
                    continue
                inner = rec.get("message")
                lane = _retry_lane(inner) if inner is not None else None
                # the name it was sent to: after the repair `lane` is the successor
                old_desk = inner is not None and inner["to_lane"].upper() in fleet_desks_retired.RETIRED
                if expired and old_desk and fleet_desks_retired.damage():
                    expired = False  # part of issue #505: it waits for the repair, however long that takes
                # The destination of an unreadable record is unknown. Keep this peer's texts
                # in order while still retrying readable control records and other peers.
                if lane is not None and unreadable:
                    continue
                can_expire = lane is not None and expired
                if lane in blocked or (now < rec["retry_at"] and not can_expire):
                    if lane is not None:
                        blocked.add(lane)
                    continue
                if inner is None:
                    # Retry only authenticated control/file messages. The envelope is kept sealed on disk.
                    settled = _retry_control(cfg, fleet, rec, key, expired)
                    if not settled:
                        storage_backoff(rec, now)
                        _files()._write_json(path, rec)
                        continue
                else:
                    try:
                        seen = _seen(fleet).get(msg_id)
                        if seen:
                            _ack(cfg, fleet, msg_id, seen["status"], seen.get("detail"), inner["from_lane"])
                        else:
                            refusal = "local mailbox storage retry expired" if expired else None
                            try:
                                # one more try for an old desk: it may have waited all that time for the repair
                                _process(cfg, fleet, msg_id, inner, None if old_desk else refusal)
                            except DeliveryStorageError as exc:
                                error = exc.__cause__
                                if expired and old_desk and not isinstance(error, fleet_desks_retired.Unreadable):
                                    _process(cfg, fleet, msg_id, inner, refusal)
                                elif not permanent_storage_error(error):
                                    raise error
                                else:
                                    _process(cfg, fleet, msg_id, inner,
                                             "local mailbox cannot be stored (%s)" % error.strerror)
                    except OSError:
                        blocked.add(lane)
                        storage_backoff(rec, now)
                        _files()._write_json(path, rec)
                        continue
                os.unlink(path)


def _drain(cfg, fleet):
    """Process held messages that are now in order; skip a gap that has held them past the bound."""
    while True:
        held = _held(fleet)
        if not held:
            try:
                os.unlink(relay_dir("gap", fleet))
            except FileNotFoundError:
                pass
            return
        nxt = _read_int(relay_dir("next", fleet), 1)
        for seq in tuple(held):
            if seq < nxt:
                os.unlink(held.pop(seq))
        if not held:
            continue
        if nxt not in held:
            since = _read_int(relay_dir("gap", fleet), None)
            if since is None:
                mesh._atomic_write(relay_dir("gap", fleet), "%d\n" % int(time.time()))
                return
            if time.time() - since < _gap_bound():
                return
            low = min(held)
            log("relay: gap from %s seq %d-%d held past %ds; delivering from seq %d" % (
                fleet, nxt, low - 1, int(_gap_bound()), low))
            mesh._atomic_write(relay_dir("next", fleet), "%d\n" % low)
            nxt = low
        path = held[nxt]
        with open(path, "rb") as f:
            raw = f.read()

        def valid(record):
            inner = record.get("inner")
            return (isinstance(record.get("id"), str) and isinstance(inner, dict)
                    and _valid_msg(inner) and inner["seq"] == nxt)

        rec = _state_row(path, raw, valid)
        if rec is None:
            os.unlink(path)
            continue
        seen = _seen(fleet).get(rec["id"])
        if seen:
            _ack(cfg, fleet, rec["id"], seen["status"], seen.get("detail"), rec["inner"]["from_lane"])
            mesh._atomic_write(relay_dir("next", fleet), "%d\n" % (nxt + 1))
        else:
            _deliver_in_order(cfg, fleet, rec["id"], rec["inner"])
        os.unlink(path)
        try:
            os.unlink(relay_dir("gap", fleet))
        except FileNotFoundError:
            pass


def _valid_msg(inner):
    try:
        mesh._check_name(inner.get("to_lane"))
        mesh._check_name(inner.get("from_lane"))
    except ValueError:
        return False
    return (type(inner.get("seq")) is int and 1 <= inner["seq"] <= MAX_SEQUENCE
            and isinstance(inner.get("text"), str))


def receipt_row(ident, to, text, status):
    """The inbox row of a RELAY-ACK or RELAY-FILE-ACK receipt. A `delivered` one is only news the lane can read at its
    next peer_inbox, so it carries `quiet` (issue #920: no doorbell, no wake, no unread watch). `queued` and `refused`
    need a reaction and stay unquiet. Neither kind reopens a lane."""
    rec = {"id": ident, "at": mesh.now(), "from": "RELAY", "to": to, "text": text}
    if status == "delivered":
        rec["quiet"] = "receipt"
    return rec


def _on_ack(cfg, fleet, inner):
    """An ack from `fleet`: a RELAY-ACK line into the inbox of the lane that sent the message, once per status."""
    of, status = inner.get("of"), inner.get("status")
    if status not in STATUSES or not isinstance(of, str):
        log("relay: dropped a malformed ack from %s" % fleet)
        return "dropped", "malformed ack"
    sent = None
    for _, it in read_items():
        if it.get("id") == of and resolve_peer(cfg, it.get("to")) == fleet:
            if it.get("kind") == RENAME_KIND:  # a peer's receipt for this fleet's rename notice (#722)
                return rename_receipt(it, fleet, status, inner.get("detail"))
            if it.get("kind") == "msg":
                sent = it
                break
    if not sent:
        if status == "refused" and _files().on_refused_wire(fleet, of, inner.get("detail"), cfg):
            return "acked", "refused file transfer"
        log("relay: dropped an ack from %s for %s: not a message this fleet sent there" % (fleet, of))
        return "dropped", "ack for an unknown message"
    key = "%s %s" % (of, status)
    acked = relay_dir("acked.jsonl")
    with _Lock("acked"):
        for row in state_rows(acked, lambda record: isinstance(record.get("key"), str)):
            if row["key"] == key:
                return "dup", "ack already recorded"
        detail = inner.get("detail") if isinstance(inner.get("detail"), str) else ""
        text = "RELAY-ACK %s %s %s@%s: %s" % (of, status, sent["to_lane"], sender_ref(fleet), detail[:DETAIL_CAP])
        ident = "relay-ack-%s-%s" % (of, status)
        frm_lane, text = fleet_desks_retired.readdress(sent["from_lane"], text, ident)
        rec = receipt_row(ident, frm_lane, text, status)
        path = mesh._inbox_path(frm_lane)
        if not any(row.get("id") == rec["id"] for row in state_rows(path)):
            mesh._append_line(path, json.dumps(rec))  # a delivered receipt is quiet (no wake); queued and refused wake
        mesh._append_line(acked, json.dumps({"key": key, "at": mesh.now()}))
    log("relay: ack %s %s from %s for %s" % (status, of, fleet, frm_lane))
    return "acked", status


def _refuse_control(cfg, fleet, wid, inner, detail, storage=False):
    log("relay: refused %s from %s: %s" % (wid, fleet, detail))
    if inner["kind"] in ("file-manifest", "file-chunk"):
        if storage and _files().refuse_storage(cfg, fleet, inner.get("xfer"), detail):
            return "refused", detail
        _ack(cfg, fleet, wid, "refused", detail)
    return "refused", detail


def _control_seen_path(fleet):
    return relay_dir("seen-control", "%s.jsonl" % fleet)


def _is_waiting(fleet, wid):
    """True while this item is stored here and will still get its own receipt. Reads only, so a damaged record
    stays for the code that owns it. Caller holds the peer lock."""
    if os.path.lexists(relay_dir("retry", fleet, wid + ".json")):
        return True
    nxt = _read_int(relay_dir("next", fleet), 1)
    for seq, path in _held(fleet).items():
        if seq < nxt:
            continue  # _drain drops these: they were already handled
        try:
            with open(path, "rb") as f:
                record = json.loads(f.read())
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(record, dict) and record.get("id") == wid:
            return True
    return False


def _was_delivered(fleet, wid):
    """True when an expired copy of this item needs no refusal: it was delivered, or it is stored and waiting."""
    seen = _seen(fleet).get(wid)
    if seen and seen["status"] in ("delivered", "queued"):
        return True
    if _is_waiting(fleet, wid):
        return True
    try:
        return any(row["id"] == wid for row in state_rows(
            _control_seen_path(fleet), lambda row: isinstance(row.get("id"), str)
            and fleet_seal.MESSAGE_ID.fullmatch(row["id"])))
    except LocalStateError as exc:
        log("relay: could not check the control record of %s from %s (%s)" % (
            wid, fleet, type(exc.__cause__).__name__))
        return False


def _record_control_delivery(fleet, wid):
    # Other ledgers identify logical transfers or receipts, rather than wire IDs. This one only keeps an
    # expired replay quiet, so a failed write must not hold up an item that was already handled.
    try:
        mesh._append_line(_control_seen_path(fleet), json.dumps({"id": wid}))
    except OSError as exc:
        log("relay: skipped the control record of %s from %s (%s)" % (wid, fleet, type(exc).__name__))


def _handle_control(cfg, fleet, wid, inner, key):
    import fleet_accounts
    try:
        kind = inner["kind"]
        if kind == fleet_accounts.KIND:
            status, detail = fleet_accounts.accept(cfg, fleet, inner, key, wid)
        elif kind == "ack":
            if fleet_accounts.acknowledge(cfg, fleet, inner, key):
                status, detail = "acked", "account claim snapshot receipt"
            else:
                status, detail = _on_ack(cfg, fleet, inner)
        else:
            status, detail = _files().on_item(cfg, fleet, wid, inner)
        if status in ("acked", "delivered", "dup", "failed", "partial", "progress", "resend", "stored"):
            _record_control_delivery(fleet, wid)
        return status, detail
    except OSError:
        raise
    except Exception as exc:
        raise LocalStateError("could not handle relay control (%s)" % type(exc).__name__) from exc


def _retry_control(cfg, fleet, rec, key, expired):
    wire = rec["wire"]
    wid = wire["id"]
    if rec.get("accepted"):  # handled by an earlier version that then waited to record it
        _record_control_delivery(fleet, wid)
        return True
    try:
        # A previously authenticated envelope can be retried after an agent outage.
        inner = fleet_seal.open_item(key, cfg["self"]["name"], _roster(cfg), wire, now=wire["ts"])
    except ValueError:
        log("relay: dropped held %s from %s: peer authentication changed" % (wid, fleet))
        return True
    try:
        _handle_control(cfg, fleet, wid, inner, key)
    except LocalStateError:
        return False
    except OSError as exc:
        if inner["kind"] in ("ack", "file-ack"):
            return False
        if permanent_storage_error(exc):
            reason = "local storage cannot accept item (%s)" % exc.strerror
        elif expired:
            reason = "local storage retry expired"
        else:
            return False
        _refuse_control(cfg, fleet, wid, inner, reason, storage=True)
    return True


def receive(cfg, wire, key=None):
    """Handle one wire envelope pulled from the relay. Returns {"id", "status", "detail"} after every local write.

    status: delivered | queued | refused (acked back), held (waits for an earlier seq), dup (seen: acked again,
    nothing written), dropped (unknown sender or bad header: no key to ack with), acked / dup for an ack."""
    wid = wire.get("id") if isinstance(wire, dict) else None
    if isinstance(wire, dict) and "from_now" in wire:  # the relay's unsealed rename hint (#722): never trusted
        wire = {k: v for k, v in wire.items() if k != "from_now"}
    me, roster = cfg["self"]["name"], _roster(cfg)
    if isinstance(wire, dict) and wire.get("to") in my_names(cfg):
        me = wire["to"]  # mail sealed for this fleet's old name, delivered through the relay alias (#722)
    try:
        fleet = fleet_seal.check_header(me, roster, wire)
    except ValueError as e:
        if str(e) == "Unknown sender":
            got = _from_renamed(cfg, wire, key, me)
            if got is not None:
                return got
        log("relay: dropped envelope %s: %s" % (wid, e))
        return {"id": wid, "status": "dropped", "detail": str(e)}
    sealed_as, fleet = fleet, resolve_peer(cfg, fleet)
    try:
        key = key or relay_key(cfg)
        inner = fleet_seal.open_item(key, me, roster, wire)
    except ValueError as e:  # nothing is written and no sequence is used up
        if isinstance(e, fleet_seal.ExpiredEnvelope):
            # A rewind can fetch envelopes that were accepted before they expired.
            with _Lock("peer-%s" % fleet):
                if _was_delivered(fleet, wid):
                    return {"id": wid, "status": "dropped", "detail": "expired envelope already delivered"}
        detail = "refused by fleet %s: the message failed authentication (%s)" % (me, e)
        log("relay: refused envelope %s from %s: %s" % (wid, fleet, e))
        with _Lock("peer-%s" % fleet):
            _ack(cfg, fleet, wid, "refused", detail)
        return {"id": wid, "status": "refused", "detail": detail}
    kind = inner.get("kind")
    if kind == RENAME_KIND:
        return _on_rename_notice(cfg, fleet, sealed_as, wid, inner, key)
    # Removal takes this same lock during cleanup. Recheck after opening the envelope
    # so neither delivery nor a deferred control can recreate state after cleanup.
    with _Lock("peer-%s" % fleet):
        cfg = without_removed(cfg)
        if fleet not in cfg["peers"]:
            return {"id": wid, "status": "dropped", "detail": "peer removed"}
        import fleet_accounts
        if kind in _files().KINDS or kind in ("ack", fleet_accounts.KIND):
            try:
                st, detail = _handle_control(cfg, fleet, wid, inner, key)
            except OSError as exc:
                receipt = kind in ("ack", "file-ack")
                if not receipt and permanent_storage_error(exc):
                    detail = "local storage cannot accept item (%s)" % exc.strerror
                    st, detail = _refuse_control(cfg, fleet, wid, inner, detail, storage=True)
                elif _defer(fleet, wid, _retry_items(fleet), wire=wire, error=exc, receipt=receipt):
                    st, detail = "held", "waiting for local storage"
                elif isinstance(exc, LocalStateError):
                    # The durable local queue is full. Leave this item with the relay.
                    raise
                else:
                    st, detail = _refuse_control(cfg, fleet, wid, inner, "local storage retry queue is full", storage=True)
            return {"id": wid, "status": st, "detail": detail}
        if kind != "msg" or not _valid_msg(inner):
            detail = "refused by fleet %s: malformed message" % me
            _ack(cfg, fleet, wid, "refused", detail)
            return {"id": wid, "status": "refused", "detail": detail}
        seen = _seen(fleet).get(wid)
        if seen:
            _ack(cfg, fleet, wid, seen["status"], seen.get("detail"), inner["from_lane"])
            if _read_int(relay_dir("next", fleet), 1) == inner["seq"]:
                try:
                    _advance(fleet, inner["seq"])
                except OSError as exc:
                    # Delivery and its receipt are already durable. Let the rest of
                    # the batch progress even if the secondary sequence file is blocked.
                    log("relay: sequence for %s could not advance (%s)" % (fleet, type(exc).__name__))
            _drain(cfg, fleet)
            return {"id": wid, "status": "dup", "detail": "already %s" % seen["status"]}
        nxt = _read_int(relay_dir("next", fleet), 1)
        if inner["seq"] > nxt:
            mesh._atomic_write(os.path.join(_held_dir(fleet), "%d.json" % inner["seq"]),
                               json.dumps({"id": wid, "inner": inner}))
            _drain(cfg, fleet)
            return {"id": wid, "status": "held", "detail": "waiting for seq %d" % nxt}
        status, detail = _deliver_in_order(cfg, fleet, wid, inner)
        _drain(cfg, fleet)
    return {"id": wid, "status": status, "detail": detail}


def flush_gaps(cfg):
    """Deliver held messages whose gap passed the bound (pump_once calls it every round)."""
    for fleet in cfg["peers"]:
        if _held(fleet):
            with _Lock("peer-%s" % fleet):
                _drain(cfg, fleet)


# ---------------------------------------------------------------- fleet rename (#722)
#
# The renaming side (fleet relay rename OLD NEW --apply, in fleet_relay_agent) renames itself at the relay, switches
# self.name to NEW (OLD goes to self.previous_names while the relay alias lives), then queues one RENAME_KIND notice per
# peer. The notice is sealed as NEW with this fleet's same static key, so a peer that only knows OLD finds it by trying
# its peers' keys (_from_renamed): only the holder of OLD's private key can seal it. The peer then re-keys its entry
# (rename_peer) and its per-peer state, keeping allow, files and account_claims as they were.

RENAME_KIND = "fleet-rename"
HELD_RENAME_MAX = 256  # per unknown sender: mail sealed as NEW that came before NEW's rename notice


def rename_journal_path():
    return relay_dir("rename.json")


def read_rename_journal():
    """The renaming side's journal ({old, new, grace_until, steps, notices, acked}), or None."""
    try:
        with open(rename_journal_path()) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise RelayError("relay/rename.json is unreadable: %s" % e)
    if not isinstance(doc, dict) or not FLEET_NAME.fullmatch(str(doc.get("old"))) or not FLEET_NAME.fullmatch(
            str(doc.get("new"))):
        raise RelayError("relay/rename.json is damaged: want {old, new, ...}")
    for k in ("steps", "notices", "acked"):
        if not isinstance(doc.get(k), dict):
            doc[k] = {}
    return doc


def config_lock():
    """The one lock every relay.json writer holds from its read to its write, so two edits never lose one (#519)."""
    return _Lock("config")


def replace_config(doc, path=None):
    """Write relay.json atomically, mode 0600, and only once the new text loads: a temp file is written, checked with
    load_config and moved into place; a refusal removes it and leaves relay.json as it was. The caller holds
    config_lock() across its read and this write (#519)."""
    path = path or config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # a stale temp file from a crash keeps its own mode through O_CREAT
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(doc, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        load_config(tmp)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def write_rename_journal(doc):
    _write_private(rename_journal_path(), json.dumps(doc, indent=2, sort_keys=True) + "\n")


def _write_private(path, text):
    """Atomic write, mode 0600 (relay.json and the rename journal)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = os.path.join(os.path.dirname(path), ".%s.%d.tmp" % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def rename_receipt(item, fleet, status, detail):
    """A peer's ack for this fleet's rename notice: record it in the journal, once per peer and status."""
    with _Lock("rename"):
        doc = read_rename_journal()
        if doc is None or doc["notices"].get(item.get("to")) != item.get("id"):
            log("relay: ack %s from %s for an old rename notice" % (status, fleet))
            return "dup", "old rename notice"
        prev = doc["acked"].get(item["to"]) or {}
        if prev.get("status") == status:
            return "dup", "rename receipt already recorded"
        doc["acked"][item["to"]] = {"status": status, "at": mesh.now(), "as": fleet,
                                    "detail": (detail if isinstance(detail, str) else "")[:DETAIL_CAP]}
        write_rename_journal(doc)
    log("relay: peer %s %s the rename %s -> %s" % (fleet, status, doc["old"], doc["new"]))
    return "acked", "rename notice %s" % status


def queue_rename_notice(cfg, peer, old, new, grace_until, pub):
    """Append one rename notice for `peer` to the outbox; returns its id. Caller records it in the journal."""
    item = {"kind": RENAME_KIND, "id": secrets.token_hex(16), "from": new, "to": peer, "old": old, "new": new,
            "pub": pub, "grace_until": grace_until, "ts": int(time.time())}
    with _Lock("outbox"), publishing(cfg, peer):
        _append_item(item)
    log("relay: queued rename notice %s -> %s for %s id %s" % (old, new, peer, item["id"]))
    return item["id"]


def _held_rename_dir(sender, *parts):
    return relay_dir("held-rename", sender, *parts)


def _from_renamed(cfg, wire, key, me):
    """An envelope from a name this fleet doesn't know. If one peer's key opens it, that peer renamed itself: a rename
    notice re-keys the peer; anything else it sent as its new name waits in relay/held-rename until the notice comes.
    None when no peer key opens it (the caller drops it, as before)."""
    sender, wid, ts = wire.get("from"), wire.get("id"), wire.get("ts")
    if not isinstance(sender, str) or not FLEET_NAME.fullmatch(sender) or not isinstance(wid, str) or not \
            fleet_seal.MESSAGE_ID.fullmatch(wid):
        return None
    key = key or relay_key(cfg)
    for name, peer in sorted(cfg["peers"].items()):
        try:
            # a notice may sit at the relay past the 24 h window while the peer is offline: its age doesn't matter,
            # it re-keys the same way whenever it comes; anything else is checked again, window included, on replay
            inner = fleet_seal.open_item(key, me, {sender: peer["pub"]}, wire, now=ts if type(ts) is int else None)
        except ValueError:
            continue
        if inner.get("kind") == RENAME_KIND:
            return _on_rename_notice(cfg, name, sender, wid, inner, key)
        held = _held_rename_dir(sender)
        try:
            n = len(os.listdir(held))
        except FileNotFoundError:
            n = 0
        if n >= HELD_RENAME_MAX:
            log("relay: dropped %s from %s (signed by peer %s): too many waiting for its rename notice" % (
                wid, sender, name))
            return {"id": wid, "status": "dropped", "detail": "too many held for a rename notice"}
        with _Lock("peer-%s" % name):
            if name not in without_removed(cfg)["peers"]:
                return {"id": wid, "status": "dropped", "detail": "peer removed"}
            row = {"wire": wire, "peer": name, "at": mesh.now()}
            mesh._atomic_write(_held_rename_dir(sender, wid + ".json"), json.dumps(row))
        log("relay: held %s from %s, signed by peer %s: waiting for its rename notice" % (wid, sender, name))
        return {"id": wid, "status": "held", "detail": "signed by peer %s under the unknown name %s; waiting for "
                "its rename notice" % (name, sender)}
    return None


def _on_rename_notice(cfg, owner, sealed_as, wid, inner, key):
    """A rename notice authenticated with peer `owner`'s key and sealed as `sealed_as`. Accepted only when it renames
    `owner` itself; re-keys the peer, acks to the new name and replays what waited for it."""
    old, new, until = inner.get("old"), inner.get("new"), inner.get("grace_until")
    if not (isinstance(old, str) and isinstance(new, str) and FLEET_NAME.fullmatch(old) and FLEET_NAME.fullmatch(new)
            and old != new and _opt_int(until)):
        return _refuse_rename(cfg, owner, wid, "malformed rename notice")
    if new == owner and resolve_peer(cfg, old) == owner:
        with _Lock("peer-%s" % owner):
            _ack(cfg, owner, wid, "delivered", "peer %s is already %s" % (old, new))
        return {"id": wid, "status": "dup", "detail": "already renamed %s -> %s" % (old, new)}
    if old != owner or sealed_as not in (old, new):
        return _refuse_rename(cfg, owner, wid, "a rename notice from %s may only rename %s (it named %s -> %s)"
                              % (owner, owner, old, new))
    if isinstance(inner.get("pub"), str) and inner["pub"] != fleet_seal.b64_encode(cfg["peers"][owner]["pub"]):
        return _refuse_rename(cfg, owner, wid, "the rename notice names another public key")
    try:
        detail = rename_peer(old, new, until=until, via="rename notice %s" % wid,
                             expected_pub=cfg["peers"][owner]["pub"])
        cfg2 = dict(load_config(), **{k: v for k, v in cfg.items() if k.startswith("_")})
    except _PeerChanged:
        return {"id": wid, "status": "dropped", "detail": "peer changed before rename"}
    except RelayConfigError as e:  # its text can name local paths and another relay: for this box only (#888)
        log("relay: relay.json can't be used for rename notice %s: %s" % (wid, e))
        return _refuse_rename(cfg, owner, wid, "its relay settings can't be used right now, so nothing was "
                              "renamed; once they are fixed, run fleet relay peer %s --renamed-to %s there" % (old, new))
    except RelayError as e:
        return _refuse_rename(cfg, owner, wid, str(e))
    with _Lock("peer-%s" % new):
        _ack(cfg2, new, wid, "delivered", detail)
    replayed = _replay_held_rename(cfg2, new, key)
    return {"id": wid, "status": "renamed", "detail": detail, "cfg": cfg2, "replayed": replayed}


def _refuse_rename(cfg, owner, wid, detail):
    detail = "refused by fleet %s: %s" % (cfg["self"]["name"], detail)
    log("relay: %s (notice %s from peer %s)" % (detail, wid, owner))
    with _Lock("peer-%s" % owner):
        _ack(cfg, owner, wid, "refused", detail)
    return {"id": wid, "status": "refused", "detail": detail}


def _replay_held_rename(cfg, new, key):
    out = []
    try:
        names = sorted(os.listdir(_held_rename_dir(new)))
    except FileNotFoundError:
        return out
    recs = []
    for n in names:
        path = _held_rename_dir(new, n)
        try:
            with open(path) as f:
                recs.append((path, json.load(f)["wire"]))
        except (OSError, ValueError, KeyError, TypeError):
            log("relay: dropped unreadable held-rename %s" % n)
            os.unlink(path)
    for path, wire in sorted(recs, key=lambda pw: (pw[1].get("ts") or 0) if isinstance(pw[1], dict) else 0):
        got = receive(cfg, wire, key)
        out.append(got)
        os.unlink(path)
    return out


PEER_STATE_FILES = ("seq/{}", "next/{}", "seen/{}.jsonl", "seen-control/{}.jsonl", "live-capabilities/{}",
                    "live-advertised/{}")
PEER_STATE_DIRS = ("held/{}", "retry/{}", "incoming/{}")


def _move_peer_state(cfg, old, new):
    """Move per-peer state OLD -> NEW so sequences, seen ids, held and retried mail, and file transfers carry on.
    A NEW file that already exists is merged (counters keep the larger value, ledgers are appended)."""
    moved = []
    for tpl in PEER_STATE_FILES + PEER_STATE_DIRS:
        src, dst = relay_dir(tpl.format(old)), relay_dir(tpl.format(new))
        if not os.path.lexists(src):
            continue
        if not os.path.lexists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
        elif tpl in ("seq/{}", "next/{}"):
            mesh._atomic_write(dst, "%d\n" % max(_read_int(src, 0), _read_int(dst, 0)))
            os.unlink(src)
        elif tpl.endswith(".jsonl"):
            with open(src, "rb") as f:
                data = f.read()
            with open(dst, "ab") as f:
                f.write(data if data.endswith(b"\n") or not data else data + b"\n")
            os.unlink(src)
        else:
            log("relay: rename %s -> %s left %s in place: %s already exists" % (old, new, src, dst))
            continue
        moved.append(tpl.format(new))
    drop = _files().drop_dir(cfg)
    for sub_ in (".staging", ".live-intake"):
        src, dst = os.path.join(drop, sub_, old), os.path.join(drop, sub_, new)
        if os.path.isdir(src) and not os.path.lexists(dst):
            os.rename(src, dst)
            moved.append("%s/%s" % (sub_, new))
    return moved


class _PeerChanged(RelayError):
    """A rename notice was opened before the sender was removed or replaced."""


def rename_peer(old, new, *, until=None, via="hand", expected_pub=None):
    """Re-key peer OLD as NEW in relay.json: the entry keeps every field it had (allow, files, account_claims, pub),
    OLD goes to renamed_peers (so OLD@... addresses and mail sealed as OLD still reach it), and the per-peer state
    moves. Returns a one-line detail; raises RelayError. Re-runnable: a done rename returns "already"."""
    with config_lock():
        cfg = load_config()
        path = config_path()
        with open(path) as f:
            doc = json.load(f)
        if expected_pub is not None and cfg["peers"].get(old, {}).get("pub") != expected_pub:
            raise _PeerChanged("peer changed before rename")
        peers = doc.setdefault("peers", {})
        renamed = doc.get("renamed_peers") if isinstance(doc.get("renamed_peers"), dict) else {}
        if new == cfg["self"]["name"]:
            raise RelayError("peer %s can't be renamed to this fleet's own name %s" % (old, new))
        if old not in peers:
            if new in peers and resolve_peer(cfg, old) == new:
                return "peer %s is already %s" % (old, new)
            raise RelayError("no peer %s in relay.json (peers: %s)" % (old, ", ".join(sorted(peers)) or "none"))
        if new in peers:
            raise RelayError("peer %s already exists in relay.json; a rename never merges two peers" % new)
        with _Lock("peer-%s" % old), _Lock("peer-%s" % new):
            moved = _move_peer_state(cfg, old, new)
        peers[new] = peers.pop(old)
        for rec in renamed.values():  # a chain A -> OLD -> NEW: A follows to NEW
            if isinstance(rec, dict) and rec.get("new") == old:
                rec["new"] = new
        renamed.pop(new, None)  # a peer renaming back to a name it had
        renamed[old] = {"new": new, "at": int(time.time()), "until": until}
        doc["renamed_peers"] = renamed
        replace_config(doc, path)  # checked before it replaces relay.json
    detail = "peer fleet %s is now %s (%s); allow, files and account_claims kept%s" % (
        old, new, via, "; moved %s" % ", ".join(moved) if moved else "")
    log("relay: %s" % detail)
    try:  # one line for this fleet's door; an inbox line never wakes or reopens
        to = mesh.orch_name()
        rec = {"id": "relay-rename-%s-%s" % (ref(old), ref(new)), "at": mesh.now(), "from": "RELAY", "to": to,
               "text": "RELAY-RENAME %s%s" % ("relay %s: " % relay_label() if relay_label() else "", detail)}
        path = mesh._inbox_path(to)
        if not any(row.get("id") == rec["id"] for row in state_rows(path)):
            mesh._append_line(path, json.dumps(rec))
    except Exception as e:  # noqa: BLE001 - the rename is done; the note is a courtesy
        log("relay: rename note for the door not written (%s)" % type(e).__name__)
    return detail


# ---------------------------------------------------------------- taking a peer away
#
# relay/removed.json: {NAME: {"at", "done", "items": [outbox ids]}} for a removed peer and each older name it had. It
# keeps what was queued before from going out after a new peer takes the name, and tells a round that began with the
# old relay.json to stop. The outbox itself is never edited: an ack still finds the message it is for.

def removed_path():
    return relay_dir("removed.json")


def removed_peers():
    """The names in removed.json, {} without one. A file that can't be read stops the caller: nothing may go out."""
    try:
        with open(removed_path(), encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict) or not all(isinstance(r, dict) and isinstance(r.get("items"), list)
                                                for r in doc.values()):
            raise ValueError("not an object of names")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise LocalStateError("cannot read %s, which names removed peers" % removed_path()) from exc
    return doc


def without_removed(cfg):
    """Drop removed peers and refresh the permissions of peers rejoined with the same key."""
    gone = removed_peers()
    if not any(name in cfg["peers"] for name in gone):
        return cfg
    try:
        now = load_config()["peers"]
    except RelayError as exc:
        raise LocalStateError("cannot tell from relay.json whether a removed peer is back") from exc
    lost = {n for n, p in cfg["peers"].items() if n in gone and (n not in now or now[n]["pub"] != p["pub"])}
    # A same-key rejoin may have narrower permissions than the round began with.
    peers = {n: now[n] if n in gone else p for n, p in cfg["peers"].items() if n not in lost}
    # DefaultAllow compares equal to a fixed desk list even when it grants extra live lanes.
    return dict(cfg, peers=peers,
                renamed_peers={old: rec for old, rec in (cfg.get("renamed_peers") or {}).items()
                               if resolve_peer(cfg, old) not in lost})


def _send_item(cfg, item, client, key):
    """Seal and send one outbox item, unless its peer was removed after it was queued."""
    if item["id"] in (removed_peers().get(item["to"]) or {}).get("items", ()):
        raise RelayError("fleet %s was removed after this was queued" % item["to"])
    client.send(seal(without_removed(cfg), item, key))


def _unlink_all(folder, keep=()):
    """Empty a folder of per-peer state; how many entries went."""
    try:
        names = [n for n in os.listdir(folder) if n not in keep]
    except (FileNotFoundError, NotADirectoryError):
        return 0
    for n in names:
        at = os.path.join(folder, n)
        if os.path.isdir(at) and not os.path.islink(at):
            shutil.rmtree(at)
        else:
            os.unlink(at)
    if not keep:
        os.rmdir(folder)
    return len(names)


def remove_peer(fleet):
    """Take peer `fleet` off the current relay: its key, lanes and settings, its older names, its account claims and
    what is still to go to it. Received files, the seen lists and inbox history stay. Returns counts for the human;
    raises RelayError. A removal that stopped half way is finished by running it again."""
    import fleet_accounts
    with config_lock():
        cfg = load_config()
        path = config_path()
        with open(path) as f:
            doc = json.load(f)
        gone = removed_peers()
        if fleet in cfg["peers"]:
            names = [fleet] + sorted(old for old in cfg.get("renamed_peers") or {} if resolve_peer(cfg, old) == fleet)
            try:
                fleet_accounts.exclusions(cfg)  # a peer kept out of account claims stays out if it is added again
            except (OSError, ValueError, RecursionError) as exc:
                raise RelayError("cannot save account claim exclusions; check private state; nothing was removed") from exc
        elif fleet in gone and not gone[fleet].get("done"):
            names = sorted(n for n, rec in gone.items() if rec.get("of") == fleet)
        else:
            raise RelayError("no peer %s in relay.json (peers: %s); nothing was removed"
                             % (fleet, ", ".join(sorted(cfg["peers"])) or "none"))

        removal = secrets.token_hex(16)
        notices = {}
        with contextlib.suppress(RelayError):
            notices = (read_rename_journal() or {}).get("notices", {})

        def record(done):
            waiting = [it for _, it in read_items(checkpoint=relay_dir("outbox.offset")) if it["to"] in names]
            for name in names:
                old = (gone.get(name) or {}).get("items", [])
                gone[name] = {"of": fleet, "notice": notices.get(name), "removal": removal, "at": int(time.time()), "done": done,
                              "items": sorted({*old, *(it["id"] for it in waiting if it["to"] == name)})}
            _write_private(removed_path(), json.dumps(gone, sort_keys=True) + "\n")
            return sum(it["kind"] == "msg" for it in waiting)

        with _Lock("publish"):
            messages = record(False)  # before relay.json changes: a round under way reads it
            if fleet in cfg["peers"]:
                doc["peers"].pop(fleet)
                for name in names[1:]:
                    doc["renamed_peers"].pop(name, None)
                replace_config(doc, path)
                messages = record(False)  # and what was queued up to that moment
        held = 0
        for name in names:
            with _Lock("peer-%s" % name), _Lock("account-claims-%s" % name):
                held += _unlink_all(relay_dir("held", name)) + _unlink_all(relay_dir("retry", name))
                _unlink_all(relay_dir("incoming", name), keep=("done.jsonl",))
                _unlink_all(relay_dir("account-claims", name))
                _unlink_all(os.path.join(_files().drop_dir(cfg), ".staging", name))
                for one in ("live-capabilities", "live-advertised"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(relay_dir(one, name))
        held += _drop_held_renames(names)
        waited = [0, 0, 0]  # calls, mail and chat items, what could not be taken back now
        import fleet_account_routing
        if fleet_account_routing.root().is_dir() or fleet_account_routing._calls_folder().is_dir():
            for name in names:
                calls, items, _, left = fleet_account_routing.keep_here(ref(name))
                waited = [waited[0] + len(calls), waited[1] + items, waited[2] + left]
        transfers = _files().stop_transfers_to(names, "fleet %s was removed from this fleet's peers" % fleet)
        record(not waited[2])
    log("relay: peer fleet %s removed: %d message(s) and %d file transfer(s) will not go out" % (
        fleet, messages, transfers))
    return {"names": names[1:], "messages": messages, "transfers": transfers, "held": held, "calls": waited[0],
            "items": waited[1], "left": waited[2]}


def _drop_held_renames(names):
    """What a peer sent under a name this fleet does not know yet, waiting for its rename notice."""
    dropped = 0
    try:
        senders = os.listdir(_held_rename_dir(""))
    except FileNotFoundError:
        return 0
    for sender in senders:
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            for n in os.listdir(_held_rename_dir(sender)):
                path = _held_rename_dir(sender, n)
                try:
                    with open(path) as f:
                        rec = json.load(f)
                except (OSError, ValueError):
                    continue
                if isinstance(rec, dict) and rec.get("peer") in names:
                    os.unlink(path)
                    dropped += 1
    return dropped


# ---------------------------------------------------------------- one push + pull round

def _refuse_unsent(cfg, item, detail):
    """An outbox message the relay will never take: tell the sender with a local RELAY-ACK refused line."""
    if item.get("kind") != "msg":
        log("relay: dropped ack %s for %s: %s" % (item.get("id"), item.get("to"), detail))
        return
    fake = {"kind": "ack", "of": item["id"], "status": "refused", "detail": detail}
    try:
        _on_ack(cfg, item["to"], fake)
    except fleet_desks_retired.Unreadable as e:  # the sender may be a retired desk: one such line never stops the round
        mesh._atomic_write(relay_dir("unsent", item["id"] + ".json"), json.dumps({"to": item["to"], "ack": fake}))
        log("relay: the refusal of %s waits: %s" % (item["id"], e))


def _flush_unsent(cfg):
    """Part of issue #505: the refusals that waited for a damaged desks-off.json. Never stops the round."""
    try:
        names = sorted(n for n in os.listdir(relay_dir("unsent")) if n.endswith(".json"))
    except FileNotFoundError:
        return
    if not names or fleet_desks_retired.damage():
        return
    for name in names:
        path = relay_dir("unsent", name)
        try:
            with open(path) as f:
                rec = json.load(f)
            _on_ack(cfg, rec["to"], rec["ack"])
            os.unlink(path)
        except Exception as e:  # noqa: BLE001
            log("relay: refusal %s not written yet (%s: %s)" % (name, type(e).__name__, e))


def pump_once(cfg, client, wait=0, *, sender_retries=None, reload=None):
    """Push every outbox item past relay/outbox.offset, then pull, receive and ack one batch.

    client: send(body) -> dict, recv(after, wait) -> {"messages": [...], "cursor": c}, ack(cursor) -> dict; a
    non-200 raises RelayHTTPError(status). A 401 or 403 on send refuses that item to its sender (RELAY-ACK
    refused); 404 too (the relay does not know the fleet). Any other error stops the push and leaves the offset, so
    the next round retries. A RelayHTTPError on recv ends the round with stats["recv_error"] = status (logged).
    reload: an optional () -> cfg called once the long poll returns, so what it brings is judged by the config as it
    is now, not as it was when the poll started up to `wait` seconds ago (#589).
    Returns {"pushed", "refused", "received"[, "recv_error"]}."""
    key = relay_key(cfg)
    stats = {"pushed": 0, "refused": 0, "received": []}
    files = _files()
    files.advertise_live_intake(cfg)
    files.send_routed_items()
    cfg = dict(cfg, _live_enabled=None)
    if sender_retries is None:
        sender_retries = {}
    _flush_unsent(cfg)
    off_path = relay_dir("outbox.offset")
    for end, item in read_items(checkpoint=off_path):
        try:
            _send_item(cfg, item, client, key)
            stats["pushed"] += 1
        except RelayHTTPError as e:
            if e.status not in (401, 403, 404, 413, 400):
                raise
            why = {401: "the relay refused this fleet's token", 403: "the relay refused this fleet's token for that "
                   "sender", 404: "the relay does not know fleet %s" % item.get("to"),
                   413: "the message is too big for the relay", 400: "the relay called the message malformed"}
            _refuse_unsent(cfg, item, "refused before sending: %s (HTTP %s)" % (why[e.status], e.status))
            stats["refused"] += 1
        except RelayError as e:
            _refuse_unsent(cfg, item, "refused before sending: %s" % e)
            stats["refused"] += 1
        mesh._atomic_write(off_path, "%d\n" % end)  # saved only after the relay took it (or it was refused)
    stats["pushed"] += files.push(cfg, client, key, sender_retries)
    if files.pending(sender_retries):  # only transfers that can make progress should bypass long polling
        wait = 0
    cur_path = relay_dir("recv.cursor")
    after = _read_recv_position(cur_path)
    try:
        got = client.recv(after, wait)
    except RelayHTTPError as e:  # nothing pulled, nothing written; the agent logs it and tries the next round
        why = getattr(e, "detail", "") or ""
        log("relay: recv refused by the relay: HTTP %s%s" % (e.status, ": " + why if why else ""))
        stats["recv_error"] = e.status
        if why:
            stats["recv_error_detail"] = why
        return stats
    if reload is not None:
        fresh = reload()
        if fresh is not None and fresh["peers"] != cfg["peers"]:
            cfg = dict(fresh, _live_enabled=None)
    last = None
    try:
        for w in got.get("messages") or []:
            body = {k: v for k, v in w.items() if k != "cursor"}
            cfg = without_removed(cfg)
            res = receive(cfg, body, key)
            if res.get("cfg") is not None:  # a peer renamed itself (#722): the rest of the batch knows its new name
                cfg = dict(res.pop("cfg"), _live_enabled=None)
            stats["received"].append(res)
            cursor = w.get("cursor")
            mesh._atomic_write(cur_path, "%s\n" % cursor)
            last = cursor
        cfg = without_removed(cfg)
        flush_gaps(cfg)
        _flush_retries(cfg, key)
        files.tick(cfg, sender_retries)
    except Exception as exc:
        raise RelayReceiveError("could not record incoming relay state (%s)" % type(exc).__name__) from exc
    finally:
        if last is not None:
            client.ack(last)
    # acks written while receiving go out on this same round
    for end, item in read_items(checkpoint=off_path):
        try:
            _send_item(cfg, item, client, key)
            stats["pushed"] += 1
        except RelayHTTPError as e:
            if e.status not in (401, 403, 404, 413, 400):
                raise
            _refuse_unsent(cfg, item, "refused before sending (HTTP %s)" % e.status)
            stats["refused"] += 1
        except RelayError as e:
            _refuse_unsent(cfg, item, "refused before sending: %s" % e)
            stats["refused"] += 1
        mesh._atomic_write(off_path, "%d\n" % end)
    stats["pushed"] += files.push(cfg, client, key, sender_retries)
    return stats


def _files():
    import fleet_relay_file
    return fleet_relay_file


def keygen():
    """A new X25519 private key (base64, for self.key_file) and its public key (for the peers' relay.json)."""
    priv = secrets.token_bytes(32)
    return fleet_seal.b64_encode(priv), public_key(priv)


def _send_main(argv):
    """fleet relay send PEER|NAME@PEER TEXT|- [--from NAME]: TEXT - reads stdin. The sender is --from, else
    mesh.sender_name(): $FLEET_NAME, never a desk's name by default (issue #1029); acks land in that sender's inbox."""
    import argparse
    ap = argparse.ArgumentParser(prog="fleet relay send")
    ap.add_argument("target", help="PEER (its ROUTE desk) or NAME@PEER, with :RELAY added to name the relay")
    ap.add_argument("text", help="the message, or - to read it from stdin")
    ap.add_argument("--from", dest="frm", help="sending lane (default $FLEET_NAME, else %s)" % mesh.HUMAN)
    a = ap.parse_args(argv)
    text = sys.stdin.read() if a.text == "-" else a.text
    frm = mesh.canonical_name(a.frm) or mesh.sender_name()
    if frm.lower() in mesh.RESERVED_SENDERS:
        mesh.refuse_name_claim(frm, "send")
    print(send_to_peer(frm, a.target, text))
    return 0


def main(argv):
    if argv[:1] == ["pub"]:  # print this fleet's public key from relay.json, for the peer's config
        print(public_key(relay_key(load_config())))
        return 0
    if argv[:1] == ["check"]:
        from fleet_accounts import record_exclusions_for_inspection
        cfg = load_config()
        record_exclusions_for_inspection(cfg)
        relay_key(cfg)
        print("relay.json OK: fleet %s, peers %s" % (cfg["self"]["name"], ", ".join(cfg["peers"]) or "none"))
        for line in auto_forward_unknown(cfg):
            print("NOTE %s" % line)
        print("types: %s" % ", ".join(["%s=%s" % (cfg["self"]["name"], type_label(cfg["self"]["type"]))]
                                      + ["%s=%s" % (f, type_label(p["type"])) for f, p in cfg["peers"].items()]))
        return 0
    if argv[:1] == ["send"]:
        return _send_main(argv[1:])
    sys.stderr.write("usage: fleet_relay.py pub | check | send PEER|NAME@PEER TEXT|- [--from NAME]\n")
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (RelayError, ValueError) as e:
        sys.stderr.write("fleet relay: %s\n" % e)
        sys.exit(1)
