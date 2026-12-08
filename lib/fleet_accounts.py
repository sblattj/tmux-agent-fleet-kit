"""Private local account ownership and leased claims from authenticated relay peers."""

import argparse
import hashlib
import hmac
import json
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
LEASE_NS = 600 * _NS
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


def _read_local():
    """None means unconfigured. A present file must be private and entirely valid."""
    try:
        fd = os.open(_settings_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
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
    return cfg["self"].get("account_claims", False) or os.path.lexists(_settings_path())


def _participants(cfg):
    return [name for name, peer in cfg["peers"].items() if peer.get("account_claims", True)]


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
    root = Path(relay.relay_dir("account-claims"))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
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


def _log_skew(root, fleet):
    _private_dir(root)
    try:
        with (root / "lease-refusal").open("x"):
            mesh.log("relay: account claim from %s outside the lease window; check clock and delivery delay" % fleet)
    except FileExistsError:
        pass


def accept(cfg, fleet, inner, key):
    """Persist a snapshot after relay authentication. The checkpoint is independent of the cached payload."""
    if fleet not in _participants(cfg) or not _enabled(cfg):
        return "dropped", "account claim exchange is disabled"
    try:
        snapshot = _snapshot(inner)
        root = _peer_path(fleet, _pair_key(cfg, fleet, key))
    except ValueError:
        return "refused", "invalid account claim snapshot"
    issued = snapshot["issued_ns"]
    with relay._Lock("account-claims-" + fleet):
        if not _fresh(issued, time.time_ns()):
            _log_skew(root, fleet)
            return "refused", "account claim snapshot outside lease window"
        try:
            checkpoint = _checkpoint(root)
        except (ValueError, RecursionError):
            return "refused", "account claim checkpoint is unreadable"
        signature = _digest(snapshot)
        if checkpoint is not None:
            if issued < checkpoint["issued_ns"]:
                return "dup", "account claim snapshot superseded"
            if issued == checkpoint["issued_ns"]:
                if signature != checkpoint["digest"]:
                    return "refused", "account claim timestamp already used"
                try:
                    if _read_snapshot(root, checkpoint) is not None:
                        return "dup", "account claim snapshot already stored"
                except (ValueError, RecursionError):
                    pass  # An exact retry can restore a damaged cache without increasing the lease.
        _write(root / "checkpoint.json", {"issued_ns": issued, "digest": signature})
        _write(root / "snapshot.json", snapshot)
        try:
            outgoing = _read(root / "outgoing.json") or {}
        except (ValueError, RecursionError):
            outgoing = {}
        if outgoing.get("legacy"):
            _write(root / "outgoing.json", {})  # Authenticated snapshot proves the peer upgraded.
    return "stored", "account claim snapshot"


def receipt_id(cfg, fleet, wid, key):
    pair_key = _pair_key(cfg, fleet, key)
    return hmac.digest(pair_key, b"receipt\0" + wid.encode("ascii"), "sha256").hex()[:32]


def acknowledge(cfg, fleet, inner, key):
    """Consume receipts only for this authenticated peer's outstanding claim."""
    if fleet not in _participants(cfg) or inner.get("status") not in ("delivered", "refused"):
        return False
    if not Path(relay.relay_dir("account-claims")).is_dir():
        return False
    try:
        root = _peer_path(fleet, _pair_key(cfg, fleet, key))
    except ValueError:
        return False
    path = root / "outgoing.json"
    if not path.is_file():
        return False
    with relay._Lock("account-claims-" + fleet):
        try:
            state = _read(path) or {}
            wire = state.get("wire")
            if not isinstance(wire, dict) or wire.get("id") != inner.get("of"):
                return False
        except (OSError, ValueError, RecursionError):
            return False
        state.pop("wire")
        if inner["status"] == "refused":
            detail = inner.get("detail")
            state["legacy"] = isinstance(detail, str) and detail.endswith(": malformed message")
            state["refused"] = True
        else:
            state.update(refused=False, delay=RENEW_SECONDS)
        _write(path, state)
    return True


class Publisher:
    """Keep one persistent relay id per unacknowledged peer snapshot."""

    def __init__(self):
        self.enabled = False
        self.settings_problem = None

    def publish(self, cfg, client):
        self.enabled = self.enabled or _enabled(cfg)
        peers = _participants(cfg)
        if not self.enabled or not peers:
            return
        try:
            accounts = _read_local() or ()
        except SettingsError as error:
            self._settings_error(str(error))
            return
        except (OSError, ValueError, RecursionError):
            self._settings_error("account settings are unreadable")
            return
        self.settings_problem = None
        key = relay.relay_key(cfg)
        for fleet in peers:
            self._publish_peer(cfg, client, fleet, key, accounts)

    def _settings_error(self, detail):
        if self.settings_problem != detail:
            mesh.log("relay: " + detail)
            self.settings_problem = detail

    def _publish_peer(self, cfg, client, fleet, key, accounts):
        now = time.time()
        with relay._Lock("account-claims-" + fleet):
            try:
                pair_key = _pair_key(cfg, fleet, key)
                path = _peer_path(fleet, pair_key) / "outgoing.json"
                state = _read(path) or {}
                if state.get("legacy"):
                    return
                wire = state.get("wire")
                next_try = state.get("retry_at", 0)
                if wire is not None or state.get("refused"):
                    if now < next_try:
                        return
                if wire is None:
                    claims = sorted(_fingerprint(pair_key, account) for account in accounts)
                    batch = _digest(claims)
                    if state.get("batch") == batch and now < next_try:
                        return
                    wire = relay.seal(cfg, {
                        "id": secrets.token_hex(16), "to": fleet, "kind": KIND,
                        "issued_ns": time.time_ns(), "claims": claims,
                    }, key)
                    state.update(wire=wire, batch=batch)
                delay = state.get("delay", RENEW_SECONDS)
                state.update(retry_at=now + delay, delay=min(2 * delay, _MAX_RETRY_SECONDS))
                # Save before POST. The relay deduplicates retries for this id for the lifetime of the queued item.
                _write(path, state)
            except (ValueError, RecursionError):
                return
        try:
            client.send(wire)
        except relay.RelayHTTPError as error:
            if error.status not in (400, 403, 404, 413):
                raise
            mesh.log("relay: account claim snapshot refused (HTTP %s)" % error.status)


def lookup(account):
    """Require a complete view for remote ownership. A local match stays local unless contested."""
    candidate = _normalize(account)
    if candidate is None:
        return {"status": "unreadable", "owner": None}

    try:
        cfg = relay.load_config()
        local = _read_local() or ()
        this_fleet = cfg["self"]["name"]
        owners = [this_fleet] if candidate in local else []
        peers = _participants(cfg) if _enabled(cfg) else []
        missing = []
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
                    missing.append(fleet)
                elif _fingerprint(pair_key, candidate) in snapshot["claims"]:
                    owners.append(fleet)
    except SettingsError as error:
        return {"status": "unreadable", "owner": None, "reason": str(error)}
    except (OSError, ValueError, RecursionError):
        return {"status": "unreadable", "owner": None}

    if len(owners) > 1:
        return {"status": "conflict", "owner": None}
    if owners == [this_fleet]:
        return {"status": "local", "owner": this_fleet}
    if missing:
        return {"status": "incomplete", "owner": None, "missing": sorted(missing)}
    if owners:
        return {"status": "owner", "owner": owners[0]}
    return {"status": "unknown", "owner": None}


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
    except (OSError, UnicodeError):
        candidate = None
    print(json.dumps(lookup(candidate)))
    return 0
