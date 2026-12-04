"""Spiral-native DVD band-ladder encoder and sync-frame carrier assembler.

Evaluates the pre-solved continuous (s_R, s_G, s_B) control field directly at
exact DVD spiral turns turn = floor((s - u) / v), applies R2 quasi-random
low-discrepancy halftoning, and assembles precomputed 91-byte carrier sequences
aligned to DVD sync-frame boundaries with 2-byte 0xA5 state-isolation guards.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .ladder_model import (
    DVD_BIT_NM,
    REFERENCE_U,
    LadderModel,
    _along_track_u,
    _band_weights_matrix,
    viewing_poses,
)

SECTOR_BYTES = 2048
DVD_SECTOR_BITS = 38688
HALF_MM = 60.0

# Sentinel carrier IDs before sync-frame assembly
CODE_OFF = -1          # Off-state baseline (model.off_byte, default 0x66)
CODE_BG = -2           # Disc background / guard (model.bg_byte, default 0xA5)
CODE_PASSTHROUGH = -3  # Preserve underlying design.npy / fallback byte

# 2D plastic constant R2 low-discrepancy sequence bases (anti-moire)
_R2_SLOT = 0.7548776662466927
_R2_RANK = 0.5698402909980532
_PICK_SLOT = 0.438579021
_PICK_RANK = 0.4142135623730951  # sqrt(2) - 1

GUARD_BYTES = 2


def _dvd_byte_bits() -> np.ndarray:
    """Exact ECMA-267 channel-bit center offsets for the 2048 user bytes in a DVD sector."""
    p = np.arange(SECTOR_BYTES, dtype=np.int64)
    df = 12 + p
    row = df // 172
    col = df % 172
    sync_bits = np.where(col >= 91, 64, 32)
    return (row * 2976 + sync_bits + col * 16 + 8).astype(np.float64)


def _sync_frame_slices() -> tuple[tuple[int, int], ...]:
    """Return (start, end) payload byte slices aligned to DVD 91-byte sync frames."""
    starts = [0]
    for p in range(1, SECTOR_BYTES):
        if (12 + p) % 172 in (0, 91):
            starts.append(p)
    starts.append(SECTOR_BYTES)
    return tuple((starts[i], starts[i + 1]) for i in range(len(starts) - 1))


DVD_SYNC_SLICES: tuple[tuple[int, int], ...] = _sync_frame_slices()
_FALLBACK_BYTE_BITS: np.ndarray = _dvd_byte_bits()


def _get_byte_bits() -> tuple[float, np.ndarray]:
    try:
        from . import calib  # type: ignore
        return float(calib.SECTOR_BITS), np.asarray(calib.BYTE_BITS, dtype=np.float64)
    except Exception:
        return float(DVD_SECTOR_BITS), _FALLBACK_BYTE_BITS


def resolve_sector(
    codes: np.ndarray,
    model: LadderModel,
    fallback: np.ndarray | None = None,
) -> np.ndarray:
    """Assemble one 2048-byte DVD sector from per-byte carrier codes.

    Splits strictly at DVD sync-frame boundaries (max slice length 91 bytes),
    replaces contiguous active carrier runs with model.carrier_bytes[c],
    inserts a 2-byte bg_byte (0xA5) EFMPlus state-isolation guard on transitions
    between distinct codes (and after the 12-byte DVD sector header at byte 0),
    and applies model.carrier_trim[c, length] at run tails.
    """
    codes_1d = np.asarray(codes, dtype=np.int16)
    if codes_1d.shape != (SECTOR_BYTES,):
        raise ValueError(f"Expected ({SECTOR_BYTES},) carrier codes, got {codes_1d.shape}")
    out = np.full(SECTOR_BYTES, model.bg_byte, dtype=np.uint8)
    fb = np.asarray(fallback, dtype=np.uint8) if fallback is not None else None

    off_b = np.uint8(model.off_byte)
    bg_b = np.uint8(model.bg_byte)
    c_bytes = model.carrier_bytes
    c_trim = model.carrier_trim
    n_carriers = len(c_bytes)

    for f_start, f_end in DVD_SYNC_SLICES:
        frame = codes_1d[f_start:f_end]
        first = int(frame[0])
        if np.all(frame == first):
            if first == CODE_PASSTHROUGH and fb is not None:
                out[f_start:f_end] = fb[f_start:f_end]
            elif first == CODE_OFF:
                out[f_start:f_end] = off_b
            elif first == CODE_BG or first < 0:
                out[f_start:f_end] = bg_b
            elif first < n_carriers:
                guard = GUARD_BYTES if f_start == 0 else 0
                body_start = f_start + guard
                body_len = f_end - body_start
                if body_len > 0:
                    trim = min(int(c_trim[first, body_len]), body_len)
                    keep = body_len - trim
                    if keep > 0:
                        out[body_start : body_start + keep] = c_bytes[first, :keep]
            continue

        changes = np.flatnonzero(frame[1:] != frame[:-1]) + 1
        bounds = np.concatenate(([0], changes, [len(frame)]))
        for r_idx in range(len(bounds) - 1):
            a = int(bounds[r_idx])
            b = int(bounds[r_idx + 1])
            code = int(frame[a])
            seg_start = f_start + a
            seg_end = f_start + b
            if code == CODE_PASSTHROUGH:
                if fb is not None:
                    out[seg_start:seg_end] = fb[seg_start:seg_end]
                continue
            if code == CODE_OFF:
                out[seg_start:seg_end] = off_b
                continue
            if code == CODE_BG or code < 0 or code >= n_carriers:
                out[seg_start:seg_end] = bg_b
                continue

            guard = GUARD_BYTES if (r_idx > 0 or f_start == 0) else 0
            body_start = seg_start + guard
            body_len = seg_end - body_start
            if body_len <= 0:
                continue
            trim = min(int(c_trim[code, body_len]), body_len)
            keep = body_len - trim
            if keep > 0:
                out[body_start : body_start + keep] = c_bytes[code, :keep]

    return out


def halftone_carriers(
    x_mm: np.ndarray,
    y_mm: np.ndarray,
    turns: np.ndarray,
    bands: np.ndarray,
    mask: np.ndarray,
    model: LadderModel,
    viewing: dict[str, Any],
    *,
    spatial: bool | None = None,
) -> np.ndarray:
    """Map exact spiral positions (x_mm, y_mm, turns) to per-byte carrier codes.

    x_mm, y_mm, turns: identical shape (count, 2048).
    bands: (H, W, 3) float32 in [0, 1]; mask: (H, W) uint8 (>0 = active ladder region).
    Returns int16 array of shape (count, 2048) with carrier IDs or sentinel codes.
    """
    h_px, w_px = mask.shape
    cell_x = 2.0 * HALF_MM / w_px
    cell_y = 2.0 * HALF_MM / h_px

    ix = np.floor((x_mm + HALF_MM) / cell_x).astype(np.int64)
    iy = np.floor((HALF_MM - y_mm) / cell_y).astype(np.int64)
    in_bounds = (ix >= 0) & (ix < w_px) & (iy >= 0) & (iy < h_px)

    codes = np.full(x_mm.shape, CODE_PASSTHROUGH, dtype=np.int16)
    if not np.any(in_bounds):
        return codes

    active = np.zeros(x_mm.shape, dtype=bool)
    active[in_bounds] = mask[iy[in_bounds], ix[in_bounds]] > 0
    if not np.any(active):
        return codes

    ax = x_mm[active]
    ay = y_mm[active]
    at = turns[active]
    s_rgb = bands[iy[active], ix[active]].astype(np.float64)

    cyc_idx = np.mod(at, model.cycle_length)
    slot = model.cycle[cyc_idx]
    rank = model.rank[cyc_idx]

    eye, light = viewing_poses(viewing)[0]
    u_val = _along_track_u(ax, ay, eye, light)

    t_on = (0.5 + slot * _R2_SLOT + rank * _R2_RANK) % 1.0

    use_spatial = model.is_spatial if spatial is None else bool(spatial)
    if use_spatial and model.is_spatial:
        t_pick = (0.5 + slot * _PICK_SLOT + rank * _PICK_RANK) % 1.0
        p_desired = model.slot_periods_t[slot] * (REFERENCE_U / np.maximum(u_val, 1e-6))
        step = max(2.0 * float(model.half_log), 1e-9)
        f = np.clip(
            np.log(model.carrier_periods_t[0] / np.maximum(p_desired, 1e-9)) / step,
            0.0,
            float(len(model.carrier_periods_t) - 1),
        )
        lo = np.floor(f).astype(np.int32)
        hi = np.minimum(lo + 1, len(model.carrier_periods_t) - 1)
        frac = f - lo
        carrier = np.where(frac > t_pick, hi, lo)
    else:
        carrier = slot

    periods = model.carrier_periods_t[carrier]
    w_rgb = _band_weights_matrix(periods[:, None], u_val, model.half_log)[:, 0, :]
    level = np.einsum("nb,nb->n", w_rgb, s_rgb) * model.slot_gains[slot]

    chosen = np.where(level > t_on, carrier, CODE_OFF).astype(np.int16)
    codes[active] = chosen
    return codes


def sector_q_ladder(
    bands: np.ndarray,
    mask: np.ndarray,
    model: LadderModel,
    viewing: dict[str, Any],
    u: float,
    v: float,
    bit_mm: float,
    lba0: int,
    count: int,
    correction: Callable[[np.ndarray], np.ndarray] | None = None,
    fallback_q: np.ndarray | None = None,
    *,
    spatial: bool | None = None,
) -> np.ndarray:
    """Compute scrambled-space target bytes (count, 2048) for DVD sectors lba0..lba0+count-1."""
    sector_bits, byte_bits = _get_byte_bits()
    lbas = np.arange(lba0, lba0 + count, dtype=np.float64)
    n = lbas[:, None] * sector_bits + byte_bits[None, :]
    s = np.sqrt(u * u + v * n / math.pi)
    r = bit_mm * s
    turns_float = (s - u) / v
    turns = np.floor(turns_float).astype(np.int64)
    th = 2.0 * math.pi * turns_float
    if correction is not None:
        th = th + np.radians(correction(r))

    x_mm = r * np.cos(th)
    y_mm = r * np.sin(th)

    codes = halftone_carriers(x_mm, y_mm, turns, bands, mask, model, viewing, spatial=spatial)
    out = np.empty((count, SECTOR_BYTES), dtype=np.uint8)
    for i in range(count):
        fb = fallback_q[i] if fallback_q is not None else None
        out[i] = resolve_sector(codes[i], model, fallback=fb)
    return out


def _dvd_scramble_masks(lbas: np.ndarray) -> np.ndarray:
    """Return DVD 15-bit LFSR scramble masks (len(lbas), 2048) via discprobe or standalone fallback."""
    try:
        from . import imagedisc  # type: ignore
        if hasattr(imagedisc, "_scramble_masks"):
            return imagedisc._scramble_masks("dvd", np.asarray(lbas, dtype=np.int64))
    except Exception:
        pass
    try:
        from . import dvd  # type: ignore
        if hasattr(dvd, "scramble_masks"):
            return dvd.scramble_masks(lbas)
        if hasattr(dvd, "MASKS"):
            return dvd.MASKS[((lbas + 0x30000) >> 4) & 0xF]
    except Exception:
        pass
    seeds = (
        0x0001, 0x5500, 0x0002, 0x2A00, 0x5400, 0xA800, 0x5001, 0x2003,
        0x4007, 0x800E, 0x001D, 0x003A, 0x0074, 0x00E8, 0x01D0, 0x03A0,
    )
    table = np.empty((16, SECTOR_BYTES), dtype=np.uint8)
    for idx, seed in enumerate(seeds):
        reg = seed
        row = np.empty(SECTOR_BYTES, dtype=np.uint8)
        for j in range(SECTOR_BYTES):
            row[j] = reg & 0xFF
            for _ in range(8):
                fb = ((reg >> 14) ^ (reg >> 10)) & 1
                reg = ((reg << 1) & 0x7FFF) | fb
        table[idx] = row
    return table[((np.asarray(lbas, dtype=np.int64) + 0x30000) >> 4) & 0xF]


def write_ladder_iso(
    path: str | Path,
    bands: np.ndarray,
    mask: np.ndarray,
    model: LadderModel,
    viewing: dict[str, Any],
    u: float,
    v: float,
    bit_nm: float,
    total_sectors: int,
    *,
    correction: Callable[[np.ndarray], np.ndarray] | None = None,
    first_lba: int = 0,
    lead_lba: int = 0,
    chunk_sectors: int = 128,
    spatial: bool | None = None,
    picture_lba: list[tuple[int, int]] | None = None,
    fallback_provider: Callable[[int, int], np.ndarray] | None = None,
) -> Path:
    """Write a complete scrambled DVD ISO using the spiral-native band-ladder writer."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    bit_mm = float(bit_nm) * 1e-6

    with target.open("wb") as stream:
        for a in range(first_lba, total_sectors, chunk_sectors):
            n = min(chunk_sectors, total_sectors - a)
            lbas = np.arange(a, a + n, dtype=np.int64)
            if picture_lba is not None:
                data = np.zeros((n, SECTOR_BYTES), dtype=np.uint8)
                for low, high in picture_lba:
                    lo, hi = max(a, int(low)), min(a + n, int(high))
                    if lo < hi:
                        fb = fallback_provider(lo, hi - lo) if fallback_provider else None
                        q = sector_q_ladder(
                            bands, mask, model, viewing, u, v, bit_mm, lo, hi - lo,
                            correction=correction, fallback_q=fb, spatial=spatial,
                        )
                        data[lo - a : hi - a] = q ^ _dvd_scramble_masks(np.arange(lo, hi, dtype=np.int64))
                stream.write(data.tobytes())
                continue

            fb = fallback_provider(a, n) if fallback_provider else None
            q = sector_q_ladder(
                bands, mask, model, viewing, u, v, bit_mm, a, n,
                correction=correction, fallback_q=fb, spatial=spatial,
            )
            if a < lead_lba:
                k = min(n, lead_lba - a)
                rng = np.random.default_rng(a)
                q[:k] = rng.integers(0, 256, size=(k, SECTOR_BYTES), dtype=np.uint8)
            stream.write((q ^ _dvd_scramble_masks(lbas)).tobytes())
    return target


def verify_ladder_iso(
    path: str | Path,
    bands: np.ndarray,
    mask: np.ndarray,
    model: LadderModel,
    viewing: dict[str, Any],
    u: float,
    v: float,
    bit_nm: float,
    total_sectors: int,
    *,
    samples: int = 64,
    seed: int = 3,
    correction: Callable[[np.ndarray], np.ndarray] | None = None,
    first_lba: int = 0,
    lead_lba: int = 0,
    spatial: bool | None = None,
    picture_lba: list[tuple[int, int]] | None = None,
    fallback_provider: Callable[[int, int], np.ndarray] | None = None,
) -> list[str]:
    """Descramble random sectors from a written ISO and verify exact byte match."""
    target = Path(path)
    problems: list[str] = []
    expected_bytes = (total_sectors - first_lba) * SECTOR_BYTES
    if target.stat().st_size != expected_bytes:
        return [f"ISO size {target.stat().st_size} != expected {expected_bytes}"]

    start = max(32, first_lba, lead_lba)
    if start >= total_sectors:
        return problems
    rng = np.random.default_rng(seed)
    bit_mm = float(bit_nm) * 1e-6

    with target.open("rb") as stream:
        for lba in rng.integers(start, total_sectors, size=samples):
            lba_i = int(lba)
            if picture_lba is not None and not any(lo <= lba_i < hi for lo, hi in picture_lba):
                continue
            stream.seek((lba_i - first_lba) * SECTOR_BYTES)
            raw = np.frombuffer(stream.read(SECTOR_BYTES), dtype=np.uint8)
            rec = raw ^ _dvd_scramble_masks(np.array([lba_i], dtype=np.int64))[0]
            fb = fallback_provider(lba_i, 1) if fallback_provider else None
            want = sector_q_ladder(
                bands, mask, model, viewing, u, v, bit_mm, lba_i, 1,
                correction=correction, fallback_q=fb, spatial=spatial,
            )[0]
            if not np.array_equal(rec, want):
                problems.append(f"LBA {lba_i} differs from band-ladder encoding")
    return problems
