# Spatial Band-Ladder Integration Guide (Stages 1–3)

This branch (`feat/spatial-ladder-colour`) adds the position-adaptive band-ladder colour engine as self-contained modules so existing `fitted` (58-material DP) and 20/10/5 µm `design.npy` sector hashes stay byte-identical.

## Completed Modules

- `discprobe/ladder_model.py`: 30/89 logarithmic carrier model, 67-track anti-clustered cycle, 490/580 nm soft waveband split, `rig`/`eye` 7-view pose sampling, affine CIE XYZ interpolation, D65 display mapping, `.npz` and DiscColorStudio JSON loaders.
- `discprobe/ladder_solver.py`: Vectorized CIE Lab Jacobian + `[0, 1]^3` box-constrained Gauss-Seidel QP solver, `Y^0.85` tone mapping, smoothstep shadow toe, tiled `solve_field`, instant `preview_field`, compact `uint16` `.ladder.npz` I/O.
- `discprobe/ladder_writer.py`: Exact DVD spiral-turn evaluator (`turn = floor((s - u) / v)`), $R_2$ quasi-random low-discrepancy halftoning, sync-frame-aligned 91-byte carrier assembler (`resolve_sector` with 2-byte `0xA5` post-header and transition guards), standalone `write_ladder_iso` & `verify_ladder_iso`.
- `tools/build_ladder_model.py`: Convert DiscColorStudio `spatial-ladder-model.json` to `discprobe/colour_print/spatial_ladder.npz` and run `discprobe.efmplus` DSV / `0x92` audit.

## Minimal Hooks to Wire Existing Files (Stage 3)

### 1. `discprobe/imagedisc.py`
In `write_iso(..., ladder_field=None)` and `verify_iso(..., ladder_field=None)`:
- Pass `ladder_field` (`(bands, mask, model, viewing, spatial)`) into `job["ladder"]`.
- Inside `_job_chunk(span)` when `j.get("ladder")` is set:
  ```python
  fb = _sector_q(j["design"], j["texs"], j["u"], j["v"], j["bit_mm"], lo, hi - lo, j["correction"], j["media"])
  q = ladder_writer.sector_q_ladder(
      *j["ladder"], j["u"], j["v"], j["bit_mm"], lo, hi - lo,
      correction=j["correction"], fallback_q=fb,
  )
  ```
- When `ladder_field is None`, the existing `_sector_q` path is untouched (0 regression on frozen 20 µm baseline hashes).

### 2. `discprobe/editor_ops.py`
- In `validate(d)`: allow optional `c.get("method", "fitted") in ("fitted", "ladder", "spatial-ladder")` and optional `c.get("viewing")` dict.
- In `compose_file(source, target, ...)`: if any visible colour assignment uses `ladder` or `spatial-ladder`, call `ladder_solver.solve_field(...)` and save `target.with_suffix(".ladder.npz")` beside `design.npy` and `.textures.json`.

### 3. `discprobe/editor_preview.py`
- When `has_ladder` is True, render lamp preview directly with `ladder_solver.preview_field(bands, mask, model, viewing)` (instant preview without 20 µm aliasing or unseen-angle hatching).

### 4. `discprobe/__main__.py`
- `colour-design`: add `--method fitted|ladder|spatial-ladder` (default `fitted`) and `--stability` (default `0.5`).
- `image`: auto-detect `Path(design_npy).with_suffix(".ladder.npz")` (or explicit `--ladder-field`) and pass `ladder_field=...` into `imagedisc.write_iso` / `verify_iso`.
