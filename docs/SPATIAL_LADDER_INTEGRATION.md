# Spatial-Ladder Colour Integration for DiscProbe

This document summarizes the three-stage integration of the DiscColorStudio (v0.9.3) spatial-ladder colour architecture into `disc-probe` on branch `feat/spatial-ladder-colour`.

## Architecture Summary

| Stage | Modules | Responsibility |
| --- | --- | --- |
| **Stage 1** | `discprobe/ladder_model.py`, `discprobe/ladder_solver.py`, `tools/build_ladder_model.py` | 4-angle spatial bilinear calibration model (`(4, 30, 89, 3)` linear RGB), CIE76 Lab band-mix NNLS solver with `(band0, band1, band2)` continuous spatial blending, `.ladder.npz` persistence, and fast preview synthesis. |
| **Stage 2** | `discprobe/ladder_writer.py` | Sector-level 16-slice interleaved carrier emitter (`128` bytes/slice, `2048` bytes/sector) with `0xA5` 2-byte boundary guards (including the post-12-byte-header guard on slice 0), 89-carrier lookup table, and `fallback_q` blending for non-ladder pixels. |
| **Stage 3** | `discprobe/editor_ops.py`, `discprobe/editor_preview.py`, `discprobe/imagedisc.py`, `discprobe/ladder_cli.py` | End-to-end work-document validation/composition (`method: "spatial-ladder"`), lamp preview compositing, DVD ISO generation/verification (`ladder_field` + `ladder_model`), and standalone CLI. |

## Work Document Schema Extension (100% Backward Compatible)

Existing `method: "fitted"` (or omitted `method`) assignments remain completely unchanged. A DVD picture layer can opt into spatial-ladder colour via:

```json
{
  "layer": 1,
  "colour": {
    "method": "spatial-ladder",
    "viewing": "eye",
    "stability": 0.5,
    "field_size": 600,
    "spatial": true,
    "model": "path/to/ladder_model.npz"
  }
}
```

Supported `viewing` values:
- `"eye"` or `{"mode": "eye", "disc_rotation_deg": 0.0, "observer_azimuth_deg": 90.0}`
- `"rig"` or `{"mode": "rig", "camera": [0, 41, 330], "flash": [-43.66, 21.21, 330]}`

When `editor_ops.compose_file(work_json, design_npy, ladder_model=...)` runs:
1. Non-ladder layers (direction arrows, text, shapes, fitted layers) are written to `design.npy` as usual.
2. Visible spatial-ladder layers are solved into `<stem>.ladder.npz`, with any upper non-ladder layers automatically masking out the ladder pixels underneath.
3. `<stem>.textures.json` adds `"ladder_file": "<stem>.ladder.npz"` only when a ladder layer is present.

## Standalone CLI (`discprobe.ladder_cli`)

```bash
# 1. Convert a DiscColorStudio calibration JSON to compact NPZ (--from-dcs or --dcs-json)
python -m tools.build_ladder_model --dcs-json colour_model.json --out ladder_model.npz --audit-report audit.json --strict

# 2. Compose a work document into design.npy + design.ladder.npz
python -m discprobe.ladder_cli compose work.json out/design.npy --ladder-model ladder_model.npz

# 3. Build & verify a DVD ISO from composed files
python -m discprobe.ladder_cli image out/design.npy out/disc.iso \
    --ladder-model ladder_model.npz --u 180000 --v 5.55 --total-sectors 2295104 --verify

# 4. Or solve an RGB/RGBA picture directly into a DVD ISO
python -m discprobe.ladder_cli picture cover.png out/disc.iso \
    --ladder-model ladder_model.npz --u 180000 --v 5.55 --viewing eye --verify

# 5. Render a preview PNG
python -m discprobe.ladder_cli preview work.json out/preview.png --ladder-model ladder_model.npz
```

## Optional Patch for `discprobe/__main__.py`

To expose `--ladder-model` and `--ladder-field` directly on the main `python -m discprobe` subcommands (`compose`, `image`, `simulate`), apply the following minimal additions in `discprobe/__main__.py`:

```diff
--- a/discprobe/__main__.py
+++ b/discprobe/__main__.py
@@ -1,6 +1,7 @@
 # In subcommand `compose`:
+    p_compose.add_argument("--ladder-model", default=None,
+                           help="Spatial-ladder calibration model (.npz or DCS .json)")
 # In cmd_compose(args):
-    editor_ops.compose_file(args.source, args.target, table_path=args.table)
+    editor_ops.compose_file(args.source, args.target, table_path=args.table,
+                            ladder_model=args.ladder_model)

 # In subcommand `image`:
+    p_image.add_argument("--ladder-field", default=None,
+                         help="Solved spatial-ladder field (.ladder.npz); auto-loaded from .textures.json if omitted")
+    p_image.add_argument("--ladder-model", default=None,
+                         help="Spatial-ladder calibration model (.npz or DCS .json)")
 # In cmd_image(args):
+    ladder_field = args.ladder_field
+    if ladder_field is None and manifest and manifest.get("ladder_file"):
+        ladder_field = str(Path(args.design).parent / manifest["ladder_file"])
     imagedisc.write_iso(
         ...,
+        ladder_field=ladder_field,
+        ladder_model=args.ladder_model,
     )
     # Pass the same ladder_field and ladder_model into imagedisc.verify_iso(...) when verifying.

 # In subcommand `simulate` / editor preview server:
+    p_sim.add_argument("--ladder-model", default=None,
+                       help="Spatial-ladder calibration model (.npz or DCS .json)")
-    renderer = editor_preview.Renderer(colour_table_path=args.table)
+    renderer = editor_preview.Renderer(colour_table_path=args.table,
+                                       ladder_model=args.ladder_model)
```
