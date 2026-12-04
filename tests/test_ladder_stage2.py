"""Stage 2 tests for spiral-native band-ladder writer and DVD sync-frame assembly."""
from __future__ import annotations

from pathlib import Path
import time

import numpy as np

from discprobe import ladder_model as M
from discprobe import ladder_solver as S
from discprobe import ladder_writer as W


def test_dvd_sync_slices_partition_sector_cleanly():
    slices = W.DVD_SYNC_SLICES
    assert slices[0][0] == 0
    assert slices[-1][1] == W.SECTOR_BYTES
    covered = 0
    for i, (a, b) in enumerate(slices):
        assert 0 < b - a <= 91
        if i > 0:
            assert a == slices[i - 1][1]
        covered += b - a
    assert covered == W.SECTOR_BYTES
    assert slices[0] == (0, 79)
    assert slices[1] == (79, 160)
    assert slices[2] == (160, 251)


def test_resolve_sector_guards_transitions_trims_tails_and_preserves_passthrough():
    model = M.synthetic_model(n_slots=30, n_carriers=89)
    trim = model.carrier_trim.copy()
    trim[5, 20] = 3
    model = M.LadderModel(**{**model.__dict__, "carrier_trim": trim})

    fallback = np.full(W.SECTOR_BYTES, 0x3C, dtype=np.uint8)
    codes = np.full(W.SECTOR_BYTES, W.CODE_PASSTHROUGH, dtype=np.int16)

    codes[160:190] = 2
    codes[190:212] = 5
    codes[212:230] = W.CODE_OFF

    out = W.resolve_sector(codes, model, fallback=fallback)
    assert np.all(out[:160] == 0x3C)
    np.testing.assert_array_equal(out[160:190], model.carrier_bytes[2, :30])
    assert np.all(out[190:192] == model.bg_byte)
    np.testing.assert_array_equal(out[192:209], model.carrier_bytes[5, :17])
    assert np.all(out[209:212] == model.bg_byte)
    assert np.all(out[212:230] == model.off_byte)
    assert np.all(out[230:251] == 0x3C)


def test_resolve_sector_applies_post_header_guard_at_slice_zero():
    model = M.synthetic_model(n_slots=30, n_carriers=89)
    codes = np.full(W.SECTOR_BYTES, 3, dtype=np.int16)
    out = W.resolve_sector(codes, model)
    assert np.all(out[0:2] == model.bg_byte)
    np.testing.assert_array_equal(out[2:79], model.carrier_bytes[3, :77])
    np.testing.assert_array_equal(out[79:160], model.carrier_bytes[3, :81])


def test_r2_halftone_matches_target_duty_cycle_across_67_tracks():
    model = M.synthetic_model()
    viewing = {"mode": "rig", "camera": [0.0, 28.45, 220.0], "flash": [0.0, 76.35, 220.0]}
    bands = np.full((64, 64, 3), 0.5, dtype=np.float32)
    mask = np.ones((64, 64), dtype=np.uint8)
    turns = np.arange(670, dtype=np.int64)[:, None]
    x = np.full((670, 1), 40.0, dtype=np.float64)
    y = np.full((670, 1), 0.0, dtype=np.float64)
    codes = W.halftone_carriers(x, y, turns, bands, mask, model, viewing, spatial=True)[:, 0]
    on_ratio = float(np.mean(codes >= 0))
    assert 0.45 <= on_ratio <= 0.55


def test_write_and_verify_ladder_iso_with_picture_lba_and_fallback(tmp_path: Path):
    model = M.synthetic_model()
    viewing = {"mode": "rig", "camera": [0.0, 28.45, 220.0], "flash": [0.0, 76.35, 220.0]}
    rgba = np.zeros((64, 64, 4), dtype=np.uint8)
    rgba[..., 0] = 210
    rgba[..., 1] = 90
    rgba[..., 2] = 40
    rgba[..., 3] = 255
    bands, mask = S.solve_field(rgba, model, viewing, annulus_mm=(24.0, 58.0), stability=0.4, tile_rows=16)

    iso_path = tmp_path / "ladder.iso"
    picture_lba = [(64, 192)]
    fallback_fn = lambda a, n: np.full((n, W.SECTOR_BYTES), 0xB9, dtype=np.uint8)

    t0 = time.perf_counter()
    W.write_ladder_iso(
        iso_path,
        bands,
        mask,
        model,
        viewing,
        u=180045.0,
        v=5.5514,
        bit_nm=133.3,
        total_sectors=192,
        picture_lba=picture_lba,
        fallback_provider=fallback_fn,
    )
    elapsed = time.perf_counter() - t0
    assert iso_path.stat().st_size == 192 * W.SECTOR_BYTES

    with iso_path.open("rb") as f:
        assert f.read(64 * W.SECTOR_BYTES) == bytes(64 * W.SECTOR_BYTES)

    problems = W.verify_ladder_iso(
        iso_path,
        bands,
        mask,
        model,
        viewing,
        u=180045.0,
        v=5.5514,
        bit_nm=133.3,
        total_sectors=192,
        samples=32,
        picture_lba=picture_lba,
        fallback_provider=fallback_fn,
    )
    assert problems == []
    print(f"  128-sector ladder write elapsed: {elapsed:.3f}s")
