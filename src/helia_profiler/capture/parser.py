"""Parse heliaPROFILER firmware output protocol.

The firmware emits a structured text format over ITM/SWO (serial)::

    --- HPX_START ---
    HPX_MODEL_SIZE=53412
    HPX_ARENA_SIZE=262144
    HPX_ALLOCATED_ARENA=65536
    HPX_NUM_PRESETS=2
    HPX_PRESETS=basic_cpu,memory
    ...
    --- HPX_PRESET basic_cpu ---
    --- HPX_ITER 0 ---
    "Layer","Op","ARM_PMU_CPU_CYCLES","ARM_PMU_INST_RETIRED",...,"overflow"
    0,CONV_2D,12345,100,...,0
    ...
    --- HPX_PRESET memory ---
    --- HPX_ITER 0 ---
    "Layer","Op","ARM_PMU_MEM_ACCESS",...,"overflow"
    ...
    --- HPX_END ---

Supports both single-preset (legacy: no ``--- HPX_PRESET ---`` markers) and
multi-preset formats.  Results from multiple presets are merged by layer
ID; incomplete or conflicting layer identities raise CaptureError.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import statistics
from typing import Any

from ..errors import CaptureError
from ..results import FirmwareMeta, LayerResult, PmuResult, PresetResult, PsramInfo
from ..vocab import Aggregation
from ..wire import (
    HPX_END_SENTINEL,
    HPX_HEARTBEAT_PREFIX,
    HPX_ITER_SENTINEL_RE,
    HPX_PRESET_SENTINEL_RE,
    HPX_PROTOCOL_VERSION,
    HPX_START_SENTINEL,
    KEY_VALUE_RE,
    HeartbeatPhase,
    WireKey,
)
from .transfer import TransferEvidenceParser
from .transfer_diagnostics import TransferDiagnosticParser

log = logging.getLogger("hpx")

# Keys the parser synthesizes from heartbeat lines.  They are NOT wire keys —
# no firmware ever prints them — so they are named here rather than in the wire
# registry, which declares only what actually travels.
_HEARTBEAT_COUNT = "heartbeat_count"
_LAST_HEARTBEAT = "last_heartbeat"
_ANNOUNCED_CLEAN_ITERS = "announced_clean_iters"

# heliaAOT's digests, output bytes and transfer lines: values whose leading
# zeros and length are the content, kept as the strings the firmware printed.
_RAW_VALUE_KEY_RE = re.compile(r"^(?:(?:input|output)_\d+_(?:fnv1a64|hex)|transfer_\w+)$")

_STRING_COLS = frozenset({"Layer", "Op", "tag", "name", "overflow"})

# A per-layer counter at or above this value is treated as a uint32 underflow
# wrap (finish < start), not a real measurement.  Per-layer counters on these
# parts are comfortably below 2^31; a sample this large means the on-device
# subtraction wrapped (the Apollo4 DWT->CYCCNT settling artifact).
_UINT32_WRAP_THRESHOLD = 1 << 31

_CYCLES_COL = "ARM_PMU_CPU_CYCLES"

_TRUNCATED_HINT = "Check transport integrity and capture timeouts, then retry."


#: ``HPX_DCACHE`` under profiling.dcache_emulate_kb: the bytes left to the model.
_EMULATED_CACHE_RE = re.compile(r"emulated:[1-9][0-9]*")


def _meta_value(key: str, value: str) -> Any:
    """An int where the value is one, except for the keys whose values are
    digests, bytes or lists, which keep their leading zeros and length."""
    if _RAW_VALUE_KEY_RE.match(key):
        return value
    try:
        return int(value)
    except ValueError:
        return value


def parse_firmware_output(
    lines: list[str], aggregation: Aggregation = Aggregation.MEDIAN
) -> PmuResult:
    """Parse HPX protocol output into structured profiling data.

    Returns a :class:`PmuResult` with firmware metadata, per-preset breakdowns,
    and merged per-layer results across all presets.

    *aggregation* selects how per-layer counters are reduced across profiled
    iterations: ``"median"`` (default, robust), ``"mean"``, or ``"trimmed"``.
    Structurally-invalid samples (uint32-wrap / frozen-zero) are rejected first.
    """
    meta_kv: dict[str, Any] = {}
    presets: dict[str, _PresetData] = {}
    current_preset: _PresetData | None = None
    in_session = False
    saw_end = False
    transfer = TransferEvidenceParser()
    diagnostics = TransferDiagnosticParser()

    for line in lines:
        line = line.strip()
        if not line:
            continue

        if line == HPX_START_SENTINEL:
            in_session = True
            continue

        if line == HPX_END_SENTINEL:
            diagnostics.finish()
            transfer.flush()
            if current_preset is not None:
                current_preset.flush_iteration()
            saw_end = True
            break

        if not in_session:
            continue

        # HPX_HEARTBEAT lines — progress markers, not data.  We count them
        # and record the last payload so the run summary can expose it, but
        # they must NOT feed into the CSV parser.  Matched before the
        # ``HPX_KEY=value`` regex below because heartbeat lines may contain
        # ``key=value`` pairs after the ``HPX_HEARTBEAT`` prefix.
        if line.startswith(HPX_HEARTBEAT_PREFIX):
            meta_kv[_HEARTBEAT_COUNT] = meta_kv.get(_HEARTBEAT_COUNT, 0) + 1
            meta_kv[_LAST_HEARTBEAT] = line
            # The clean_window_begin heartbeat announces the count the window
            # will complete (planned iterations; 1 for a busy-loop pass,
            # #170) BEFORE it runs, while the transport is still reliably
            # alive.  Keep it as a fallback for clean_infer_count: the
            # authoritative HPX_CLEAN_INFER_COUNT line is printed right after
            # the transport peripheral is re-enabled post-window and can be
            # lost on lossy transports (observed on SWO: ITM re-sync after
            # nsx_itm_printf_disable/enable dropped the whole result block,
            # silently downgrading the power capture to the ungated
            # whole-capture path).
            m_iters = re.search(rf"phase={HeartbeatPhase.CLEAN_WINDOW_BEGIN} iters=(\d+)", line)
            if m_iters:
                meta_kv[_ANNOUNCED_CLEAN_ITERS] = int(m_iters.group(1))
            continue

        if diagnostics.feed_line(line) or transfer.feed_line(line):
            continue

        m = KEY_VALUE_RE.match(line)
        if m:
            key = m.group(1).lower()
            meta_kv[key] = _meta_value(key, m.group(2))
            continue

        m = HPX_PRESET_SENTINEL_RE.match(line)
        if m:
            if current_preset is not None:
                current_preset.flush_iteration()
            preset_name = m.group(1)
            transfer.start_preset(preset_name)
            if preset_name in presets:
                raise CaptureError(
                    f"PMU pass {preset_name} appeared twice.",
                    hint=_TRUNCATED_HINT,
                )
            current_preset = _PresetData()
            presets[preset_name] = current_preset
            continue

        m = HPX_ITER_SENTINEL_RE.match(line)
        if m:
            transfer.start_iteration(int(m.group(1)))
            # Auto-create a default preset for legacy single-preset streams
            if current_preset is None:
                current_preset = _PresetData()
                presets["_default"] = current_preset
            current_preset.start_iteration()
            continue

        if current_preset is not None and current_preset.in_iteration:
            current_preset.feed_line(line)

    if in_session and not saw_end:
        raise CaptureError(
            "Firmware output ended before HPX_END.",
            hint=_TRUNCATED_HINT,
        )

    preset_names_str = meta_kv.get(WireKey.PRESETS, "")
    preset_names = (
        tuple(preset_names_str.split(","))
        if isinstance(preset_names_str, str) and preset_names_str
        else ()
    )
    psram = None
    if WireKey.PSRAM_CLOCK_HZ in meta_kv:
        psram = PsramInfo(
            size_bytes=meta_kv.get(WireKey.PSRAM_SIZE_BYTES, 0),
            clock_hz=meta_kv[WireKey.PSRAM_CLOCK_HZ],
            capabilities=meta_kv.get(WireKey.PSRAM_CAPABILITIES, 0),
            state=meta_kv.get(WireKey.PSRAM_STATE, 0),
            last_init_status=meta_kv.get(WireKey.PSRAM_LAST_INIT_STATUS, 0),
            xip_enabled=bool(meta_kv.get(WireKey.PSRAM_XIP_ENABLED, 0)),
            timing_status=meta_kv.get(WireKey.PSRAM_TIMING_STATUS, 0),
            rxdqs_delay=meta_kv.get(WireKey.PSRAM_RXDQS_DELAY, 0),
        )

    dcache = meta_kv.get(WireKey.DCACHE)
    if dcache not in (None, "on", "off") and not _EMULATED_CACHE_RE.fullmatch(str(dcache)):
        raise CaptureError(f"Invalid HPX_DCACHE mode: {dcache!r}")
    per_layer = _per_layer_capability(meta_kv)
    clean_count = meta_kv.get(WireKey.CLEAN_INFER_COUNT)
    # A heartbeat announces a plan; model-only timing requires completed samples.
    if clean_count is None and per_layer is not False:
        clean_count = meta_kv.get(_ANNOUNCED_CLEAN_ITERS)
    firmware_meta = FirmwareMeta(
        per_layer_profiling=per_layer,
        dcache=dcache,
        model_size=meta_kv.get(WireKey.MODEL_SIZE),
        arena_size=meta_kv.get(WireKey.ARENA_SIZE),
        allocated_arena=meta_kv.get(WireKey.ALLOCATED_ARENA),
        input_size=meta_kv.get(WireKey.INPUT_SIZE),
        output_size=meta_kv.get(WireKey.OUTPUT_SIZE),
        num_tensors=meta_kv.get(WireKey.NUM_TENSORS),
        num_inputs=meta_kv.get(WireKey.NUM_INPUTS),
        num_outputs=meta_kv.get(WireKey.NUM_OUTPUTS),
        num_presets=meta_kv.get(WireKey.NUM_PRESETS),
        system_clock_hz=meta_kv.get(WireKey.SYSTEM_CLOCK_HZ),
        measured_clock_hz=meta_kv.get(WireKey.MEASURED_CLOCK_HZ),
        profiled_infer_count=meta_kv.get(WireKey.PROFILED_INFER_COUNT),
        profiled_infer_total_us=meta_kv.get(WireKey.PROFILED_INFER_TOTAL_US),
        profiled_infer_avg_us=meta_kv.get(WireKey.PROFILED_INFER_AVG_US),
        clean_infer_count=clean_count,
        clean_infer_total_cycles=meta_kv.get(WireKey.CLEAN_INFER_TOTAL_CYCLES),
        clean_infer_avg_cycles=meta_kv.get(WireKey.CLEAN_INFER_AVG_CYCLES),
        clean_infer_avg_us=meta_kv.get(WireKey.CLEAN_INFER_AVG_US),
        clean_stalled_iters=meta_kv.get(WireKey.CLEAN_STALLED_ITERS),
        clean_partial_iters=meta_kv.get(WireKey.CLEAN_PARTIAL_ITERS),
        clean_ref_cycles=meta_kv.get(WireKey.CLEAN_REF_CYCLES),
        clean_dwt_rate_cyc=meta_kv.get(WireKey.CLEAN_DWT_RATE_CYC),
        clean_dwt_rate_us=meta_kv.get(WireKey.CLEAN_DWT_RATE_US),
        clean_attach_wait_us=meta_kv.get(WireKey.CLEAN_ATTACH_WAIT_US),
        clean_filler_cycles=meta_kv.get(WireKey.CLEAN_FILLER_CYCLES),
        profiled_filler_cycles=meta_kv.get(WireKey.PROFILED_FILLER_CYCLES),
        psram=psram,
        presets=preset_names,
    )
    _check_presets(firmware_meta, list(presets))
    _check_iterations(presets, meta_kv.get(WireKey.ITERATIONS))
    if firmware_meta.per_layer_profiling is False:
        _check_model_timing(firmware_meta, presets, completed=in_session and saw_end)

    typed_presets: dict[str, PresetResult] = {}
    for name, pd in presets.items():
        avg_layers = _average_iterations(pd.iterations, pd.header or [], aggregation=aggregation)
        typed_iters = _raw_iterations_to_typed(pd.iterations, pd.header or [])
        typed_presets[name] = PresetResult(
            name=name,
            header=pd.header or [],
            iterations=typed_iters,
            layers=avg_layers,
        )

    version = meta_kv.get(WireKey.VERSION)
    if version is not None and version != HPX_PROTOCOL_VERSION:
        log.warning(
            "HPX protocol version mismatch: firmware=%s, expected=%d. "
            "Results may be incorrectly parsed.",
            version,
            HPX_PROTOCOL_VERSION,
        )

    total_parse_errors = sum(pd.parse_errors for pd in presets.values())
    if total_parse_errors > 0:
        log.warning(
            "%d parse error(s) in firmware output — results may be unreliable. "
            "Check transport integrity (consider --transport rtt for lossless capture).",
            total_parse_errors,
        )

    for name, pd in presets.items():
        layer_counts = [len(it) for it in pd.iterations]
        if layer_counts and len(set(layer_counts)) > 1:
            log.warning(
                "Preset '%s': inconsistent layer counts across iterations %s — "
                "data may be truncated or corrupted",
                name,
                layer_counts,
            )

    merged_layers = _merge_presets(typed_presets)
    groups = _group_presets(typed_presets)

    overflow_detected = any(
        layer.overflow
        for pr in typed_presets.values()
        for iteration in pr.iterations
        for layer in iteration
    )

    log.info(
        "Parsed %d preset(s), %d layers per iteration%s",
        len(typed_presets),
        len(merged_layers),
        " [OVERFLOW DETECTED]" if overflow_detected else "",
    )

    return PmuResult(
        meta=firmware_meta,
        presets=typed_presets,
        layers=merged_layers,
        overflow_detected=overflow_detected,
        groups=groups,
        raw_output=tuple(lines)
        if (
            firmware_meta.per_layer_profiling is False
            or WireKey.AOT_RUN_EVIDENCE in meta_kv
            or WireKey.XFER_START in meta_kv
        )
        else (),
        transfer_evidence=tuple(transfer.records),
        transfer_diagnostics=tuple(diagnostics.records),
    )


def _check_model_timing(
    meta: FirmwareMeta, presets: dict[str, _PresetData], *, completed: bool
) -> None:
    if meta.num_presets != 0 or presets:
        raise CaptureError("Model-only capture must announce zero PMU passes.")
    positive = (meta.clean_infer_count, meta.clean_infer_total_cycles, meta.clean_infer_avg_cycles)
    microseconds = meta.clean_infer_avg_us
    if (
        not completed
        or any(type(value) is not int or value <= 0 for value in positive)
        or type(microseconds) is not int
        or microseconds < 0
    ):
        raise CaptureError("Model-only capture lacks complete clean-window timing.")


def _per_layer_capability(metadata: dict[str, Any]) -> bool | None:
    value = metadata.get(WireKey.PER_LAYER_PROFILING)
    if value is None:
        return None
    if type(value) is not int or value not in (0, 1):
        raise CaptureError(f"Invalid HPX_PER_LAYER_PROFILING value: {value!r}")
    return bool(value)


def _check_presets(meta: FirmwareMeta, parsed: list[str]) -> None:
    """Reject a capture missing any announced PMU pass."""
    if parsed == ["_default"] and len(meta.presets) == 1:
        parsed = list(meta.presets)
    if meta.presets and set(parsed) != set(meta.presets):
        missing = [name for name in meta.presets if name not in parsed]
        extra = [name for name in parsed if name not in meta.presets]
        raise CaptureError(
            f"PMU passes differ from HPX_PRESETS: missing {missing}, unexpected {extra}.",
            hint=_TRUNCATED_HINT,
        )
    if isinstance(meta.num_presets, int) and meta.num_presets != len(parsed):
        raise CaptureError(
            f"Captured {len(parsed)} PMU passes; firmware announced {meta.num_presets}.",
            hint=_TRUNCATED_HINT,
        )


def _check_iterations(presets: dict[str, _PresetData], announced: Any) -> None:
    """Reject a pass with missing or empty iterations."""
    for name, pd in presets.items():
        if not pd.iterations or not all(pd.iterations):
            raise CaptureError(f"PMU pass {name} has no layer data.", hint=_TRUNCATED_HINT)
        if isinstance(announced, int) and len(pd.iterations) != announced:
            raise CaptureError(
                f"PMU pass {name} has {len(pd.iterations)} of {announced} iterations.",
                hint=_TRUNCATED_HINT,
            )


class _PresetData:
    """Accumulator for a single PMU preset's iterations."""

    def __init__(self) -> None:
        self.iterations: list[list[dict[str, Any]]] = []
        self.header: list[str] | None = None
        self._current_layers: list[dict[str, Any]] | None = None
        self.in_iteration = False
        self.parse_errors: int = 0

    def start_iteration(self) -> None:
        if self._current_layers is not None:
            self.iterations.append(self._current_layers)
        self._current_layers = []
        self.in_iteration = True
        self.header = None  # Reset — first row of each iteration is header

    def flush_iteration(self) -> None:
        if self._current_layers is not None:
            self.iterations.append(self._current_layers)
            self._current_layers = None
        self.in_iteration = False

    def feed_line(self, line: str) -> None:
        if self._current_layers is None:
            return
        if self.header is None:
            reader = csv.reader(io.StringIO(line))
            for row in reader:
                self.header = [c.strip().strip('"') for c in row]
                break
            if self.header is None:
                self.header = [c.strip().strip('"') for c in line.split(",")]
            return

        reader = csv.reader(io.StringIO(line))
        for row in reader:
            if len(row) != len(self.header):
                log.warning(
                    "Malformed CSV row (expected %d fields, got %d): %.200s",
                    len(self.header),
                    len(row),
                    line,
                )
                self.parse_errors += 1
                continue
            layer: dict[str, Any] = {}
            for col, val_str in zip(self.header, row):
                val_str = val_str.strip()
                if col in _STRING_COLS:
                    try:
                        layer[col] = int(val_str)
                    except ValueError:
                        layer[col] = val_str
                else:
                    try:
                        layer[col] = int(val_str)
                    except ValueError:
                        try:
                            layer[col] = float(val_str)
                        except ValueError:
                            log.warning(
                                "Non-numeric value in PMU column '%s': %r",
                                col,
                                val_str,
                            )
                            layer[col] = None  # excluded from averaging
                            self.parse_errors += 1
            self._current_layers.append(layer)


def _row_is_frozen(row: dict[str, Any], numeric_cols: list[str]) -> bool:
    """Whether a single per-iteration sample row is a frozen PMU readout.

    A genuine debug-domain freeze (the probe not yet powered / still settling)
    zeroes the *entire* PMU readout for that iteration at once.  A row is
    therefore only "frozen" when **every** numeric counter present in it reads
    ``0`` — a single legitimately-zero counter (e.g. a sparse stall counter on
    a tiny layer) must not trip the detector, or healthy samples get discarded
    and the user sees a confusing false alert.  Returns ``False`` for a row
    with no numeric counters (nothing to judge).
    """
    seen = False
    for col in numeric_cols:
        v = row.get(col)
        if isinstance(v, (int, float)):
            seen = True
            if v != 0:
                return False
    return seen


def _aggregate(vals: list[float], method: Aggregation) -> float:
    if not vals:
        return 0.0
    if method == Aggregation.MEAN:
        return sum(vals) / len(vals)
    if method == Aggregation.MEDIAN:
        return float(statistics.median(vals))
    if method == Aggregation.TRIMMED:
        if len(vals) >= 3:
            ordered = sorted(vals)[1:-1]
            return sum(ordered) / len(ordered)
        return sum(vals) / len(vals)
    # Unknown method should have been rejected at config load; be safe.
    return float(statistics.median(vals))


def _record_identity(identities: dict[int | str, str], layer_id: Any, op: Any) -> int | str:
    """Require a unique explicit layer ID and a nonempty operator label."""
    if (
        not isinstance(layer_id, (int, str))
        or isinstance(layer_id, bool)
        or layer_id == ""
        or not isinstance(op, str)
        or not op
    ):
        raise CaptureError("PMU row has a missing or invalid layer identity.")
    if layer_id in identities:
        raise CaptureError(f"PMU capture contains duplicate layer ID {layer_id!r}.")
    identities[layer_id] = op
    return layer_id


def _check_identities(expected: dict[int | str, str] | None, actual: dict[int | str, str]) -> None:
    """Reject incomplete or conflicting layer sets across iterations and presets."""
    if expected is not None and expected != actual:
        raise CaptureError(
            "PMU layer identities differ across iterations or presets: "
            + _identity_diff_summary(expected, actual),
            hint="The capture is incomplete or inconsistent. Retry with a lossless transport.",
        )


def _identity_diff_summary(expected: dict[int | str, str], actual: dict[int | str, str]) -> str:
    """Describe at most three bounded examples of each identity mismatch."""

    def short(value: int | str) -> str:
        text = repr(value)
        return text if len(text) <= 48 else text[:45] + "..."

    missing = [key for key in expected if key not in actual]
    extra = [key for key in actual if key not in expected]
    conflicting = [key for key in expected if key in actual and expected[key] != actual[key]]
    parts: list[str] = []
    for label, keys in (
        ("missing IDs", missing),
        ("extra IDs", extra),
        ("conflicting labels", conflicting),
    ):
        if not keys:
            continue
        examples = [
            f"{short(key)} (expected {short(expected[key])}, got {short(actual[key])})"
            if label == "conflicting labels"
            else short(key)
            for key in keys[:3]
        ]
        suffix = f", ... (+{len(keys) - 3} more)" if len(keys) > 3 else ""
        parts.append(f"{label} ({len(keys)}): " + ", ".join(examples) + suffix)
    return "; ".join(parts)


def _average_iterations(
    iterations: list[list[dict[str, Any]]],
    header: list[str],
    aggregation: Aggregation = Aggregation.MEDIAN,
) -> list[LayerResult]:
    """Aggregate numeric columns across iterations, returning typed LayerResult.

    Per ``aggregation`` (``mean`` | ``median`` | ``trimmed``), each per-layer
    counter is reduced across profiled iterations after rejecting
    structurally-invalid samples (uint32-wrap / frozen-zero).  Rejections are
    summarised in a single warning so a corrupted iteration is visible without
    per-layer log spam.
    """
    if not iterations:
        return []

    indexed: list[dict[int | str, dict[str, Any]]] = []
    identities: dict[int | str, str] | None = None
    for iteration in iterations:
        rows_by_id: dict[int | str, dict[str, Any]] = {}
        current: dict[int | str, str] = {}
        for row in iteration:
            layer_id = row.get("Layer")
            op = row.get("Op", row.get("tag"))
            layer_id = _record_identity(current, layer_id, op)
            rows_by_id[layer_id] = row
        _check_identities(identities, current)
        identities = current if identities is None else identities
        indexed.append(rows_by_id)
    numeric_cols = [c for c in header if c not in _STRING_COLS]

    total_wrap = 0
    total_frozen = 0

    averaged: list[LayerResult] = []
    for layer_id, op_name in (identities or {}).items():
        rows = [(it_idx, iteration[layer_id]) for it_idx, iteration in enumerate(indexed)]

        # Row-level frozen-zero rejection: drop an iteration only when its
        # *entire* PMU readout was zero.  Keep them when every iteration is
        # frozen (a genuinely-zero layer) so a counter is never silently
        # emptied.
        frozen_iters = {it_idx for it_idx, row in rows if _row_is_frozen(row, numeric_cols)}
        # Zero cycles witness a debug-domain freeze.
        if _CYCLES_COL not in numeric_cols or len(frozen_iters) >= len(rows):
            frozen_iters = set()
        total_frozen += len(frozen_iters)

        counters: dict[str, float] = {}
        for col in numeric_cols:
            clean: list[float] = []
            for it_idx, row in rows:
                v = row.get(col)
                if not isinstance(v, (int, float)):
                    continue
                # uint32-wrap is an independent per-counter underflow, judged
                # on the individual value rather than the whole row.
                if v >= _UINT32_WRAP_THRESHOLD:
                    total_wrap += 1
                    continue
                if it_idx in frozen_iters:
                    continue
                clean.append(float(v))
            if clean:
                counters[col] = _aggregate(clean, aggregation)

        cycles = counters.get(_CYCLES_COL)

        overflow_count = sum(1 for _, row in rows if row.get("overflow", 0) not in (0, "0", False))

        averaged.append(
            LayerResult(
                id=layer_id,
                op=op_name,
                counters=counters,
                cycles=cycles,
                overflow=overflow_count > 0,
            )
        )

    if total_wrap or total_frozen:
        log.warning(
            "Rejected %d uint32-wrap value(s) and %d frozen-zero sample row(s) "
            "before %s aggregation (likely debug-probe settling on the first "
            "iterations; counters reflect the surviving samples, and counters "
            "without surviving samples are omitted).",
            total_wrap,
            total_frozen,
            aggregation,
        )

    return averaged


def _raw_iterations_to_typed(
    iterations: list[list[dict[str, Any]]],
    header: list[str],
) -> list[list[LayerResult]]:
    numeric_cols = [c for c in header if c not in _STRING_COLS]
    typed: list[list[LayerResult]] = []
    for iteration in iterations:
        layer_list: list[LayerResult] = []
        for row in iteration:
            counters = {
                col: float(row[col])
                for col in numeric_cols
                if col in row and isinstance(row[col], (int, float))
            }
            layer_list.append(
                LayerResult(
                    id=row.get("Layer", 0),
                    op=row.get("Op", row.get("tag", "unknown")),
                    counters=counters,
                    cycles=counters.get(_CYCLES_COL),
                    overflow=row.get("overflow", 0) not in (0, "0", False),
                )
            )
        typed.append(layer_list)
    return typed


def _merge_presets(
    preset_results: dict[str, PresetResult],
) -> list[LayerResult]:
    """Merge averaged layer data from multiple presets into unified rows.

    Each preset contributes its own set of PMU counter columns.  Layers are
    matched by explicit layer ID; incomplete or conflicting layer sets fail.
    """
    if not preset_results:
        return []

    identities: dict[int | str, str] | None = None
    merged_counters: dict[int | str, dict[str, float]] = {}
    merged_overflow: dict[int | str, bool] = {}
    for pr in preset_results.values():
        current: dict[int | str, str] = {}
        for layer in pr.layers:
            _record_identity(current, layer.id, layer.op)
        _check_identities(identities, current)
        identities = current if identities is None else identities
        for layer in pr.layers:
            counters = merged_counters.setdefault(layer.id, {})
            for key, val in layer.counters.items():
                counters.setdefault(key, val)
            merged_overflow[layer.id] = merged_overflow.get(layer.id, False) or layer.overflow

    result = [
        LayerResult(
            id=layer_id,
            op=op,
            counters=merged_counters[layer_id],
            cycles=merged_counters[layer_id].get(_CYCLES_COL),
            overflow=merged_overflow[layer_id],
        )
        for layer_id, op in (identities or {}).items()
    ]

    return result


def _infer_group(preset_name: str) -> str:
    """Derive the compute-unit group from a preset/pass name.

    New-style pass names use ``<group>_<index>`` (e.g. ``mve_0``,
    ``ethos_npu_0``). Legacy preset names are mapped directly.
    """
    # New convention: group_index (group names may contain underscores)
    m = re.match(r"^([a-z_]+)_\d+$", preset_name)
    if m:
        return m.group(1)
    # Legacy preset names map 1:1
    return preset_name


def _group_presets(
    preset_results: dict[str, PresetResult],
) -> dict[str, list[LayerResult]]:
    """Merge presets that belong to the same compute-unit group.

    Returns a dict mapping group name → list of merged LayerResult.
    Multiple passes for the same group (e.g. ``mve_0``, ``mve_1``) are
    merged together so the result contains all counters from all passes.
    """
    # Bucket presets by group
    group_presets: dict[str, dict[str, PresetResult]] = {}
    for name, pr in preset_results.items():
        if name.startswith("_"):
            continue
        group = _infer_group(name)
        group_presets.setdefault(group, {})[name] = pr

    groups: dict[str, list[LayerResult]] = {}
    for group, prs in group_presets.items():
        groups[group] = _merge_presets(prs)

    return groups
