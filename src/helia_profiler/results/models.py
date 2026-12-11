"""Typed result models for profiling data.

Structured data flowing between pipeline stages, capture, and reports uses
typed dataclasses. Core measurement records are frozen against field
reassignment, while run metadata is intentionally enriched by pipeline stages.

Nested dynamic collections remain mutable for compatibility and efficient
capture assembly. In particular, PMU counter names, engine extensions, power
samples, and metadata are open-ended. Public consumers should treat returned
collections as read-only; structural deep immutability is not currently part
of the API contract.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..deps.compatibility import CompatibilityResolution
from ..engines import EngineType
from ..modelcost.layer_attribution import source_index_from_op
from ..placement import MemoryRegion
from ..platform.linker.model import LinkerVerification
from ..platform.provenance import PlatformSnapshot
from ..power.base import PowerResult
from .transfer import TransferDiagnostic, TransferEvidence

RUN_METADATA_SCHEMA = "hpx.run-metadata"
RUN_METADATA_SCHEMA_VERSION = 3

if TYPE_CHECKING:
    from ..evaluation import RunEvaluation
    from ..identity import RunIdentity
    from .artifacts import OnDevicePowerSummary, PowerObservation, PowerTerminalRecord
    from .dependencies import DependencyProvenance


class ConsumerKind(StrEnum):
    """Logical role of a :class:`MemoryConsumer` entry."""

    ARENA = "arena"
    WEIGHTS = "weights"
    CODE = "code"
    STACK = "stack"
    OTHER = "other"


@dataclass(frozen=True)
class LayerResult:
    """Profiling result for a single model layer (averaged across iterations).

    ``source_index`` is the ORIGINAL tflite operator index this measured
    layer corresponds to, when the op label carries one. ``id`` is
    the firmware's execution position, which on AOT engines is NOT the
    original index — helia-aot skips ops without renumbering.
    """

    id: int | str
    op: str
    counters: dict[str, float] = field(default_factory=dict)
    cycles: float | None = None
    overflow: bool = False
    source_index: int | None = None

    def __post_init__(self) -> None:
        if self.source_index is None:
            derived = source_index_from_op(self.op)
            if derived is not None:
                object.__setattr__(self, "source_index", derived)


def total_layer_cycles(layers: Sequence[LayerResult]) -> float | None:
    """Return a complete sum; absent layers or cycles are not a measured zero."""
    if not layers:
        return None
    total = 0.0
    for layer in layers:
        if layer.cycles is None:
            return None
        total += layer.cycles
    return total


@dataclass(frozen=True)
class PresetResult:
    """Results for a single PMU counter preset (e.g. ``basic_cpu``)."""

    name: str
    header: list[str] = field(default_factory=list)
    iterations: list[list[LayerResult]] = field(default_factory=list)
    layers: list[LayerResult] = field(default_factory=list)


@dataclass(frozen=True)
class PsramInfo:
    """PSRAM state and timing diagnostics reported by ``nsx-psram``."""

    size_bytes: int
    clock_hz: int
    capabilities: int
    state: int
    last_init_status: int
    xip_enabled: bool
    timing_status: int
    rxdqs_delay: int


#: Largest relative difference between an on-device clock reading and the clock
#: the host assumed that still counts as agreement. The STIMER probe is quantized
#: to one 32.768 kHz tick over its ~17 ms window (~0.2%), so the margin covers
#: core-oscillator (HFRC) trim; a perf mode that did not engage is off by a multiple.
DEVICE_CLOCK_TOLERANCE = 0.05


@dataclass(frozen=True)
class FirmwareMeta:
    """Metadata reported by the profiler firmware at startup.

    All fields are optional because older firmware versions may not report
    every field.
    """

    model_size: int | None = None
    arena_size: int | None = None
    allocated_arena: int | None = None
    input_size: int | None = None
    output_size: int | None = None
    num_tensors: int | None = None
    num_inputs: int | None = None
    num_outputs: int | None = None
    num_presets: int | None = None
    #: Firmware's ``SystemCoreClock`` (Hz), set from the host's clock choice.
    system_clock_hz: int | None = None
    profiled_infer_count: int | None = None
    profiled_infer_total_us: int | None = None
    profiled_infer_avg_us: int | None = None
    #: Clean end-to-end inference timing measured with per-layer
    #: instrumentation disabled, under the configured data-cache policy.
    #: Cycles are DWT core cycles,
    #: directly comparable to the per-layer ``cycles`` sum.
    clean_infer_count: int | None = None
    clean_infer_total_cycles: int | None = None
    clean_infer_avg_cycles: int | None = None
    clean_infer_avg_us: int | None = None
    #: Clean-window iterations whose DWT delta came back as exactly zero
    #: (``HPX_CLEAN_STALLED_ITERS``) -- a frozen cycle counter.  An inference
    #: cannot take zero core cycles, so any non-zero value means the counter
    #: stopped mid-window and the timing above is short by those iterations.
    clean_stalled_iters: int | None = None
    #: Clean-window iterations whose delta was non-zero but below the
    #: firmware's warm-derived floor (``HPX_CLEAN_PARTIAL_ITERS``) -- a counter
    #: that kept advancing far too slowly rather than stopping. Such deltas
    #: pass the zero test, so they are counted separately.
    clean_partial_iters: int | None = None
    #: The warm per-inference cycle count that floor was derived from
    #: (``HPX_CLEAN_REF_CYCLES``), so the threshold is auditable from the
    #: capture rather than taken on trust.
    #:
    #: For all three: ``None`` means the firmware did not report it -- either a
    #: build whose window is not DWT-timed per-iteration (Apollo5 / STIMER, or
    #: the busy_loop probe), or firmware predating the check.  Absence is
    #: "unknown", never "healthy".  See
    #: ``power.clean_window.assess_clean_window_stall``.
    clean_ref_cycles: int | None = None
    #: DWT cycles counted across the firmware's ``HPX_CLEAN_DWT_RATE_US``
    #: calibration interval (``HPX_CLEAN_DWT_RATE_CYC``), timed by
    #: nsx_delay_us's BOOTROM cycle loop -- a clock that shares none of DWT's
    #: dependencies.  The only clean-window check whose reference is not itself
    #: DWT, and so the only one that can see a uniform slowdown.
    clean_dwt_rate_cyc: int | None = None
    clean_dwt_rate_us: int | None = None
    #: Microseconds the firmware spent waiting for the host debug probe to
    #: attach before opening the window (``HPX_CLEAN_ATTACH_WAIT_US``).  0 means
    #: the host was already draining RTT; a value at the budget means the wait
    #: timed out and the detectors above are the only cover for that run.
    clean_attach_wait_us: int | None = None
    #: Under ``profiling.dcache_emulate_kb``, the filler cycles the clean
    #: window (``HPX_CLEAN_FILLER_CYCLES``) and the profiled runs
    #: (``HPX_PROFILED_FILLER_CYCLES``) took out of their totals; ``None``
    #: otherwise.
    clean_filler_cycles: int | None = None
    profiled_filler_cycles: int | None = None
    psram: PsramInfo | None = None
    presets: tuple[str, ...] = ()
    #: Core clock (Hz) measured on-device against STIMER.
    measured_clock_hz: int | None = None
    #: Data-cache policy reported by the firmware (``on``, ``off`` or
    #: ``emulated:<bytes>``); absent in older streams.
    dcache: str | None = None
    #: False for an explicitly model-only capture; absent in older streams.
    per_layer_profiling: bool | None = None

    @property
    def reported_model_bytes(self) -> int | None:
        """``model_size`` when it is a usable byte count, else ``None``.

        The wire parser keeps an unparseable ``HPX_MODEL_SIZE`` as the raw
        string it received, so a corrupted or foreign line reaches consumers
        as text. Anything that needs a number asks here instead of assuming;
        the raw value stays on ``model_size`` so diagnostics can still quote
        what the device actually said.
        """
        value = self.model_size
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value


#: The data-cache policies a ``cache_regime`` can describe: on, or a smaller emulated cache.
_CACHED_POLICY = re.compile(r"on|emulated:[1-9][0-9]*")


@dataclass(frozen=True)
class Conditions:
    """The board conditions a run's measurements refer to.

    Derived once, when the report is written, from the frozen configuration
    and the capture; readers take the recorded facts rather than deriving
    them again. The field names match heliaOptimus's ``Conditions`` so a
    calibration table written from a run prices a plan made under the same
    conditions.

    Attributes:
        target: heliaAOT's canonical name for the board profiled.
        cpu_hz: The configured core clock. The on-device measurement
            jitters from run to run and stays in ``firmware.measured_clock_hz``.
        weights_memory: The memory hpx placed the model's constants in, as a
            lowercase heliaAOT memory type (``dtcm``, ``sram``, ``mram``,
            ``psram``); ``None`` when hpx set no placement rule for them.
        weights_cache: The reported data-cache policy: ``on``, ``off``, or
            ``emulated:<bytes>`` when a filler left that many bytes of the
            cache to the model at each operator start.
            For captures without a reported policy, HPX uses the target’s D-cache capability.
        external_memory_clock: The PSRAM interface clock in MHz; ``None``
            when the run used no PSRAM.
        cache_regime: Constant-cache preparation for each instrumented run, when recorded.
        application_load: What else the core ran during the capture; ``none``
            for every run this release makes.
    """

    target: str
    cpu_hz: int | None = None
    weights_memory: str | None = None
    weights_cache: str = "on"
    external_memory_clock: int | None = None
    application_load: str = "none"
    cache_regime: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form; ``external_memory_clock`` is absent without PSRAM."""
        out: dict[str, Any] = {
            "target": self.target,
            "cpu_hz": self.cpu_hz,
            "weights_memory": self.weights_memory,
            "weights_cache": self.weights_cache,
        }
        if self.external_memory_clock is not None:
            out["external_memory_clock"] = self.external_memory_clock
        out["application_load"] = self.application_load
        if self.cache_regime is not None:
            out["cache_regime"] = self.cache_regime
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Conditions:
        """Read a recorded ``conditions`` block.

        Raises:
            ValueError: when a field is missing or has the wrong type.
        """
        target = data.get("target")
        if not isinstance(target, str) or not target:
            raise ValueError("conditions.target must be a non-empty string")
        cpu_hz = data.get("cpu_hz")
        if cpu_hz is not None and (isinstance(cpu_hz, bool) or not isinstance(cpu_hz, int)):
            raise ValueError("conditions.cpu_hz must be an integer or null")
        weights_memory = data.get("weights_memory")
        if weights_memory is not None and not isinstance(weights_memory, str):
            raise ValueError("conditions.weights_memory must be a string or null")
        clock = data.get("external_memory_clock")
        if clock is not None and (isinstance(clock, bool) or not isinstance(clock, int)):
            raise ValueError("conditions.external_memory_clock must be an integer when present")
        weights_cache = data.get("weights_cache", "on")
        application_load = data.get("application_load", "none")
        if not isinstance(weights_cache, str) or not isinstance(application_load, str):
            raise ValueError("conditions.weights_cache and application_load must be strings")
        regime = data.get("cache_regime")
        if "cache_regime" in data and (
            regime not in ("cold", "warm") or not _CACHED_POLICY.fullmatch(weights_cache)
        ):
            raise ValueError(
                "conditions.cache_regime requires cold or warm and weights_cache on or "
                "emulated:<bytes>"
            )
        return cls(
            cache_regime=regime,
            target=target,
            cpu_hz=cpu_hz,
            weights_memory=weights_memory,
            weights_cache=weights_cache,
            external_memory_clock=clock,
            application_load=application_load,
        )


@dataclass(frozen=True)
class PmuResult:
    """Complete PMU profiling result across all presets."""

    meta: FirmwareMeta
    presets: dict[str, PresetResult] = field(default_factory=dict)
    layers: list[LayerResult] = field(default_factory=list)
    overflow_detected: bool = False
    #: Per-compute-unit merged layers.  Keys are group names (``cpu``,
    #: ``mve``, ``memory``, …).  Each value is a list of LayerResult whose
    #: ``counters`` contain all columns for that compute unit, merged
    #: across multiple firmware passes.
    groups: dict[str, list[LayerResult]] = field(default_factory=dict)
    #: Exact model-only stream, retaining optional tensor digests and diagnostics.
    raw_output: tuple[str, ...] = ()
    transfer_evidence: tuple[TransferEvidence, ...] = ()
    transfer_diagnostics: tuple[TransferDiagnostic, ...] = ()


@dataclass
class TimingInfo:
    """Host-observed wall-clock timings for a profiling capture."""

    capture_duration_s: float | None = None
    hpx_start_latency_s: float | None = None
    protocol_duration_s: float | None = None
    # Attributed breakdown of the boot/attach window into named phases
    # (e.g. ``reset``, ``sbl_settle``, ``attach``, ``control_block_scan``).
    # Lets the few unavoidable settle floors be inspected and tuned with data
    # instead of guesswork.  Currently populated for the RTT transport.
    phases: dict[str, float] | None = None


@dataclass
class PlatformInfo:
    """Resolved platform details (populated by stage 1)."""

    board: str = ""
    soc: str = ""
    core: str = ""
    pmu_tier: str = ""
    has_mve: bool = False
    profiling_backends: list[str] = field(default_factory=list)
    profiling_domains: list[str] = field(default_factory=list)
    cpu_clock_name: str = ""
    cpu_clock_mhz: int = 0
    cpu_perf_tier: str = ""
    #: Which linker family built the firmware -- "gnu" (gcc, ATfE: *.ld) or
    #: "armlink" (armclang: scatter). Measured memory used/free are only
    #: comparable WITHIN a family (GNU counts the floating stack inside the
    #: app extent; armlink's reservations sit outside it), so compare gates
    #: per-region rows on it. Computed by the same classifier the
    #: memory measurer uses, so the two artifact copies cannot disagree.
    #: ``None`` on older artifacts that did not record the link family.
    link_family: str | None = None


@dataclass
class ModelInfo:
    """Model file metadata (populated by stage 1)."""

    name: str = ""
    size_bytes: int = 0
    sha256: str = ""


@dataclass
class ToolchainInfo:
    """Build toolchain versions (populated by stage 4)."""

    compiler: str = ""
    compiler_version: str = ""
    cmake_version: str = ""


@dataclass
class EngineInfo:
    """Resolved inference-engine identity and version for one run."""

    type: str = ""
    version: str | None = None
    #: Compute backend the engine resolved (e.g. "cmsis_nn", "ethos_u");
    #: ``None`` when the engine has no backend notion.
    backend: str | None = None
    #: The sha256 of the configuration the engine's compiler received, less
    #: ``optimization.<knob>`` and ``operators[].optimization.<knob>`` for
    #: every knob heliaAOT registers, and the top-level keys it covers;
    #: ``None`` for an engine that compiles nothing.
    effective_config_sha256: str | None = None
    effective_config_keys: tuple[str, ...] | None = None
    #: The same digest less the constants' placement rules,
    #: ``optimization.plan`` and every ``memory.constraints[].max_size``, so two
    #: runs that differ only in where the weights sit record the same value.
    effective_config_pairing_sha256: str | None = None


@dataclass(frozen=True)
class BuildImage:
    """Identity of one binary a run actually built.

    Records output hashes and architecture flags alongside source provenance,
    so runs built from the same sources with different ISA flags can be
    distinguished by their recorded build evidence.

    ``architecture_flags`` maps each ISA-selecting flag to the number of
    configured translation units containing it, across the whole build tree
    including potentially unbuilt targets. Prebuilt-library flags are unavailable;
    the mapping is empty when the build left no compile database.

    ``sha256`` hashes the linked ELF, whose debug info names host paths.
    ``flash_sha256`` hashes the flat ``.bin`` image the probe writes, which
    does not; it is ``None`` when the build left no such image.
    """

    role: str = ""
    target_name: str = ""
    binary_name: str = ""
    sha256: str = ""
    size_bytes: int = 0
    architecture_flags: dict[str, int] = field(default_factory=dict)
    translation_units: int = 0
    flash_sha256: str | None = None


@dataclass
class RunMetadata:
    """Accumulated run metadata — enriched by stages, consumed by reports."""

    hpx_version: str = ""
    run_id: str = ""
    timestamp: str = ""
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    platform: PlatformInfo | None = None
    platform_provenance: PlatformSnapshot | None = field(default=None, kw_only=True)
    linker_verifications: tuple[LinkerVerification, ...] = field(default=(), kw_only=True)
    model: ModelInfo | None = None
    toolchain: ToolchainInfo | None = None
    #: One entry per built target ("profile", "power"). Appended as each
    #: build stage completes, so a power run records both images.
    build_images: tuple[BuildImage, ...] = ()
    engine: EngineInfo | None = None
    firmware: FirmwareMeta | None = None
    memory_plan: "MemoryPlan | None" = None
    timing: TimingInfo | None = None
    compatibility: CompatibilityResolution | None = None
    dependencies: "DependencyProvenance | None" = None
    #: What ran, in the vocabulary fixture builds share. Set when the report
    #: is written, once the capture it hashes is complete.
    identity: "RunIdentity | None" = None
    #: The conditions the measurements refer to. Set when the report is
    #: written, from the frozen configuration and the capture.
    conditions: Conditions | None = None


@dataclass(frozen=True)
class BinarySections:
    """ELF binary section sizes (from ``arm-none-eabi-size``).

    ``bss`` counts zero-initialized state the program actually uses --
    including the stack, which is live memory whatever its section says.

    ``reserved`` is separate: the linker's ``.heap`` region, which NSX scripts
    size to whatever remained in the memory region rather than to a
    requirement, purely so ``_sbrk`` has a bounded area. Its size states
    leftover space, not need. ``size``'s Berkeley output folds it into bss,
    so reporting that value as live state would count unused heap capacity
    as program usage.

    ``total`` keeps the tool's own inclusive sum, so
    ``text + data + bss + reserved`` reconciles against it.
    """

    text: int = 0
    data: int = 0
    bss: int = 0
    total: int = 0
    reserved: int = 0


@dataclass(frozen=True)
class NsxModuleRef:
    """Reference to an NSX module needed by the profiler firmware build.

    A module is resolved one of two ways:

    * **Registry** (``local=False``) — NSX clones the module from its
      registered upstream (GitHub). ``project`` is the registry project
      name and ``ref`` optionally pins a tag/branch. ``path`` is unused.
    * **Local** (``local=True``) — hpx vendors the module on disk. ``path``
      is the source directory to copy into the app, and ``project`` (when
      set) selects the registry-derived install location so NSX's
      registry-aware lock can find it.
    """

    name: str
    path: Path
    version: str = ""
    local: bool = True
    project: str = ""
    #: ``None`` and ``""`` are distinct on purpose: the arm-cmsis-nn resolver
    #: passes an unset ``cmsis_nn_ref`` through as ``None``, and that None reaches
    #: the dependency-lock digest as ``null`` -- coercing to ``""`` would
    #: silently re-key every existing workspace digest. The default stays
    #: ``""`` for the same reason.
    ref: str | None = ""

    @classmethod
    def registry(
        cls, name: str, project: str, *, ref: str | None = "", version: str = ""
    ) -> NsxModuleRef:
        """A module NSX clones from its registered upstream project."""
        return cls(name=name, path=Path(), version=version, local=False, project=project, ref=ref)


@dataclass(frozen=True)
class MemoryConsumer:
    """One named thing that consumes bytes in a memory region.

    Examples: model weights, tensor arena, per-DTCM scratch, code/text.
    """

    name: str
    size: int
    kind: ConsumerKind = ConsumerKind.ARENA
    #: Optional linked-symbol hint for plan-vs-measured reconciliation.
    #: Set where the consumer name does not resemble its
    #: symbol (heliaAOT: consumer ``dtcm_scratch_arena_0`` vs symbol
    #: ``hpx_arena_dtcm_buffer``); the reconciler's name table covers the
    #: rest. Serialized only when present.
    symbol: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ConsumerKind):
            object.__setattr__(self, "kind", ConsumerKind(self.kind))


@dataclass(frozen=True)
class MemoryRegionUsage:
    """PLANNED usage for a single memory region (e.g. DTCM, MRAM).

    Part of the memory-plan DECISION RECORD: ``capacity`` is the SoC's
    declared size, except MRAM, which since run-summary schema v13 is the
    linker's application window where the SoC has a linked memory map; ``used``
    sums only what hpx itself placed. Since
    run-summary schema v3 the ``free``/``overflow`` properties are
    plan-time capacity checks (``plan_memory`` raises on oversubscription)
    and are NOT serialized — the measured truth is
    :class:`MeasuredRegion`, read from the linked ELF.
    """

    region: MemoryRegion
    capacity: int
    used: int
    consumers: tuple[MemoryConsumer, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.region, MemoryRegion):
            object.__setattr__(self, "region", MemoryRegion(str(self.region).upper()))

    @property
    def free(self) -> int:
        return max(0, self.capacity - self.used)

    @property
    def overflow(self) -> bool:
        return self.capacity > 0 and self.used > self.capacity


@dataclass(frozen=True)
class MemoryPlan:
    """Engine-agnostic memory plan for a single profiling run.

    Produced by the ``plan_memory`` stage by combining engine-specific
    knowledge (AOT arena regions, TFLM single-arena size, weight placement)
    with the SoC's physical memory layout.  Consumed by the report and by
    the firmware template generator for placement macros / linker hints.
    """

    engine: EngineType
    regions: tuple[MemoryRegionUsage, ...] = ()
    # Total model weight bytes (informational — where they go is in regions).
    model_weight_bytes: int = 0
    # True if ANY region is oversubscribed.  A run with overflow will
    # typically fail at build/flash/boot; the stage raises PlatformError
    # before that happens so the user gets a clear hint.
    has_overflow: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.engine, EngineType):
            object.__setattr__(self, "engine", EngineType(self.engine))

    def region(self, name: str | MemoryRegion) -> MemoryRegionUsage | None:
        key = MemoryRegion(str(name).upper()) if not isinstance(name, MemoryRegion) else name
        for r in self.regions:
            if r.region is key:
                return r
        return None


@dataclass(frozen=True)
class MeasuredRegion:
    """One region's MEASURED occupancy, read from the linked ELF.

    The counterpart to :class:`MemoryRegionUsage`: that one is the memory
    PLAN's decision record (what hpx intended, computed before any compiler
    ran); this one is what the linker actually did, computed from the
    binary's section inventory classified into the verified per-SoC windows
    (``platform.memory_map``). Since run-summary schema v3, saved summaries
    keep measured ``used``/``free``/``reserved`` here, separate from planned
    usage. The plan records intended consumers and capacity checks.

    ``window_*`` is the classification aperture; ``app_*`` is the link
    family's app extent inside it. ``used`` sums allocated, non-reserved
    sections inside the app extent (gcc's floating ``.stack`` included —
    live memory). ``reserved`` sums the linker's own reservations: the
    fill-to-end/fixed heap sections inside the extent plus allocated
    sections inside the window but outside the extent (armlink's fixed
    heap/stack, apollo3p's STACKMEM). ``load_image`` is the PT_LOAD file
    bytes whose PHYSICAL address lands here — initialized data's flash
    image (summed per segment, never per section: armlink emits one
    aggregate PT_LOAD).

    Attribution is by section START address, all-or-nothing: a section
    straddling an extent boundary is charged entirely to where it begins.
    No NSX script produces one; if a future link does, the per-region
    numbers will show it (negative or inflated free), not hide it.
    """

    region: MemoryRegion
    window_start: int
    window_length: int
    app_start: int
    app_length: int
    used: int
    reserved: int
    load_image: int = 0
    window_provenance: str = "hardware-aperture"
    app_provenance: str = "linker-script"

    def __post_init__(self) -> None:
        if not isinstance(self.region, MemoryRegion):
            object.__setattr__(self, "region", MemoryRegion(str(self.region).upper()))

    @property
    def free(self) -> int:
        """App extent minus measured usage. Deliberately unclamped: a
        negative value means the inventory and the characterized extent
        disagree — surface it, never hide it."""
        return self.app_length - self.used


@dataclass(frozen=True)
class UnattributedSection:
    """An allocated section outside every verified window — the police
    flag: either the binary put bytes somewhere hpx has not characterized,
    or the characterized table is wrong for this part."""

    name: str
    address: int
    size: int


@dataclass(frozen=True)
class MeasuredMemoryRegions:
    """Measured per-region occupancy of one linked binary.

    Unavailable (``None`` upstream) for an unknown SoC or
    linker profile, tool failure, or a partial section inventory
    (``unparsed_rows`` nonzero). Regions without a section-attributable
    window in the characterized linker map (PSRAM) are excluded; the plan
    owns their occupancy.
    """

    link_family: str
    linker_profile: str
    regions: tuple[MeasuredRegion, ...]
    unattributed: tuple[UnattributedSection, ...] = ()
    #: PT_LOAD file bytes whose PHYSICAL address classifies to no
    #: attributable window — the segment-side police flag (sections have
    #: ``unattributed``).
    unattributed_load_bytes: int = 0

    def region(self, name: str | MemoryRegion) -> MeasuredRegion | None:
        key = MemoryRegion(str(name).upper()) if not isinstance(name, MemoryRegion) else name
        for r in self.regions:
            if r.region is key:
                return r
        return None


@dataclass(frozen=True)
class ConsumerReconciliation:
    """One plan consumer held against the linked binary's symbols.

    ``status``: ``matched`` (symbols found; ``measured_size``/``delta``
    populated — delta is measured minus planned, so positive means the
    firmware reserves MORE than the plan booked), ``missing`` (planned
    but no symbol found — either the plan is wrong or the symbol table
    is), or ``unmatchable`` (structural: no symbol mapping exists for
    this consumer — PSRAM-placed weights are a runtime pointer with no
    sized symbol, armlink's stack is a scatter region, and some staged
    entries have no single symbol)."""

    name: str
    kind: str
    region: str
    planned_size: int
    status: str
    matched_symbols: tuple[str, ...] = ()
    measured_size: int | None = None
    #: The measured region the DOMINANT matched symbol's address falls in
    #: (None when nothing matched or the address is outside every
    #: window). A matched consumer whose measured_region differs from
    #: ``region`` landed somewhere the plan did not intend — the check
    #: that catches wrong-region "clean" matches.
    measured_region: str | None = None
    delta: int | None = None


@dataclass(frozen=True)
class RegionReconciliation:
    """Plan ``used`` vs measured ``used`` for one region — the honest
    "the plan missed N bytes here" figure the hpx-owned consumers exist
    to drive toward zero."""

    region: str
    planned_used: int
    measured_used: int

    @property
    def delta(self) -> int:
        return self.measured_used - self.planned_used


@dataclass(frozen=True)
class MemoryReconciliation:
    """Planned and linked memory usage, compared by consumer and region."""

    consumers: tuple[ConsumerReconciliation, ...] = ()
    regions: tuple[RegionReconciliation, ...] = ()


@dataclass(frozen=True)
class ProfileResult:
    """Complete profiling result — the public return type of ``hpx.profile()``.

    Carries PMU data, optional power data, run metadata, report paths, and the
    stored report evaluation. ``evaluation=None`` means no evaluation was
    supplied, not a valid verdict. The evaluation payload retains the
    experimental :class:`RunEvaluation` contract.

    This in-memory result does not define a saved-record schema.
    """

    pmu: PmuResult
    power: PowerResult | None = None
    power_observation: PowerObservation | None = None
    power_terminal: PowerTerminalRecord | None = None
    on_device_power: OnDevicePowerSummary | None = None
    metadata: RunMetadata = field(default_factory=RunMetadata)
    report_paths: list[Path] = field(default_factory=list)
    evaluation: RunEvaluation | None = None

    @property
    def layers(self) -> list[LayerResult]:
        """Merged per-layer results across all PMU presets."""
        return self.pmu.layers

    @property
    def total_cycles(self) -> float | None:
        return total_layer_cycles(self.pmu.layers)

    @property
    def layer_count(self) -> int:
        return len(self.pmu.layers)

    @property
    def overflow_detected(self) -> bool:
        return self.pmu.overflow_detected
