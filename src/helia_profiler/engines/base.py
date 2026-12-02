"""Engine adapter protocol and artifact types."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ..modelcost import ModelAnalysis
    from ..runtime.archive import VerifiedPreparedRuntime

from ..config import ProfileConfig
from ..identity import Unknown
from ..lifecycle import InstanceBoundary, Lifecycle
from ..placement import ArenaRole, Placement
from ..results import MemoryPlan, NsxModuleRef
from . import EngineType


class PsramWeightsSource(StrEnum):
    """How an engine's PSRAM-resident content gets there at runtime.

    The engine, not the placement, determines whether the host has a role
    in populating PSRAM — which is why the RTT transport must consult this
    capability instead of inferring an upload from ``weights_region``
    (#219: inferring from placement made the host demand ``HPX_PSRAM_READY``
    from heliaAOT firmware that correctly never sends it).
    """

    #: Firmware initialises PSRAM, emits ``HPX_PSRAM_READY``, and waits for
    #: the host to write the model image over J-Link and answer ``HPX_GO``.
    #: The interpreter engines (LiteRT, heliaRT) work this way: their weights
    #: are a host-side flatbuffer the firmware cannot embed.
    HOST_UPLOAD = "host_upload"

    #: Firmware carries its constants as flash-resident sidecar blobs and
    #: writes them into PSRAM itself (``nsx_psram_write`` + ``bind_arena``).
    #: No handshake, no host role.  heliaAOT works this way — but only in
    #: external-arena mode; :meth:`EngineAdapter.check_psram_placement`
    #: guards the config that enables it.
    SELF_CONTAINED = "self_contained"

    #: The engine has no PSRAM story at all; preflight refuses the placement.
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class ArenaRegion:
    """One arena buffer emitted by an engine adapter.

    AOT-style engines (e.g. heliaAOT) split the working set into multiple
    arenas — typically scratch / persistent / constant — each with its
    own size, alignment, and target memory.  The firmware template binds
    each region individually via ``bind_arena()``.

    Attributes:
        region_id: Stable AOT region index — also the enum value passed to
            ``bind_arena()`` from firmware.
        name: Human-readable region name (used in firmware logs / report
            tables).
        size: Byte size of the backing buffer.
        alignment: Required alignment of the backing buffer.
        role: Region role — drives firmware-level placement overrides.
        memory: Original physical memory name from the AOT planner (e.g.
            ``"dtcm"``, ``"itcm"``, ``"sram"``).  Used in symbol names and
            diagnostics; placement decisions should consult :attr:`placement`
            instead.
        placement: Logical placement region — the single vocabulary used by
            the firmware Jinja templates and the rest of the pipeline.
    """

    region_id: int
    name: str
    size: int
    alignment: int
    role: ArenaRole
    memory: str
    placement: Placement
    blob_filename: str | None = None


@dataclass(frozen=True)
class EngineSource:
    """Installed engine package: its version and, for a VCS install, the commit."""

    package: str
    version: str
    commit: str | None = None


@dataclass(frozen=True, kw_only=True)
class EngineArtifacts:
    """Common core of the outputs produced by an engine adapter's prepare step.

    Every adapter returns a per-engine subclass (:class:`LiteRtArtifacts`,
    :class:`HeliaRtArtifacts`, :class:`HeliaAotArtifacts`,
    :class:`ExecutorchArtifacts`).  This base carries what *every* engine
    produces plus the preparation facts any engine may report (``source``,
    ``report_files``); engine-specific outputs live on the subclass, so a
    wrong-engine read is an ``AttributeError`` at the access site instead
    of a silently-defaulted ``None``.

    Consumers that need engine-specific fields narrow with ``isinstance``
    at their existing ``engine_type`` branch points.  The four
    ``resolved_*`` identity properties stay on the base so the workspace
    fingerprint (``dependencies.py``) remains engine-agnostic.
    """

    #: Identity of the producing engine — single source of truth.  Use
    #: this for engine-specific dispatch instead of branching on a string.
    #: Each subclass pins it; a mismatched value raises ``ValueError``.
    engine_type: EngineType

    #: C/C++ header included by the firmware main template to pull in the
    #: engine's public API.  Every adapter states its own — there is no
    #: cross-engine default for a new adapter to inherit by accident.
    engine_header: str

    extra_modules: list[NsxModuleRef] = field(default_factory=list)
    cmake_vars: dict[str, str] = field(default_factory=dict)
    #: Cache keys the engine controls even when it leaves the provider default unset.
    reserved_cmake_options: frozenset[str] = field(default_factory=frozenset)

    # Optional memory plan the engine reports (e.g. heliaAOT's arena
    # regions).  If None, the ``plan_memory`` stage synthesises a conservative plan from ``model.arena_size`` and
    # the resolved split placement.
    memory_plan: MemoryPlan | None = None

    #: The installed package that generated the model code, when one did.
    #: Interpreter engines resolve their runtime as an NSX module instead.
    source: EngineSource | None = None
    #: Files the engine wrote describing this preparation, such as heliaAOT's
    #: plan and report JSON. Fixture builds pin them as evidence.
    report_files: tuple[Path, ...] = ()
    #: Source trees the build compiles in place outside the app directory, each
    #: with the name the image records it under instead of its host path.
    source_roots: tuple[tuple[Path, str], ...] = ()

    #: False when the generated module has no per-operator measurement callbacks.
    per_layer_profiling: bool = True

    #: Engine type this class is pinned to — ``None`` on the base, which
    #: accepts any.  Read by :meth:`__post_init__`.
    _PINNED_ENGINE_TYPE: ClassVar[EngineType | None] = None

    def __post_init__(self) -> None:
        if type(self) is EngineArtifacts:
            # The base is a common core, not a constructible engine identity:
            # a bare instance would silently take every non-matching branch at
            # the isinstance dispatch sites (the exact failure mode the split
            # exists to make loud).
            raise TypeError(
                "EngineArtifacts is abstract - construct the engine's artifact "
                "type (LiteRtArtifacts, HeliaRtArtifacts, HeliaAotArtifacts, "
                "ExecutorchArtifacts) instead."
            )
        pinned = type(self)._PINNED_ENGINE_TYPE
        # Identity, not equality: EngineType is a StrEnum, so `!=` would let a
        # raw string like "helia-aot" pass the pin and then fail every
        # downstream `engine_type is EngineType.X` dispatch.
        if pinned is not None and self.engine_type is not pinned:
            raise ValueError(
                f"{type(self).__name__} is pinned to engine_type {pinned.value!r}, "
                f"got {self.engine_type!r}"
            )

    # ``dependencies.py`` records the identity the adapter actually resolved.
    # These four properties keep that call site engine-agnostic: the base
    # answers ``None`` and each subclass routes to its own fields.

    @property
    def resolved_backend(self) -> str | None:
        return None

    @property
    def effective_config_sha256(self) -> str | None:
        """The sha256 of the configuration the engine's compiler received, less
        ``optimization.<knob>`` and ``operators[].optimization.<knob>``."""
        return None

    @property
    def effective_config_keys(self) -> tuple[str, ...]:
        """The top-level keys :attr:`effective_config_sha256` covers."""
        return ()

    @property
    def effective_config_pairing_sha256(self) -> str | None:
        """:attr:`effective_config_sha256` less the constants' placement rules,
        ``optimization.plan`` and every ``memory.constraints[].max_size``."""
        return None

    @property
    def resolved_version(self) -> str | None:
        return None

    @property
    def resolved_variant(self) -> str | None:
        return None

    @property
    def resolved_toolchain_tag(self) -> str | None:
        return None


@dataclass(frozen=True, kw_only=True)
class LiteRtArtifacts(EngineArtifacts):
    """LiteRT adapter outputs — the common core, nothing more."""

    engine_type: EngineType = EngineType.LITERT

    _PINNED_ENGINE_TYPE: ClassVar[EngineType | None] = EngineType.LITERT


@dataclass(frozen=True, kw_only=True)
class HeliaRtArtifacts(EngineArtifacts):
    """heliaRT adapter outputs.

    All four identity fields are required: both construction paths in
    ``engines/helia_rt/adapter.py`` — the NSX-registry release and the
    local/custom module (source build or prebuilt distribution) — set every
    one of them unconditionally.  They are surfaced in report metadata,
    used by version-compat assertions, and recorded in the workspace
    fingerprint.
    """

    engine_type: EngineType = EngineType.HELIA_RT

    engine_backend: str
    heliart_version: str
    heliart_variant: str
    heliart_toolchain_tag: str

    _PINNED_ENGINE_TYPE: ClassVar[EngineType | None] = EngineType.HELIA_RT

    @property
    def resolved_backend(self) -> str | None:
        return self.engine_backend

    @property
    def resolved_version(self) -> str | None:
        return self.heliart_version

    @property
    def resolved_variant(self) -> str | None:
        return self.heliart_variant

    @property
    def resolved_toolchain_tag(self) -> str | None:
        return self.heliart_toolchain_tag


@dataclass(frozen=True, kw_only=True)
class HeliaAotArtifacts(EngineArtifacts):
    """heliaAOT adapter outputs — generated module, arenas, operator manifest."""

    engine_type: EngineType = EngineType.HELIA_AOT

    #: Symbol prefix of the generated AOT module.  Required: the firmware
    #: template names every generated entry point through it.
    aot_prefix: str
    aot_module_name: str
    #: CMake target the app links against (``nsx::<module>``).
    aot_cmake_target: str
    helia_aot_version: str
    #: Compiler target selected during preparation, retained for capture conditions.
    aot_platform_name: str | None = None
    #: The module's emitted transfer provider (``nsx::<module>_nsx_transfer``),
    #: linked after :attr:`aot_cmake_target`; ``None`` when the module ships
    #: no ``includes-api/<prefix>_nsx_transfer.h``.
    aot_transfer_cmake_target: str | None = None

    #: False when the AOT module expects externally bound arenas.
    aot_allocate_arenas: bool = True
    #: True when the user supplied their own heliaAOT memory config (an
    #: ``engine.config_path`` file or ``memory.tensors`` rules); firmware
    #: then keeps the planner's arena placement instead of applying the
    #: profiler's arena override.
    aot_user_memory_config: bool = False
    #: Canonical caller memory intent frozen before compiler invocation.
    aot_memory_intent_json: str = "{}"
    #: Arena buffers the firmware binds individually via ``bind_arena()``.
    aot_arena_regions: list[ArenaRegion] = field(default_factory=list)

    #: AOT operator manifest — ordered list of post-codegen operator
    #: descriptors (idx, id, source_indices, op_type, name, kernel_calls,
    #: inputs, outputs).  Consumed by the firmware template
    #: (``main_aot.cc.j2``) for the per-op callback table and by the report
    #: stage.  ``None`` when heliaAOT generated no operators.
    aot_op_manifest: list[dict[str, Any]] | None = None
    compiled_analysis: ModelAnalysis | None = None
    """Analysis of the same transformed graph used to generate the firmware."""

    #: heliaAOT's ``engine.backend`` selector (e.g. ``"ethos_u"``), or
    #: ``None`` for the default CMSIS-NN-only codegen path.
    engine_backend: str | None = None
    #: What the compiler received (``compile.effective_config_digest``):
    #: the merged heliaAOT arguments with hpx's forced fields and placement
    #: rulesets, less ``optimization.<knob>`` and
    #: ``operators[].optimization.<knob>`` for every registered knob.
    aot_effective_config_sha256: str | None = None
    aot_effective_config_keys: tuple[str, ...] = ()
    #: The same digest less the constants' placement rules, the plan read and
    #: the memories' size limits (``pairing.effective_config_pairing_digest``).
    aot_effective_config_pairing_sha256: str | None = None

    _PINNED_ENGINE_TYPE: ClassVar[EngineType | None] = EngineType.HELIA_AOT

    @property
    def effective_config_sha256(self) -> str | None:
        return self.aot_effective_config_sha256

    @property
    def effective_config_keys(self) -> tuple[str, ...]:
        return self.aot_effective_config_keys

    @property
    def effective_config_pairing_sha256(self) -> str | None:
        return self.aot_effective_config_pairing_sha256

    @property
    def resolved_version(self) -> str | None:
        return self.helia_aot_version

    @property
    def resolved_backend(self) -> str | None:
        return self.engine_backend


@dataclass(frozen=True, kw_only=True)
class ExecutorchArtifacts(EngineArtifacts):
    """ExecuTorch adapter outputs — the explicit PTE runtime contract.

    ExecuTorch keeps the buffer sizes explicit because a PTE does not
    expose a stable host-side sizing API.  All five are required: the
    adapter resolves each through ``_positive_int``, which either returns
    a positive ``int`` or raises.
    """

    engine_type: EngineType = EngineType.EXECUTORCH

    executorch_method_arena_size: int
    executorch_planned_arena_size: int
    executorch_temporary_arena_size: int
    executorch_input_size: int
    executorch_output_size: int

    #: Per-buffer memory regions ("tcm" | "sram"); None = follow the run's
    #: resolved arena region (model.arena_location or the planner's choice).
    executorch_planned_arena_region: str | None = None
    executorch_method_arena_region: str | None = None
    executorch_temporary_arena_region: str | None = None
    executorch_io_region: str | None = None

    _PINNED_ENGINE_TYPE: ClassVar[EngineType | None] = EngineType.EXECUTORCH


@runtime_checkable
class PreparedRuntimeAdapter(Protocol):
    """An interpreter adapter that can consume an explicit verified archive."""

    prepared_runtime_contract: tuple[str, str]

    def prepare_runtime(
        self, config: ProfileConfig, work_dir: Path, runtime: VerifiedPreparedRuntime
    ) -> EngineArtifacts: ...


class FixtureModelPreparation(Protocol):
    """Common fixture metadata; concrete results retain format-specific details."""

    @property
    def analysis(self) -> ModelAnalysis: ...

    @property
    def input_bytes(self) -> int: ...

    @property
    def output_bytes(self) -> int: ...

    @property
    def has_internal_state(self) -> bool: ...


@runtime_checkable
class EngineAdapter(Protocol):
    """Interface that each inference engine adapter must implement.

    Adapters own all engine-specific behaviour.  Shared pipeline stages
    (preflight, plan_memory, firmware) call the methods defined here
    instead of branching on :class:`EngineType`.

    Adapters are cheap to instantiate — preflight (stage 0) constructs
    one via :func:`get_adapter` to query capabilities before
    ``prepare()`` runs in stage 2.
    """

    @property
    def name(self) -> str: ...

    @property
    def engine_type(self) -> EngineType:
        """Identity of this adapter (single source of truth)."""
        ...

    def prepare_fixture_model(self, path: Path, *, single_io: bool) -> FixtureModelPreparation:
        """Inspect and admit a fixture model without compiling or executing it.

        The adapter owns format decoding and runtime integration limits.
        Unsupported integrations raise a concrete error. Format-specific
        metadata belongs to the concrete result, not this common contract.
        """
        ...

    def prepare(self, config: ProfileConfig, work_dir: Path) -> EngineArtifacts:
        """Produce engine-specific artifacts needed for the profiler firmware.

        This may involve running an AOT compiler, fetching static libraries,
        generating wrapper source files, etc.
        """
        ...

    # -- Capability hooks (called by shared stages) --

    @property
    def psram_weights_source(self) -> PsramWeightsSource:
        """How this engine's PSRAM-resident content gets there at runtime.

        Consulted by preflight (to refuse unsupported placements) and by
        the RTT transport (to decide whether a host-side model upload and
        the ``HPX_PSRAM_READY``/``HPX_GO`` handshake exist for this run).
        """
        ...

    @property
    def lifecycles(self) -> frozenset[Lifecycle]:
        """The state lifecycles this engine's own firmware implements.

        Consulted by :func:`~helia_profiler.lifecycle.require_lifecycle`,
        which refuses any other lifecycle with :meth:`lifecycle_refusal`.
        Declared per adapter, never inferred from the model graph.
        """
        ...

    def lifecycle_refusal(self, lifecycle: Lifecycle) -> str:
        """Why this engine's firmware cannot run *lifecycle*.

        Called only for a lifecycle outside :attr:`lifecycles`; the message
        names the engine and the firmware behaviour that rules it out.
        """
        ...

    @property
    def instance_boundary(self) -> InstanceBoundary:
        """Whether this engine's firmware keeps one model instance per boot or per invocation."""
        ...

    def first_invoke_initializer(self, model_initializer: bool | Unknown) -> bool | Unknown:
        """Whether the first invocation of an instance runs the model's one-time initializer.

        *model_initializer* is whether the source model declares one (a
        LiteRT ``CALL_ONCE``), or why that is unknown. An engine that runs
        the initializer before the first invocation answers ``False``
        whatever the model declares; ``Unknown`` carries the reason HPX
        cannot tell.
        """
        ...

    def placement_config(self, config: ProfileConfig) -> ProfileConfig:
        """Return ``config`` with the engine settings its requested placement implies.

        Placement owns these settings: they take precedence over caller
        values. Identity for engines whose placement needs none.
        """
        ...

    def check_psram_placement(self, config: ProfileConfig) -> None:
        """Validate engine-specific PSRAM-placement constraints.

        Called unconditionally by preflight — the adapter decides for
        itself whether the config steers anything into PSRAM, because
        that can happen through engine-private config (heliaAOT's
        per-tensor rules) with the coarse split fields unset.  Raise
        ``ConfigError`` when the engine cannot honour the placement under
        the given config — the point is to fail in stage 0 with an
        actionable message, not to build firmware whose memory plan and
        generated code disagree (#219).
        """
        ...

    def apply_arena_placement_override(
        self,
        regions: list["ArenaRegion"],
        target: Placement,
    ) -> list["ArenaRegion"]:
        """Apply firmware-level arena placement override.

        Called after ``prepare()`` produced :attr:`EngineArtifacts.aot_arena_regions`.
        Default impl is identity (no override).
        AOT-style engines move *scratch* regions to ``target``.
        """
        ...


class SingleArenaPlacementMixin:
    """No-op capability-hook defaults for single-arena engines.

    Engines whose firmware template manages one arena (LiteRT, heliaRT,
    ExecuTorch) share these identity implementations; AOT-style engines
    override these hooks with real placement logic.
    """

    def apply_arena_placement_override(
        self, regions: list[ArenaRegion], target: Placement
    ) -> list[ArenaRegion]:
        # A single template-managed arena: no engine-side override needed.
        del target
        return regions

    def placement_config(self, config: ProfileConfig) -> ProfileConfig:
        # One template-managed arena: placement selects a section, not an engine setting.
        return config

    def check_psram_placement(self, config: ProfileConfig) -> None:
        # Single-arena engines have no engine-specific PSRAM config to
        # validate: either the shared host-upload path serves them
        # (LiteRT, heliaRT) or preflight already refused the placement via
        # ``psram_weights_source`` (ExecuTorch).  Each adapter still
        # declares that property itself — this mixin deliberately does
        # not, so a new engine cannot inherit a PSRAM story by accident.
        del config
