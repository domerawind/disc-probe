"""Stage 3 end-to-end tests for editor_ops, editor_preview, imagedisc, and ladder_cli.

Runnable directly without pytest:
    PYTHONPATH=stage1 python3 stage1/tests/test_ladder_stage3.py
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import types
from pathlib import Path

import numpy as np
from PIL import Image


def _install_dp_sibling_stubs_if_missing() -> None:
    """Install lightweight stubs for DP-only sibling modules when running outside a full checkout."""
    def _ensure(name: str, builder):
        try:
            __import__(name)
        except ModuleNotFoundError:
            mod = types.ModuleType(name)
            builder(mod)
            sys.modules[name] = mod

    def _build_dvd(m):
        m.SECTOR_BYTES = 2048
        m.DATA_START_PSN = 0x30000
        rng = np.random.default_rng(42)
        m.MASKS = rng.integers(0, 256, size=(16, 2048), dtype=np.uint8)

    def _build_iso9660(m):
        m.calls = []
        def add(path, total_sectors, volume_id, identity=None):
            m.calls.append((path, total_sectors, volume_id, identity))
        m.add = add

    def _build_qos(m):
        m.keep_full_speed = lambda: None

    def _build_calib(m):
        m.GROUP_BYTES = 16
        m.SECTOR_BITS = 38688
        m.SECTOR_BITS_BD = 49152
        def sector_bits(media="dvd", step=16):
            bits = m.SECTOR_BITS_BD if media == "bd" else m.SECTOR_BITS
            n_groups = 2048 // step
            return bits, np.arange(n_groups, dtype=np.float64) * (bits / n_groups)
        m.sector_bits = sector_bits

    def _build_discid(m):
        m.requested = lambda disc_id, code: bool(disc_id or code)
        m.sectors_for = lambda total: []
        m.read_image = lambda path: None

    def _build_editor_pattern(m):
        m.validate = lambda p: p
        m.render = lambda p, g: np.zeros((g["height"], g["width"]), dtype=np.uint8)

    def _build_editor_tone(m):
        m.tone = lambda t=None: {"dither": "bayer", "strength": 1.0}
        m.table = lambda t: np.arange(256, dtype=np.uint8)
        m.luminance = lambda r, g, b: ((r * 77 + g * 150 + b * 29) >> 8).astype(np.uint8)
        m.matrix_dark = lambda dither, strength, j, cols, grey: grey < 128

    def _build_simulate(m):
        m.CAMERA = (0.0, 41.0, 330.0)
        m.FLASH = (-43.66, 21.21, 330.0)
        def along_track(x, y, camera, flash):
            return np.full(np.broadcast(x, y).shape, 0.25, dtype=np.float64)
        m.along_track = along_track

    def _build_simulate_a3(m):
        m.tables = lambda: {"source_key": "stub-a3", "fitted": False, "specs": {}, "delta": [0.0, 1.0]}
        def render(design, size, **kwargs):
            arr = np.full((size, size, 3), 20, dtype=np.uint8)
            return Image.fromarray(arr, mode="RGB")
        m.render = render
        m.burn_colours = lambda mats, table=None: {}

    def _build_texlib(m):
        m.library = lambda: None

    _ensure("discprobe.dvd", _build_dvd)
    _ensure("discprobe.iso9660", _build_iso9660)
    _ensure("discprobe.qos", _build_qos)
    _ensure("discprobe.calib", _build_calib)
    _ensure("discprobe.discid", _build_discid)
    _ensure("discprobe.editor_pattern", _build_editor_pattern)
    _ensure("discprobe.editor_tone", _build_editor_tone)
    _ensure("discprobe.simulate", _build_simulate)
    _ensure("discprobe.simulate_a3", _build_simulate_a3)
    _ensure("discprobe.texlib", _build_texlib)


_install_dp_sibling_stubs_if_missing()

from discprobe import editor_ops, editor_preview, imagedisc, ladder_cli, ladder_model, ladder_solver  # noqa: E402


def _make_rgba_layer(w: int = 32, h: int = 32, rgb=(220, 60, 40), alpha=255) -> dict:
    arr = np.zeros((h, w, 4), dtype=np.uint8)
    arr[..., 0] = rgb[0]
    arr[..., 1] = rgb[1]
    arr[..., 2] = rgb[2]
    arr[..., 3] = alpha
    return {
        "id": 1,
        "kind": "image",
        "visible": True,
        "x": 0.0,
        "y": 0.0,
        "width": 120.0,
        "height": 120.0,
        "rot": 0.0,
        "opacity": 1.0,
        "w": w,
        "h": h,
        "raster": {
            "width": w,
            "height": h,
            "rgba": base64.b64encode(arr.tobytes()).decode("ascii"),
        },
    }


def _make_ladder_doc(field_size: int = 120, viewing="eye", include_upper_shape: bool = False) -> dict:
    layers = [_make_rgba_layer()]
    if include_upper_shape:
        layers.append({
            "id": 2,
            "kind": "shape",
            "visible": True,
            "x": 0.0,
            "y": 40.0,
            "width": 20.0,
            "height": 20.0,
            "rot": 0.0,
            "opacity": 1.0,
            "shape": {"type": "rectangle"},
        })
    assignments = [
        {
            "id": "a1",
            "layer": 1,
            "colour": {
                "method": "spatial-ladder",
                "viewing": viewing,
                "stability": 0.5,
                "field_size": field_size,
            },
        }
    ]
    if include_upper_shape:
        assignments.append({"id": "a2", "layer": 2, "material": "dark"})
    return {
        "version": 2,
        "media": "dvd",
        "cell": 0.02,
        "annulus_mm": [24, 58],
        "layers": layers,
        "assignments": assignments,
    }


def test_validate_and_compose_ladder():
    model = ladder_model.synthetic_model()
    doc = _make_ladder_doc(field_size=96, viewing="eye", include_upper_shape=True)
    d = editor_ops.validate(editor_ops.migrate(doc))
    assert editor_ops.has_ladder(d)

    # Non-ladder design grid should contain the upper shape (slot 1), NOT the ladder layer
    g = editor_ops.grid(96)
    design = editor_ops.compose(doc, g=g)
    assert design.shape == (96, 96)
    assert np.any(design == 1), "upper non-ladder shape must still rasterize to design.npy"

    # Ladder field should solve the annulus and be punched out where the upper shape sits
    lf = editor_ops.compose_ladder(doc, g=g, ladder_model=model)
    assert lf is not None
    assert lf["bands"].shape == (96, 96, 3)
    assert lf["mask"].shape == (96, 96)
    assert lf["mask"].any()
    # Where upper shape covers design==1, ladder mask must be False
    assert not np.any(lf["mask"] & (design == 1)), "upper non-ladder layer must occlude ladder mask"

    # Reject invalid ladder params
    bad = _make_ladder_doc(field_size=10)
    try:
        editor_ops.validate(editor_ops.migrate(bad))
        raise AssertionError("expected ValueError for field_size=10")
    except ValueError:
        pass

    bad_method = _make_ladder_doc()
    bad_method["assignments"][0]["colour"]["method"] = "bogus"
    try:
        editor_ops.validate(editor_ops.migrate(bad_method))
        raise AssertionError("expected ValueError for unknown colour method")
    except ValueError:
        pass
    print("PASS test_validate_and_compose_ladder")


def test_compose_file_writes_ladder_npz_and_manifest():
    model = ladder_model.synthetic_model()
    doc = _make_ladder_doc(field_size=80, viewing={"mode": "rig", "camera": [0, 41, 330], "flash": [-43.66, 21.21, 330]})
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        work_path = td_path / "work.json"
        design_path = td_path / "design.npy"
        work_path.write_text(json.dumps(doc), encoding="utf-8")

        # Keep cell=0.02? 6000x6000 is 36MB, fast enough in memmap (<0.3s)
        editor_ops.compose_file(work_path, design_path, ladder_model=model)
        assert design_path.exists()
        ladder_path = design_path.with_suffix(".ladder.npz")
        assert ladder_path.exists()
        manifest = json.loads(design_path.with_suffix(".textures.json").read_text(encoding="utf-8"))
        assert manifest["ladder_file"] == "design.ladder.npz"

        bands, mask, meta = ladder_solver.load_field(ladder_path)
        assert bands.shape == (80, 80, 3)
        assert mask.shape == (80, 80)
        assert meta["viewing"]["mode"] == "rig"
    print("PASS test_compose_file_writes_ladder_npz_and_manifest")


def test_editor_preview_ladder_renderer():
    model = ladder_model.synthetic_model()
    doc = _make_ladder_doc(field_size=96, viewing="eye")
    renderer = editor_preview.Renderer(ladder_model=model)

    png1, meta1 = renderer.render({"document": doc, "size": 240, "quality": "draft", "view": "lamp", "exposure": 0.5})
    assert meta1["cache_hit"] is False
    assert png1[:8] == b"\x89PNG\r\n\x1a\n"
    import io
    im = Image.open(io.BytesIO(png1))
    assert im.size == (240, 240)
    arr = np.asarray(im)
    # Stub simulate_a3 fills 20; ladder overlay must visibly paint non-20 pixels
    assert np.any(arr != 20), "ladder preview must composite over base disc image"

    # Second identical call hits cache
    png2, meta2 = renderer.render({"document": doc, "size": 240, "quality": "draft", "view": "lamp", "exposure": 0.5})
    assert meta2["cache_hit"] is True
    assert png1 == png2

    # Rotated pose renders cleanly without crashing
    png3, meta3 = renderer.render({
        "document": doc, "size": 240, "quality": "draft", "view": "lamp", "pose": {"rotate": 45},
    })
    assert meta3["cache_hit"] is False
    assert png3[:8] == b"\x89PNG\r\n\x1a\n"
    print("PASS test_editor_preview_ladder_renderer")


def test_imagedisc_write_and_verify_iso_with_ladder():
    model = ladder_model.synthetic_model()
    doc = _make_ladder_doc(field_size=96, viewing="eye")
    lf = editor_ops.compose_ladder(doc, g=editor_ops.grid(96), ladder_model=model)
    assert lf is not None

    design = np.zeros((600, 600), dtype=np.uint8)
    u, v, bit_nm = 260000.0, 5.55, 133.33
    total_sectors = 256
    os.environ["DISCPROBE_WORKERS"] = "1"

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        iso_plain = str(td_path / "plain.iso")
        iso_ladder = str(td_path / "ladder.iso")
        field_npz = td_path / "field.ladder.npz"
        ladder_solver.save_field(field_npz, lf["bands"], lf["mask"], lf["meta"])

        # 1. Plain ISO (ladder_field=None) remains untouched and has no spatial_ladder spec key
        spec_plain = imagedisc.write_iso(
            iso_plain, design, u, v, bit_nm, total_sectors,
            textures=["B9", "A5"], lead_lba=16, log=lambda *a, **k: None,
        )
        plain_meta = json.loads(Path(spec_plain).read_text(encoding="utf-8"))
        assert "spatial_ladder" not in plain_meta
        assert imagedisc.verify_iso(
            iso_plain, design, u, v, bit_nm, total_sectors,
            samples=40, textures=["B9", "A5"], lead_lba=16,
        ) == []

        # 2. Ladder ISO from .ladder.npz path verifies 100% byte-for-byte
        spec_ladder = imagedisc.write_iso(
            iso_ladder, design, u, v, bit_nm, total_sectors,
            textures=["B9", "A5"], lead_lba=16, log=lambda *a, **k: None,
            ladder_field=field_npz, ladder_model=model,
        )
        ladder_meta = json.loads(Path(spec_ladder).read_text(encoding="utf-8"))
        assert "spatial_ladder" in ladder_meta
        assert ladder_meta["spatial_ladder"]["field_shape"] == [96, 96]

        probs = imagedisc.verify_iso(
            iso_ladder, design, u, v, bit_nm, total_sectors,
            samples=60, textures=["B9", "A5"], lead_lba=16,
            ladder_field=field_npz, ladder_model=model,
        )
        assert probs == [], f"verify_iso reported problems: {probs[:5]}"

        # Verify ladder ISO actually differs from plain ISO (sectors inside annulus carry ladder carriers)
        assert Path(iso_plain).read_bytes() != Path(iso_ladder).read_bytes()

        # Verify BD media raises ValueError for ladder_field
        try:
            imagedisc.write_iso(
                str(td_path / "bd.iso"), design, u, v, bit_nm, total_sectors,
                textures=["B9", "A5"], media="bd", log=lambda *a, **k: None,
                ladder_field=lf, ladder_model=model,
            )
            raise AssertionError("expected ValueError for media='bd' with ladder_field")
        except ValueError:
            pass

        # A field solved with one model must not be burned with another: the colours would be wrong
        other = ladder_model.synthetic_model(n_slots=12, n_carriers=89)
        assert other.signature != model.signature
        try:
            imagedisc.write_iso(
                str(td_path / "wrong.iso"), design, u, v, bit_nm, total_sectors,
                textures=["B9", "A5"], log=lambda *a, **k: None,
                ladder_field=field_npz, ladder_model=other,
            )
            raise AssertionError("expected ValueError when the model does not match the field")
        except ValueError as exc:
            assert "solved with model" in str(exc), exc
    print("PASS test_imagedisc_write_and_verify_iso_with_ladder")


def test_ladder_cli_end_to_end():
    model = ladder_model.synthetic_model()
    os.environ["DISCPROBE_WORKERS"] = "1"
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        model_path = td_path / "model.npz"
        ladder_model.save_npz(model, model_path)

        # 1. picture subcommand -> solves PNG directly into ISO + verifies
        pic_path = td_path / "pic.png"
        arr = np.zeros((64, 64, 4), dtype=np.uint8)
        arr[..., 0] = 60
        arr[..., 1] = 190
        arr[..., 2] = 230
        arr[..., 3] = 255
        Image.fromarray(arr, mode="RGBA").save(pic_path)
        pic_iso = td_path / "pic.iso"
        rc = ladder_cli.main([
            "picture", str(pic_path), str(pic_iso),
            "--ladder-model", str(model_path),
            "--u", "260000", "--v", "5.55",
            "--total-sectors", "128",
            "--field-size", "64",
            "--verify", "--verify-samples", "30",
        ])
        assert rc == 0
        assert pic_iso.exists()
        assert pic_iso.with_suffix(".ladder.npz").exists()

        # 2. preview subcommand (--fast-ladder and full Renderer)
        work_path = td_path / "work.json"
        work_path.write_text(json.dumps(_make_ladder_doc(field_size=64)), encoding="utf-8")
        prev_fast = td_path / "prev_fast.png"
        rc = ladder_cli.main([
            "preview", str(work_path), str(prev_fast),
            "--ladder-model", str(model_path),
            "--size", "200", "--fast-ladder",
        ])
        assert rc == 0 and prev_fast.exists()

        prev_full = td_path / "prev_full.png"
        rc = ladder_cli.main([
            "preview", str(work_path), str(prev_full),
            "--ladder-model", str(model_path),
            "--size", "200", "--quality", "draft",
        ])
        assert rc == 0 and prev_full.exists()
    print("PASS test_ladder_cli_end_to_end")


def _make_asymmetric_ladder_doc(viewing, *, include_shape: bool = True) -> dict:
    layers = [_make_rgba_layer(w=48, h=48, rgb=(230, 175, 55), alpha=255)]
    if include_shape:
        layers.append({
            "id": 2,
            "kind": "shape",
            "visible": True,
            "x": 35.0,
            "y": 25.0,
            "width": 16.0,
            "height": 16.0,
            "rot": 0.0,
            "opacity": 1.0,
            "shape": {"type": "rectangle"},
        })
    assignments = [
        {
            "id": "a1",
            "layer": 1,
            "colour": {
                "method": "spatial-ladder",
                "viewing": viewing,
                "stability": 0.5,
                "field_size": 120,
            },
        }
    ]
    if include_shape:
        assignments.append({"id": "a2", "layer": 2, "material": "dark"})
    return {
        "version": 2,
        "media": "dvd",
        "cell": 0.02,
        "annulus_mm": [24, 58],
        "layers": layers,
        "assignments": assignments,
    }


def _patch_center_px(x0_mm: float, y0_mm: float, rot_deg: float, size: int) -> tuple[int, int]:
    import math
    rad = math.radians(rot_deg)
    rx = x0_mm * math.cos(rad) - y0_mm * math.sin(rad)
    ry = x0_mm * math.sin(rad) + y0_mm * math.cos(rad)
    col = int(round((rx + 60.0) / 120.0 * size))
    row = int(round((60.0 - ry) / 120.0 * size))
    return row, col


def test_editor_preview_rotation_and_coordinate_alignment():
    import io
    from discprobe import simulate_a3

    model = ladder_model.synthetic_model()
    size = 240
    rig_viewing = {"mode": "rig", "camera": [0.0, 41.0, 330.0], "flash": [-43.66, 21.21, 330.0]}
    real_sim = getattr(simulate_a3, "__file__", None) is not None

    for mode_label, viewing in (("eye", "eye"), ("rig", rig_viewing)):
        doc = _make_asymmetric_ladder_doc(viewing, include_shape=True)
        design = editor_ops.compose(doc)
        renderer = editor_preview.Renderer(ladder_model=model)

        for rot in (0, 90, 180, 270):
            pose = {"rotate": rot}
            png, _ = renderer.render({"document": doc, "size": size, "quality": "draft", "view": "lamp", "pose": pose})
            ren_arr = np.asarray(Image.open(io.BytesIO(png)))

            # editor_ops canvas y=+25 (down) maps to optical y=-25 at rotate=0
            r_hit, c_hit = _patch_center_px(35.0, -25.0, rot, size)
            if real_sim:
                sim_img = simulate_a3.render(
                    design, size, materials=editor_ops.validate(editor_ops.migrate(doc))["materials"],
                    fine=False, annulus_mm=[24, 58], rotate=rot,
                )
                sim_arr = np.asarray(sim_img)
                np.testing.assert_allclose(
                    ren_arr[r_hit - 3 : r_hit + 4, c_hit - 3 : c_hit + 4],
                    sim_arr[r_hit - 3 : r_hit + 4, c_hit - 3 : c_hit + 4],
                    atol=1,
                    err_msg=f"{mode_label} rotate={rot}: cutout/shape misaligned with simulate_a3",
                )
                for other_rot in (90, 180, 270):
                    r_o, c_o = _patch_center_px(35.0, -25.0, rot + other_rot, size)
                    diff = np.abs(
                        ren_arr[r_o - 3 : r_o + 4, c_o - 3 : c_o + 4].astype(int)
                        - sim_arr[r_o - 3 : r_o + 4, c_o - 3 : c_o + 4].astype(int)
                    )
                    assert diff.max() > 10, f"{mode_label} rotate={rot}: expected ladder overlay in non-cutout quadrant"
            else:
                assert np.all(ren_arr[r_hit - 3 : r_hit + 4, c_hit - 3 : c_hit + 4] == 20)

    # Verify 'rig' mode lighting shifts under rotation rather than rotating rigidly with the disc
    sym_doc = _make_asymmetric_ladder_doc(rig_viewing, include_shape=False)
    sym_renderer = editor_preview.Renderer(ladder_model=model)
    png0, _ = sym_renderer.render({"document": sym_doc, "size": size, "quality": "draft", "view": "lamp", "pose": {"rotate": 0}})
    png90, _ = sym_renderer.render({"document": sym_doc, "size": size, "quality": "draft", "view": "lamp", "pose": {"rotate": 90}})
    arr0 = np.asarray(Image.open(io.BytesIO(png0)))
    arr90 = np.asarray(Image.open(io.BytesIO(png90)))
    rigid_diff = float(np.mean(np.abs(arr90.astype(np.float64) - np.rot90(arr0, k=1).astype(np.float64))))
    assert rigid_diff > 2.0, f"rig lighting appears to rotate rigidly with disc (mean diff={rigid_diff:.3f})"

    # Verify cache keys never collide across explicit eye/rig pose overrides
    _, m_eye = sym_renderer.render({
        "document": sym_doc, "size": size, "quality": "draft", "view": "lamp", "pose": {"mode": "eye", "rotate": 0},
    })
    _, m_rig = sym_renderer.render({
        "document": sym_doc, "size": size, "quality": "draft", "view": "lamp", "pose": {"mode": "rig", "rotate": 0},
    })
    _, m_cam = sym_renderer.render({
        "document": sym_doc, "size": size, "quality": "draft", "view": "lamp",
        "pose": {"camera": [0.0, 70.0, 330.0], "flash": [-43.66, 89.79, 330.0], "rotate": 0},
    })
    assert not m_eye["cache_hit"] and not m_rig["cache_hit"] and not m_cam["cache_hit"]

    # Verify ladder_cli --fast-ladder eye-mode rotation matches base_rot - rotate
    lf = editor_ops.compose_ladder(_make_asymmetric_ladder_doc("eye", include_shape=False), g=editor_ops.grid(120), ladder_model=model)
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        mpath = td_path / "model.npz"
        wpath = td_path / "work.json"
        opath = td_path / "fast90.png"
        ladder_model.save_npz(model, mpath)
        wpath.write_text(json.dumps(_make_asymmetric_ladder_doc("eye", include_shape=False)), encoding="utf-8")
        assert ladder_cli.main([
            "preview", str(wpath), str(opath), "--ladder-model", str(mpath), "--size", "120", "--rotate", "90", "--fast-ladder",
        ]) == 0
        got = np.asarray(Image.open(opath))
        exp_view = dict(lf["viewing"], disc_rotation_deg=(float(lf["viewing"]["disc_rotation_deg"]) - 90.0) % 360.0)
        exp = ladder_solver.preview_field(lf["bands"], lf["mask"], model, exp_view, spatial=lf.get("spatial"))
        np.testing.assert_array_equal(got, exp)
    print("PASS test_editor_preview_rotation_and_coordinate_alignment")


if __name__ == "__main__":
    test_validate_and_compose_ladder()
    test_compose_file_writes_ladder_npz_and_manifest()
    test_editor_preview_ladder_renderer()
    test_imagedisc_write_and_verify_iso_with_ladder()
    test_ladder_cli_end_to_end()
    test_editor_preview_rotation_and_coordinate_alignment()
    print("ALL STAGE 3 TESTS PASSED (6/6)")
