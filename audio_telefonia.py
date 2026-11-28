"""Códec μ-law (sin audioop, Python 3.13+) y remuestreo para audio de telefonía."""
from math import gcd

import numpy as np

ULAW_BIAS = 0x84
ULAW_CLIP = 32635


def ulaw_encode(samples: np.ndarray) -> bytes:
    samples = samples.astype(np.int32)
    sign = np.where(samples < 0, 0x80, 0)
    samples = np.abs(samples)
    samples = np.minimum(samples + ULAW_BIAS, ULAW_CLIP + ULAW_BIAS)
    exp = (np.floor(np.log2(samples)).astype(np.int32) - 7).clip(0, 7)  # samples >= BIAS: log2 seguro
    mantissa = ((samples >> (exp + 3)) & 0x0F).astype(np.int32)
    ulaw = ~(sign | (exp << 4) | mantissa) & 0xFF
    return ulaw.astype(np.uint8).tobytes()


def ulaw_decode(data: bytes) -> np.ndarray:
    ulaw = np.frombuffer(data, dtype=np.uint8).astype(np.int32)
    ulaw = ~ulaw & 0xFF
    sign = ulaw & 0x80
    exp = (ulaw >> 4) & 0x07
    mantissa = ulaw & 0x0F
    magnitude = (((mantissa << 3) + ULAW_BIAS) << exp) - ULAW_BIAS
    samples = np.where(sign != 0, -magnitude, magnitude)
    return samples.astype(np.int16)


def resample(data: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    from scipy.signal import resample_poly
    g = gcd(orig_sr, target_sr)
    up = target_sr // g
    down = orig_sr // g
    return resample_poly(data, up, down).astype(np.int16)
