"""Boundary, parity, multiprocessing, disc_id, and discfiles tests for spatial-ladder ISO writing."""
from __future__ import annotations

import datetime
import hashlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from discprobe import discfiles, discid, imagedisc, iso9660
from discprobe import ladder_model as M
from discprobe import ladder_solver as S
from discprobe import ladder_writer as W
from discprobe.iso_read import read_tree


U_NOM = 24.0 / 0.0001333
V_NOM = 0.00074 / 0.0001333
BIT_NM = 133.3
VIEWING_RIG = {"mode": "rig", "camera": [0.0, 28.45, 220.0], "flash": [0.0, 76.35, 220.0]}


def _edge_case_model() -> M.LadderModel:
    base = M.synthetic_model(n_slots=30, n_carriers=89)
    trim = base.carrier_trim.copy()
    # Exercise non-trivial tail trims, including trim == body_len and trim > body_len
    trim[0, 10] = 3
    trim[1, 5] = 5
    trim[2, 7] = 10
    trim[5, 20] = 4
    trim[12, 91] = 7
    return M.LadderModel(**{**base.__dict__, "carrier_trim": trim})


def test_resolve_sectors_batch_matches_scalar_oracle_fuzz_and_edges():
    model = _edge_case_model()
    n_carriers = len(model.carrier_bytes)
    rng = np.random.default_rng(20261204)

    edge_rows: list[np.ndarray] = [
        np.full(W.SECTOR_BYTES, W.CODE_PASSTHROUGH, dtype=np.int16),
        np.full(W.SECTOR_BYTES, W.CODE_OFF, dtype=np.int16),
        np.full(W.SECTOR_BYTES, W.CODE_BG, dtype=np.int16),
        np.full(W.SECTOR_BYTES, -99, dtype=np.int16),
        np.full(W.SECTOR_BYTES, n_carriers, dtype=np.int16),
        np.full(W.SECTOR_BYTES, n_carriers + 50, dtype=np.int16),
        np.full(W.SECTOR_BYTES, 0, dtype=np.int16),
        np.full(W.SECTOR_BYTES, 12, dtype=np.int16),
    ]

    # Specific slice-0 and transition-length edge cases (1, 2, 3, 5, 7 bytes)
    row_edges = np.full(W.SECTOR_BYTES, W.CODE_PASSTHROUGH, dtype=np.int16)
    row_edges[0:1] = 1
    row_edges[1:3] = 2
    row_edges[3:6] = 3
    row_edges[79:81] = 1
    row_edges[81:86] = 1
    row_edges[86:93] = 2
    row_edges[160:162] = 5
    row_edges[162:182] = 5
    row_edges[182:185] = W.CODE_OFF
    row_edges[185:190] = W.CODE_BG
    row_edges[190:195] = -5
    row_edges[195:200] = n_carriers + 1
    edge_rows.append(row_edges)

    # Random mixed + uniform sectors (220 sectors total -> >200)
    pool = np.array(
        [W.CODE_PASSTHROUGH, W.CODE_OFF, W.CODE_BG, -4, n_carriers, 0, 1, 2, 5, 12, 40, n_carriers - 1],
        dtype=np.int16,
    )
    random_rows: list[np.ndarray] = []
    for i in range(211):
        row = np.empty(W.SECTOR_BYTES, dtype=np.int16)
        pos = 0
        while pos < W.SECTOR_BYTES:
            run_len = int(rng.choice([1, 2, 3, 5, 7, 10, 20, 45, 91]))
            code = int(rng.choice(pool))
            end = min(W.SECTOR_BYTES, pos + run_len)
            row[pos:end] = code
            pos = end
        # Force some slices to stay uniform so uniform+mixed dispatch in same batch is exercised
        if i % 3 == 0:
            s0, s1 = W.DVD_SYNC_SLICES[i % len(W.DVD_SYNC_SLICES)]
            row[s0:s1] = int(rng.choice(pool))
        random_rows.append(row)

    codes = np.vstack(edge_rows + random_rows)
    fallback_q = rng.integers(0, 256, size=codes.shape, dtype=np.uint8)

    # Empty batch check
    empty_out = W.resolve_sectors_batch(np.empty((0, W.SECTOR_BYTES), dtype=np.int16), model)
    assert empty_out.shape == (0, W.SECTOR_BYTES)

    # With fallback
    batch_fb = W.resolve_sectors_batch(codes, model, fallback_q=fallback_q)
    for idx in range(len(codes)):
        oracle = W.resolve_sector(codes[idx], model, fallback=fallback_q[idx])
        np.testing.assert_array_equal(batch_fb[idx], oracle, err_msg=f"Mismatch with fallback at row {idx}")

    # Without fallback
    batch_no_fb = W.resolve_sectors_batch(codes, model, fallback_q=None)
    for idx in range(len(codes)):
        oracle = W.resolve_sector(codes[idx], model, fallback=None)
        np.testing.assert_array_equal(batch_no_fb[idx], oracle, err_msg=f"Mismatch without fallback at row {idx}")


def test_spiral_y_alignment_matches_imagedisc_sample():
    size = 512
    x_grid, y_grid = imagedisc._grid_coords(size)
    # Place a top-half-only feature around (x=0, y=+40 mm)
    feature = (x_grid >= -2.5) & (x_grid <= 2.5) & (y_grid >= 38.0) & (y_grid <= 42.0)

    design = feature.copy()
    mask = feature.astype(np.uint8)
    bands = np.full((size, size, 3), 1.0, dtype=np.float32)

    model = M.synthetic_model()
    bit_mm = BIT_NM * 1e-6
    center_lba = imagedisc.sectors_to_radius(U_NOM, V_NOM, BIT_NM, 40.0)
    lba0 = max(0, center_lba - 16)
    count = 32

    corr = imagedisc.Correction([0.0, 1.5], 24.0, 58.0)
    sampled = imagedisc._sample(design, U_NOM, V_NOM, bit_mm, lba0, count, correction=corr, media="dvd")
    design_hit_lbas = np.flatnonzero(np.any(sampled, axis=1))
    assert len(design_hit_lbas) > 0

    fallback = np.full((count, W.SECTOR_BYTES), 0x3C, dtype=np.uint8)
    q_ladder = W.sector_q_ladder(
        bands,
        mask,
        model,
        VIEWING_RIG,
        U_NOM,
        V_NOM,
        bit_mm,
        lba0,
        count,
        correction=corr,
        fallback_q=fallback,
    )
    ladder_hit_mask = q_ladder != fallback
    ladder_hit_lbas = np.flatnonzero(np.any(ladder_hit_mask, axis=1))

    # Every LBA where imagedisc._sample hits the top-half feature must also hit in sector_q_ladder
    assert set(design_hit_lbas.tolist()).issubset(set(ladder_hit_lbas.tolist()))

    # Verify byte coordinates match imagedisc._sample (y > 0 for all hit points, never y < 0)
    x_mm, y_mm, _ = W._spiral_coords(U_NOM, V_NOM, bit_mm, lba0, count, correction=corr)
    assert np.all(y_mm[ladder_hit_mask] > 37.5)
    assert np.all(np.abs(x_mm[ladder_hit_mask]) < 3.0)

    # A bottom-half-only mask around (x=0, y=-40 mm) must NOT hit those same bytes
    bottom_mask = ((x_grid >= -2.5) & (x_grid <= 2.5) & (y_grid >= -42.0) & (y_grid <= -38.0)).astype(np.uint8)
    q_bottom = W.sector_q_ladder(
        bands,
        bottom_mask,
        model,
        VIEWING_RIG,
        U_NOM,
        V_NOM,
        bit_mm,
        lba0,
        count,
        correction=corr,
        fallback_q=fallback,
    )
    bottom_hits = q_bottom != fallback
    assert not np.any(ladder_hit_mask & bottom_hits)


def test_multiprocessing_and_mmap_offload_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    model = M.synthetic_model()
    rgba = np.zeros((128, 128, 4), dtype=np.uint8)
    rgba[..., 0] = 200
    rgba[..., 1] = 110
    rgba[..., 2] = 60
    rgba[..., 3] = 255
    bands, mask = S.solve_field(rgba, model, VIEWING_RIG, annulus_mm=(24.0, 24.5), stability=0.2, tile_rows=32)

    design = np.zeros((256, 256), dtype=bool)
    total_sectors = 512

    monkeypatch.setattr(imagedisc, "PARALLEL_MIN_SECTORS", 256)
    fixed_now = datetime.datetime(2026, 12, 4, 12, 0, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr(
        iso9660,
        "datetime",
        SimpleNamespace(datetime=SimpleNamespace(now=lambda tz=None: fixed_now), timezone=datetime.timezone),
    )

    iso_1 = tmp_path / "w1.iso"
    monkeypatch.setenv("DISCPROBE_WORKERS", "1")
    imagedisc.write_iso(
        str(iso_1),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total_sectors,
        lead_lba=160,
        ladder_field={"bands": bands, "mask": mask, "viewing": VIEWING_RIG},
        ladder_model=model,
        log=lambda _: None,
    )

    # Multi-worker with default SHARED_DESIGN_BYTES
    iso_2 = tmp_path / "w2.iso"
    monkeypatch.setenv("DISCPROBE_WORKERS", "2")
    imagedisc.write_iso(
        str(iso_2),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total_sectors,
        lead_lba=160,
        ladder_field={"bands": bands, "mask": mask, "viewing": VIEWING_RIG},
        ladder_model=model,
        log=lambda _: None,
    )

    h1 = hashlib.sha256(iso_1.read_bytes()).hexdigest()
    h2 = hashlib.sha256(iso_2.read_bytes()).hexdigest()
    assert h1 == h2

    # Multi-worker with mmap offload forced via tiny SHARED_DESIGN_BYTES
    iso_mmap = tmp_path / "w2_mmap.iso"
    monkeypatch.setattr(imagedisc, "SHARED_DESIGN_BYTES", 1024)
    model_path = tmp_path / "model.npz"
    M.save_npz(model, model_path)
    monkeypatch.setenv("DISCPROBE_LADDER_MODEL", str(model_path))

    imagedisc.write_iso(
        str(iso_mmap),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total_sectors,
        lead_lba=160,
        ladder_field={"bands": bands, "mask": mask, "viewing": VIEWING_RIG},
        ladder_model=None,
        log=lambda _: None,
    )

    assert hashlib.sha256(iso_mmap.read_bytes()).hexdigest() == h1
    assert not (tmp_path / "w2_mmap.iso.ladder_bands.npy").exists()
    assert not (tmp_path / "w2_mmap.iso.ladder_mask.npy").exists()
    assert not (tmp_path / "w2_mmap.iso.design.npy").exists()

    assert imagedisc.verify_iso(
        str(iso_mmap),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total_sectors,
        lead_lba=160,
        samples=64,
        ladder_field={"bands": bands, "mask": mask, "viewing": VIEWING_RIG},
        ladder_model=model,
    ) == []


def test_disc_id_overlap_and_margin_compatibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    model = M.synthetic_model()
    total = discid.MIN_SECTORS
    design = np.zeros((256, 256), dtype=bool)
    x_grid, y_grid = imagedisc._grid_coords(256)
    r_grid = np.hypot(x_grid, y_grid)

    # (a) Inner overlap with ladder mask in LBAs 0..31 raises ValueError even when design is blank
    overlap_mask = (r_grid >= 23.8) & (r_grid <= 25.0)
    overlap_bands = np.full((256, 256, 3), 0.5, dtype=np.float32)
    with pytest.raises(ValueError, match="Disc identity overlaps"):
        imagedisc.write_iso(
            str(tmp_path / "overlap.iso"),
            design,
            U_NOM,
            V_NOM,
            BIT_NM,
            total,
            disc_id=True,
            ladder_field={"bands": overlap_bands, "mask": overlap_mask, "viewing": VIEWING_RIG},
            ladder_model=model,
            log=lambda _: None,
        )

    # (b) Inner margin (r >= 24.5 mm) succeeds, disc_id is readable, and verify_iso passes
    margin_mask = (r_grid >= 24.5) & (r_grid <= 26.0)
    margin_bands = np.full((256, 256, 3), 0.5, dtype=np.float32)
    iso_ok = tmp_path / "ok_id.iso"
    monkeypatch.setenv("DISCPROBE_WORKERS", "1")
    imagedisc.write_iso(
        str(iso_ok),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total,
        disc_id=True,
        disc_id_code="TEST-LADDER-1",
        ladder_field={"bands": margin_bands, "mask": margin_mask, "viewing": VIEWING_RIG},
        ladder_model=model,
        log=lambda _: None,
    )
    rec = discid.read_image(iso_ok)
    assert rec is not None
    assert rec["body"]["code"] == "TEST-LADDER-1"
    assert imagedisc.verify_iso(
        str(iso_ok),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total,
        samples=64,
        ladder_field={"bands": margin_bands, "mask": margin_mask, "viewing": VIEWING_RIG},
        ladder_model=model,
    ) == []


@pytest.mark.parametrize("use_disc_id", [False, True])
def test_file_layout_discfiles_compatibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_disc_id: bool):
    model = M.synthetic_model()
    total = discid.MIN_SECTORS if use_disc_id else 2048
    src_dir = tmp_path / "files"
    (src_dir / "sub").mkdir(parents=True)
    (src_dir / "hello.txt").write_text("spatial ladder disc files", encoding="utf-8")
    (src_dir / "sub" / "blob.bin").write_bytes(bytes(range(256)) * 20)

    layout = discfiles.plan(src_dir, "inner", total, identity=use_disc_id)
    assert layout.picture_lba

    design = np.zeros((256, 256), dtype=bool)
    x_grid, y_grid = imagedisc._grid_coords(256)
    r_grid = np.hypot(x_grid, y_grid)
    mask = (r_grid >= 24.0) & (r_grid <= 58.0)
    bands = np.full((256, 256, 3), 0.5, dtype=np.float32)
    lf = {"bands": bands, "mask": mask, "viewing": VIEWING_RIG}

    monkeypatch.setenv("DISCPROBE_WORKERS", "1")
    iso_ladder = tmp_path / f"ladder_files_{use_disc_id}.iso"
    iso_plain = tmp_path / f"plain_files_{use_disc_id}.iso"

    imagedisc.write_iso(
        str(iso_ladder),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total,
        disc_id=use_disc_id,
        file_layout=layout,
        ladder_field=lf,
        ladder_model=model,
        log=lambda _: None,
    )
    imagedisc.write_iso(
        str(iso_plain),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total,
        disc_id=use_disc_id,
        file_layout=layout,
        log=lambda _: None,
    )

    assert imagedisc.verify_iso(
        str(iso_ladder),
        design,
        U_NOM,
        V_NOM,
        BIT_NM,
        total,
        samples=64,
        file_layout=layout,
        ladder_field=lf,
        ladder_model=model,
    ) == []

    tree = read_tree(str(iso_ladder), hashes=True)
    assert tree["hello.txt"]["sha256"] == discid.file_sha256(src_dir / "hello.txt")
    assert tree["sub/blob.bin"]["sha256"] == discid.file_sha256(src_dir / "sub" / "blob.bin")
    if use_disc_id:
        assert discid.read_image(iso_ladder) is not None

    # Picture LBA region differs from plain ISO
    pic_start, pic_end = layout.picture_lba[0]
    probe_lba = pic_start + min(16, (pic_end - pic_start) // 2)
    with iso_ladder.open("rb") as f_lad, iso_plain.open("rb") as f_pln:
        f_lad.seek(probe_lba * W.SECTOR_BYTES)
        f_pln.seek(probe_lba * W.SECTOR_BYTES)
        assert f_lad.read(W.SECTOR_BYTES) != f_pln.read(W.SECTOR_BYTES)
