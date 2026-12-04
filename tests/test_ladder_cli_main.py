"""CLI integration tests for spatial-ladder colour wired into ``python -m discprobe``."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

from discprobe import ladder_model


ROOT = Path(__file__).resolve().parents[1]


def _make_work_doc(field_size: int = 96) -> dict:
    rgba = np.zeros((32, 32, 4), dtype=np.uint8)
    rgba[..., 0] = 210
    rgba[..., 1] = 140
    rgba[..., 2] = 60
    rgba[..., 3] = 255
    return {
        "version": 2,
        "media": "dvd",
        "cell": 0.02,
        "annulus_mm": [24, 58],
        "layers": [
            {
                "id": 1,
                "kind": "image",
                "visible": True,
                "x": 0.0,
                "y": 0.0,
                "width": 120.0,
                "height": 120.0,
                "rot": 0.0,
                "opacity": 1.0,
                "w": 32,
                "h": 32,
                "raster": {
                    "width": 32,
                    "height": 32,
                    "rgba": base64.b64encode(rgba.tobytes()).decode("ascii"),
                },
            }
        ],
        "assignments": [
            {
                "id": "a1",
                "layer": 1,
                "colour": {
                    "method": "spatial-ladder",
                    "viewing": "eye",
                    "stability": 0.5,
                    "field_size": field_size,
                },
            }
        ],
    }


def _write_geo_summary(path: Path) -> Path:
    summary = {
        "fit": {
            "media": "dvd",
            "model": "dis_import",
            "image_compatible": True,
            "u": 180518.0,
            "v": 5.591,
            "bit_nm_assumed": 133.3,
            "capacity_sectors": 512,
        }
    }
    path.write_text(json.dumps(summary), encoding="utf-8")
    return path


def _run_cli(*argv: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DISCPROBE_WORKERS"] = "1"
    env.pop("DISCPROBE_LADDER_MODEL", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "discprobe", *argv],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def test_main_cli_compose_simulate_image_and_env_fallback(tmp_path: Path):
    model = ladder_model.synthetic_model()
    model_path = tmp_path / "model.npz"
    ladder_model.save_npz(model, model_path)

    work_path = tmp_path / "work.json"
    work_path.write_text(json.dumps(_make_work_doc()), encoding="utf-8")
    geo_path = _write_geo_summary(tmp_path / "geo.summary.json")

    # 1. compose --ladder-model writes design.npy, .textures.json, and .ladder.npz
    design_path = tmp_path / "design.npy"
    res = _run_cli("compose", str(work_path), "--out", str(design_path), "--ladder-model", str(model_path))
    assert res.returncode == 0, res.stderr + res.stdout
    assert "Ladder field:" in res.stdout
    ladder_path = design_path.with_suffix(".ladder.npz")
    assert design_path.is_file() and ladder_path.is_file()
    manifest = json.loads(design_path.with_suffix(".textures.json").read_text(encoding="utf-8"))
    assert manifest["ladder_file"] == ladder_path.name

    # 2. simulate --work ... --ladder-model renders a valid PNG
    sim_png = tmp_path / "sim.png"
    res = _run_cli(
        "simulate", "--work", str(work_path), "--size", "200",
        "--ladder-model", str(model_path), "--output", str(sim_png),
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert sim_png.is_file()
    with Image.open(sim_png) as im:
        assert im.size == (200, 200)

    # 3. image --design-npy ... --ladder-model auto-loads sibling .ladder.npz and verifies
    iso_auto = tmp_path / "auto.iso"
    res = _run_cli(
        "image", "--geo", str(geo_path), "--design-npy", str(design_path),
        "--textures", "B9", "A5", "--ladder-model", str(model_path),
        "--output", str(iso_auto),
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert iso_auto.is_file()
    assert "Verified: sampled sectors match the design" in res.stdout
    auto_spec = json.loads(iso_auto.with_suffix(".image.json").read_text(encoding="utf-8"))
    assert "spatial_ladder" in auto_spec

    # 4. image with explicit --ladder-field and DISCPROBE_LADDER_MODEL env fallback
    moved_field = tmp_path / "explicit.ladder.npz"
    moved_field.write_bytes(ladder_path.read_bytes())
    iso_explicit = tmp_path / "explicit.iso"
    bool_design = tmp_path / "bool_design.npy"
    np.save(bool_design, np.zeros((6000, 6000), dtype=bool))
    res = _run_cli(
        "image", "--geo", str(geo_path), "--design-npy", str(bool_design),
        "--ladder-field", str(moved_field), "--output", str(iso_explicit),
        env_extra={"DISCPROBE_LADDER_MODEL": str(model_path)},
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert iso_explicit.is_file()
    assert "Verified: sampled sectors match the design" in res.stdout
    exp_spec = json.loads(iso_explicit.with_suffix(".image.json").read_text(encoding="utf-8"))
    assert "spatial_ladder" in exp_spec

    # 5. compose and simulate also fall back to DISCPROBE_LADDER_MODEL when --ladder-model is omitted
    design_env = tmp_path / "design_env.npy"
    res = _run_cli(
        "compose", str(work_path), "--out", str(design_env),
        env_extra={"DISCPROBE_LADDER_MODEL": str(model_path)},
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert design_env.with_suffix(".ladder.npz").is_file()

    sim_env = tmp_path / "sim_env.png"
    res = _run_cli(
        "simulate", "--work", str(work_path), "--size", "200", "--output", str(sim_env),
        env_extra={"DISCPROBE_LADDER_MODEL": str(model_path)},
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert sim_env.is_file()

    # 6. --media cd is rejected when spatial-ladder flags or auto-detected ladder_file are present
    cd_iso = tmp_path / "cd_reject.iso"
    res = _run_cli(
        "image", "--geo", str(geo_path), "--media", "cd",
        "--design-npy", str(design_path), "--textures", "B9", "A5",
        "--ladder-model", str(model_path), "--output", str(cd_iso),
    )
    assert res.returncode != 0
    assert not cd_iso.exists()

    res_auto_cd = _run_cli(
        "image", "--geo", str(geo_path), "--media", "cd",
        "--design-npy", str(design_path), "--textures", "B9", "A5",
        "--output", str(cd_iso),
    )
    assert res_auto_cd.returncode != 0
    assert not cd_iso.exists()
