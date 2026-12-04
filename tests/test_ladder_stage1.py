"""Stage 1 tests for band-ladder optical model, position-adaptive choices, and Lab QP solver."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import numpy as np

from discprobe import ladder_model as M
from discprobe import ladder_solver as S
from tools import build_ladder_model as B


def test_build_cycle_preserves_counts_and_spreads_occurrences():
    counts = np.array([1, 2, 3, 4, 2, 1], dtype=np.int32)
    cycle, rank = M.build_cycle(counts)
    assert len(cycle) == int(counts.sum())
    assert len(rank) == len(cycle)
    for slot, expected in enumerate(counts.tolist()):
        positions = np.flatnonzero(cycle == slot)
        assert len(positions) == expected
        assert rank[positions].tolist() == list(range(expected))
        if expected == 2:
            assert abs(int(positions[1] - positions[0]) - len(cycle) / 2) <= 2


def test_band_weights_partition_unity_and_transition_at_490_580():
    periods = np.geomspace(20.4, 8.0, 30)
    hl = M.compute_half_log(periods)
    w = M.band_weights(periods, np.array([0.31]), hl)[0]
    assert w.shape == (30, 3)
    assert np.all(w >= 0.0) and np.all(w <= 1.0)
    np.testing.assert_allclose(w.sum(axis=-1), 1.0, atol=1e-12)
    assert w[0, 0] == 1.0 and w[-1, 2] == 1.0
    lam = 0.31 * periods * M.DVD_BIT_NM
    green_idx = int(np.argmin(np.abs(lam - 535.0)))
    assert w[green_idx, 1] == 1.0


def test_spatial_choices_tracks_reference_wavelength_across_u():
    model = M.synthetic_model()
    u_vals = np.array([0.18, 0.31, 0.55])
    lo, hi, t = M.spatial_choices(u_vals, model.slot_periods_t, model.carrier_periods_t, model.half_log)
    assert lo.shape == hi.shape == t.shape == (3, 30)
    assert np.all((lo >= 0) & (hi < len(model.carrier_periods_t)))
    assert np.all((t >= 0.0) & (t <= 1.0))
    eff_log_p = (1.0 - t) * np.log(model.carrier_periods_t[lo]) + t * np.log(model.carrier_periods_t[hi])
    eff_lam = np.exp(eff_log_p) * u_vals[:, None] * M.DVD_BIT_NM
    ref_lam = model.slot_periods_t[None, :] * M.REFERENCE_U * M.DVD_BIT_NM
    interior = (lo > 0) & (hi < len(model.carrier_periods_t) - 1)
    assert np.any(interior)
    np.testing.assert_allclose(eff_lam[interior], np.broadcast_to(ref_lam, eff_lam.shape)[interior], rtol=1e-3)


def test_box_qp_satisfies_kkt_optimality():
    rng = np.random.default_rng(7)
    n = 200
    m = rng.normal(size=(n, 3, 3))
    h = np.einsum("nki,nkj->nij", m, m) + np.eye(3)[None, :, :] * 0.05
    rhs = rng.normal(scale=2.0, size=(n, 3))
    s = S.solve_box_qp(h, rhs, max_iter=80, tol=1e-10)
    assert np.all((s >= 0.0) & (s <= 1.0))
    grad = np.einsum("nij,nj->ni", h, s) - rhs
    interior = (s > 1e-7) & (s < 1.0 - 1e-7)
    at_zero = s <= 1e-7
    at_one = s >= 1.0 - 1e-7
    assert np.max(np.abs(grad[interior])) < 1e-6
    assert np.min(grad[at_zero]) > -1e-6
    assert np.max(grad[at_one]) < 1e-6


def test_fit_bands_separates_rgb_primaries_and_suppresses_black():
    model = M.synthetic_model()
    viewing = {"mode": "eye", "disc_rotation_deg": 0.0, "observer_azimuth_deg": 0.0}
    x = np.array([0.0, 0.0, 0.0, 0.0])
    y = np.array([40.0, 40.0, 40.0, 40.0])
    u_views = M.viewing_u_samples(x, y, viewing, include_neighbors=True)
    rgb = np.array([
        [0, 0, 0],
        [240, 20, 20],
        [20, 230, 20],
        [20, 30, 240],
    ], dtype=np.uint8)
    s = S.fit_bands(rgb, u_views, model, stability=0.5, spatial=True)
    assert s.shape == (4, 3)
    np.testing.assert_allclose(s[0], [0.0, 0.0, 0.0], atol=1e-12)
    assert int(np.argmax(s[1])) == 0
    assert int(np.argmax(s[2])) == 1
    assert int(np.argmax(s[3])) == 2


def test_solve_field_preview_and_roundtrip_io(tmp_path: Path):
    model = M.synthetic_model()
    model_path = M.save_npz(model, tmp_path / "spatial_ladder.npz")
    reloaded = M.load_npz(model_path)
    assert reloaded.signature == model.signature
    np.testing.assert_array_equal(reloaded.cycle, model.cycle)
    np.testing.assert_allclose(reloaded.carrier_xyz, model.carrier_xyz)

    rgba = np.zeros((64, 64, 4), dtype=np.uint8)
    rgba[..., 0] = 220
    rgba[..., 1] = 80
    rgba[..., 2] = 40
    rgba[..., 3] = 255
    viewing = {"mode": "rig", "camera": [0.0, 28.45, 220.0], "flash": [0.0, 76.35, 220.0]}
    bands, mask = S.solve_field(rgba, reloaded, viewing, stability=0.4, tile_rows=16)
    assert mask.sum() > 0
    assert np.all(bands[mask == 0] == 0.0)

    preview = S.preview_field(bands, mask, reloaded, viewing)
    assert preview.shape == (64, 64, 3) and preview.dtype == np.uint8
    assert preview[mask > 0].mean() > 10.0

    field_path = S.save_field(tmp_path / "design.ladder.npz", bands, mask, {"viewing": viewing})
    b2, m2, meta = S.load_field(field_path)
    np.testing.assert_array_equal(m2, mask)
    np.testing.assert_allclose(b2, bands, atol=2e-5)
    assert meta["viewing"] == viewing


def _sample_dcs_json(*, bytes_list: tuple[str, str, str] = ("A5", "B9", "66")) -> dict:
    """Build a minimal 3-carrier DiscColorStudio ladder-model JSON payload."""
    return {
        "UMin": 0.1,
        "UStep": 0.1,
        "Exposure": 1.0,
        "White": [0.95047, 1.0, 1.08883],
        "OffResponse": [[0.04, 0.04, 0.04], [0.04, 0.04, 0.04], [0.04, 0.04, 0.04]],
        "Slots": [
            {"PeriodT": 18.0, "Count": 2, "Gain": 1.0},
            {"PeriodT": 12.0, "Count": 3, "Gain": 1.0},
        ],
        "Carriers": [
            {"PeriodT": 18.0, "Response": [[0.5, 0.2, 0.05]] * 3, "Bytes": bytes_list[0] * 91, "Trim": [0] * 92},
            {"PeriodT": 15.0, "Response": [[0.2, 0.6, 0.1]] * 3, "Bytes": bytes_list[1] * 91, "Trim": [0] * 92},
            {"PeriodT": 12.0, "Response": [[0.05, 0.2, 0.7]] * 3, "Bytes": bytes_list[2] * 91, "Trim": [0] * 92},
        ],
    }


def test_load_dcs_json_and_audit(tmp_path: Path):
    src = tmp_path / "spatial-ladder-model.json"
    src.write_text(json.dumps(_sample_dcs_json()), encoding="utf-8")
    loaded = M.load_dcs_json(src)
    assert loaded.is_spatial
    assert loaded.cycle_length == 5
    assert loaded.carrier_bytes.shape == (3, 91)
    assert int(loaded.carrier_bytes[0, 0]) == 0xA5

    report = B.audit_carriers(loaded)
    assert report["carriers"] == 3
    assert report["efmplus_checked"] is True
    assert report["carriers_with_0x92"] == []
    assert report["failed_dsv"] == []


def test_audit_carriers_flags_0x92():
    model = M.synthetic_model(n_slots=4, n_carriers=6)
    bad_bytes = model.carrier_bytes.copy()
    bad_bytes[2, 17] = 0x92
    flagged = replace(model, carrier_bytes=bad_bytes)

    report = B.audit_carriers(flagged)
    assert report["efmplus_checked"] is True
    assert 2 in report["carriers_with_0x92"]
    failed = [entry for entry in report["failed_dsv"] if entry["carrier"] == 2]
    assert len(failed) == 1
    assert failed[0]["has_0x92"] is True


def test_build_ladder_model_main_dcs_json_and_audit_report(tmp_path: Path):
    src = tmp_path / "colour_model.json"
    out_npz = tmp_path / "ladder_model.npz"
    audit_path = tmp_path / "audit.json"
    src.write_text(json.dumps(_sample_dcs_json()), encoding="utf-8")

    rc = B.main([
        "--dcs-json",
        str(src),
        "--out",
        str(out_npz),
        "--audit-report",
        str(audit_path),
        "--strict",
    ])
    assert rc == 0
    assert out_npz.exists()
    assert audit_path.exists()

    reloaded = M.load_npz(out_npz)
    assert reloaded.signature == M.load_dcs_json(src).signature

    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["efmplus_checked"] is True
    assert audit["carriers"] == 3
    assert audit["carriers_with_0x92"] == []
    assert audit["failed_dsv"] == []

    bad_src = tmp_path / "bad_model.json"
    bad_src.write_text(json.dumps(_sample_dcs_json(bytes_list=("A5", "92", "66"))), encoding="utf-8")
    rc_bad = B.main([
        "--from-dcs",
        str(bad_src),
        "--out",
        str(tmp_path / "bad.npz"),
        "--audit-report",
        str(tmp_path / "bad_audit.json"),
        "--strict",
    ])
    assert rc_bad == 1
