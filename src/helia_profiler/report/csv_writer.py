"""Core per-layer CSV writers.

``_layer_to_flat_dict`` is the shared row-flattening helper used by both
``_write_csv``/``_write_preset_csv`` here and ``_write_json`` in
``json_writer.py``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import ReportError
from ..modelcost.layer_attribution import LayerAttribution, LayerAttributor
from ..results import LayerResult
from ..results.models import total_layer_cycles
from ..results.serde import write_dict_csv

if TYPE_CHECKING:
    from ..modelcost import ModelAnalysis
    from ..results import PmuResult

log = logging.getLogger("hpx")


def _layer_to_flat_dict(
    layer: LayerResult,
    attribution: LayerAttribution | None = None,
    total_cycles: float | None = None,
    emulated_cache_bytes: int | None = None,
) -> dict[str, Any]:
    """Flatten a LayerResult into a CSV-friendly dict.

    ``attribution`` carries the analysis facts already resolved on the
    ORIGINAL operator index (#218) — this function never indexes the
    analysis positionally.
    """
    row: dict[str, Any] = {"id": layer.id, "op": layer.op}
    if attribution is not None and attribution.explicit and attribution.source_index is not None:
        row["source_index"] = attribution.source_index
    if attribution is not None and attribution.kernel_calls is not None:
        # The compiler's recorded calls by role; an unrecorded operator leaves the cell empty.
        row["kernel_calls"] = (
            ";".join(f"{role}={symbol}" for role, symbol in attribution.kernel_calls) or "none"
        )
    if attribution is not None and attribution.constant_bytes is not None:
        row["constant_bytes"] = attribution.constant_bytes
        if emulated_cache_bytes is not None:
            # A filler between operators cannot shrink the cache inside one,
            # so this row's counts are a lower bound for the emulated cache.
            row["exceeds_emulated_cache"] = attribution.constant_bytes > emulated_cache_bytes
    row.update(layer.counters)
    if layer.cycles is not None:
        row["cycles"] = layer.cycles
    if total_cycles is not None:
        if layer.cycles is None or total_cycles <= 0:
            row["cycles_pct"] = None
        else:
            row["cycles_pct"] = round(layer.cycles / total_cycles * 100, 1)
    row["overflow"] = layer.overflow

    if attribution is not None and attribution.macs is not None:
        row["macs"] = attribution.macs
        row["ops"] = attribution.ops
        if attribution.macs > 0 and layer.cycles:
            row["cycles_per_mac"] = round(layer.cycles / attribution.macs, 2)

    return row


def emulated_cache_bytes(dcache: str | None) -> int | None:
    """The bytes an ``emulated:<bytes>`` data-cache policy left to the model."""
    if dcache is None or not dcache.startswith("emulated:"):
        return None
    return int(dcache.removeprefix("emulated:"))


def _union_fieldnames(rows: list[dict[str, Any]]) -> list[str]:
    # Any layer may lack a rejected counter.
    return list(dict.fromkeys(key for row in rows for key in row))


def _write_csv(
    pmu: PmuResult,
    output_dir: Path,
    analysis: ModelAnalysis | None = None,
    aot_op_manifest: list[dict[str, Any]] | None = None,
) -> Path:
    layers = pmu.layers
    if not layers:
        raise ReportError("No layer data to write.")

    out_path = output_dir / "profile_results.csv"
    total_cycles = total_layer_cycles(layers)
    attributor = LayerAttributor(analysis, aot_op_manifest)
    emulated = emulated_cache_bytes(pmu.meta.dcache)
    rows = [
        _layer_to_flat_dict(
            layer,
            attributor.attribute(layer.id, layer.op, layer.source_index),
            total_cycles,
            emulated,
        )
        for layer in layers
    ]
    exceeded = [row["op"] for row in rows if row.get("exceeds_emulated_cache")]
    if exceeded:
        log.warning(
            "%d operator(s) read more constants than the emulated %d-byte data cache; "
            "their rows are lower bounds: %s",
            len(exceeded),
            emulated,
            ", ".join(exceeded),
        )
    fieldnames = _union_fieldnames(rows)
    # Provenance columns form one fixed-order block after ``op``, whatever row 0 has.
    provenance = [
        name
        for name in ("source_index", "kernel_calls", "constant_bytes", "exceeds_emulated_cache")
        if name in fieldnames
    ]
    fieldnames = [name for name in fieldnames if name not in provenance]
    fieldnames[fieldnames.index("op") + 1 : fieldnames.index("op") + 1] = provenance
    if analysis is not None:
        for col in ("macs", "ops", "cycles_per_mac"):
            if col not in fieldnames:
                fieldnames.append(col)

    write_dict_csv(out_path, fieldnames, rows)

    log.info("Wrote CSV report: %s (%d layers)", out_path, len(layers))
    return out_path


def _write_preset_csv(
    preset_name: str,
    layers: list[LayerResult],
    output_dir: Path,
) -> Path:
    out_path = output_dir / f"profile_{preset_name}.csv"
    if not layers:
        return out_path

    total_cycles = total_layer_cycles(layers)
    rows = [_layer_to_flat_dict(layer, total_cycles=total_cycles) for layer in layers]
    fieldnames = _union_fieldnames(rows)

    write_dict_csv(out_path, fieldnames, rows)

    log.info("Wrote preset CSV: %s (%d layers)", out_path, len(layers))
    return out_path
