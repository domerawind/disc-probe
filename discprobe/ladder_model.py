"""Position-adaptive band-ladder carrier model and viewing geometry for DVD colour.

Implements the optical and carrier-schedule primitives used by the band-ladder
colour pipeline:
- Logarithmic carrier ladders (30 fixed slots or 89 position-adaptive carriers)
  interleaved across a 67-track cycle to prevent macroscopic banding.
- Logarithmic R/G/B waveband soft partitioning around 490 nm and 580 nm.
- Local tangential diffraction parameter u(x, y) for both phone-rig and
  binocular human-eye viewing poses (including 6 neighborhood stability views).
- Affine CIE XYZ response interpolation and D65 sRGB display mapping.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

DVD_BIT_NM = 133.3
REFERENCE_U = 0.31
BLUE_GREEN_NM = 490.0
GREEN_RED_NM = 580.0
EYE_HEIGHT_MM = 500.0
EYE_HALF_IPD_MM = 32.0
EYE_VIEW_OFFSET_MM = 160.0
DEFAULT_OFF_BYTE = 0x66
DEFAULT_BG_BYTE = 0xA5
D65_WHITE = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)

# Standard D65 CIE XYZ -> linear sRGB matrix
XYZ_TO_SRGB = np.array([
    [3.2404542, -1.5371385, -0.4985314],
    [-0.9692660, 1.8760108, 0.0415560],
    [0.0556434, -0.2040259, 1.0572252],
], dtype=np.float64)


@dataclass(frozen=True)
class LadderModel:
    """Precomputed carrier ladder geometry, spectral XYZ response, and frame bytes."""

    slot_periods_t: np.ndarray      # (S,) float64, descending periods in T (e.g. 30 slots)
    slot_counts: np.ndarray         # (S,) int32, track counts per cycle (sum = 67)
    slot_gains: np.ndarray          # (S,) float64, per-slot optical gain
    carrier_periods_t: np.ndarray   # (C,) float64, descending periods in T (30 or 89)
    u_grid: np.ndarray              # (U,) float64, ascending |u| nodes
    carrier_xyz: np.ndarray         # (C, U, 3) float64, CIE XYZ response per carrier
    off_xyz: np.ndarray             # (U, 3) float64, off-state (0x66) CIE XYZ baseline
    white: np.ndarray               # (3,) float64, reference illuminant white XYZ
    exposure: float                 # scalar normalization divisor
    carrier_bytes: np.ndarray       # (C, 91) uint8, 91-byte sync-frame sequences
    carrier_trim: np.ndarray        # (C, 92) uint8, tail trim counts by run length
    cycle: np.ndarray               # (T,) int32, slot index per track in cycle
    rank: np.ndarray                # (T,) int32, occurrence index of that slot
    half_log: float                 # 0.5 * ln(P_0 / P_1) logarithmic half-step
    off_byte: int = DEFAULT_OFF_BYTE
    bg_byte: int = DEFAULT_BG_BYTE
    signature: str = ""

    @property
    def is_spatial(self) -> bool:
        return len(self.carrier_periods_t) > len(self.slot_periods_t)

    @property
    def cycle_length(self) -> int:
        return int(len(self.cycle))

    @property
    def slot_shares(self) -> np.ndarray:
        return self.slot_counts.astype(np.float64) / float(self.cycle_length)


def build_cycle(counts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Interleave slot occurrences evenly across one cycle to suppress banding.

    Maps occurrence r of slot v to (r + 0.5) / count_v and sorts by that phase.
    """
    counts = np.asarray(counts, dtype=np.int32)
    if counts.ndim != 1 or len(counts) == 0 or np.any(counts <= 0):
        raise ValueError("slot_counts must be a non-empty 1D array of positive integers")
    entries: list[tuple[float, int, int]] = []
    for slot, count in enumerate(counts.tolist()):
        for occ in range(count):
            entries.append(((occ + 0.5) / count, slot, occ))
    entries.sort(key=lambda item: (item[0], item[1]))
    cycle = np.array([e[1] for e in entries], dtype=np.int32)
    rank = np.array([e[2] for e in entries], dtype=np.int32)
    return cycle, rank


def compute_half_log(periods_t: np.ndarray) -> float:
    periods = np.asarray(periods_t, dtype=np.float64)
    if len(periods) < 2:
        return 0.015
    ratios = np.log(periods[:-1] / periods[1:])
    return float(0.5 * np.median(np.abs(ratios)))


def _model_signature(carrier_periods_t: np.ndarray, carrier_bytes: np.ndarray, u_grid: np.ndarray) -> str:
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(carrier_periods_t, dtype=np.float64).tobytes())
    h.update(np.ascontiguousarray(carrier_bytes, dtype=np.uint8).tobytes())
    h.update(np.ascontiguousarray(u_grid, dtype=np.float64).tobytes())
    return h.hexdigest()[:16]


def band_weights(periods_t: np.ndarray, u: np.ndarray | float, half_log: float) -> np.ndarray:
    """Logarithmic R/G/B waveband weights for carrier periods at diffraction parameter u.

    Returns array of shape (*u.shape, len(periods_t), 3) with channels (R, G, B).
    """
    periods = np.asarray(periods_t, dtype=np.float64)
    u_arr = np.abs(np.asarray(u, dtype=np.float64))
    lam = u_arr[..., None] * periods * DVD_BIT_NM
    out = np.zeros((*lam.shape, 3), dtype=np.float64)

    hl = max(float(half_log), 1e-6)
    inv_2hl = 1.0 / (2.0 * hl)
    ln_bg = math.log(BLUE_GREEN_NM)
    ln_gr = math.log(GREEN_RED_NM)

    # Fast masks matching the 470 / 510 / 560 / 600 nm guards
    pure_b = (lam > 0.0) & (lam <= 470.0)
    pure_g = (lam >= 510.0) & (lam <= 560.0)
    pure_r = lam >= 600.0

    out[..., 2] = np.where(pure_b, 1.0, 0.0)
    out[..., 1] = np.where(pure_g, 1.0, 0.0)
    out[..., 0] = np.where(pure_r, 1.0, 0.0)

    # Soft transition around 490 nm (blue <-> green)
    bg_band = (lam > 470.0) & (lam < 510.0)
    if np.any(bg_band):
        t = np.clip((np.log(lam[bg_band]) - (ln_bg - hl)) * inv_2hl, 0.0, 1.0)
        out[..., 1][bg_band] = t
        out[..., 2][bg_band] = 1.0 - t

    # Soft transition around 580 nm (green <-> red)
    gr_band = (lam > 560.0) & (lam < 600.0)
    if np.any(gr_band):
        t = np.clip((np.log(lam[gr_band]) - (ln_gr - hl)) * inv_2hl, 0.0, 1.0)
        out[..., 0][gr_band] = t
        out[..., 1][gr_band] = 1.0 - t

    return out


def spatial_choices(
    u: np.ndarray | float,
    slot_periods_t: np.ndarray,
    carrier_periods_t: np.ndarray,
    half_log: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Map each logical slot to bracketing physical carriers (lo, hi, t) for local |u|.

    Scales target period inversely with |u| so each slot stays locked to its
    reference visible wavelength across the disc:
        P_desired(k, u) = P_slot[k] * (0.31 / max(|u|, 1e-6))
    """
    u_abs = np.maximum(np.abs(np.asarray(u, dtype=np.float64)), 1e-6)
    slots = np.asarray(slot_periods_t, dtype=np.float64)
    carriers = np.asarray(carrier_periods_t, dtype=np.float64)
    n_carriers = len(carriers)

    p_desired = slots * (REFERENCE_U / u_abs[..., None])
    step = max(2.0 * float(half_log), 1e-9)
    # carrier_periods_t is descending (largest period at index 0)
    f = np.log(carriers[0] / np.maximum(p_desired, 1e-9)) / step
    f = np.clip(f, 0.0, float(n_carriers - 1))
    lo = np.floor(f).astype(np.int32)
    hi = np.minimum(lo + 1, n_carriers - 1)
    t = f - lo
    return lo, hi, t


def lookup_xyz(u_grid: np.ndarray, table_xyz: np.ndarray, u: np.ndarray) -> np.ndarray:
    """Linearly interpolate XYZ curves along u_grid.

    u_grid: (U,) ascending
    table_xyz: (..., U, 3)
    u: (N,)
    Returns: (..., N, 3)
    """
    u_abs = np.clip(np.abs(np.asarray(u, dtype=np.float64)), u_grid[0], u_grid[-1])
    hi = np.clip(np.searchsorted(u_grid, u_abs, side="right"), 1, len(u_grid) - 1)
    lo = hi - 1
    denom = np.maximum(u_grid[hi] - u_grid[lo], 1e-12)
    w = (u_abs - u_grid[lo]) / denom
    return table_xyz[..., lo, :] * (1.0 - w[..., None]) + table_xyz[..., hi, :] * w[..., None]


def affine_response(
    model: LadderModel,
    u: np.ndarray,
    *,
    spatial: bool | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute affine CIE XYZ response (b, A) for a 1D array of local |u| values.

    XYZ_pred[i] = b[i] + A[i, :, 0]*s_R + A[i, :, 1]*s_G + A[i, :, 2]*s_B
    where b has shape (N, 3) and A has shape (N, 3, 3) (axis 1 = XYZ, axis 2 = RGB).
    """
    u_arr = np.abs(np.asarray(u, dtype=np.float64))
    use_spatial = model.is_spatial if spatial is None else bool(spatial)
    inv_exp = 1.0 / max(float(model.exposure), 1e-12)

    off = lookup_xyz(model.u_grid, model.off_xyz, u_arr)  # (N, 3)
    b = off * inv_exp

    # Carrier delta XYZ over off-state: (C, N, 3) -> transpose to (N, C, 3)
    c_xyz = lookup_xyz(model.u_grid, model.carrier_xyz, u_arr)  # (C, N, 3)
    delta_xyz = np.swapaxes(c_xyz, 0, 1) - off[:, None, :]      # (N, C, 3)

    shares = model.slot_shares * model.slot_gains               # (S,)
    if use_spatial and model.is_spatial:
        lo, hi, t = spatial_choices(u_arr, model.slot_periods_t, model.carrier_periods_t, model.half_log)
        p_lo = model.carrier_periods_t[lo]                      # (N, S)
        p_hi = model.carrier_periods_t[hi]                      # (N, S)
        w_lo = _band_weights_matrix(p_lo, u_arr, model.half_log)
        w_hi = _band_weights_matrix(p_hi, u_arr, model.half_log)

        n_idx = np.arange(len(u_arr))[:, None]
        d_lo = delta_xyz[n_idx, lo]                             # (N, S, 3)
        d_hi = delta_xyz[n_idx, hi]                             # (N, S, 3)
        sw_lo = shares[None, :] * (1.0 - t)
        sw_hi = shares[None, :] * t
        a = (
            np.einsum("ns,nsx,nsb->nxb", sw_lo, d_lo, w_lo)
            + np.einsum("ns,nsx,nsb->nxb", sw_hi, d_hi, w_hi)
        ) * inv_exp
    else:
        w = band_weights(model.slot_periods_t, u_arr, model.half_log)  # (N, S, 3)
        d = delta_xyz[:, :len(model.slot_periods_t), :]                # (N, S, 3)
        a = np.einsum("s,nsx,nsb->nxb", shares, d, w) * inv_exp

    return b, a


def _band_weights_matrix(periods_ns: np.ndarray, u_n: np.ndarray, half_log: float) -> np.ndarray:
    """Variant of band_weights where periods already has shape (N, S)."""
    lam = u_n[:, None] * periods_ns * DVD_BIT_NM
    out = np.zeros((*lam.shape, 3), dtype=np.float64)
    hl = max(float(half_log), 1e-6)
    inv_2hl = 1.0 / (2.0 * hl)
    ln_bg = math.log(BLUE_GREEN_NM)
    ln_gr = math.log(GREEN_RED_NM)

    out[..., 2] = np.where((lam > 0.0) & (lam <= 470.0), 1.0, 0.0)
    out[..., 1] = np.where((lam >= 510.0) & (lam <= 560.0), 1.0, 0.0)
    out[..., 0] = np.where(lam >= 600.0, 1.0, 0.0)

    bg = (lam > 470.0) & (lam < 510.0)
    if np.any(bg):
        t = np.clip((np.log(lam[bg]) - (ln_bg - hl)) * inv_2hl, 0.0, 1.0)
        out[..., 1][bg] = t
        out[..., 2][bg] = 1.0 - t

    gr = (lam > 560.0) & (lam < 600.0)
    if np.any(gr):
        t = np.clip((np.log(lam[gr]) - (ln_gr - hl)) * inv_2hl, 0.0, 1.0)
        out[..., 0][gr] = t
        out[..., 1][gr] = 1.0 - t

    return out


def _rot_z(vec: np.ndarray, rad: float) -> np.ndarray:
    c, s = math.cos(rad), math.sin(rad)
    x, y, z = vec[0], vec[1], vec[2]
    return np.array([c * x - s * y, s * x + c * y, z], dtype=np.float64)


def _rot_x(vec: np.ndarray, rad: float) -> np.ndarray:
    c, s = math.cos(rad), math.sin(rad)
    x, y, z = vec[0], vec[1], vec[2]
    return np.array([x, c * y - s * z, s * y + c * z], dtype=np.float64)


def _along_track_u(x: np.ndarray, y: np.ndarray, eye: np.ndarray, light: np.ndarray) -> np.ndarray:
    """Compute local tangential diffraction parameter u(x, y) in disc optical frame (y up)."""
    r = np.maximum(np.hypot(x, y), 1e-9)
    tx, ty = -y / r, x / r

    ex, ey, ez = eye[0] - x, eye[1] - y, np.full_like(x, eye[2])
    en = np.maximum(np.sqrt(ex * ex + ey * ey + ez * ez), 1e-9)
    lx, ly, lz = light[0] - x, light[1] - y, np.full_like(x, light[2])
    ln = np.maximum(np.sqrt(lx * lx + ly * ly + lz * lz), 1e-9)

    return np.abs(tx * (ex / en + lx / ln) + ty * (ey / en + ly / ln))


def viewing_poses(viewing: dict[str, Any], center_xy: tuple[float, float] = (0.0, 41.0)) -> list[tuple[np.ndarray, np.ndarray]]:
    """Build [center_pose, *6_stability_poses] as (eye_xyz, light_xyz) pairs in mm (y up).

    Supports:
    - viewing['mode'] == 'rig': uses viewing['camera'] and viewing['flash'] (3-tuples in mm).
    - viewing['mode'] == 'eye': binocular human-eye model with disc_rotation_deg (alpha)
      and observer_azimuth_deg (beta), plus optional height_mm (default 500 mm)
      and offset_mm (default 160 mm, yielding u ~ 0.31 at the reference angle).
    """
    mode = viewing.get("mode", "rig")
    if mode == "rig":
        cam = np.asarray(viewing["camera"], dtype=np.float64)
        flash = np.asarray(viewing["flash"], dtype=np.float64)
        poses = [(cam, flash)]
        for dx in (-12.0, 12.0):
            for tilt_deg in (-0.5, 0.0, 0.5):
                tilt = math.radians(tilt_deg)
                poses.append((_rot_x(cam + np.array([dx, 0.0, 0.0]), tilt), _rot_x(flash, tilt)))
        return poses

    if mode == "eye":
        alpha = math.radians(float(viewing.get("disc_rotation_deg", 0.0)))
        beta = math.radians(float(viewing.get("observer_azimuth_deg", 90.0)))
        height = float(viewing.get("height_mm", EYE_HEIGHT_MM))
        cx, cy = float(center_xy[0]), float(center_xy[1])
        offset = float(viewing.get("offset_mm", EYE_VIEW_OFFSET_MM))
        p_world = _rot_z(np.array([cx, cy, 0.0]), -alpha)
        dir_xy = np.array([math.cos(beta), math.sin(beta), 0.0])
        lat_xy = np.array([-math.sin(beta), math.cos(beta), 0.0])
        eye_world = p_world + dir_xy * offset + np.array([0.0, 0.0, height])
        light_world = p_world + np.array([0.0, 0.0, height])

        center_eye = _rot_z(eye_world, alpha)
        center_light = _rot_z(light_world, alpha)
        poses = [(center_eye, center_light)]
        for side in (-1.0, 1.0):
            e_side = eye_world + lat_xy * (side * EYE_HALF_IPD_MM)
            for tilt_deg in (-0.5, 0.0, 0.5):
                tilt = math.radians(tilt_deg)
                poses.append((_rot_z(_rot_x(e_side, tilt), alpha), _rot_z(_rot_x(light_world, tilt), alpha)))
        return poses

    raise ValueError(f"Unsupported viewing mode: {mode!r}")


def viewing_u_samples(
    x_mm: np.ndarray,
    y_mm: np.ndarray,
    viewing: dict[str, Any],
    *,
    include_neighbors: bool = True,
    center_xy: tuple[float, float] = (0.0, 41.0),
) -> list[np.ndarray]:
    """Evaluate local |u(x, y)| for center view and optionally 6 neighborhood stability views."""
    poses = viewing_poses(viewing, center_xy=center_xy)
    if not include_neighbors:
        poses = poses[:1]
    return [_along_track_u(x_mm, y_mm, eye, light) for eye, light in poses]


def xyz_to_display_srgb(xyz: np.ndarray, white: np.ndarray = D65_WHITE) -> np.ndarray:
    """Convert predicted CIE XYZ to display sRGB in [0, 1] with luminance-preserving gamut clip."""
    xyz_arr = np.asarray(xyz, dtype=np.float64)
    w = np.asarray(white, dtype=np.float64)
    norm = xyz_arr * (D65_WHITE / np.maximum(w, 1e-9))
    rgb = norm @ XYZ_TO_SRGB.T

    lum = np.maximum(norm[..., 1:2], 0.0)
    low = np.minimum(rgb.min(axis=-1, keepdims=True), 0.0)
    denom = lum - low
    t = np.where(low < 0.0, np.divide(lum, denom, out=np.zeros_like(lum), where=denom > 1e-12), 1.0)
    rgb = lum + t * (rgb - lum)

    peak = np.maximum(rgb.max(axis=-1, keepdims=True), 1.0)
    rgb = np.clip(rgb / peak, 0.0, 1.0)

    return np.where(rgb <= 0.0031308, 12.92 * rgb, 1.055 * np.power(np.maximum(rgb, 0.0), 1.0 / 2.4) - 0.055)


def save_npz(model: LadderModel, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        target,
        slot_periods_t=model.slot_periods_t,
        slot_counts=model.slot_counts,
        slot_gains=model.slot_gains,
        carrier_periods_t=model.carrier_periods_t,
        u_grid=model.u_grid,
        carrier_xyz=model.carrier_xyz,
        off_xyz=model.off_xyz,
        white=model.white,
        exposure=np.array(model.exposure, dtype=np.float64),
        carrier_bytes=model.carrier_bytes,
        carrier_trim=model.carrier_trim,
        cycle=model.cycle,
        rank=model.rank,
        half_log=np.array(model.half_log, dtype=np.float64),
        off_byte=np.array(model.off_byte, dtype=np.int32),
        bg_byte=np.array(model.bg_byte, dtype=np.int32),
        signature=np.array(model.signature),
    )
    return target


def load_npz(path: str | Path) -> LadderModel:
    with np.load(path, allow_pickle=False) as z:
        return LadderModel(
            slot_periods_t=z["slot_periods_t"].astype(np.float64),
            slot_counts=z["slot_counts"].astype(np.int32),
            slot_gains=z["slot_gains"].astype(np.float64),
            carrier_periods_t=z["carrier_periods_t"].astype(np.float64),
            u_grid=z["u_grid"].astype(np.float64),
            carrier_xyz=z["carrier_xyz"].astype(np.float64),
            off_xyz=z["off_xyz"].astype(np.float64),
            white=z["white"].astype(np.float64),
            exposure=float(z["exposure"]),
            carrier_bytes=z["carrier_bytes"].astype(np.uint8),
            carrier_trim=z["carrier_trim"].astype(np.uint8),
            cycle=z["cycle"].astype(np.int32),
            rank=z["rank"].astype(np.int32),
            half_log=float(z["half_log"]),
            off_byte=int(z["off_byte"]),
            bg_byte=int(z["bg_byte"]),
            signature=str(z["signature"]),
        )


def load_dcs_json(path: str | Path) -> LadderModel:
    """Import a DiscColorStudio ladder-model.json or spatial-ladder-model.json."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))

    def _get(obj: dict[str, Any], *names: str, default: Any = None) -> Any:
        for n in names:
            if n in obj:
                return obj[n]
        return default

    carriers_raw = _get(raw, "Carriers", "carriers")
    if not carriers_raw:
        raise ValueError("Missing Carriers array in ladder model JSON")
    slots_raw = _get(raw, "Slots", "slots") or carriers_raw

    slot_periods = np.array([float(_get(s, "PeriodT", "periodT", "Period", "period")) for s in slots_raw], dtype=np.float64)
    slot_counts = np.array([int(_get(s, "Count", "count", default=1)) for s in slots_raw], dtype=np.int32)
    slot_gains = np.array([float(_get(s, "Gain", "gain", default=1.0)) for s in slots_raw], dtype=np.float64)

    carrier_periods = np.array([float(_get(c, "PeriodT", "periodT", "Period", "period")) for c in carriers_raw], dtype=np.float64)
    carrier_xyz = np.array([_get(c, "Response", "response", "Xyz", "xyz") for c in carriers_raw], dtype=np.float64)
    off_xyz = np.array(_get(raw, "OffResponse", "offResponse", "OffXyz", "offXyz"), dtype=np.float64)

    u_count = off_xyz.shape[0]
    u_min = float(_get(raw, "UMin", "uMin", default=0.0))
    u_step = float(_get(raw, "UStep", "uStep", default=0.005))
    u_grid = u_min + np.arange(u_count, dtype=np.float64) * u_step

    white = np.array(_get(raw, "White", "white", default=D65_WHITE.tolist()), dtype=np.float64)
    exposure = float(_get(raw, "Exposure", "exposure", default=1.0))

    c_bytes = np.zeros((len(carriers_raw), 91), dtype=np.uint8)
    c_trim = np.zeros((len(carriers_raw), 92), dtype=np.uint8)
    for i, c in enumerate(carriers_raw):
        b = _get(c, "Bytes", "bytes")
        if isinstance(b, str):
            raw_b = bytes.fromhex(b.replace(" ", ""))
            c_bytes[i, :min(91, len(raw_b))] = np.frombuffer(raw_b[:91], dtype=np.uint8)
        elif b is not None:
            arr = np.asarray(b, dtype=np.uint8)
            c_bytes[i, :min(91, len(arr))] = arr[:91]
        tr = _get(c, "Trim", "trim")
        if tr is not None:
            arr = np.asarray(tr, dtype=np.uint8)
            c_trim[i, :min(92, len(arr))] = arr[:92]

    cycle, rank = build_cycle(slot_counts)
    half_log = compute_half_log(carrier_periods)
    sig = _model_signature(carrier_periods, c_bytes, u_grid)
    return LadderModel(
        slot_periods_t=slot_periods,
        slot_counts=slot_counts,
        slot_gains=slot_gains,
        carrier_periods_t=carrier_periods,
        u_grid=u_grid,
        carrier_xyz=carrier_xyz,
        off_xyz=off_xyz,
        white=white,
        exposure=exposure,
        carrier_bytes=c_bytes,
        carrier_trim=c_trim,
        cycle=cycle,
        rank=rank,
        half_log=half_log,
        signature=sig,
    )


def synthetic_model(*, n_slots: int = 30, n_carriers: int = 89) -> LadderModel:
    """Create a physically plausible synthetic spatial-ladder model for tests and prototyping."""
    slot_periods = np.geomspace(20.4, 8.0, n_slots)
    weights = 1.0 + 0.6 * np.abs(np.linspace(-1.0, 1.0, n_slots))
    raw_counts = np.maximum(1, np.rint(weights / weights.sum() * 67).astype(np.int32))
    while int(raw_counts.sum()) > 67:
        raw_counts[int(np.argmax(raw_counts))] -= 1
    while int(raw_counts.sum()) < 67:
        raw_counts[int(np.argmin(raw_counts))] += 1

    half_log = compute_half_log(slot_periods)
    step = 2.0 * half_log
    extra_lo = (n_carriers - n_slots) // 2
    p0 = slot_periods[0] * math.exp(extra_lo * step)
    carrier_periods = p0 * np.exp(-np.arange(n_carriers, dtype=np.float64) * step)

    u_grid = np.linspace(0.05, 0.95, 181)
    lam = u_grid[None, :] * carrier_periods[:, None] * DVD_BIT_NM
    x = 1.056 * np.exp(-0.5 * ((lam - 599.8) / 37.9) ** 2) + 0.362 * np.exp(-0.5 * ((lam - 442.0) / 16.0) ** 2)
    y = 0.821 * np.exp(-0.5 * ((lam - 568.8) / 46.9) ** 2) + 0.286 * np.exp(-0.5 * ((lam - 530.9) / 31.1) ** 2)
    z = 1.217 * np.exp(-0.5 * ((lam - 437.0) / 11.8) ** 2) + 0.681 * np.exp(-0.5 * ((lam - 459.0) / 26.0) ** 2)
    off_xyz = np.broadcast_to(np.array([0.04, 0.04, 0.045]), (len(u_grid), 3)).copy()
    carrier_xyz = off_xyz[None, :, :] + np.stack([x, y, z], axis=-1) * 0.9

    safe_pool = np.array([b for b in range(256) if b != 0x92], dtype=np.uint8)
    rng = np.random.default_rng(2026)
    carrier_bytes = safe_pool[rng.integers(0, len(safe_pool), size=(n_carriers, 91))]
    carrier_trim = np.zeros((n_carriers, 92), dtype=np.uint8)

    cycle, rank = build_cycle(raw_counts)
    return LadderModel(
        slot_periods_t=slot_periods,
        slot_counts=raw_counts,
        slot_gains=np.ones(n_slots, dtype=np.float64),
        carrier_periods_t=carrier_periods,
        u_grid=u_grid,
        carrier_xyz=carrier_xyz,
        off_xyz=off_xyz,
        white=D65_WHITE.copy(),
        exposure=1.0,
        carrier_bytes=carrier_bytes,
        carrier_trim=carrier_trim,
        cycle=cycle,
        rank=rank,
        half_log=half_log,
        signature=_model_signature(carrier_periods, carrier_bytes, u_grid),
    )
