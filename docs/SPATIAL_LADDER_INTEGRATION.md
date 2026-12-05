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

## Web UI

The design page exposes the architecture next to the fitted colour table. A DVD picture layer has a
**配色方式** (colour method) switch: **实拍查表** is the fitted table as before, **梯度配色** solves the layer
from a ladder model instead.

Spatial-ladder mode keeps the model out of the work document. The active model belongs to the server
session and reaches every job through the `DISCPROBE_LADDER_MODEL` environment variable:

- start the server with `python -m discprobe webui --ladder-model ladder_model.npz`, or
- pick a model in the panel: **导入模型…** loads an `.npz` or a DiscColorStudio calibration `.json`
  (32 MiB at most), **演示模型** installs a synthetic 30-slot, 89-carrier model, **清除** unloads it.

The panel also sets the observation (**观察方式**: 正面看/按机位看), the field resolution
(600, 900 or 1200; 600 is usually enough) and the solver stability. A fill then writes

```json
{"colour": {"method": "spatial-ladder", "viewing": "eye", "stability": 0.5, "field_size": 600}}
```

so the same work document reads back on the command line with `compose --ladder-model …`. `POST /api/compose`
returns `ladder_file` for the solved field, and the design page passes that as `ladder_field` to the `image`
job; the model is inherited from the server environment. `GET /api/ladder-model` reports the active model
(`loaded`, `name`, `path`, `signature`, `carriers`, `slots`, `cycle_length`, `spatial`, `synthetic`) and
`POST /api/ladder-model` accepts `{"synthetic": true}`, `{"clear": true}` or
`{"filename": …, "data_b64": …}`.

## What a burn can and cannot show

A solved field is a table of *byte combinations per position*, so the disc only shows the predicted
colours if the model's bytes are the measured ones. Two consequences worth knowing before judging a
burn:

- **The demo model cannot burn real colour.** `演示模型` exists to prove the wiring, not the optics: its
  per-carrier byte sequences are placeholders, so a disc made with it lands on the ordinary disc bytes
  and looks like a normal dithered colour disc. Import a DiscColorStudio calibration `.json` (or an
  `.npz` built from one) for an actual colour test. The panel says this in so many words.
- **A spatial gradient needs more than one viewing angle.** The point of the ladder is that different
  sectors carry different carrier sets; from a single camera angle it reads like the fitted table. Judge
  it by looking at two or three angles (or by `simulate`), not by one photo.

Verified end to end on 2026-12-04: a work document with
`{"method": "spatial-ladder", "viewing": "rig", "stability": 0.5, "field_size": 1200}` (model signature
`6802c3b697d566df`) composed to a 1200×1200 field, built into a DVD image whose `.image.json` carries the
`spatial_ladder` block, and passed verification — the fitted colour table is not used anywhere on that
path.

## Guards against a silent fallback

Three cases would otherwise put the fitted/background bytes on the disc while the UI says "gradient":

1. **A ladder colour with no solved field** (for example the picture layer is hidden, so the solver has
   nothing to work on). `Backend.compose_document` raises *"this work asks for a spatial ladder colour but
   no ladder field was written; load the ladder model again and rebuild"* instead of returning a plain
   composition.
2. **A field burned with a different model than the one that solved it.** `imagedisc._resolve_ladder`
   compares the field's `model_signature` with `LadderModel.signature` and raises *"the ladder field was
   solved with model … but … was given"*. Without the check the disc would simply be wrong.
3. **A missing `ladder_field` in the browser job.** `makeBurnFile` refuses to start the image job when the
   document carries a ladder colour but `/api/compose` returned no `ladder_file`.

## Applied Wiring in `discprobe/__main__.py`

Commit `0565548` already wires `--ladder-model` into the main `python -m discprobe` subcommands (`compose`,
`image`, `simulate`, `webui`) and `--ladder-field` into `image`. The patch below is the shape it took, kept
here as a reference:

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
