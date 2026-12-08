"""Private local account ownership and leased claims from authenticated relay peers."""

import argparse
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
_CLOCK_SKEW_NS = 60 * _NS
_MAX_ACCOUNTS = 256  # A full encrypted snapshot fits the relay's 64 KiB envelope limit.
_MAX_SETTINGS_BYTES = 128 * 1024
_ACCOUNT = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+", re.ASCII)
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _normalize(account):
    if not isinstance(account, str) or not account.isascii():
        return None
    account = account.strip().lower()
    if len(account) > 254 or not _ACCOUNT.fullmatch(account):
        return None
    local, domain = account.split("@")
    if any(not part for part in local.split(".")) or any(
        not part or part.startswith("-") or part.endswith("-") for part in domain.split(".")
    ):
        return None
    return account


def _read_local():
    """None means unconfigured. A present file must be private and entirely valid."""
    path = Path(mesh.state_dir(), "accounts.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("account settings must be a private 0600 file")
        raw = source.read(_MAX_SETTINGS_BYTES + 1)
        if len(raw) > _MAX_SETTINGS_BYTES:
            raise ValueError("account settings exceed the size limit")
        settings = json.loads(raw)
    items = settings.get("accounts") if isinstance(settings, dict) else None
    if not isinstance(items, list) or len(items) > _MAX_ACCOUNTS:
        raise ValueError("invalid account list")
    accounts = {_normalize(item) for item in items}
    if None in accounts:
        raise ValueError("invalid account list")
    return tuple(sorted(accounts))


def _pair_key(cfg, fleet, key):
    shared = fleet_seal.x25519(key, cfg["peers"][fleet]["pub"])
    if hmac.compare_digest(shared, bytes(32)):
        raise ValueError("invalid account claim peer key")
    names = sorted((cfg["self"]["name"], fleet))
    return hmac.digest(shared, b"tafk account claims v1\0" + "/".join(names).encode("ascii"), "sha256")


def _fingerprint(pair_key, account):
    return hmac.digest(pair_key, b"account\0" + account.encode("ascii"), "sha256").hex()


def _snapshot_path(fleet, pair_key):
    # Bind stored snapshots to both relay keys as well as the fleet names. A key rotation
    # must never attribute a claim from the old identity to its replacement.
    binding = hmac.digest(pair_key, b"snapshot cache v1", "sha256").hex()
    return Path(relay.relay_dir("account-claims", fleet, binding + ".json"))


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


def _read_snapshot(path):
    try:
        with path.open(encoding="ascii") as source:
            return _snapshot(json.load(source))
    except FileNotFoundError:
        return None


def _fresh(issued_ns, now_ns):
    return now_ns - LEASE_NS < issued_ns <= now_ns + _CLOCK_SKEW_NS


def accept(cfg, fleet, inner, key):
    """Persist a complete snapshot after relay authentication; never process it as lane input."""
    try:
        snapshot = _snapshot(inner)
        path = _snapshot_path(fleet, _pair_key(cfg, fleet, key))
    except ValueError:
        return "refused", "invalid account claim snapshot"
    issued = snapshot["issued_ns"]
    if not _fresh(issued, time.time_ns()):
        return "refused", "account claim snapshot outside lease window"

    with relay._Lock("account-claims-" + fleet):
        try:
            previous = _read_snapshot(path)
        except (ValueError, RecursionError):
            return "refused", "stored account claim snapshot is unreadable"
        if previous is not None and issued <= previous["issued_ns"]:
            return "dup", "account claim snapshot superseded"
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as target:
            tmp = Path(target.name)
            try:
                json.dump(snapshot, target)
                target.flush()
                os.fsync(target.fileno())
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
    return "stored", "account claim snapshot"


class Publisher:
    """Send current snapshots directly from the relay agent rather than queueing old claims."""

    def __init__(self):
        self.sent = {}

    def publish(self, cfg, client):
        if not cfg["peers"]:
            return
        try:
            current = _read_local()
        except (OSError, ValueError, RecursionError):
            return  # Invalid settings never renew a claim.
        if current is None and not self.sent:
            return  # An unconfigured relay has no account traffic.
        accounts = current or ()
        now = time.monotonic()
        due = [
            fleet for fleet in cfg["peers"]
            if fleet not in self.sent
            or self.sent[fleet][0] != accounts
            or now - self.sent[fleet][1] >= RENEW_SECONDS
        ]
        if not due:
            return
        key = relay.relay_key(cfg)
        for fleet in due:
            try:
                pair_key = _pair_key(cfg, fleet, key)
                item = {
                    "id": secrets.token_hex(16),
                    "to": fleet,
                    "kind": KIND,
                    "issued_ns": time.time_ns(),
                    "claims": sorted(_fingerprint(pair_key, account) for account in accounts),
                }
                client.send(relay.seal(cfg, item, key))
            except ValueError:
                # An invalid peer key must not stop the rest of the relay.
                mesh.log("relay: invalid key for account claim snapshot")
            except relay.RelayHTTPError as error:
                if error.status not in (400, 403, 404, 413):
                    raise
                mesh.log("relay: account claim snapshot refused (HTTP %s)" % error.status)
            self.sent[fleet] = (accounts, now)


def lookup(account):
    """Return a unique owner or a status requiring the caller to stay local and ask DECIDE."""
    candidate = _normalize(account)
    if candidate is None:
        return {"status": "unreadable", "owner": None}

    try:
        cfg = relay.load_config()
        local = _read_local() or ()
        owners = [cfg["self"]["name"]] if candidate in local else []
        if cfg["peers"]:
            key = relay.relay_key(cfg)
            now = time.time_ns()
            for fleet in cfg["peers"]:
                pair_key = _pair_key(cfg, fleet, key)
                snapshot = _read_snapshot(_snapshot_path(fleet, pair_key))
                if snapshot is not None and _fresh(snapshot["issued_ns"], now):
                    if _fingerprint(pair_key, candidate) in snapshot["claims"]:
                        owners.append(fleet)
    except (OSError, ValueError, RecursionError):
        return {"status": "unreadable", "owner": None}

    if len(owners) > 1:
        return {"status": "conflict", "owner": None}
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
        supplied = sys.stdin.buffer.read(1025)
        candidate = supplied.decode("ascii") if len(supplied) <= 1024 else None
    except (OSError, UnicodeError):
        candidate = None
    print(json.dumps(lookup(candidate)))
    return 0
