"""Fleet relay envelopes (issue #93) built from RFC 7748 X25519 and RFC 8439 ChaCha20-Poly1305, stdlib only.

A per-pair key comes from both fleets' static X25519 keys plus a one-time key (HKDF-SHA256), so a relay sees
ciphertext only and cannot forge or read a message. Wire format: INTERFACES.md, "Fleet-to-fleet relay".

The pure-Python math is not constant-time. Tag comparison uses compare_digest.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time

BASE_POINT = (9).to_bytes(32, "little")
CURVE_PRIME = 2**255 - 19
WORD_MASK = 2**32 - 1
HEADER_FIELDS = ("v", "id", "from", "to", "ts")
MESSAGE_ID = re.compile(r"[0-9a-f]{32}")


def x25519(k, u):
    """Multiply a little-endian X25519 u-coordinate by a clamped scalar."""
    if len(k) != 32 or len(u) != 32:
        raise ValueError("X25519 inputs must be 32 bytes")
    scalar = (int.from_bytes(k, "little") & (2**254 - 8)) | (1 << 254)
    p = CURVE_PRIME
    x1 = (int.from_bytes(u, "little") & (2**255 - 1)) % p
    x2, z2 = 1, 0
    x3, z3 = x1, 1
    swap = 0
    for bit in range(254, -1, -1):
        current = (scalar >> bit) & 1
        if swap ^ current:
            x2, x3 = x3, x2
            z2, z3 = z3, z2
        swap = current
        a, b = (x2 + z2) % p, (x2 - z2) % p
        aa, bb = a * a % p, b * b % p
        e = (aa - bb) % p
        c, d = (x3 + z3) % p, (x3 - z3) % p
        da, cb = d * a % p, c * b % p
        x3 = (da + cb)**2 % p
        z3 = x1 * (da - cb)**2 % p
        x2 = aa * bb % p
        z2 = e * (aa + 121665 * e) % p
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, p - 2, p) % p).to_bytes(32, "little")


def rotate_left(word, bits):
    return ((word << bits) | (word >> (32 - bits))) & WORD_MASK


def quarter_round(state, a, b, c, d):
    state[a] = (state[a] + state[b]) & WORD_MASK
    state[d] = rotate_left(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & WORD_MASK
    state[b] = rotate_left(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & WORD_MASK
    state[d] = rotate_left(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & WORD_MASK
    state[b] = rotate_left(state[b] ^ state[c], 7)


def chacha_block(key, counter, nonce):
    initial = struct.unpack("<16I", b"expand 32-byte k" + key + struct.pack("<I", counter) + nonce)
    state = list(initial)
    for _ in range(10):
        for column in range(4):
            quarter_round(state, column, column + 4, column + 8, column + 12)
        quarter_round(state, 0, 5, 10, 15)
        quarter_round(state, 1, 6, 11, 12)
        quarter_round(state, 2, 7, 8, 13)
        quarter_round(state, 3, 4, 9, 14)
    return struct.pack("<16I", *((a + b) & WORD_MASK for a, b in zip(state, initial)))


def chacha_xor(key, nonce, data):
    result = bytearray()
    for offset in range(0, len(data), 64):
        stream = chacha_block(key, 1 + offset // 64, nonce)
        result.extend(a ^ b for a, b in zip(data[offset:offset + 64], stream))
    return bytes(result)


def aead_tag(key, nonce, ciphertext, aad):
    one_time_key = chacha_block(key, 0, nonce)[:32]
    r = int.from_bytes(one_time_key[:16], "little") & 0x0ffffffc0ffffffc0ffffffc0fffffff
    s = int.from_bytes(one_time_key[16:], "little")
    mac_data = (
        aad + bytes(-len(aad) % 16) + ciphertext + bytes(-len(ciphertext) % 16)
        + struct.pack("<QQ", len(aad), len(ciphertext))
    )
    acc = 0
    for offset in range(0, len(mac_data), 16):
        number = int.from_bytes(mac_data[offset:offset + 16] + b"\x01", "little")
        acc = (acc + number) * r % (2**130 - 5)
    return ((acc + s) % 2**128).to_bytes(16, "little")


def seal(key, nonce, pt, aad):
    """Return RFC 8439 ciphertext followed by its 16-byte tag."""
    if len(key) != 32 or len(nonce) != 12:
        raise ValueError("Invalid key or nonce size")
    ciphertext = chacha_xor(key, nonce, pt)
    return ciphertext + aead_tag(key, nonce, ciphertext, aad)


def open_(key, nonce, ct, aad):
    """Authenticate an RFC 8439 ciphertext and return its plaintext."""
    if len(key) != 32 or len(nonce) != 12 or len(ct) < 16:
        raise ValueError("Invalid key, nonce or ciphertext size")
    ciphertext, tag = ct[:-16], ct[-16:]
    if not hmac.compare_digest(tag, aead_tag(key, nonce, ciphertext, aad)):
        raise ValueError("Authentication tag mismatch")
    return chacha_xor(key, nonce, ciphertext)


def b64_encode(raw):
    return base64.b64encode(raw).decode("ascii")


def b64_decode(value, size=None):
    if not isinstance(value, str):
        raise ValueError("Invalid base64 data")
    raw = base64.b64decode(value, validate=True)
    padded = b64_encode(raw)
    if len(value) != len(padded) or value.count("=") != padded.count("="):
        raise ValueError("Invalid base64 padding")
    if size is not None and len(raw) != size:
        raise ValueError("Invalid decoded size")
    return raw


def canonical_header(envelope):
    header = {field: envelope[field] for field in HEADER_FIELDS}
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")


def envelope_key(ss1, ss2, ephemeral_pub, sender_pub, recipient_pub):
    zero = bytes(32)
    if hmac.compare_digest(ss1, zero) or hmac.compare_digest(ss2, zero):
        raise ValueError("Invalid X25519 shared secret")
    # RFC 5869 extract and one expand block for a 32-byte output.
    prk = hmac.digest(zero, ss1 + ss2, "sha256")
    info = b"tafk-relay v1" + ephemeral_pub + sender_pub + recipient_pub
    return hmac.digest(prk, info + b"\x01", "sha256")


def seal_item(sender_private, recipient_public, header, inner):
    """Seal one dict `inner` under the wire header {v, id, from, to, ts}; return the wire envelope.

    Every field of `inner` rides encrypted and authenticated; the relay sees the header and ciphertext only."""
    envelope = {field: header[field] for field in HEADER_FIELDS}
    ephemeral_private = secrets.token_bytes(32)
    ephemeral_pub = x25519(ephemeral_private, BASE_POINT)
    sender_pub = x25519(sender_private, BASE_POINT)
    key = envelope_key(
        x25519(ephemeral_private, recipient_public),
        x25519(sender_private, recipient_public),
        ephemeral_pub, sender_pub, recipient_public,
    )
    nonce = secrets.token_bytes(12)
    pt = json.dumps(inner, ensure_ascii=True, sort_keys=True).encode("utf-8")
    envelope.update(
        eph=b64_encode(ephemeral_pub),
        nonce=b64_encode(nonce),
        ct=b64_encode(seal(key, nonce, pt, canonical_header(envelope))),
    )
    return envelope


def check_header(recipient_name, roster, envelope, now=None):
    """Check the plain header of a wire envelope; return the sender fleet or raise ValueError."""
    if not isinstance(envelope, dict) or type(envelope.get("v")) is not int or envelope["v"] != 1:
        raise ValueError("Invalid envelope version")
    msg_id = envelope.get("id")
    if not isinstance(msg_id, str) or not MESSAGE_ID.fullmatch(msg_id):
        raise ValueError("Invalid message ID")
    if envelope.get("to") != recipient_name:
        raise ValueError("Wrong recipient")
    sender = envelope.get("from")
    if not isinstance(sender, str) or sender not in roster:
        raise ValueError("Unknown sender")
    return sender


class ExpiredEnvelope(ValueError):
    """The relay returned an envelope older than the acceptance window."""


def open_item(recipient_private, recipient_name, roster, envelope, now=None):
    """Open a wire envelope sealed by seal_item; return the inner dict. Raises ValueError on any failure:
    bad header, unknown sender, timestamp outside the window, or a tag that does not verify."""
    sender = check_header(recipient_name, roster, envelope)
    timestamp = envelope.get("ts")
    now = int(time.time() if now is None else now)
    if type(timestamp) is not int or timestamp > now + 300:
        raise ValueError("Timestamp outside acceptance window")
    if timestamp < now - 86400:
        raise ExpiredEnvelope("Timestamp outside acceptance window")
    sender_pub = roster[sender]
    recipient_pub = x25519(recipient_private, BASE_POINT)
    ephemeral_pub = b64_decode(envelope.get("eph"), 32)
    key = envelope_key(
        x25519(recipient_private, ephemeral_pub),
        x25519(recipient_private, sender_pub),
        ephemeral_pub, sender_pub, recipient_pub,
    )
    pt = open_(
        key, b64_decode(envelope.get("nonce"), 12), b64_decode(envelope.get("ct")),
        canonical_header(envelope),
    )
    try:
        obj = json.loads(pt.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("Plaintext JSON nesting exceeds the decoder limit") from exc
    if not isinstance(obj, dict):
        raise ValueError("Invalid plaintext payload")
    return obj


def seal_msg(sender_private, recipient_public, from_fleet, to_fleet, lane, from_lane, text):
    """Return a wire envelope, using raw X25519 keys and string message fields."""
    header = {
        "v": 1, "id": secrets.token_hex(16), "from": from_fleet,
        "to": to_fleet, "ts": int(time.time()),
    }
    return seal_item(sender_private, recipient_public, header,
                     {"lane": lane, "from_lane": from_lane, "text": text})


def open_msg(recipient_private, recipient_name, roster, envelope, *, now=None):
    """Open a wire envelope using a local roster of fleet names to raw public keys."""
    obj = open_item(recipient_private, recipient_name, roster, envelope, now=now)
    if any(not isinstance(obj.get(field), str) for field in ("lane", "from_lane", "text")):
        raise ValueError("Invalid plaintext payload")
    return obj


def fingerprint(public_key):
    return hashlib.sha256(public_key).hexdigest()[:16]
