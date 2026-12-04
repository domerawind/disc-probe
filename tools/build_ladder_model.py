"""Convert/build and DSV-audit a spatial-ladder model for disc-probe.

Usage:
  python tools/build_ladder_model.py --from-dcs spatial-ladder-model.json --out discprobe/colour_print/spatial_ladder.npz
  python tools/build_ladder_model.py --dcs-json spatial-ladder-model.json --out ... --audit-report audit.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from discprobe.ladder_model import LadderModel, load_dcs_json, save_npz, synthetic_model


def _measure_carrier_dsv(efmplus: Any, seq: np.ndarray) -> tuple[int, float]:
    """Return worst frame-end |DSV| and 512-bit window F512 (%) across initial states."""
    if not hasattr(efmplus, "encode_rows"):
        return 0, 0.0

    rows = np.tile(seq, (16, 2))
    boundary_cls = getattr(efmplus, "Boundary", None)
    bits_per_frame = int(getattr(efmplus, "BITS_PER_FRAME", 1488))
    boundaries = (
        [boundary_cls(state=init_state, dsv=0, land=True) for init_state in (1, 2, 3, 4)]
        if boundary_cls is not None
        else [None]
    )

    worst_dsv = 0
    worst_f512 = 0.0
    for boundary in boundaries:
        encoded = efmplus.encode_rows(rows) if boundary is None else efmplus.encode_rows(rows, boundary)
        levels = encoded[0] if isinstance(encoded, tuple) else encoded
        nrzi = np.asarray(levels, dtype=np.int32) * 2 - 1
        dsv = np.cumsum(nrzi)

        frame_ends = dsv[bits_per_frame - 1 :: bits_per_frame]
        state_dsv = (
            int(np.max(np.abs(frame_ends)))
            if len(frame_ends)
            else (int(np.max(np.abs(dsv))) if len(dsv) else 0)
        )
        worst_dsv = max(worst_dsv, state_dsv)

        if len(dsv) > 512:
            win = dsv[512:] - dsv[:-512]
            worst_f512 = max(worst_f512, float(np.mean(np.abs(win) > 64) * 100.0))

    return worst_dsv, worst_f512


def audit_carriers(model: LadderModel) -> dict[str, Any]:
    """Audit all carrier 91-byte sequences against disc-probe channel safety rules.

    Checks:
    1. Forbidden 0x92 byte (EFMPlus State-2 DC lock hazard).
    2. When discprobe.efmplus is available, runs full EFMPlus modulation on
       repeated 91-byte sync frames across all 4 initial states to measure
       worst frame-end |DSV| and 512-bit window F512 percentage.
    """
    n = len(model.carrier_bytes)
    has_0x92 = [int(i) for i in range(n) if np.any(model.carrier_bytes[i] == 0x92)]
    has_0x92_set = set(has_0x92)
    report: dict[str, Any] = {
        "carriers": n,
        "slots": len(model.slot_periods_t),
        "cycle_length": model.cycle_length,
        "signature": model.signature,
        "carriers_with_0x92": has_0x92,
        "efmplus_checked": False,
        "failed_dsv": [],
    }

    try:
        from discprobe import efmplus  # type: ignore
    except ImportError:
        return report

    report["efmplus_checked"] = True
    failed: list[dict[str, Any]] = []
    for idx in range(n):
        worst_dsv, worst_f512 = _measure_carrier_dsv(efmplus, model.carrier_bytes[idx])
        if idx in has_0x92_set or worst_dsv > 100 or worst_f512 >= 1.5:
            failed.append({
                "carrier": idx,
                "period_t": float(model.carrier_periods_t[idx]),
                "has_0x92": idx in has_0x92_set,
                "max_abs_dsv": worst_dsv,
                "f512_percent": round(worst_f512, 4),
            })
    report["failed_dsv"] = failed
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and DSV-audit a spatial-ladder model NPZ.")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--from-dcs",
        "--dcs-json",
        dest="from_dcs",
        type=Path,
        help="Import DiscColorStudio ladder-model.json / spatial-ladder-model.json",
    )
    src.add_argument("--synthetic", action="store_true", help="Generate a synthetic 89-carrier test model")
    parser.add_argument("--out", type=Path, required=True, help="Output .npz path")
    parser.add_argument("--audit-report", type=Path, help="Optional JSON path for carrier DSV audit report")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any carrier fails DSV audit")
    args = parser.parse_args(argv)

    model = synthetic_model() if args.synthetic else load_dcs_json(args.from_dcs)
    report = audit_carriers(model)
    save_npz(model, args.out)
    if args.audit_report:
        args.audit_report.parent.mkdir(parents=True, exist_ok=True)
        args.audit_report.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {args.out} ({model.signature}, {len(model.carrier_periods_t)} carriers, {model.cycle_length} tracks/cycle)")
    if args.strict and (report["carriers_with_0x92"] or report["failed_dsv"]):
        print(f"DSV audit failed: {len(report['carriers_with_0x92'])} with 0x92, {len(report['failed_dsv'])} over threshold", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
