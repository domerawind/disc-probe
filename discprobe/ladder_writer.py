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
    BLUE_GREEN_NM,
    DVD_BIT_NM,
    GREEN_RED_NM,
    REFERENCE_U,
    LadderModel,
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


def _resolve_uniform_rows(
    out_slice: np.ndarray,
    first: np.ndarray,
    f_start: int,
    length: int,
    model: LadderModel,
    fb_slice: np.ndarray | None,
) -> None:
    """Resolve uniform sync-frame rows in-place on out_slice (M, length)."""
    off_b = np.uint8(model.off_byte)
    bg_b = np.uint8(model.bg_byte)
    c_bytes = model.carrier_bytes
    c_trim = model.carrier_trim
    n_carriers = len(c_bytes)

    if fb_slice is not None:
        pt = first == CODE_PASSTHROUGH
        if np.any(pt):
            out_slice[pt] = fb_slice[pt]

    off_m = first == CODE_OFF
    if np.any(off_m):
        out_slice[off_m] = off_b

    act = (first >= 0) & (first < n_carriers)
    if not np.any(act):
        return

    guard = GUARD_BYTES if f_start == 0 else 0
    body_len = length - guard
    if body_len <= 0:
        return

    c_act = first[act]
    trim = np.minimum(c_trim[c_act, body_len].astype(np.int16), body_len)
    keep = body_len - trim
    col = np.arange(body_len, dtype=np.int16)
    write = col[None, :] < keep[:, None]
    gathered = c_bytes[c_act[:, None], col[None, :]]
    out_slice[act, guard:] = np.where(write, gathered, bg_b)


def _resolve_mixed_rows(
    out_slice: np.ndarray,
    frame: np.ndarray,
    f_start: int,
    length: int,
    model: LadderModel,
    fb_slice: np.ndarray | None,
) -> None:
    """Resolve sync-frame rows containing run transitions in-place on out_slice (M, length)."""
    off_b = np.uint8(model.off_byte)
    bg_b = np.uint8(model.bg_byte)
    c_bytes = model.carrier_bytes
    c_trim = model.carrier_trim
    n_carriers = len(c_bytes)
    col_idx = np.arange(length, dtype=np.int16)

    if fb_slice is not None:
        pt = frame == CODE_PASSTHROUGH
        if np.any(pt):
            out_slice[pt] = fb_slice[pt]

    off_m = frame == CODE_OFF
    if np.any(off_m):
        out_slice[off_m] = off_b

    active = (frame >= 0) & (frame < n_carriers)
    if not np.any(active):
        return

    m_rows = frame.shape[0]
    is_start = np.empty((m_rows, length), dtype=bool)
    is_start[:, 0] = True
    is_start[:, 1:] = frame[:, 1:] != frame[:, :-1]
    run_start = np.maximum.accumulate(np.where(is_start, col_idx[None, :], 0), axis=1)

    is_end = np.empty((m_rows, length), dtype=bool)
    is_end[:, :-1] = frame[:, :-1] != frame[:, 1:]
    is_end[:, -1] = True
    end_vals = np.where(is_end, col_idx[None, :] + 1, length)
    run_end = np.minimum.accumulate(end_vals[:, ::-1], axis=1)[:, ::-1]

    guard = GUARD_BYTES if f_start == 0 else np.where(run_start > 0, GUARD_BYTES, 0)
    body_start = run_start + guard
    body_len = np.maximum(0, run_end - body_start)

    safe_c = np.where(active, frame, 0)
    trim = np.minimum(c_trim[safe_c, body_len].astype(np.int16), body_len)
    keep = body_len - trim
    offset = col_idx[None, :] - body_start
    write_carrier = active & (offset >= 0) & (offset < keep)
    safe_off = np.where(write_carrier, offset, 0)
    gathered = c_bytes[safe_c, safe_off]
    out_slice[write_carrier] = gathered[write_carrier]


def resolve_sectors_batch(
    codes: np.ndarray,
    model: LadderModel,
    fallback_q: np.ndarray | None = None,
) -> np.ndarray:
    """Vectorized sync-frame carrier assembler for a batch of (N, 2048) carrier codes.

    Produces output bit-for-bit identical to calling resolve_sector() per row,
    looping only over the 24 DVD sync-frame slices.
    """
    codes_2d = np.asarray(codes, dtype=np.int16)
    if codes_2d.ndim != 2 or codes_2d.shape[1] != SECTOR_BYTES:
        raise ValueError(f"Expected (N, {SECTOR_BYTES}) carrier codes, got {codes_2d.shape}")
    n_sectors = codes_2d.shape[0]
    if n_sectors == 0:
        return np.empty((0, SECTOR_BYTES), dtype=np.uint8)

    fb: np.ndarray | None = None
    if fallback_q is not None:
        fb = np.asarray(fallback_q, dtype=np.uint8)
        if fb.shape != (n_sectors, SECTOR_BYTES):
            raise ValueError(f"Expected fallback_q shape {(n_sectors, SECTOR_BYTES)}, got {fb.shape}")

    out = np.full((n_sectors, SECTOR_BYTES), model.bg_byte, dtype=np.uint8)
    for f_start, f_end in DVD_SYNC_SLICES:
        length = f_end - f_start
        frame = codes_2d[:, f_start:f_end]
        first = frame[:, 0]
        uniform = np.all(frame == first[:, None], axis=1)
        fb_slice = fb[:, f_start:f_end] if fb is not None else None

        if np.all(uniform):
            _resolve_uniform_rows(out[:, f_start:f_end], first, f_start, length, model, fb_slice)
        elif not np.any(uniform):
            _resolve_mixed_rows(out[:, f_start:f_end], frame, f_start, length, model, fb_slice)
        else:
            u_idx = np.flatnonzero(uniform)
            m_idx = np.flatnonzero(~uniform)
            u_out = out[u_idx, f_start:f_end]
            _resolve_uniform_rows(
                u_out, first[u_idx], f_start, length, model,
                fb_slice[u_idx] if fb_slice is not None else None,
            )
            out[u_idx, f_start:f_end] = u_out
            m_out = out[m_idx, f_start:f_end]
            _resolve_mixed_rows(
                m_out, frame[m_idx], f_start, length, model,
                fb_slice[m_idx] if fb_slice is not None else None,
            )
            out[m_idx, f_start:f_end] = m_out

    return out


def _along_track_u_f32(x: np.ndarray, y: np.ndarray, eye: np.ndarray, light: np.ndarray) -> np.ndarray:
    """Compute local tangential diffraction parameter |u(x, y)| in float32."""
    r = np.maximum(np.hypot(x, y), np.float32(1e-9))
    tx = -y / r
    ty = x / r
    ex = np.float32(eye[0]) - x
    ey = np.float32(eye[1]) - y
    ez = np.float32(eye[2])
    en = np.maximum(np.sqrt(ex * ex + ey * ey + ez * ez), np.float32(1e-9))
    lx = np.float32(light[0]) - x
    ly = np.float32(light[1]) - y
    lz = np.float32(light[2])
    ln = np.maximum(np.sqrt(lx * lx + ly * ly + lz * lz), np.float32(1e-9))
    return np.abs(tx * (ex / en + lx / ln) + ty * (ey / en + ly / ln))


def _band_weights_1d_f32(
    periods: np.ndarray,
    u_val: np.ndarray,
    half_log: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """1D float32 R/G/B waveband weights matching ladder_model.band_weights."""
    lam = u_val * periods * np.float32(DVD_BIT_NM)
    hl = max(float(half_log), 1e-6)
    inv_2hl = np.float32(1.0 / (2.0 * hl))
    ln_bg_lo = np.float32(math.log(BLUE_GREEN_NM) - hl)
    ln_gr_lo = np.float32(math.log(GREEN_RED_NM) - hl)

    w_r = np.where(lam >= np.float32(600.0), np.float32(1.0), np.float32(0.0))
    w_g = np.where((lam >= np.float32(510.0)) & (lam <= np.float32(560.0)), np.float32(1.0), np.float32(0.0))
    w_b = np.where((lam > np.float32(0.0)) & (lam <= np.float32(470.0)), np.float32(1.0), np.float32(0.0))

    bg = (lam > np.float32(470.0)) & (lam < np.float32(510.0))
    if np.any(bg):
        t = np.clip((np.log(lam[bg]) - ln_bg_lo) * inv_2hl, np.float32(0.0), np.float32(1.0))
        w_g[bg] = t
        w_b[bg] = np.float32(1.0) - t

    gr = (lam > np.float32(560.0)) & (lam < np.float32(600.0))
    if np.any(gr):
        t = np.clip((np.log(lam[gr]) - ln_gr_lo) * inv_2hl, np.float32(0.0), np.float32(1.0))
        w_r[gr] = t
        w_g[gr] = np.float32(1.0) - t

    return w_r, w_g, w_b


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

    ax = x_mm[active].astype(np.float32, copy=False)
    ay = y_mm[active].astype(np.float32, copy=False)
    at = turns[active]
    s_rgb = bands[iy[active], ix[active]].astype(np.float32, copy=False)
    del ix, iy, in_bounds

    cyc_idx = np.mod(at, model.cycle_length)
    slot = model.cycle[cyc_idx]

    eye, light = viewing_poses(viewing)[0]
    u_val = _along_track_u_f32(ax, ay, eye, light)

    t_on_lut = ((0.5 + model.cycle.astype(np.float64) * _R2_SLOT + model.rank.astype(np.float64) * _R2_RANK) % 1.0).astype(np.float32)
    t_on = t_on_lut[cyc_idx]

    use_spatial = model.is_spatial if spatial is None else bool(spatial)
    if use_spatial and model.is_spatial:
        t_pick_lut = ((0.5 + model.cycle.astype(np.float64) * _PICK_SLOT + model.rank.astype(np.float64) * _PICK_RANK) % 1.0).astype(np.float32)
        t_pick = t_pick_lut[cyc_idx]
        slot_periods32 = model.slot_periods_t.astype(np.float32)
        carrier_periods32 = model.carrier_periods_t.astype(np.float32)
        p_desired = slot_periods32[slot] * (np.float32(REFERENCE_U) / np.maximum(u_val, np.float32(1e-6)))
        step = np.float32(max(2.0 * float(model.half_log), 1e-9))
        f = np.clip(
            np.log(carrier_periods32[0] / np.maximum(p_desired, np.float32(1e-9))) / step,
            np.float32(0.0),
            np.float32(len(carrier_periods32) - 1),
        )
        lo = np.floor(f).astype(np.int32)
        hi = np.minimum(lo + 1, len(carrier_periods32) - 1)
        frac = f - lo
        carrier = np.where(frac > t_pick, hi, lo)
    else:
        carrier = slot
        carrier_periods32 = model.carrier_periods_t.astype(np.float32)

    periods = carrier_periods32[carrier]
    w_r, w_g, w_b = _band_weights_1d_f32(periods, u_val, model.half_log)
    slot_gains32 = model.slot_gains.astype(np.float32)
    level = (w_r * s_rgb[:, 0] + w_g * s_rgb[:, 1] + w_b * s_rgb[:, 2]) * slot_gains32[slot]

    chosen = np.where(level > t_on, carrier, CODE_OFF).astype(np.int16)
    codes[active] = chosen
    return codes


_UNSET = object()


def mask_radial_span(mask: np.ndarray) -> tuple[float, float] | None:
    """Return conservative [r_min, r_max] mm radial bounds of active mask pixels, or None if empty."""
    h_px, w_px = mask.shape
    if h_px == 0 or w_px == 0:
        return None
    cell_x = 2.0 * HALF_MM / w_px
    cell_y = 2.0 * HALF_MM / h_px
    xs = (np.arange(w_px, dtype=np.float64) + 0.5) * cell_x - HALF_MM
    ys = HALF_MM - (np.arange(h_px, dtype=np.float64) + 0.5) * cell_y
    lo = float("inf")
    hi = 0.0
    for y0 in range(0, h_px, 128):
        iy, ix = np.nonzero(mask[y0 : y0 + 128])
        if len(ix):
            radii = np.hypot(xs[ix], ys[y0 + iy])
            lo = min(lo, float(radii.min()))
            hi = max(hi, float(radii.max()))
    if not math.isfinite(lo):
        return None
    half_diag = 0.5 * math.hypot(cell_x, cell_y)
    return (max(0.0, lo - half_diag), hi + half_diag)


def _spiral_coords(
    u: float,
    v: float,
    bit_mm: float,
    lba0: int,
    count: int,
    correction: Callable[[np.ndarray], np.ndarray] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute (x_mm, y_mm, turns) of shape (count, 2048) matching imagedisc._sample."""
    sector_bits, byte_bits = _get_byte_bits()
    lbas = np.arange(lba0, lba0 + count, dtype=np.float64)
    n = lbas[:, None] * sector_bits + byte_bits[None, :]
    s = np.sqrt(u * u + v * n / math.pi)
    r = bit_mm * s
    turns_float = n / (math.pi * (s + u))
    turns = np.floor(turns_float).astype(np.int64)
    th = -(2.0 * math.pi * turns_float)
    if correction is not None:
        th = th + np.radians(correction(r))
    x_mm = r * np.cos(th)
    y_mm = r * np.sin(th)
    del n, s, turns_float, th, r
    return x_mm, y_mm, turns


def mask_hits_lbas(
    mask: np.ndarray,
    u: float,
    v: float,
    bit_mm: float,
    lba0: int,
    count: int,
    correction: Callable[[np.ndarray], np.ndarray] | None = None,
) -> bool:
    """Return True if any byte in LBAs lba0..lba0+count-1 lands on an active mask pixel."""
    if count <= 0:
        return False
    x_mm, y_mm, _ = _spiral_coords(u, v, bit_mm, lba0, count, correction)
    h_px, w_px = mask.shape
    cell_x = 2.0 * HALF_MM / w_px
    cell_y = 2.0 * HALF_MM / h_px
    ix = np.floor((x_mm + HALF_MM) / cell_x).astype(np.int64)
    iy = np.floor((HALF_MM - y_mm) / cell_y).astype(np.int64)
    in_bounds = (ix >= 0) & (ix < w_px) & (iy >= 0) & (iy < h_px)
    if not np.any(in_bounds):
        return False
    return bool(np.any(mask[iy[in_bounds], ix[in_bounds]] > 0))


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
    mask_span: Any = _UNSET,
) -> np.ndarray:
    """Compute scrambled-space target bytes (count, 2048) for DVD sectors lba0..lba0+count-1."""
    if count <= 0:
        return np.empty((0, SECTOR_BYTES), dtype=np.uint8)

    resolved_span = mask_radial_span(mask) if mask_span is _UNSET else mask_span
    if resolved_span is None:
        return (
            np.array(fallback_q, dtype=np.uint8, copy=True)
            if fallback_q is not None
            else np.full((count, SECTOR_BYTES), model.bg_byte, dtype=np.uint8)
        )

    sector_bits, byte_bits = _get_byte_bits()
    n_min = float(lba0) * sector_bits + float(byte_bits[0])
    n_max = float(lba0 + count - 1) * sector_bits + float(byte_bits[-1])
    r_min = bit_mm * math.sqrt(u * u + v * n_min / math.pi)
    r_max = bit_mm * math.sqrt(u * u + v * n_max / math.pi)
    if r_max < resolved_span[0] or r_min > resolved_span[1]:
        return (
            np.array(fallback_q, dtype=np.uint8, copy=True)
            if fallback_q is not None
            else np.full((count, SECTOR_BYTES), model.bg_byte, dtype=np.uint8)
        )

    x_mm, y_mm, turns = _spiral_coords(u, v, bit_mm, lba0, count, correction)
    codes = halftone_carriers(x_mm, y_mm, turns, bands, mask, model, viewing, spatial=spatial)
    del x_mm, y_mm, turns
    return resolve_sectors_batch(codes, model, fallback_q=fallback_q)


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
    m_span = mask_radial_span(mask)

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
                            correction=correction, fallback_q=fb, spatial=spatial, mask_span=m_span,
                        )
                        data[lo - a : hi - a] = q ^ _dvd_scramble_masks(np.arange(lo, hi, dtype=np.int64))
                stream.write(data.tobytes())
                continue

            fb = fallback_provider(a, n) if fallback_provider else None
            q = sector_q_ladder(
                bands, mask, model, viewing, u, v, bit_mm, a, n,
                correction=correction, fallback_q=fb, spatial=spatial, mask_span=m_span,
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
    m_span = mask_radial_span(mask)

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
                correction=correction, fallback_q=fb, spatial=spatial, mask_span=m_span,
            )[0]
            if not np.array_equal(rec, want):
                problems.append(f"LBA {lba_i} differs from band-ladder encoding")
    return problems
