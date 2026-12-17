"""Private local account ownership and leased claims from authenticated relay peers."""

import argparse
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import time

import fleet_mesh as mesh
import fleet_relay as relay
import fleet_seal

KIND = "account-claims-v1"
_NS = 10**9
_LEASE_SECONDS = 600
LEASE_NS = _LEASE_SECONDS * _NS
_QUIET_PROBE_SECONDS = 24 * 3600
RENEW_SECONDS = 60
_MAX_RETRY_SECONDS = 3600
_CLOCK_SKEW_NS = 60 * _NS
_MAX_ACCOUNTS = 256  # A full encrypted snapshot fits the relay's 64 KiB envelope limit.
_MAX_SETTINGS_BYTES = 128 * 1024
_ACCOUNT = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+", re.ASCII)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PHONE = re.compile(r"\+[1-9][0-9]{1,14}")
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_TEAMS = re.compile(r"teams:" + _UUID + "/" + _UUID)
_STATE_ERRORS = (OSError, ValueError, RecursionError, TypeError, KeyError, OverflowError)
_PEER_PROBLEMS = set()


class SettingsError(ValueError):
    """A configuration diagnostic that can be shown without exposing input values."""


def _normalize(account):
    if not isinstance(account, str) or not account.isascii():
        return None
    account = account.strip().lower()
    if _PHONE.fullmatch(account) or _TEAMS.fullmatch(account):
        return account
    if len(account) > 254 or not _ACCOUNT.fullmatch(account):
        return None
    local, domain = account.split("@")
    if any(not part for part in local.split(".")) or any(
        not part or part.startswith("-") or part.endswith("-") for part in domain.split(".")
    ):
        return None
    return account


def _settings_path():
    return Path(mesh.state_dir(), "accounts.json")


def _claims_root():
    return Path(relay.relay_dir("account-claims"))


def _private_root():
    root = _claims_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    return root


def _settings_seen():
    return _claims_root() / "settings-seen"


def _state_exists(path):
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _read_local():
    """None means unconfigured. A present file must be private and entirely valid."""
    try:
        fd = os.open(_settings_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if _state_exists(_settings_seen()):
            raise SettingsError("account settings file is missing")
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise SettingsError("account settings must be a private 0600 regular file")
        marker = _settings_seen()
        if not _state_exists(marker):
            _private_root()
            os.close(os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise SettingsError("account settings must be a private 0600 regular file")
        with os.fdopen(fd, "rb", closefd=False) as source:
            raw = source.read(_MAX_SETTINGS_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MAX_SETTINGS_BYTES:
        raise SettingsError("account settings exceed the size limit")
    try:
        settings = json.loads(raw)
    except json.JSONDecodeError as error:
        raise SettingsError("invalid account settings JSON at line %d" % error.lineno) from None
    items = settings.get("accounts") if isinstance(settings, dict) else None
    if not isinstance(items, list) or len(items) > _MAX_ACCOUNTS:
        raise SettingsError("invalid account list")
    accounts = set()
    for number, item in enumerate(items, 1):
        normalized = _normalize(item)
        if normalized is None:
            raise SettingsError("invalid account settings entry %d" % number)
        accounts.add(normalized)
    return tuple(sorted(accounts))


def _enabled(cfg):
    return (cfg["self"].get("account_claims", False) or os.path.lexists(_settings_path())
            or _state_exists(_settings_seen()))


def exclusions(cfg):
    """Remember excluded names and keys whenever relay policy observes them."""
    peers = cfg["peers"]
    explicit = {name for name, peer in peers.items() if peer.get("account_claims") is False}
    path = _claims_root() / "exclusions.json"
    if not explicit and not _state_exists(path):
        return set(), set()
    with relay._Lock("account-claim-exclusions"):
        saved = _read(path)
        if saved is None:
            saved = {"names": [], "keys": []}
        names, keys = saved.get("names"), saved.get("keys")
        if (not isinstance(names, list) or not all(isinstance(name, str) and relay.FLEET_NAME.fullmatch(name)
                                                   for name in names)
                or not isinstance(keys, list) or not all(isinstance(key, str) and _DIGEST.fullmatch(key)
                                                        for key in keys)):
            raise ValueError("invalid account claim exclusions")
        known_names, known_keys = set(names), set(keys)
        candidates = {name: peer["pub"].hex() for name, peer in peers.items()
                      if peer.get("account_claims") is not True}
        excluded_names = known_names | explicit
        all_keys = known_keys | {key for name, key in candidates.items() if name in excluded_names}
        all_names = excluded_names | {name for name, key in candidates.items() if key in all_keys}
        if all_names != known_names or all_keys != known_keys:
            _write(path, {"names": sorted(all_names), "keys": sorted(all_keys)})
        return all_names, all_keys


def record_exclusions_for_inspection(cfg):
    """Report a failed exclusion write without suppressing the requested relay information."""
    try:
        exclusions(cfg)
    except _STATE_ERRORS:
        print("WARN cannot record account claim exclusions; check private relay state", file=sys.stderr)


def _participants(cfg):
    names, keys = exclusions(cfg)
    if relay.relay_label():  # a further relay shares claims only with a peer turned on by name there (#888):
        return [name for name, peer in cfg["peers"].items()  # accounts.json was filled in for the first relay's peers
                if peer.get("account_claims") is True]
    return [name for name, peer in cfg["peers"].items()
            if peer.get("account_claims") is True or (peer.get("account_claims") is not False
                and name not in names and peer["pub"].hex() not in keys)]


def _eligible_peers(cfg):
    """Use current account policy without replacing the agent's active relay identity or keys."""
    name = cfg["self"]["name"]
    try:
        current = relay.load_config()
        same_identity = (current["self"]["name"] == name
                         and current["self"]["key_file"] == cfg["self"]["key_file"])
        names = _participants(current)
        if not same_identity or (names and not _enabled(current)):
            names = []
    except _STATE_ERRORS:
        _problem(name, "policy", "cannot read account claim policy; check relay.json and private state permissions")
        return []
    _problem(name, "policy")
    return [fleet for fleet in names if fleet in cfg["peers"]
            and current["peers"][fleet]["pub"] == cfg["peers"][fleet]["pub"]]


def _pair_key(cfg, fleet, key):
    shared = fleet_seal.x25519(key, cfg["peers"][fleet]["pub"])
    if hmac.compare_digest(shared, bytes(32)):
        raise ValueError("invalid account claim peer key")
    names = sorted((cfg["self"]["name"], fleet))
    return hmac.digest(shared, b"tafk account claims v1\0" + "/".join(names).encode("ascii"), "sha256")


def _fingerprint(pair_key, account):
    return hmac.digest(pair_key, b"account\0" + account.encode("ascii"), "sha256").hex()


def _peer_path(fleet, pair_key):
    # Separate the files for different key pairs, even when a peer keeps its fleet name.
    binding = hmac.digest(pair_key, b"snapshot cache v1", "sha256").hex()
    return Path(relay.relay_dir("account-claims", fleet, binding))


def _private_dir(path):
    _private_root()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.mkdir(mode=0o700, exist_ok=True)


def _read(path):
    try:
        with path.open(encoding="ascii") as source:
            doc = json.load(source)
    except FileNotFoundError:
        return None
    if not isinstance(doc, dict):
        raise ValueError("invalid account claim state")
    return doc


def _write(path, doc):
    _private_dir(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as target:
            json.dump(doc, target, separators=(",", ":"))
            target.flush()
            os.fsync(target.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode("ascii")).hexdigest()


def _snapshot(doc):
    if not isinstance(doc, dict):
        raise ValueError("invalid account claim snapshot")
    issued = doc.get("issued_ns")
    claims = doc.get("claims")
    if (
        type(issued) is not int or issued <= 0
        or not isinstance(claims, list) or len(claims) > _MAX_ACCOUNTS
        or any(not isinstance(item, str) or not _DIGEST.fullmatch(item) for item in claims)
    ):
        raise ValueError("invalid account claim snapshot")
    return {"issued_ns": issued, "claims": claims}


def _checkpoint(root):
    checkpoint = _read(root / "checkpoint.json")
    if checkpoint is not None:
        issued, digest = checkpoint.get("issued_ns"), checkpoint.get("digest")
        if type(issued) is not int or issued <= 0 or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("invalid account claim checkpoint")
    return checkpoint


def _read_snapshot(root, checkpoint=None):
    if checkpoint is None:
        checkpoint = _checkpoint(root)
    stored = _read(root / "snapshot.json")
    if stored is None or checkpoint is None:
        return None
    snapshot = _snapshot(stored)
    if snapshot["issued_ns"] != checkpoint["issued_ns"] or _digest(snapshot) != checkpoint["digest"]:
        return None
    return snapshot


def _fresh(issued_ns, now_ns):
    return now_ns - LEASE_NS < issued_ns <= now_ns + _CLOCK_SKEW_NS


def _problem(fleet, section, detail=None):
    key = (mesh.state_dir(), relay.relay_label(), fleet, section)
    if detail is None:
        _PEER_PROBLEMS.discard(key)
    elif key not in _PEER_PROBLEMS:
        _PEER_PROBLEMS.add(key)
        relay.log("relay: account claims for %s: %s" % (fleet, detail))


def _outgoing(path, fleet):
    try:
        state = _read(path) or {}
        for field in ("retry_at", "replace_at", "delay"):
            minimum = RENEW_SECONDS if field == "delay" else 0
            number = state.get(field, minimum)
            if type(number) not in (int, float) or not math.isfinite(number) or number < minimum:
                raise ValueError("invalid retry state")
        wire = state.get("wire")
        if wire is not None and (
            not isinstance(wire, dict) or not isinstance(wire.get("id"), str)
            or type(wire.get("ts")) is not int or wire.get("to") != fleet
        ):
            raise ValueError("invalid pending snapshot")
    except (ValueError, RecursionError, OverflowError, IsADirectoryError):
        _problem(fleet, "outgoing", "outgoing.json is damaged; rebuilding retry state")
        if path.is_dir():
            path.rmdir()  # Replace an empty directory, but retain unexpected contents.
        _write(path, {})
        return {}
    _problem(fleet, "outgoing")
    return state


def _lease_refusal(root, fleet, healthy=False):
    marker = root / "lease-refusal"
    if healthy:
        marker.unlink(missing_ok=True)
        _problem(fleet, "lease")
        return
    try:
        _private_dir(root)
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return
    _problem(fleet, "lease", "snapshot outside the lease window; check clock and delivery delay")


def _store_snapshot(root, fleet, snapshot):
    issued = snapshot["issued_ns"]
    now = time.time_ns()
    if not _fresh(issued, now):
        _lease_refusal(root, fleet)
        return "refused", "account claim snapshot outside lease window"
    try:
        checkpoint = _checkpoint(root)
    except _STATE_ERRORS:
        _problem(fleet, "checkpoint", "checkpoint.json is unreadable; restore it from a trusted backup")
        return "refused", "account claim checkpoint is unreadable"
    _problem(fleet, "checkpoint")
    signature = _digest(snapshot)
    if checkpoint is not None:
        if issued < checkpoint["issued_ns"]:
            return "dup", "account claim snapshot superseded"
        if issued == checkpoint["issued_ns"]:
            if signature != checkpoint["digest"]:
                return "refused", "account claim timestamp already used"
            try:
                if _read_snapshot(root, checkpoint) is not None:
                    _lease_refusal(root, fleet, healthy=True)
                    return "dup", "account claim snapshot already stored"
            except _STATE_ERRORS:
                pass  # An exact retry can restore a damaged cache without increasing its lease.
    _write(root / "checkpoint.json", {"issued_ns": issued, "digest": signature})
    _write(root / "snapshot.json", snapshot)
    _lease_refusal(root, fleet, healthy=True)
    try:
        outgoing_path = root / "outgoing.json"
        outgoing = _outgoing(outgoing_path, fleet)
        pending = outgoing.get("wire")
        if outgoing.get("legacy") or (pending and (
            checkpoint is None or not _fresh(checkpoint["issued_ns"], now)
            or now - pending["ts"] * _NS >= LEASE_NS
        )):
            # A newly active peer can consume a new ID even when the relay remembers the old ID.
            _write(outgoing_path, {})
    except _STATE_ERRORS:
        _problem(fleet, "publish", "cannot update outgoing snapshot state")
    return "stored", "account claim snapshot"


def accept(cfg, fleet, inner, key, wid=None):
    """Persist authenticated claims and keep just the latest receipt per peer."""
    if fleet not in _eligible_peers(cfg):
        return "dropped", "account claim exchange is disabled"
    try:
        pair_key = _pair_key(cfg, fleet, key)
        root = _peer_path(fleet, pair_key)
        with relay._Lock("account-claims-" + fleet):
            try:
                snapshot = _snapshot(inner)
            except ValueError:
                status, detail = "refused", "invalid account claim snapshot"
            else:
                status, detail = _store_snapshot(root, fleet, snapshot)
            if wid is not None:
                ack_id = hmac.digest(pair_key, b"receipt\0" + wid.encode("ascii"), "sha256").hex()[:32]
                receipt = {"kind": "ack", "id": ack_id, "to": fleet, "of": wid, "detail": detail,
                           "status": "refused" if status == "refused" else "delivered"}
                _write(root / "receipt.json", receipt)
        _problem(fleet, "receive")
        return status, detail
    except _STATE_ERRORS:
        _problem(fleet, "receive", "cannot store account snapshot or receipt; check private state permissions")
        return "refused", "account claim state is unwritable"


def acknowledge(cfg, fleet, inner, key):
    """Consume receipts only for this authenticated peer's outstanding claim."""
    if inner.get("status") not in ("delivered", "refused"):
        return False
    try:
        if not _claims_root().is_dir() or fleet not in _eligible_peers(cfg):
            return False
        root = _peer_path(fleet, _pair_key(cfg, fleet, key))
        path = root / "outgoing.json"
        if not path.exists():
            return False
        with relay._Lock("account-claims-" + fleet):
            state = _outgoing(path, fleet)
            wire = state.get("wire")
            if wire is None or wire["id"] != inner.get("of"):
                return False
            state.pop("wire")
            state.pop("replace_at", None)
            now = time.time()
            if inner["status"] == "delivered":
                state.update(refused=False, delay=RENEW_SECONDS, retry_at=now + RENEW_SECONDS)
            else:
                detail = inner.get("detail")
                legacy = isinstance(detail, str) and detail.endswith(": malformed message")
                stale = isinstance(detail, str) and (
                    detail == "account claim snapshot outside lease window"
                    or "Timestamp outside acceptance window" in detail
                )
                retry_at = now + state.get("delay", RENEW_SECONDS)
                if stale and now - wire["ts"] >= _LEASE_SECONDS:
                    retry_at = now
                state.update(legacy=legacy, refused=True, retry_at=retry_at)
            _write(path, state)
        _problem(fleet, "receipt")
        return True
    except _STATE_ERRORS:
        _problem(fleet, "receipt", "cannot update retry state from account receipt")
        return False


class Publisher:
    """Persist retries separately for each peer and coalesce unsent receipts."""

    def __init__(self):
        self.settings_problem = None

    def observe_policy(self, cfg):
        # Record exclusions even when the round cannot reach the relay.
        _eligible_peers(cfg)

    def publish(self, cfg, client):
        peers = _eligible_peers(cfg)
        if not peers:
            return
        key = relay.relay_key(cfg)
        for fleet in peers:
            try:
                self._flush_receipt(cfg, client, fleet, key)
                _problem(fleet, "receipt-send")
            except _STATE_ERRORS:
                _problem(fleet, "receipt-send", "cannot read or send the pending account receipt")
        try:
            accounts = _read_local() or ()
        except SettingsError as error:
            self._settings_error(str(error))
            return
        except _STATE_ERRORS:
            self._settings_error("account settings are unreadable")
            return
        self.settings_problem = None
        for fleet in peers:
            try:
                self._publish_peer(cfg, client, fleet, key, accounts)
                _problem(fleet, "publish")
            except _STATE_ERRORS:
                _problem(fleet, "publish", "cannot read or write outgoing account snapshot state")

    def _settings_error(self, detail):
        if self.settings_problem != detail:
            relay.log("relay: " + detail)
            self.settings_problem = detail

    def _flush_receipt(self, cfg, client, fleet, key):
        path = _peer_path(fleet, _pair_key(cfg, fleet, key)) / "receipt.json"
        if not path.exists():
            return
        with relay._Lock("account-claims-" + fleet):
            receipt = _read(path)
            if receipt is None:
                return
            if self._send(cfg, client, fleet, relay.seal(cfg, receipt, key), "receipt"):
                path.unlink(missing_ok=True)

    def _publish_peer(self, cfg, client, fleet, key, accounts):
        now = time.time()
        with relay._Lock("account-claims-" + fleet):
            pair_key = _pair_key(cfg, fleet, key)
            path = _peer_path(fleet, pair_key) / "outgoing.json"
            state = _outgoing(path, fleet)
            if state.get("legacy"):
                return
            wire = state.get("wire")
            delay = min(state.get("delay", RENEW_SECONDS), _MAX_RETRY_SECONDS)
            next_try = state.get("retry_at", 0)
            # A retry further away than its stored delay means the wall clock moved back.
            if next_try > now + delay:
                next_try = now
            replace_at = state.get("replace_at", wire["ts"] + _LEASE_SECONDS) if wire is not None else 0
            clock_changed = wire is not None and (
                replace_at > now + _QUIET_PROBE_SECONDS or wire["ts"] > now + _CLOCK_SKEW_NS / _NS)
            if not clock_changed and (wire is not None or state.get("refused")) and now < next_try:
                return
            rotating = wire is not None and (now >= replace_at or clock_changed)
            if wire is None or rotating:
                claims = sorted(_fingerprint(pair_key, account) for account in accounts)
                batch = _digest(claims)
                if state.get("batch") == batch and now < next_try:
                    return
                wire = relay.seal(cfg, {
                    "id": secrets.token_hex(16), "to": fleet, "kind": KIND,
                    "issued_ns": time.time_ns(), "claims": claims,
                }, key)
                lease = _QUIET_PROBE_SECONDS if rotating else _LEASE_SECONDS
                state.update(wire=wire, batch=batch, replace_at=now + lease)
            state.update(retry_at=now + delay, delay=min(2 * delay, _MAX_RETRY_SECONDS))
            # The relay remembers IDs through retention, even after delivery. Reuse this ID
            # between probes; after the first lease, rotate at most once a day without a receipt.
            _write(path, state)
        self._send(cfg, client, fleet, wire, "snapshot")

    def _send(self, cfg, client, fleet, wire, kind):
        if fleet not in _eligible_peers(cfg):
            return False
        try:
            client.send(wire)
        except relay.RelayHTTPError as error:
            if error.status not in (400, 403, 404, 413):
                raise
            _problem(fleet, kind + "-http", "%s refused (HTTP %s)" % (kind, error.status))
            return False
        _problem(fleet, kind + "-http")
        return True


def _owners_here(candidate):
    """(peers on the current relay that claim the account, peers there with no fresh claims), as refs."""
    cfg = relay.load_config()
    peers = _participants(cfg) if _enabled(cfg) else []
    owners, missing = [], []
    if peers:
        key = relay.relay_key(cfg)
        now = time.time_ns()
        for fleet in peers:
            try:
                pair_key = _pair_key(cfg, fleet, key)
                snapshot = _read_snapshot(_peer_path(fleet, pair_key))
            except (OSError, ValueError, RecursionError):
                snapshot = None
            if snapshot is None or not _fresh(snapshot["issued_ns"], now):
                missing.append(relay.ref(fleet))
            elif _fingerprint(pair_key, candidate) in snapshot["claims"]:
                owners.append(relay.ref(fleet))
    return owners, missing


def lookup(account):
    """Require a complete view for remote ownership. A local match stays local unless contested. Every relay this
    fleet is on counts (#888): the owner comes back as a stored ref (FLEET, or FLEET:LABEL on a further relay), two
    owners on different relays are a conflict, and the view must be complete on the owner's own relay, so one relay
    being down does not stop routing on the other."""
    candidate = _normalize(account)
    if candidate is None:
        return {"status": "unreadable", "owner": None}

    try:
        local = _read_local() or ()
        mine = candidate in local
        have = relay.relays()
        if not have:
            return {"status": "local" if mine else "unknown", "owner": None}
        this_fleet, owners, missing, broken, gaps = None, [], [], False, {}
        for label in have:
            with relay.on_relay(label):
                try:
                    found, gaps[label] = _owners_here(candidate)
                    this_fleet = this_fleet or relay.load_config()["self"]["name"]
                except (OSError, ValueError, RecursionError):
                    if len(have) == 1:
                        raise
                    broken = True
                    continue
            owners += found
            missing += gaps[label]
    except SettingsError as error:
        return {"status": "unreadable", "owner": None, "reason": str(error)}
    except (OSError, ValueError, RecursionError):
        return {"status": "unreadable", "owner": None}

    if len(owners) + mine > 1:
        return {"status": "conflict", "owner": None}
    if mine:
        return {"status": "local", "owner": this_fleet}
    if owners and not gaps[relay.split_ref(owners[0])[1]]:
        return {"status": "owner", "owner": owners[0]}
    if missing:
        return {"status": "incomplete", "owner": None, "missing": sorted(missing)}
    if broken:
        return {"status": "unreadable", "owner": None}
    return {"status": "unknown", "owner": None}


def summary():
    """What the owner map looks like from here, for `fleet inbox routing status` (issue #495). Counts and fleet names
    only: never an account, a fingerprint or a key. "listed" is None without accounts.json; "problem" names what can't
    be read. Each peer's "claims" is fresh, stale (older than the lease), missing (none received), excluded
    (account_claims false or a remembered exclusion) or off (this fleet shares no claims). Peers of a further relay
    are listed as FLEET:LABEL (#888)."""
    doc = {"listed": None, "problem": None, "relay": False, "claims": False, "peers": {}}
    try:
        local = _read_local()
        doc["listed"] = None if local is None else len(local)
    except SettingsError as error:
        doc["problem"] = str(error)
    for label in relay.relays():
        with relay.on_relay(label):
            _summary_here(doc)
    return doc


def _summary_here(doc):
    """Add the current relay's part to summary()."""
    try:
        cfg = relay.load_config()
        doc["relay"] = True
        enabled = bool(_enabled(cfg))
        doc["claims"] = doc["claims"] or enabled
        taking = set(_participants(cfg)) if enabled else set()
        key = relay.relay_key(cfg) if taking else None
    except (SettingsError, *_STATE_ERRORS) as error:
        where = " on relay %s" % relay.relay_label() if relay.relay_label() else ""
        doc["problem"] = doc["problem"] or ("relay.json or the claim state%s can't be read (%s)"
                                            % (where, type(error).__name__))
        return
    now = time.time_ns()
    for fleet, peer in sorted(cfg["peers"].items()):
        row = {"claims": "off" if not enabled else "excluded", "accounts": None,
               "liveIntake": "LIVE-INTAKE" in peer["allow"], "inboxIntake": "INBOX-INTAKE" in peer["allow"],
               "files": bool(peer["files"])}
        if fleet in taking:
            try:
                snapshot = _read_snapshot(_peer_path(fleet, _pair_key(cfg, fleet, key)))
            except (OSError, ValueError, RecursionError):
                snapshot = None
            if snapshot is None:
                row["claims"] = "missing"
            else:
                row["claims"] = "fresh" if _fresh(snapshot["issued_ns"], now) else "stale"
                row["accounts"] = len(snapshot["claims"])
        doc["peers"][relay.ref(fleet)] = row


def cli(argv):
    parser = argparse.ArgumentParser(prog="fleet relay account-owner", description="Look up an account read from stdin.")
    if argv == ["-h"] or argv == ["--help"]:
        parser.print_help()
        return 0
    if argv:
        # The standard parser echoes unrecognized arguments, which can include an account.
        parser.print_usage(sys.stderr)
        return 2
    try:
        # Read one bounded input. Keep its value out of error output, including decoding errors.
        supplied = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(1025)
        candidate = supplied.decode("ascii") if len(supplied) <= 1024 else None
    except (OSError, UnicodeError, AttributeError, ValueError):
        candidate = None
    print(json.dumps(lookup(candidate)))
    return 0
