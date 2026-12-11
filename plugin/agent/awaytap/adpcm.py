"""IMA-ADPCM 4 bits + format des paquets audio du bracelet (référence).

Implémentation de référence en Python : le firmware (firmware/awaytap-band/adpcm.h)
et l'app Mac (AwaytapHub.swift) doivent produire / relire exactement les mêmes
octets — c'est vérifié par les tests.
"""
from __future__ import annotations

import struct
import wave
from typing import Iterable, List, Tuple

INDEX_TABLE = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
STEP_TABLE = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
]
SAMPLES_PER_PACKET = 480  # 30 ms à 16 kHz → 240 octets de données + 4 d'en-tête
HEADER = struct.Struct("<BhB")  # seq, prédicteur, index


def _clamp(v: int, lo: int, hi: int) -> int:
    return lo if v < lo else hi if v > hi else v


def encode_sample(sample: int, pred: int, index: int) -> Tuple[int, int, int]:
    step = STEP_TABLE[index]
    diff = sample - pred
    code = 0
    if diff < 0:
        code = 8
        diff = -diff
    vpdiff = step >> 3
    if diff >= step:
        code |= 4
        diff -= step
        vpdiff += step
    step >>= 1
    if diff >= step:
        code |= 2
        diff -= step
        vpdiff += step
    step >>= 1
    if diff >= step:
        code |= 1
        vpdiff += step
    pred = _clamp(pred - vpdiff if code & 8 else pred + vpdiff, -32768, 32767)
    index = _clamp(index + INDEX_TABLE[code], 0, 88)
    return code, pred, index


def decode_sample(code: int, pred: int, index: int) -> Tuple[int, int]:
    step = STEP_TABLE[index]
    vpdiff = step >> 3
    if code & 4:
        vpdiff += step
    if code & 2:
        vpdiff += step >> 1
    if code & 1:
        vpdiff += step >> 2
    pred = _clamp(pred - vpdiff if code & 8 else pred + vpdiff, -32768, 32767)
    index = _clamp(index + INDEX_TABLE[code], 0, 88)
    return pred, index


def encode_packets(samples: List[int]) -> List[bytes]:
    """PCM 16 bits → paquets BLE (comme le firmware)."""
    packets, pred, index = [], 0, 0
    for seq, start in enumerate(range(0, len(samples), SAMPLES_PER_PACKET)):
        chunk = samples[start:start + SAMPLES_PER_PACKET]
        if len(chunk) % 2:
            chunk = chunk + [0]
        out = bytearray(HEADER.pack(seq & 0xFF, pred, index))
        for i in range(0, len(chunk), 2):
            lo, pred, index = encode_sample(chunk[i], pred, index)
            hi, pred, index = encode_sample(chunk[i + 1], pred, index)
            out.append(lo | (hi << 4))
        packets.append(bytes(out))
    return packets


def decode_packets(packets: Iterable[bytes]) -> List[int]:
    """Paquets BLE → PCM 16 bits ; un paquet manquant est remplacé par du silence."""
    samples: List[int] = []
    expected = 0
    for p in packets:
        if len(p) < HEADER.size:
            continue
        seq, pred, index = HEADER.unpack_from(p)
        missing = (seq - expected) & 0xFF
        samples.extend([0] * (missing * SAMPLES_PER_PACKET))
        expected = (seq + 1) & 0xFF
        index = _clamp(index, 0, 88)
        for byte in p[HEADER.size:]:
            for code in (byte & 0x0F, byte >> 4):
                pred, index = decode_sample(code, pred, index)
                samples.append(pred)
    return samples


def read_wav(path: str) -> List[int]:
    with wave.open(path) as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1, "expected a 16-bit mono WAV"
        raw = w.readframes(w.getnframes())
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


def write_wav(path: str, samples: List[int], rate: int = 16000) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def write_packet_file(path: str, packets: List[bytes]) -> None:
    """Format de test : [longueur u16 LE][paquet]… (pour l'app Mac en mode --decode-packets)."""
    with open(path, "wb") as f:
        for p in packets:
            f.write(struct.pack("<H", len(p)) + p)
