"""Standalone CLI for the spatial-ladder colour pipeline in DiscProbe.

Usage:
    python -m discprobe.ladder_cli compose <work.json> <design.npy> --ladder-model <model.npz|.json>
    python -m discprobe.ladder_cli image   <design.npy> <out.iso>   --ladder-model <model.npz|.json> --u ... --v ...
    python -m discprobe.ladder_cli picture <image.png>  <out.iso>   --ladder-model <model.npz|.json> --u ... --v ...
    python -m discprobe.ladder_cli preview <work.json>  <out.png>   --ladder-model <model.npz|.json>

This module provides an immediate, self-contained entry point for Stage 3 without
modifying ``discprobe/__main__.py``; see ``docs/SPATIAL_LADDER_INTEGRATION.md`` for
the minimal patch to wire the same flags into ``python -m discprobe``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

from . import editor_ops, imagedisc, ladder_model, ladder_solver


def _parse_vec3(text: str) -> tuple[float, float, float]:
    parts = [float(p.strip()) for p in text.split(",")]
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("expected 3 comma-separated floats (x,y,z)")
    return (parts[0], parts[1], parts[2])


def _parse_annulus(text: str) -> tuple[float, float]:
    parts = [float(p.strip()) for p in text.split(",")]
    if len(parts) != 2 or not (0.0 <= parts[0] < parts[1] <= 60.0):
        raise argparse.ArgumentTypeError("expected inner,outer mm with 0 <= inner < outer <= 60")
    return (parts[0], parts[1])


def _load_model(path_or_none: str | None) -> ladder_model.LadderModel:
    if path_or_none is None:
        raise ValueError("--ladder-model is required (path to .npz or DiscColorStudio .json)")
    p = Path(path_or_none)
    if p.suffix.lower() == ".json":
        return ladder_model.load_dcs_json(p)
    return ladder_model.load_npz(p)


def _build_viewing(args) -> dict:
    mode = getattr(args, "viewing", "eye")
    if mode == "rig":
        cam = args.camera or (0.0, 41.0, 330.0)
        fl = args.flash or (-43.66, 21.21, 330.0)
        return {"mode": "rig", "camera": cam, "flash": fl}
    return {
        "mode": "eye",
        "disc_rotation_deg": float(getattr(args, "disc_rotation", 0.0)),
        "observer_azimuth_deg": float(getattr(args, "observer_azimuth", 90.0)),
    }


def _cmd_compose(args) -> int:
    model = _load_model(args.ladder_model)
    doc = editor_ops.compose_file(
        args.work,
        args.target,
        table_path=args.table,
        ladder_model=model,
    )
    target = Path(args.target)
    print(f"Composed {target}")
    print(f"Manifest {target.with_suffix('.textures.json')}")
    if editor_ops.has_ladder(doc):
        print(f"Ladder   {target.with_suffix('.ladder.npz')}")
    return 0


def _cmd_image(args) -> int:
    design_path = Path(args.design)
    design = np.load(design_path, mmap_mode="r")
    manifest_path = design_path.with_suffix(".textures.json")
    textures = None
    ladder_field_path = Path(args.ladder_field) if args.ladder_field else None
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        textures = manifest.get("textures")
        if ladder_field_path is None and manifest.get("ladder_file"):
            ladder_field_path = design_path.parent / manifest["ladder_file"]
    if ladder_field_path is None:
        candidate = design_path.with_suffix(".ladder.npz")
        if candidate.exists():
            ladder_field_path = candidate
    model = _load_model(args.ladder_model) if ladder_field_path is not None else None
    spec_path = imagedisc.write_iso(
        str(args.output),
        design,
        u=args.u,
        v=args.v,
        bit_nm=args.bit_nm,
        total_sectors=args.total_sectors,
        textures=textures,
        first_lba=args.first_lba,
        lead_lba=args.lead_lba,
        media="dvd",
        ladder_field=ladder_field_path,
        ladder_model=model,
    )
    print(f"Wrote ISO  {args.output}")
    print(f"Wrote spec {spec_path}")
    if args.verify:
        problems = imagedisc.verify_iso(
            str(args.output),
            design,
            u=args.u,
            v=args.v,
            bit_nm=args.bit_nm,
            total_sectors=args.total_sectors,
            samples=args.verify_samples,
            textures=textures,
            first_lba=args.first_lba,
            lead_lba=args.lead_lba,
            media="dvd",
            ladder_field=ladder_field_path,
            ladder_model=model,
        )
        if problems:
            print(f"Verification FAILED ({len(problems)} issues): {problems[:5]}", file=sys.stderr)
            return 2
        print(f"Verified {args.verify_samples} random sectors: OK")
    return 0


def _cmd_picture(args) -> int:
    from PIL import Image

    model = _load_model(args.ladder_model)
    viewing = _build_viewing(args)
    im = Image.open(args.picture).convert("RGBA")
    if im.size != (args.field_size, args.field_size):
        im = im.resize((args.field_size, args.field_size), Image.Resampling.LANCZOS)
    rgba = np.asarray(im, dtype=np.uint8)
    bands, mask = ladder_solver.solve_field(
        rgba,
        model,
        viewing,
        annulus_mm=args.annulus,
        stability=args.stability,
        spatial=args.spatial,
    )
    out_path = Path(args.output)
    field_path = Path(args.save_field) if args.save_field else out_path.with_suffix(".ladder.npz")
    meta = {
        "viewing": viewing,
        "spatial": args.spatial,
        "stability": args.stability,
        "annulus_mm": list(args.annulus),
        "field_size": int(args.field_size),
        "model_signature": model.signature,
        "model_is_spatial": bool(model.is_spatial),
    }
    ladder_solver.save_field(field_path, bands, mask, meta)
    # Minimal blank background design for fallback pixels outside the annulus/mask.
    blank = np.zeros((600, 600), dtype=np.uint8)
    textures = [args.background, "A5"]
    lf = {"bands": bands, "mask": mask, "viewing": viewing, "spatial": args.spatial, "meta": meta}
    spec_path = imagedisc.write_iso(
        str(out_path),
        blank,
        u=args.u,
        v=args.v,
        bit_nm=args.bit_nm,
        total_sectors=args.total_sectors,
        textures=textures,
        first_lba=args.first_lba,
        lead_lba=args.lead_lba,
        media="dvd",
        ladder_field=lf,
        ladder_model=model,
    )
    print(f"Saved field {field_path}")
    print(f"Wrote ISO   {out_path}")
    print(f"Wrote spec  {spec_path}")
    if args.verify:
        problems = imagedisc.verify_iso(
            str(out_path),
            blank,
            u=args.u,
            v=args.v,
            bit_nm=args.bit_nm,
            total_sectors=args.total_sectors,
            samples=args.verify_samples,
            textures=textures,
            first_lba=args.first_lba,
            lead_lba=args.lead_lba,
            media="dvd",
            ladder_field=lf,
            ladder_model=model,
        )
        if problems:
            print(f"Verification FAILED ({len(problems)} issues): {problems[:5]}", file=sys.stderr)
            return 2
        print(f"Verified {args.verify_samples} random sectors: OK")
    return 0


def _cmd_preview(args) -> int:
    from PIL import Image

    model = _load_model(args.ladder_model)
    doc = json.loads(Path(args.work).read_text(encoding="utf-8-sig"))
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.fast_ladder:
        lf = editor_ops.compose_ladder(doc, g=editor_ops.grid(args.size), ladder_model=model)
        if lf is None:
            raise ValueError("work document has no visible spatial-ladder colour layer")
        viewing = dict(lf["viewing"])
        if args.rotate and viewing.get("mode") == "eye":
            viewing["disc_rotation_deg"] = (float(viewing.get("disc_rotation_deg", 0.0)) + args.rotate) % 360.0
        rgb = ladder_solver.preview_field(lf["bands"], lf["mask"], model, viewing, spatial=lf.get("spatial"))
        Image.fromarray(rgb, mode="RGB").save(out_path)
    else:
        from . import editor_preview
        renderer = editor_preview.Renderer(ladder_model=model)
        payload = {
            "document": doc,
            "size": args.size,
            "quality": args.quality,
            "view": args.view,
            "exposure": args.exposure,
            "pose": {"rotate": args.rotate},
        }
        png_data, _ = renderer.render(payload)
        out_path.write_bytes(png_data)
    print(f"Wrote preview {out_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m discprobe.ladder_cli",
        description="Spatial-ladder colour pipeline CLI for DiscProbe",
    )
    sub = p.add_subparsers(dest="command", required=True)

    pc = sub.add_parser("compose", help="Compose a work document into design.npy + .ladder.npz")
    pc.add_argument("work", help="Input editor work JSON")
    pc.add_argument("target", help="Output design.npy path")
    pc.add_argument("--ladder-model", required=True, help="Ladder calibration model (.npz or DCS .json)")
    pc.add_argument("--table", default=None, help="Optional fitted colour table for mixed documents")
    pc.set_defaults(func=_cmd_compose)

    def _add_iso_args(sp):
        sp.add_argument("--ladder-model", required=True, help="Ladder calibration model (.npz or DCS .json)")
        sp.add_argument("--u", type=float, required=True, help="Measured spiral parameter u = r0 / b")
        sp.add_argument("--v", type=float, required=True, help="Measured spiral parameter v = p / b")
        sp.add_argument("--bit-nm", type=float, default=133.33, help="Channel bit length in nm (default: 133.33)")
        sp.add_argument("--total-sectors", type=int, default=2_295_104, help="Total DVD sectors (default: 2295104)")
        sp.add_argument("--first-lba", type=int, default=0, help="Starting LBA for append images")
        sp.add_argument("--lead-lba", type=int, default=0, help="Random inner-ring sectors below lead_lba")
        sp.add_argument("--verify", action="store_true", help="Verify written ISO sectors after generation")
        sp.add_argument("--verify-samples", type=int, default=200, help="Random sectors to verify (default: 200)")

    pi = sub.add_parser("image", help="Write a DVD ISO from composed design.npy + .ladder.npz")
    pi.add_argument("design", help="Input design.npy path")
    pi.add_argument("output", help="Output .iso path")
    pi.add_argument("--ladder-field", default=None, help="Path to .ladder.npz (auto-detected if omitted)")
    _add_iso_args(pi)
    pi.set_defaults(func=_cmd_image)

    pp = sub.add_parser("picture", help="Directly solve an RGB/RGBA image and write a spatial-ladder DVD ISO")
    pp.add_argument("picture", help="Input PNG/JPG image")
    pp.add_argument("output", help="Output .iso path")
    pp.add_argument("--save-field", default=None, help="Optional path to save solved .ladder.npz")
    pp.add_argument("--viewing", choices=("eye", "rig"), default="eye", help="Viewing mode (default: eye)")
    pp.add_argument("--camera", type=_parse_vec3, default=None, help="Rig camera x,y,z mm")
    pp.add_argument("--flash", type=_parse_vec3, default=None, help="Rig flash x,y,z mm")
    pp.add_argument("--disc-rotation", type=float, default=0.0, help="Eye-mode disc rotation deg")
    pp.add_argument("--observer-azimuth", type=float, default=90.0, help="Eye-mode observer azimuth deg")
    pp.add_argument("--stability", type=float, default=0.5, help="Smoothness / stability penalty (default: 0.5)")
    pp.add_argument("--field-size", type=int, default=600, help="Solved band-field resolution (default: 600)")
    pp.add_argument("--annulus", type=_parse_annulus, default=(24.0, 58.0), help="Writable annulus inner,outer mm")
    pp.add_argument("--spatial", dest="spatial", action="store_true", default=None, help="Force spatial interpolation")
    pp.add_argument("--no-spatial", dest="spatial", action="store_false", help="Disable spatial interpolation")
    pp.add_argument("--background", default="B9", help="Fallback hex byte texture outside mask (default: B9)")
    _add_iso_args(pp)
    pp.set_defaults(func=_cmd_picture)

    pv = sub.add_parser("preview", help="Render a lamp/burn preview PNG of a spatial-ladder work document")
    pv.add_argument("work", help="Input editor work JSON")
    pv.add_argument("output", help="Output .png path")
    pv.add_argument("--ladder-model", required=True, help="Ladder calibration model (.npz or DCS .json)")
    pv.add_argument("--size", type=int, default=600, help="Preview size in pixels (200..2048, default: 600)")
    pv.add_argument("--quality", choices=("full", "draft"), default="full")
    pv.add_argument("--view", choices=("lamp", "burn"), default="lamp")
    pv.add_argument("--exposure", type=float, default=0.0, help="Exposure adjustment in stops (-3..3)")
    pv.add_argument("--rotate", type=float, default=0.0, help="Preview rotation in degrees")
    pv.add_argument("--fast-ladder", action="store_true", help="Render ladder preview directly without simulate_a3")
    pv.set_defaults(func=_cmd_preview)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
