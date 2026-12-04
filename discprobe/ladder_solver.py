"""Vectorized perceptual CIE Lab QP solver for the band-ladder control field.

Solves continuous R/G/B waveband shares s = (s_R, s_G, s_B) in [0, 1]^3 directly
from sRGB/linear pixels without 256-colour pre-quantization:
- Off-state-aware nonlinear tone mapping (Y^0.85, gain cap 8x).
- Local CIE Lab Jacobian perceptual weighting (L* 0.65x, a*, b*).
- Multi-view stability normal equations (center view + 6 neighborhood views).
- Box-constrained [0, 1]^3 Gauss-Seidel coordinate descent with Cramer init.
- Smoothstep shadow toe to suppress dark-region noise.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from .ladder_model import (
    D65_WHITE,
    LadderModel,
    affine_response,
    viewing_u_samples,
    xyz_to_display_srgb,
)

# Standard D65 linear sRGB -> CIE XYZ matrix
SRGB_TO_XYZ = np.array([
    [0.4124564, 0.3575761, 0.1804375],
    [0.2126729, 0.7151522, 0.0721750],
    [0.0193339, 0.1191920, 0.9503041],
], dtype=np.float64)

LAB_EPSILON = 216.0 / 24389.0
LAB_KAPPA = 24389.0 / 27.0
LAB_DERIV_FLOOR = 1.0 / (3.0 * (LAB_EPSILON ** (2.0 / 3.0)))  # 7.787037...
TONE_WHITE_SCALE = 0.9
TONE_GAMMA = 0.85
MAX_TONE_GAIN = 8.0
LUMA_WEIGHT = 116.0 * 0.65
A_WEIGHT = 500.0
B_WEIGHT = 200.0
TOE_LOW = 0.003
TOE_HIGH = 0.035


def srgb_to_linear(srgb: np.ndarray) -> np.ndarray:
    c = np.clip(np.asarray(srgb, dtype=np.float64), 0.0, 1.0)
    return np.where(c <= 0.04045, c / 12.92, np.power((c + 0.055) / 1.055, 2.4))


def linear_rgb_to_xyz(linear_rgb: np.ndarray) -> np.ndarray:
    return np.asarray(linear_rgb, dtype=np.float64) @ SRGB_TO_XYZ.T


def _lab_f_prime(t: np.ndarray) -> np.ndarray:
    t_pos = np.maximum(t, 0.0)
    return np.where(t_pos > LAB_EPSILON, (1.0 / 3.0) * np.power(np.maximum(t_pos, LAB_EPSILON), -2.0 / 3.0), LAB_DERIV_FLOOR)


def lab_jacobian(xyz_goal: np.ndarray, white: np.ndarray = D65_WHITE) -> np.ndarray:
    """Compute local perceptual Lab Jacobian J (N, 3, 3) mapping dXYZ -> (w_L dL*, w_a da*, w_b db*)."""
    w = np.maximum(np.asarray(white, dtype=np.float64), 1e-9)
    t = xyz_goal / w
    fp = _lab_f_prime(t) / w  # (N, 3): df/dX, df/dY, df/dZ

    n = len(xyz_goal)
    j = np.zeros((n, 3, 3), dtype=np.float64)
    j[:, 0, 1] = LUMA_WEIGHT * fp[:, 1]
    j[:, 1, 0] = A_WEIGHT * fp[:, 0]
    j[:, 1, 1] = -A_WEIGHT * fp[:, 1]
    j[:, 2, 1] = B_WEIGHT * fp[:, 1]
    j[:, 2, 2] = -B_WEIGHT * fp[:, 2]
    return j


def _cramer_3x3(h: np.ndarray, rhs: np.ndarray) -> np.ndarray:
    """Solve 3x3 linear systems h @ s = rhs vectorized over axis 0; fallback to 0.5 on singular."""
    a, b, c = h[:, 0, 0], h[:, 0, 1], h[:, 0, 2]
    d, e, f = h[:, 1, 0], h[:, 1, 1], h[:, 1, 2]
    g, i, k = h[:, 2, 0], h[:, 2, 1], h[:, 2, 2]

    det = a * (e * k - f * i) - b * (d * k - f * g) + c * (d * i - e * g)
    r0, r1, r2 = rhs[:, 0], rhs[:, 1], rhs[:, 2]

    d0 = r0 * (e * k - f * i) - b * (r1 * k - f * r2) + c * (r1 * i - e * r2)
    d1 = a * (r1 * k - f * r2) - r0 * (d * k - f * g) + c * (d * r2 - r1 * g)
    d2 = a * (e * r2 - r1 * i) - b * (d * r2 - r1 * g) + r0 * (d * i - e * g)

    ok = np.abs(det) > 1e-12
    safe_det = np.where(ok, det, 1.0)
    s = np.stack([d0 / safe_det, d1 / safe_det, d2 / safe_det], axis=-1)
    return np.where(ok[:, None], s, 0.5)


def solve_box_qp(
    h: np.ndarray,
    rhs: np.ndarray,
    s_init: np.ndarray | None = None,
    *,
    max_iter: int = 60,
    tol: float = 2e-8,
) -> np.ndarray:
    """Vectorized Gauss-Seidel coordinate descent for min_{s in [0,1]^3} 0.5 s^T H s - rhs^T s."""
    s = np.clip(_cramer_3x3(h, rhs) if s_init is None else s_init.copy(), 0.0, 1.0)
    h00, h01, h02 = h[:, 0, 0], h[:, 0, 1], h[:, 0, 2]
    h11, h12 = h[:, 1, 1], h[:, 1, 2]
    h22 = h[:, 2, 2]
    r0, r1, r2 = rhs[:, 0], rhs[:, 1], rhs[:, 2]

    ok0 = h00 > 1e-12
    ok1 = h11 > 1e-12
    ok2 = h22 > 1e-12
    inv0 = np.where(ok0, 1.0 / np.where(ok0, h00, 1.0), 0.0)
    inv1 = np.where(ok1, 1.0 / np.where(ok1, h11, 1.0), 0.0)
    inv2 = np.where(ok2, 1.0 / np.where(ok2, h22, 1.0), 0.0)

    s0, s1, s2 = s[:, 0].copy(), s[:, 1].copy(), s[:, 2].copy()
    for _ in range(max_iter):
        n0 = np.where(ok0, np.clip((r0 - h01 * s1 - h02 * s2) * inv0, 0.0, 1.0), s0)
        n1 = np.where(ok1, np.clip((r1 - h01 * n0 - h12 * s2) * inv1, 0.0, 1.0), s1)
        n2 = np.where(ok2, np.clip((r2 - h02 * n0 - h12 * n1) * inv2, 0.0, 1.0), s2)
        diff = max(
            float(np.max(np.abs(n0 - s0))) if len(s0) else 0.0,
            float(np.max(np.abs(n1 - s1))) if len(s1) else 0.0,
            float(np.max(np.abs(n2 - s2))) if len(s2) else 0.0,
        )
        s0, s1, s2 = n0, n1, n2
        if diff < tol:
            break
    return np.stack([s0, s1, s2], axis=-1)


def fit_bands(
    srgb: np.ndarray,
    u_views: list[np.ndarray],
    model: LadderModel,
    *,
    stability: float = 0.5,
    spatial: bool | None = None,
    max_iter: int = 60,
) -> np.ndarray:
    """Solve optimal (s_R, s_G, s_B) in [0, 1]^3 for N sRGB pixels across viewing samples.

    srgb: (N, 3) float in [0, 1] or uint8 in [0, 255].
    u_views: list of 1 or 7 1D arrays of shape (N,) giving |u| per view (index 0 = center).
    """
    rgb = np.asarray(srgb, dtype=np.float64)
    if srgb.dtype == np.uint8:
        rgb = rgb / 255.0
    if len(rgb) == 0:
        return np.zeros((0, 3), dtype=np.float64)

    linear = srgb_to_linear(rgb)
    xyz_src = linear_rgb_to_xyz(linear) * (model.white / D65_WHITE) * TONE_WHITE_SCALE

    b0, a0 = affine_response(model, u_views[0], spatial=spatial)

    b_y = np.clip(b0[:, 1], 0.0, TONE_WHITE_SCALE)
    src_y = np.maximum(xyz_src[:, 1], 0.0)
    tone_y = b_y + np.maximum(TONE_WHITE_SCALE - b_y, 0.0) * np.power(np.clip(src_y / TONE_WHITE_SCALE, 0.0, 1.0), TONE_GAMMA)
    gain = np.where(src_y > 1e-7, np.minimum(tone_y / np.maximum(src_y, 1e-7), MAX_TONE_GAIN), 1.0)
    xyz_goal = xyz_src * gain[:, None]

    jac = lab_jacobian(xyz_goal, model.white)

    ja0 = np.einsum("npe,neb->npb", jac, a0)
    jr0 = np.einsum("npe,ne->np", jac, xyz_goal - b0)
    h_center = np.einsum("npi,npj->nij", ja0, ja0)
    rhs_center = np.einsum("npi,np->ni", ja0, jr0)
    s_init = np.clip(_cramer_3x3(h_center, rhs_center), 0.0, 1.0)

    h = h_center
    rhs = rhs_center

    neighbors = u_views[1:]
    stab = max(0.0, float(stability))
    if neighbors and stab > 0.0:
        w_view = (0.25 * stab) / len(neighbors)
        for u_v in neighbors:
            bv, av = affine_response(model, u_v, spatial=spatial)
            jav = np.einsum("npe,neb->npb", jac, av)
            jrv = np.einsum("npe,ne->np", jac, xyz_goal - bv)
            h = h + w_view * np.einsum("npi,npj->nij", jav, jav)
            rhs = rhs + w_view * np.einsum("npi,np->ni", jav, jrv)

    h[:, 0, 0] += 1e-9
    h[:, 1, 1] += 1e-9
    h[:, 2, 2] += 1e-9

    s = solve_box_qp(h, rhs, s_init=s_init, max_iter=max_iter)

    peak = linear.max(axis=-1)
    u_toe = np.clip((peak - TOE_LOW) / (TOE_HIGH - TOE_LOW), 0.0, 1.0)
    toe = u_toe * u_toe * (3.0 - 2.0 * u_toe)
    return s * toe[:, None]


def solve_field(
    rgba: np.ndarray,
    model: LadderModel,
    viewing: dict[str, Any],
    *,
    annulus_mm: tuple[float, float] = (24.0, 58.0),
    stability: float = 0.5,
    spatial: bool | None = None,
    tile_rows: int = 64,
    alpha_threshold: int = 128,
) -> tuple[np.ndarray, np.ndarray]:
    """Solve a full-disc 2D (H, W, 3) band-control field from a disc-centered RGBA image.

    Returns (bands_f32, mask_u8) where bands_f32 is in [0, 1] and mask_u8 is 1 inside
    the active writable annulus and opaque pixels, 0 elsewhere.
    """
    h_px, w_px = rgba.shape[:2]
    bands = np.zeros((h_px, w_px, 3), dtype=np.float32)
    mask = np.zeros((h_px, w_px), dtype=np.uint8)

    xs = (np.arange(w_px, dtype=np.float64) + 0.5) * (120.0 / w_px) - 60.0
    ys = 60.0 - (np.arange(h_px, dtype=np.float64) + 0.5) * (120.0 / h_px)
    r_in, r_out = float(annulus_mm[0]), float(annulus_mm[1])
    include_neighbors = stability > 0.0

    for y0 in range(0, h_px, tile_rows):
        y1 = min(h_px, y0 + tile_rows)
        gx, gy = np.meshgrid(xs, ys[y0:y1])
        r = np.hypot(gx, gy)
        tile_rgba = rgba[y0:y1]
        active = (r >= r_in) & (r <= r_out) & (tile_rgba[..., 3] >= alpha_threshold)
        if not np.any(active):
            continue
        ax, ay = gx[active], gy[active]
        u_views = viewing_u_samples(ax, ay, viewing, include_neighbors=include_neighbors)
        solved = fit_bands(
            tile_rgba[active, :3],
            u_views,
            model,
            stability=stability,
            spatial=spatial,
        )
        bands[y0:y1][active] = solved.astype(np.float32)
        mask[y0:y1][active] = 1

    return bands, mask


def preview_field(
    bands: np.ndarray,
    mask: np.ndarray,
    model: LadderModel,
    viewing: dict[str, Any],
    *,
    spatial: bool | None = None,
    tile_rows: int = 64,
) -> np.ndarray:
    """Render an instant physical sRGB preview (H, W, 3) uint8 from a solved band field."""
    h_px, w_px = bands.shape[:2]
    out = np.zeros((h_px, w_px, 3), dtype=np.uint8)
    xs = (np.arange(w_px, dtype=np.float64) + 0.5) * (120.0 / w_px) - 60.0
    ys = 60.0 - (np.arange(h_px, dtype=np.float64) + 0.5) * (120.0 / h_px)

    for y0 in range(0, h_px, tile_rows):
        y1 = min(h_px, y0 + tile_rows)
        active = mask[y0:y1] > 0
        if not np.any(active):
            continue
        gx, gy = np.meshgrid(xs, ys[y0:y1])
        u_center = viewing_u_samples(gx[active], gy[active], viewing, include_neighbors=False)[0]
        b, a = affine_response(model, u_center, spatial=spatial)
        s = bands[y0:y1][active].astype(np.float64)
        xyz = b + np.einsum("nxb,nb->nx", a, s)
        srgb = xyz_to_display_srgb(xyz, model.white)
        out[y0:y1][active] = np.rint(np.clip(srgb, 0.0, 1.0) * 255.0).astype(np.uint8)
    return out


def save_field(
    path: str | Path,
    bands: np.ndarray,
    mask: np.ndarray,
    meta: dict[str, Any],
) -> Path:
    """Save a solved band field as compact uint16 NPZ (~17 MB at 2400x2400)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    bands_u16 = np.rint(np.clip(bands, 0.0, 1.0) * 65535.0).astype(np.uint16)
    np.savez_compressed(
        target,
        bands=bands_u16,
        mask=np.asarray(mask, dtype=np.uint8),
        meta_json=np.array(json.dumps(meta, ensure_ascii=False)),
    )
    return target


def load_field(path: str | Path) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Load a saved band field, returning (bands_f32, mask_u8, meta)."""
    with np.load(path, allow_pickle=False) as z:
        bands = z["bands"].astype(np.float32) / 65535.0
        mask = z["mask"].astype(np.uint8)
        meta = json.loads(str(z["meta_json"]))
    return bands, mask, meta
