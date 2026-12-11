"""Chiffrement de bout en bout entre le Mac et la Watch (relais en ligne).

Le serveur transporte les dictées et la commande en attente sans pouvoir les lire.
Compatible avec CryptoKit (watchOS) :
  - échange de clés X25519 (RFC 7748)            ↔ Curve25519.KeyAgreement
  - clé dérivée HKDF-SHA256 (RFC 5869), 32 octets ↔ hkdfDerivedSymmetricKey(using: SHA256.self, …)
  - ChaCha20-Poly1305 (RFC 8439)                 ↔ ChaChaPoly, format « combined » : nonce ‖ chiffré ‖ tag
Python pur : l'agent n'a aucune dépendance externe (les messages font quelques centaines d'octets).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct

SALT = b"awaytap-relay-v1"
INFO = b"awaytap e2e"


class E2EError(Exception):
    pass


# --- X25519 ------------------------------------------------------------------------

_P = 2 ** 255 - 19
_A24 = 121665


def _decode_scalar(k: bytes) -> int:
    b = bytearray(k)
    b[0] &= 248
    b[31] &= 127
    b[31] |= 64
    return int.from_bytes(b, "little")


def x25519(k: bytes, u: bytes) -> bytes:
    if len(k) != 32 or len(u) != 32:
        raise E2EError("X25519 keys are 32 bytes")
    scalar = _decode_scalar(k)
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        bit = (scalar >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3 = (da + cb) ** 2 % _P
        z3 = x1 * (da - cb) ** 2 % _P
        x2 = aa * bb % _P
        z2 = e * (aa + _A24 * e) % _P
    if swap:
        x2, z2 = x3, z3
    out = (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")
    if out == bytes(32):
        raise E2EError("invalid public key")
    return out


def public_key(private: bytes) -> bytes:
    return x25519(private, (9).to_bytes(32, "little"))


def new_private_key() -> bytes:
    return os.urandom(32)


# --- HKDF ----------------------------------------------------------------------------

def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out += block
        i += 1
    return out[:length]


def shared_key(my_private: bytes, their_public: bytes) -> bytes:
    return hkdf_sha256(x25519(my_private, their_public), SALT, INFO)


# --- ChaCha20-Poly1305 ---------------------------------------------------------------

def _rotl(v: int, c: int) -> int:
    return ((v << c) & 0xFFFFFFFF) | (v >> (32 - c))


def _block(key: bytes, counter: int, nonce: bytes) -> bytes:
    s = list(struct.unpack("<4I", b"expand 32-byte k")) + list(struct.unpack("<8I", key)) \
        + [counter] + list(struct.unpack("<3I", nonce))
    w = s[:]

    def qr(a, b, c, d):
        w[a] = (w[a] + w[b]) & 0xFFFFFFFF; w[d] = _rotl(w[d] ^ w[a], 16)
        w[c] = (w[c] + w[d]) & 0xFFFFFFFF; w[b] = _rotl(w[b] ^ w[c], 12)
        w[a] = (w[a] + w[b]) & 0xFFFFFFFF; w[d] = _rotl(w[d] ^ w[a], 8)
        w[c] = (w[c] + w[d]) & 0xFFFFFFFF; w[b] = _rotl(w[b] ^ w[c], 7)

    for _ in range(10):
        qr(0, 4, 8, 12); qr(1, 5, 9, 13); qr(2, 6, 10, 14); qr(3, 7, 11, 15)
        qr(0, 5, 10, 15); qr(1, 6, 11, 12); qr(2, 7, 8, 13); qr(3, 4, 9, 14)
    return struct.pack("<16I", *((w[i] + s[i]) & 0xFFFFFFFF for i in range(16)))


def _chacha20(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(data), 64):
        ks = _block(key, counter + i // 64, nonce)
        out += bytes(a ^ b for a, b in zip(data[i:i + 64], ks))
    return bytes(out)


def _poly1305(key: bytes, msg: bytes) -> bytes:
    r = int.from_bytes(key[:16], "little") & 0x0ffffffc0ffffffc0ffffffc0fffffff
    s = int.from_bytes(key[16:], "little")
    p, acc = (1 << 130) - 5, 0
    for i in range(0, len(msg), 16):
        n = int.from_bytes(msg[i:i + 16] + b"\x01", "little")
        acc = (acc + n) * r % p
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def _pad16(b: bytes) -> bytes:
    return b"\x00" * (-len(b) % 16)


def _tag(key: bytes, nonce: bytes, aad: bytes, ct: bytes) -> bytes:
    otk = _block(key, 0, nonce)[:32]
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack("<QQ", len(aad), len(ct))
    return _poly1305(otk, mac_data)


def seal(key: bytes, plaintext: bytes, aad: bytes = b"", nonce: bytes = b"") -> bytes:
    nonce = nonce or os.urandom(12)
    ct = _chacha20(key, 1, nonce, plaintext)
    return nonce + ct + _tag(key, nonce, aad, ct)


def open_(key: bytes, sealed: bytes, aad: bytes = b"") -> bytes:
    if len(sealed) < 28:
        raise E2EError("message too short")
    nonce, ct, tag = sealed[:12], sealed[12:-16], sealed[-16:]
    if not hmac.compare_digest(_tag(key, nonce, aad, ct), tag):
        raise E2EError("message altered or wrong key")
    return _chacha20(key, 1, nonce, ct)


# --- Texte (base64) --------------------------------------------------------------------

def seal_text(key: bytes, text: str, purpose: str) -> str:
    """`purpose` (ex. « prompt », « pending ») est authentifié : un chiffré ne peut pas changer d'usage."""
    return base64.b64encode(seal(key, text.encode("utf-8"), purpose.encode())).decode()


def open_text(key: bytes, b64: str, purpose: str) -> str:
    try:
        raw = base64.b64decode(b64, validate=True)
    except (ValueError, TypeError) as e:
        raise E2EError("not base64") from e
    return open_(key, raw, purpose.encode()).decode("utf-8")


def fingerprint(pub: bytes) -> str:
    """Empreinte courte d'une clé publique, à comparer entre la Watch et le Mac."""
    h = hashlib.sha256(pub).hexdigest()[:12].upper()
    return "-".join(h[i:i + 4] for i in range(0, 12, 4))
