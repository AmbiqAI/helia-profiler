"""Typed reader and canonical writer for ``summary.json``.

``RunSummary.from_dict`` accepts the current schema identity and version.
Root and typed-section fields that are not recognized are retained in
``extras`` for inspection; ``to_dict`` omits those extras. Untyped nested
mappings are carried through. Optional measurements may remain absent.
Properties provide unit conversions and gate-drift interpretation.

``report.summary`` assembles the producer's data and checks that its rendered
form is unchanged after passing through this model. This protects emission
order, absent-field conventions and values from reader coercion or omission.

This module imports neither ``evaluation`` nor ``report``: both consume these
result types. Schema history and reader boundaries are documented at
https://ambiqai.github.io/helia-profiler/reference/run-summary-schema/
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..platform.provenance import PlatformSnapshot
from .serde import to_float, to_int

RUN_SUMMARY_SCHEMA = "hpx.run-summary"
#: Current summary format; historical changes are in the schema reference above.
RUN_SUMMARY_SCHEMA_VERSION = 25


def _require_current_summary(data: Mapping[str, Any]) -> None:
    version = data.get("schema_version")
    if type(version) is not int or version != RUN_SUMMARY_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported run summary version: {version!r}; this heliaPROFILER reads "
            f"version {RUN_SUMMARY_SCHEMA_VERSION}, so read the result with the HPX "
            "release that wrote it"
        )
    if data.get("schema") != RUN_SUMMARY_SCHEMA:
        raise ValueError(f"Expected summary schema {RUN_SUMMARY_SCHEMA!r}")


__all__ = [
    "RUN_SUMMARY_SCHEMA",
    "RUN_SUMMARY_SCHEMA_VERSION",
    "BinarySection",
    "LatencySection",
    "MemorySection",
    "PowerSection",
    "RunSummary",
    "load_run_summary",
]


def _put(target: dict[str, Any], key: str, value: Any) -> None:
    """Emit ``key`` unless the value is ``None`` (absent-field convention)."""
    if value is not None:
        target[key] = value


@dataclass(frozen=True)
class MemorySection:
    """``summary["memory"]`` — firmware-reported model memory figures."""

    arena_size: int | None = None
    allocated_arena: int | None = None
    model_size: int | None = None
    num_tensors: int | None = None
    input_size: int | None = None
    output_size: int | None = None
    #: Unrecognized fields from an admitted document, retained for inspection only.
    extras: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        _put(out, "arena_size", self.arena_size)
        _put(out, "allocated_arena", self.allocated_arena)
        _put(out, "model_size", self.model_size)
        _put(out, "num_tensors", self.num_tensors)
        _put(out, "input_size", self.input_size)
        _put(out, "output_size", self.output_size)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MemorySection:
        known = {
            "arena_size",
            "allocated_arena",
            "model_size",
            "num_tensors",
            "input_size",
            "output_size",
        }
        return cls(
            arena_size=to_int(data.get("arena_size")),
            allocated_arena=to_int(data.get("allocated_arena")),
            model_size=to_int(data.get("model_size")),
            num_tensors=to_int(data.get("num_tensors")),
            input_size=to_int(data.get("input_size")),
            output_size=to_int(data.get("output_size")),
            extras={k: v for k, v in data.items() if k not in known},
        )


@dataclass(frozen=True)
class BinarySection:
    """``summary["binary"]`` — ELF section byte totals."""

    #: Optional so a partial or unparseable foreign block reads as absent
    #: fields, never as fabricated zero-byte sections. The producer always
    #: supplies all four.
    text: int | None = None
    data: int | None = None
    bss: int | None = None
    total: int | None = None
    #: Emitted only when truthy.
    reserved: int | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        _put(out, "text", self.text)
        _put(out, "data", self.data)
        _put(out, "bss", self.bss)
        _put(out, "total", self.total)
        if self.reserved:
            out["reserved"] = self.reserved
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BinarySection:
        known = {"text", "data", "bss", "total", "reserved"}
        return cls(
            text=to_int(data.get("text")),
            data=to_int(data.get("data")),
            bss=to_int(data.get("bss")),
            total=to_int(data.get("total")),
            reserved=to_int(data.get("reserved")),
            extras={k: v for k, v in data.items() if k not in known},
        )


@dataclass(frozen=True)
class LatencySection:
    """``summary["latency"]`` — host timing plus device-reported windows.

    Field order is emission order, covering both the with- and
    without-host-timing cases.
    """

    #: JSON numbers carried VERBATIM: the producer writes ints for the
    #: device fields, but a tolerant reader must not round what an older or
    #: foreign artifact wrote -- coercion belongs at the consumer.
    capture_duration_s: float | int | None = None
    hpx_start_latency_s: float | int | None = None
    protocol_duration_s: float | int | None = None
    boot_phases_s: Mapping[str, float] | None = None
    device_profiled_infer_count: float | int | None = None
    device_profiled_infer_total_us: float | int | None = None
    device_profiled_infer_avg_us: float | int | None = None
    clean_workload: str | None = None
    device_clean_infer_count: float | int | None = None
    device_clean_infer_total_cycles: float | int | None = None
    device_clean_infer_avg_cycles: float | int | None = None
    device_clean_infer_avg_us: float | int | None = None
    device_clean_stalled_iters: float | int | None = None
    device_clean_partial_iters: float | int | None = None
    device_clean_ref_cycles: float | int | None = None
    device_clean_dwt_rate_cyc: float | int | None = None
    device_clean_dwt_rate_us: float | int | None = None
    device_clean_attach_wait_us: float | int | None = None
    #: Under ``profiling.dcache_emulate_kb``: filler cycles already taken out
    #: of the clean window's and the profiled runs' totals.
    device_clean_filler_cycles: float | int | None = None
    device_profiled_filler_cycles: float | int | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        _put(out, "capture_duration_s", self.capture_duration_s)
        _put(out, "hpx_start_latency_s", self.hpx_start_latency_s)
        _put(out, "protocol_duration_s", self.protocol_duration_s)
        _put(out, "boot_phases_s", self.boot_phases_s)
        _put(out, "device_profiled_infer_count", self.device_profiled_infer_count)
        _put(out, "device_profiled_infer_total_us", self.device_profiled_infer_total_us)
        _put(out, "device_profiled_infer_avg_us", self.device_profiled_infer_avg_us)
        _put(out, "device_clean_infer_count", self.device_clean_infer_count)
        _put(out, "device_clean_infer_total_cycles", self.device_clean_infer_total_cycles)
        _put(out, "device_clean_infer_avg_cycles", self.device_clean_infer_avg_cycles)
        _put(out, "device_clean_infer_avg_us", self.device_clean_infer_avg_us)
        _put(out, "device_clean_stalled_iters", self.device_clean_stalled_iters)
        _put(out, "device_clean_partial_iters", self.device_clean_partial_iters)
        _put(out, "device_clean_ref_cycles", self.device_clean_ref_cycles)
        _put(out, "device_clean_dwt_rate_cyc", self.device_clean_dwt_rate_cyc)
        _put(out, "device_clean_dwt_rate_us", self.device_clean_dwt_rate_us)
        _put(out, "device_clean_attach_wait_us", self.device_clean_attach_wait_us)
        _put(out, "device_clean_filler_cycles", self.device_clean_filler_cycles)
        _put(out, "device_profiled_filler_cycles", self.device_profiled_filler_cycles)
        _put(out, "clean_workload", self.clean_workload)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LatencySection:
        known = {
            "capture_duration_s",
            "hpx_start_latency_s",
            "protocol_duration_s",
            "boot_phases_s",
            "device_profiled_infer_count",
            "device_profiled_infer_total_us",
            "device_profiled_infer_avg_us",
            "clean_workload",
            "device_clean_infer_count",
            "device_clean_infer_total_cycles",
            "device_clean_infer_avg_cycles",
            "device_clean_infer_avg_us",
            "device_clean_stalled_iters",
            "device_clean_partial_iters",
            "device_clean_ref_cycles",
            "device_clean_dwt_rate_cyc",
            "device_clean_dwt_rate_us",
            "device_clean_attach_wait_us",
            "device_clean_filler_cycles",
            "device_profiled_filler_cycles",
        }
        return cls(
            capture_duration_s=data.get("capture_duration_s"),
            hpx_start_latency_s=data.get("hpx_start_latency_s"),
            protocol_duration_s=data.get("protocol_duration_s"),
            boot_phases_s=data.get("boot_phases_s"),
            device_profiled_infer_count=data.get("device_profiled_infer_count"),
            device_profiled_infer_total_us=data.get("device_profiled_infer_total_us"),
            device_profiled_infer_avg_us=data.get("device_profiled_infer_avg_us"),
            clean_workload=(
                data["clean_workload"] if isinstance(data.get("clean_workload"), str) else None
            ),
            device_clean_infer_count=data.get("device_clean_infer_count"),
            device_clean_infer_total_cycles=data.get("device_clean_infer_total_cycles"),
            device_clean_infer_avg_cycles=data.get("device_clean_infer_avg_cycles"),
            device_clean_infer_avg_us=data.get("device_clean_infer_avg_us"),
            device_clean_stalled_iters=data.get("device_clean_stalled_iters"),
            device_clean_partial_iters=data.get("device_clean_partial_iters"),
            device_clean_ref_cycles=data.get("device_clean_ref_cycles"),
            device_clean_dwt_rate_cyc=data.get("device_clean_dwt_rate_cyc"),
            device_clean_dwt_rate_us=data.get("device_clean_dwt_rate_us"),
            device_clean_attach_wait_us=data.get("device_clean_attach_wait_us"),
            device_clean_filler_cycles=data.get("device_clean_filler_cycles"),
            device_profiled_filler_cycles=data.get("device_profiled_filler_cycles"),
            extras={k: v for k, v in data.items() if k not in known},
        )

    @property
    def best_latency_avg_us(self) -> float | None:
        """The per-inference latency a consumer should headline.

        Clean-window first (the deliberate measurement), profiled average as
        the fallback — the precedence the validation runner has always
        applied, now stated once.
        """
        clean = to_float(self.device_clean_infer_avg_us)
        if clean is not None:
            return clean
        return to_float(self.device_profiled_infer_avg_us)


@dataclass(frozen=True)
class PowerSection:
    """``summary["power"]`` — instrument metrics plus the gate verdict render.

    Field order is emission order. Nested mappings retain their recorded keys
    and values; their contents are not converted into typed sections.
    """

    avg_current_a: float | None = None
    avg_power_w: float | None = None
    peak_current_a: float | None = None
    energy_j: float | None = None
    capture_duration_s: float | None = None
    measurement_scope: str | None = None
    clean_workload: str | None = None
    firmware_code_fingerprint: str | None = None
    observation_mode: str | None = None
    integrity: str | None = None
    gate_failure: Mapping[str, Any] | None = None
    #: Optional[bool]: ``False`` is a real, emitted value (a missing gate
    #: edge); ``None`` means the capture never recorded the field.
    gate_rise_observed: bool | None = None
    gate_fall_observed: bool | None = None
    gpi_poll_count: int | None = None
    stat_packets: int | None = None
    capture_window_s: float | None = None
    gating_diagnostics: Mapping[str, Any] | None = None
    window_clock_ceiling: Mapping[str, Any] | None = None
    terminal: Mapping[str, Any] | None = None
    on_device_summary: Mapping[str, Any] | None = None
    sync_input_index: int | None = None
    gating_method: str | None = None
    power_firmware: str | None = None
    target_lifecycle: Mapping[str, Any] | None = None
    sync: Mapping[str, Any] | None = None
    sync_timing_s: Mapping[str, Any] | None = None
    gate_duration_integrity: Mapping[str, Any] | None = None
    power_plan: Mapping[str, Any] | None = None
    short_gate_pulses_ignored: int | None = None
    short_gate_pulse_diagnostics: Mapping[str, Any] | None = None
    gated_window_count: int | None = None
    per_inference_metrics_omitted: str | None = None
    median_current_a: float | None = None
    p95_current_a: float | None = None
    p99_current_a: float | None = None
    peak_current_p99_a: float | None = None
    median_power_w: float | None = None
    p95_power_w: float | None = None
    p99_power_w: float | None = None
    gated_window_expected_duration_s: float | None = None
    gated_window_duration_ratio: float | None = None
    #: ``True`` or absent — the writer never emits ``False``.
    gated_window_duration_suspect: bool | None = None
    gated_window_reference_drift: str | None = None
    energy_per_inference_j: float | None = None
    inferences_per_joule: float | None = None
    active_window_estimated_duration_s: float | None = None
    active_window_estimated_energy_j: float | None = None
    active_window_estimate_method: str | None = None
    active_window_estimated_energy_per_inference_j: float | None = None
    active_window_estimated_inferences_per_joule: float | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    negative_current_diagnostic: bool | None = None

    _KNOWN = (
        "avg_current_a",
        "avg_power_w",
        "peak_current_a",
        "energy_j",
        "capture_duration_s",
        "measurement_scope",
        "clean_workload",
        "firmware_code_fingerprint",
        "observation_mode",
        "integrity",
        "gate_failure",
        "gate_rise_observed",
        "gate_fall_observed",
        "gpi_poll_count",
        "stat_packets",
        "capture_window_s",
        "gating_diagnostics",
        "window_clock_ceiling",
        "negative_current_diagnostic",
        "terminal",
        "on_device_summary",
        "sync_input_index",
        "gating_method",
        "power_firmware",
        "target_lifecycle",
        "sync",
        "sync_timing_s",
        "gate_duration_integrity",
        "power_plan",
        "short_gate_pulses_ignored",
        "short_gate_pulse_diagnostics",
        "gated_window_count",
        "per_inference_metrics_omitted",
        "median_current_a",
        "p95_current_a",
        "p99_current_a",
        "peak_current_p99_a",
        "median_power_w",
        "p95_power_w",
        "p99_power_w",
        "gated_window_expected_duration_s",
        "gated_window_duration_ratio",
        "gated_window_duration_suspect",
        "gated_window_reference_drift",
        "energy_per_inference_j",
        "inferences_per_joule",
        "active_window_estimated_duration_s",
        "active_window_estimated_energy_j",
        "active_window_estimate_method",
        "active_window_estimated_energy_per_inference_j",
        "active_window_estimated_inferences_per_joule",
    )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in self._KNOWN:
            _put(out, key, getattr(self, key))
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PowerSection:
        known = set(cls._KNOWN)
        kwargs: dict[str, Any] = {key: data.get(key) for key in cls._KNOWN}
        kwargs["clean_workload"] = (
            data["clean_workload"] if isinstance(data.get("clean_workload"), str) else None
        )
        return cls(
            **kwargs,
            extras={k: v for k, v in data.items() if k not in known},
        )

    # -- derived readings, interpreted once for every consumer --

    @property
    def energy_uj(self) -> float | None:
        """Total gated energy in µJ."""
        value = to_float(self.energy_j)
        return value * 1e6 if value is not None else None

    @property
    def avg_current_ma(self) -> float | None:
        value = to_float(self.avg_current_a)
        return value * 1e3 if value is not None else None

    @property
    def avg_power_mw(self) -> float | None:
        value = to_float(self.avg_power_w)
        return value * 1e3 if value is not None else None

    @property
    def peak_current_ma(self) -> float | None:
        value = to_float(self.peak_current_a)
        return value * 1e3 if value is not None else None

    @property
    def energy_per_inference_uj(self) -> float | None:
        value = to_float(self.energy_per_inference_j)
        return value * 1e6 if value is not None else None

    @property
    def gate_duration_integrity_valid(self) -> bool | None:
        blob = self.gate_duration_integrity
        if isinstance(blob, Mapping) and "valid" in blob:
            return bool(blob["valid"])
        return None

    @property
    def gate_failure_kind(self) -> str | None:
        blob = self.gate_failure
        if isinstance(blob, Mapping) and blob.get("kind") is not None:
            return str(blob["kind"])
        return None

    @property
    def gate_duration_unarbitrated_failure(self) -> bool:
        """The est*count band failed with nothing to reclassify it.

        True when the gate failed and the firmware's own window clock did
        not confirm it via ``gated_window_reference_drift`` (which marks a
        stale reference, not a bad capture).
        """
        return (
            self.gate_duration_integrity_valid is False
            and self.gated_window_reference_drift is None
        )


@dataclass(frozen=True)
class RunSummary:
    """The ``summary.json`` artifact, typed. Field order is emission order."""

    engine: str
    layers: int
    #: Complete sum of per-layer cycles, or None when layer measurements are unavailable.
    #: Use :attr:`total_cycles_int` for a rounded reading.
    total_cycles: float | None
    overflow_detected: bool
    validity: str | None = None
    issues: tuple[Mapping[str, Any], ...] = ()
    schema: str = RUN_SUMMARY_SCHEMA
    schema_version: int = RUN_SUMMARY_SCHEMA_VERSION
    compatibility: Mapping[str, Any] | None = None
    dependencies: Mapping[str, Any] | None = None
    #: The run's ``RunIdentity.to_dict()``; absent before schema v14.
    identity: Mapping[str, Any] | None = None
    #: The run's ``Conditions.to_dict()``; absent before schema v20.
    conditions: Mapping[str, Any] | None = None
    platform_provenance: PlatformSnapshot | None = field(default=None, kw_only=True)
    top_layers: tuple[Mapping[str, Any], ...] = ()
    memory: MemorySection | None = None
    psram: Mapping[str, Any] | None = None
    memory_plan: Mapping[str, Any] | None = None
    memory_regions: Mapping[str, Any] | None = None
    memory_reconciliation: Mapping[str, Any] | None = None
    binary: BinarySection | None = None
    cache: Mapping[str, Any] | None = None
    model_analysis: Mapping[str, Any] | None = None
    power: PowerSection | None = None
    latency: LatencySection | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)
    per_layer_profiling: bool = field(default=True, kw_only=True)

    @property
    def total_cycles_int(self) -> int | None:
        if not self.total_cycles:
            return None
        return to_int(self.total_cycles)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": self.schema,
            "schema_version": self.schema_version,
            "engine": self.engine,
            "layers": self.layers,
            "total_cycles": self.total_cycles,
            "overflow_detected": self.overflow_detected,
        }
        if not self.per_layer_profiling:
            out["per_layer_profiling"] = False
        _put(out, "compatibility", self.compatibility)
        _put(out, "dependencies", self.dependencies)
        _put(out, "identity", self.identity)
        if self.platform_provenance is not None:
            out["platform_provenance"] = self.platform_provenance.to_dict()
        _put(out, "conditions", self.conditions)
        out["top_layers"] = list(self.top_layers)
        if self.memory is not None:
            memory = self.memory.to_dict()
            if memory:
                out["memory"] = memory
        _put(out, "psram", self.psram)
        _put(out, "memory_plan", self.memory_plan)
        _put(out, "memory_regions", self.memory_regions)
        _put(out, "memory_reconciliation", self.memory_reconciliation)
        if self.binary is not None:
            out["binary"] = self.binary.to_dict()
        _put(out, "cache", self.cache)
        _put(out, "model_analysis", self.model_analysis)
        if self.power is not None:
            out["power"] = self.power.to_dict()
        if self.latency is not None:
            latency = self.latency.to_dict()
            if latency:
                out["latency"] = latency
        _put(out, "validity", self.validity)
        out["issues"] = list(self.issues)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunSummary:
        _require_current_summary(data)
        per_layer = data.get("per_layer_profiling", True)
        if type(per_layer) is not bool:
            raise ValueError("per_layer_profiling must be a boolean")
        if not per_layer and (data.get("layers") != 0 or data.get("total_cycles") is not None):
            raise ValueError("Model-only summaries cannot contain per-layer measurements")
        known = {
            "schema",
            "schema_version",
            "engine",
            "layers",
            "total_cycles",
            "overflow_detected",
            "per_layer_profiling",
            "compatibility",
            "dependencies",
            "identity",
            "conditions",
            "platform_provenance",
            "top_layers",
            "memory",
            "psram",
            "memory_plan",
            "memory_regions",
            "memory_reconciliation",
            "binary",
            "cache",
            "model_analysis",
            "power",
            "latency",
            "validity",
            "issues",
        }
        memory = data.get("memory")
        binary = data.get("binary")
        power = data.get("power")
        latency = data.get("latency")
        return cls(
            engine=str(data.get("engine", "")),
            layers=to_int(data.get("layers")) or 0,
            total_cycles=data.get("total_cycles"),
            overflow_detected=bool(data.get("overflow_detected", False)),
            per_layer_profiling=per_layer,
            validity=(str(data["validity"]) if data.get("validity") is not None else None),
            issues=_tuple_of_mappings(data.get("issues")),
            schema=str(data.get("schema", RUN_SUMMARY_SCHEMA)),
            schema_version=RUN_SUMMARY_SCHEMA_VERSION,
            compatibility=data.get("compatibility"),
            dependencies=data.get("dependencies"),
            identity=data.get("identity"),
            conditions=data.get("conditions"),
            platform_provenance=PlatformSnapshot.from_dict(data["platform_provenance"])
            if data.get("platform_provenance") is not None
            else None,
            top_layers=_tuple_of_mappings(data.get("top_layers")),
            memory=(MemorySection.from_dict(memory) if isinstance(memory, Mapping) else None),
            psram=data.get("psram"),
            memory_plan=data.get("memory_plan"),
            memory_regions=data.get("memory_regions"),
            memory_reconciliation=data.get("memory_reconciliation"),
            binary=(BinarySection.from_dict(binary) if isinstance(binary, Mapping) else None),
            cache=data.get("cache"),
            model_analysis=data.get("model_analysis"),
            power=(PowerSection.from_dict(power) if isinstance(power, Mapping) else None),
            latency=(LatencySection.from_dict(latency) if isinstance(latency, Mapping) else None),
            extras={k: v for k, v in data.items() if k not in known},
        )


def load_run_summary(path: str | Path) -> RunSummary:
    """Load a current-version ``summary.json`` from disk.

    Raises ``OSError``/``json.JSONDecodeError``/``ValueError`` for an
    unreadable, non-object or unsupported-schema document — the caller decides what a broken
    artifact means (the validation runner fails the case; a report viewer
    might not).
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"summary.json is not a JSON object: {path}")
    return RunSummary.from_dict(data)


def _tuple_of_mappings(value: Any) -> tuple[Mapping[str, Any], ...]:
    """Tolerant list-of-objects read: anything else is an empty tuple."""
    if isinstance(value, list):
        return tuple(item for item in value if isinstance(item, Mapping))
    return ()
