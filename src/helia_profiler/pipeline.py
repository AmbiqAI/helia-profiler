"""Pipeline primitives — Stage protocol, PipelineContext, and PipelineRunner.

The profiling pipeline is a linear sequence of stages.  Each stage reads from
and writes to a shared ``PipelineContext``.  The runner iterates stages,
handles skip logic, wraps exceptions with stage context, and logs progress.
"""

from __future__ import annotations

import logging
import shutil
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, runtime_checkable

from neuralspotx.file_lock import file_mutex

from ._version import __version__
from .config import ProfileConfig
from .engines.base import EngineAdapter, EngineArtifacts
from .errors import CaptureError, HpxError, PipelineError
from .evaluation import RunEvaluation
from .hostenv.toolchain_probe import SymbolEntry
from .modelcost import ModelAnalysis
from .placement import Placement
from .platform import BoardDef, SocDef
from .power.base import PowerMode, PowerResult
from .power.metadata import ObservationMode
from .results import (
    BinarySections,
    DependencyWorkspace,
    DeploymentRecord,
    FirmwareArtifact,
    MeasuredMemoryRegions,
    MemoryPlan,
    MemoryReconciliation,
    PmuResult,
    PowerObservation,
    PowerRun,
    PowerRunPlan,
    PowerTerminalEnvelope,
    PowerTerminalRecord,
    ProfileRun,
    RunMetadata,
)
from .target.probe.base import ResetController

if TYPE_CHECKING:
    from .fixtures.types import FixtureRenderSpec

log = logging.getLogger("hpx")


@dataclass(frozen=True)
class ProgressUpdate:
    """User-meaningful progress within a pipeline stage."""

    message: str
    kind: Literal["status", "checkpoint"] = "status"
    completed: int | None = None
    total: int | None = None
    unit: str | None = None
    eta_s: float | None = None
    min_verbosity: int = 0


ProgressSink = Callable[[ProgressUpdate], None]


_T = TypeVar("_T")


def _require(value: _T | None, field_name: str, stage: str) -> _T:
    """Return *value*, or explain which stage should have produced it.

    Shared by every :class:`PipelineContext` narrowing accessor so a
    stage-ordering mistake names the missing product *and* its producer
    rather than surfacing as a bare ``AssertionError``.
    """
    if value is None:
        raise PipelineError(
            f"ctx.{field_name} is not available — {stage} has not run.",
            hint=f"{stage} must run before ctx.{field_name} is read. "
            "This is a bug in heliaPROFILER — please file an issue.",
        )
    return value


@dataclass
class PipelineContext:
    """Mutable state bag that flows through all pipeline stages.

    Stages read their inputs and write their outputs here.  Fields start as
    ``None`` and are populated by the stage responsible for producing them.
    """

    config: ProfileConfig
    work_dir: Path

    # Platform resolution (stage: resolve_platform)
    soc: SocDef | None = None
    board: BoardDef | None = None
    resolved_jlink_serial: str | None = None
    reset_controller: ResetController | None = None

    # Engine preparation (stage: prepare_engine)
    engine_adapter: EngineAdapter | None = None
    engine_artifacts: EngineArtifacts | None = None

    # Firmware generation (stage: generate_firmware)
    fixture: FixtureRenderSpec | None = None
    firmware_dir: Path | None = None
    dependency_workspace: DependencyWorkspace | None = None
    dependency_lock_path: Path | None = None

    # Build (stage: build_firmware)
    binary_sections: BinarySections | None = None

    # Grouped immutable workflow records.
    profile_run: ProfileRun | None = None
    power_run: PowerRun | None = None

    # Model analysis (stage: analyze_model — optional)
    model_analysis: ModelAnalysis | None = None

    # Memory plan (stage: plan_memory)
    memory_plan: MemoryPlan | None = None
    #: Original declared-capacity plan, reused for each target admission decision.
    declared_memory_plan: MemoryPlan | None = None
    #: Measured per-region occupancy from the built ELF;
    #: None whenever it cannot be true (uncharacterized map, tool failure,
    #: partial inventory).
    memory_regions: MeasuredMemoryRegions | None = None
    #: Sized symbols from the built ELF; None when nm is
    #: unavailable or its listing was partial.
    memory_symbols: tuple[SymbolEntry, ...] | None = None
    #: Plan-vs-measured reconciliation; needs plan,
    #: measured regions, AND symbols.
    memory_reconciliation: MemoryReconciliation | None = None

    #: Resolved arena placement region.  Set by :class:`PlanMemoryStage`
    #: from split model placement controls / compatibility presets and the
    #: SoC memory layout.
    arena_region: Placement | None = None

    #: Resolved weights placement region.  Set by :class:`PlanMemoryStage`.
    #: For TFLM/heliaRT this drives the section attribute applied to
    #: ``model_data[]``.
    weights_region: Placement | None = None

    #: The run's single authoritative evaluation: computed once per publication
    #: in ``report.write_report`` and stored here so the console footer and
    #: the ``--fail-on-invalid`` exit policy consume the same object the
    #: summary rendered and the manifest recorded.
    run_evaluation: RunEvaluation | None = None

    # Run metadata — enriched by stages, written to report
    run_metadata: RunMetadata = field(default_factory=RunMetadata)

    # Report (stage: generate_report)
    report_paths: list[Path] = field(default_factory=list)

    #: True if :class:`EnsureBoardPoweredStage` skipped passthrough (no JS,
    #: driver missing, ambiguous selection, etc.). Used by downstream stages
    #: (notably ``flash_firmware``) to surface a "is your EVB powered?" hint
    #: when failures look connection-related.
    passthrough_skipped: bool = False

    #: True only when EnsureBoardPoweredStage successfully energized the target
    #: during this run. Probe discovery uses this to tolerate bounded USB
    #: re-enumeration after a Joulescope relay closes.
    target_power_ensured: bool = False

    progress_sink: ProgressSink | None = field(default=None, repr=False, compare=False)

    @property
    def build_dir(self) -> Path | None:
        return self.profile_run.firmware.build_dir if self.profile_run else None

    @property
    def binary_path(self) -> Path | None:
        return self.profile_run.firmware.binary_path if self.profile_run else None

    @property
    def pmu_result(self) -> PmuResult | None:
        return self.profile_run.result if self.profile_run else None

    @property
    def power_plan(self) -> PowerRunPlan | None:
        return self.power_run.plan if self.power_run else None

    @property
    def power_firmware(self) -> FirmwareArtifact | None:
        return self.power_run.firmware if self.power_run else None

    @property
    def power_result(self) -> PowerResult | None:
        if self.power_run is None or self.power_run.observation is None:
            return None
        return self.power_run.observation.result

    @property
    def effective_jlink_serial(self) -> str | None:
        """The probe ResolveProbeStage selected, else the configured serial."""
        return self.resolved_jlink_serial or self.config.target.jlink_serial

    # Narrowing accessors: the *write* surface above is set by the stage
    # that produces it; these are the *read* surface, returning the
    # non-optional type or raising :class:`PipelineError` naming the
    # missing field and its stage — not a bare ``assert`` (stripped by
    # ``-O``) or a ``None`` that fails obscurely somewhere else.

    @property
    def resolved_soc(self) -> SocDef:
        return _require(self.soc, "soc", "ResolvePlatformStage")

    @property
    def resolved_board(self) -> BoardDef:
        return _require(self.board, "board", "ResolvePlatformStage")

    @property
    def prepared_artifacts(self) -> EngineArtifacts:
        return _require(self.engine_artifacts, "engine_artifacts", "PrepareEngineStage")

    @property
    def prepared_adapter(self) -> EngineAdapter:
        return _require(self.engine_adapter, "engine_adapter", "PrepareEngineStage")

    @property
    def resolved_firmware_dir(self) -> Path:
        return _require(self.firmware_dir, "firmware_dir", "GenerateFirmwareStage")

    @property
    def resolved_workspace(self) -> DependencyWorkspace:
        return _require(self.dependency_workspace, "dependency_workspace", "GenerateFirmwareStage")

    @property
    def built_binary_path(self) -> Path:
        return _require(self.binary_path, "binary_path", "BuildFirmwareStage")

    @property
    def captured_pmu(self) -> PmuResult:
        return _require(self.pmu_result, "pmu_result", "CapturePmuStage")

    @property
    def planned_arena_region(self) -> Placement:
        return _require(self.arena_region, "arena_region", "PlanMemoryStage")

    def publish_profile_firmware(self, firmware: FirmwareArtifact) -> None:
        if firmware.role != "profile":
            raise PipelineError("Profile run requires a profile firmware artifact.")
        self.profile_run = ProfileRun(firmware=firmware)

    def publish_profile_deployment(self, deployment: DeploymentRecord) -> None:
        if self.profile_run is None:
            raise PipelineError("Profile firmware must be published before deployment.")
        if deployment.firmware != self.profile_run.firmware:
            raise PipelineError("Profile deployment must reference the current firmware artifact.")
        self.profile_run = replace(self.profile_run, deployment=deployment)

    def publish_profile_result(self, result: PmuResult) -> None:
        if self.profile_run is None or self.profile_run.deployment is None:
            raise PipelineError("Profile firmware must be deployed before capture.")
        expected_layers = (
            self.engine_artifacts.per_layer_profiling if self.engine_artifacts else True
        )
        if (result.meta.per_layer_profiling is not False) != expected_layers:
            raise CaptureError(
                "Firmware per-layer profiling capability does not match the prepared engine.",
                hint="Rebuild and flash the profile firmware for this module schedule.",
            )
        reported = result.meta.dcache
        emulate_kb = self.config.profiling.dcache_emulate_kb
        expected_cache = (
            f"emulated:{emulate_kb * 1024}" if emulate_kb else self.config.profiling.dcache
        )
        if (
            self.config.profiling.sweep_evidence
            and self.soc
            and not self.soc.capabilities.memory.has_dcache
        ):
            expected_cache = "off"
        if (reported or "on") != expected_cache:
            raise CaptureError(
                "Firmware data-cache mode does not match profiling.dcache or "
                "profiling.dcache_emulate_kb.",
                hint="Rebuild and flash the profile firmware with the requested cache setting.",
            )
        self.profile_run = replace(self.profile_run, result=result)

    def publish_power_plan(self, plan: PowerRunPlan) -> None:
        self.power_run = PowerRun(plan=plan)

    def publish_power_firmware(self, firmware: FirmwareArtifact) -> None:
        if self.power_run is None:
            raise PipelineError("Power plan must be published before firmware.")
        if self.power_run.plan.firmware_mode != "dedicated":
            raise PipelineError("Shared power runs do not accept dedicated firmware artifacts.")
        if firmware.role != "power":
            raise PipelineError("Power run requires a power firmware artifact.")
        self.power_run = replace(
            self.power_run,
            firmware=firmware,
            deployment=None,
            observation=None,
        )

    def publish_power_deployment(self, deployment: DeploymentRecord) -> None:
        if self.power_run is None or self.power_run.firmware is None:
            raise PipelineError("Power firmware must be published before deployment.")
        if deployment.firmware != self.power_run.firmware:
            raise PipelineError("Power deployment must reference the current firmware artifact.")
        self.power_run = replace(self.power_run, deployment=deployment)

    def publish_power_observation(self, observation: PowerObservation) -> None:
        if self.power_run is None:
            raise PipelineError("Power plan must be published before capture.")
        if self.power_run.plan.firmware_mode == "dedicated" and self.power_run.deployment is None:
            raise PipelineError("Dedicated power firmware must be deployed before capture.")
        observation.result.metadata.set_observation(
            observation_mode=ObservationMode(observation.mode),
            integrity=observation.integrity,
            gate_rise_observed=observation.gate_rise_observed,
            gate_fall_observed=observation.gate_fall_observed,
            observation_deadline_s=observation.deadline_s,
        )
        self.power_run = replace(self.power_run, observation=observation)

    def publish_power_terminal(self, terminal: PowerTerminalRecord) -> None:
        if self.power_run is None or self.power_run.deployment is None:
            raise PipelineError("Power firmware must be deployed before terminal status.")
        if self.power_run.observation is None and self.config.power.mode is not PowerMode.INTERNAL:
            raise PipelineError("Power observation must complete before terminal status.")
        if self.power_run.terminal is not None:
            raise PipelineError("Power terminal status has already been published.")
        self.power_run = replace(self.power_run, terminal=terminal)

    def publish_power_terminal_envelope(self, envelope: PowerTerminalEnvelope) -> None:
        self.publish_power_terminal(envelope.terminal)
        # publish_power_terminal raised if power_run was None, so this is a
        # post-condition restated for the type-narrowing, not a stage gate.
        if self.power_run is None:  # pragma: no cover - unreachable
            raise PipelineError("publish_power_terminal left power_run unset.")
        self.power_run = replace(
            self.power_run,
            on_device_summary=envelope.measurement,
        )

    def report_progress(
        self,
        message: str,
        *,
        kind: Literal["status", "checkpoint"] = "status",
        completed: int | None = None,
        total: int | None = None,
        unit: str | None = None,
        eta_s: float | None = None,
        min_verbosity: int = 0,
    ) -> None:
        """Publish an optional progress update without depending on a UI."""
        if self.progress_sink is not None:
            self.progress_sink(
                ProgressUpdate(
                    message=message,
                    kind=kind,
                    completed=completed,
                    total=total,
                    unit=unit,
                    eta_s=eta_s,
                    min_verbosity=min_verbosity,
                )
            )


@runtime_checkable
class Stage(Protocol):
    @property
    def name(self) -> str:
        """Short human-readable stage name shown in logs."""
        ...

    def should_skip(self, ctx: PipelineContext) -> bool: ...

    def run(self, ctx: PipelineContext) -> None:
        """Raise a specific ``HpxError`` subclass on failure."""
        ...


class PipelineObserver(Protocol):
    """Internal notifications for an observed profiling run."""

    def stage_start(self, name: str, index: int, total: int) -> None: ...

    def stage_done(self, name: str) -> None: ...

    def stage_skip(self, name: str) -> None: ...

    def progress_update(self, update: ProgressUpdate) -> None: ...

    def pipeline_done(self) -> None: ...

    def profile_done(self, ctx: PipelineContext) -> None: ...


class PipelineRunner:
    def __init__(
        self,
        stages: list[Stage],
        observer: PipelineObserver | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> None:
        self._stages = list(stages)
        self._observer = observer
        self._progress_sink = progress_sink

    def run(self, config: ProfileConfig) -> PipelineContext:
        work_dir = _resolve_work_dir(config)
        lock_path = work_dir / ".hpx-run.lock"
        from .target.probe.reservation import reserve_probe

        uses_probe = any(
            stage.name in ("resolve_jlink_probe", "flash_firmware") for stage in self._stages
        )
        reservation = reserve_probe(config.target.jlink_serial) if uses_probe else nullcontext()
        with reservation, file_mutex(lock_path):
            if config.clean and config.work_dir is None:
                # Preserve the lock inode so waiting runs retain the same mutex.
                for child in work_dir.iterdir():
                    if child == lock_path:
                        continue
                    try:
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                    except OSError as exc:
                        log.warning(
                            "Could not remove cached entry %s: %s. Close programs using it "
                            "or check permissions; continuing with remaining cache contents.",
                            child,
                            exc,
                        )
                log.info("Finished cached workspace cleanup: %s", work_dir)
            return self._run_in_workspace(config, work_dir)

    def _run_in_workspace(self, config: ProfileConfig, work_dir: Path) -> PipelineContext:
        """Hold workspace ownership through engine preparation, capture, and reporting."""
        ctx = PipelineContext(config=config, work_dir=work_dir)
        if self._progress_sink is not None:
            ctx.progress_sink = self._progress_sink
        elif self._observer is not None:
            ctx.progress_sink = self._observer.progress_update

        ctx.run_metadata.hpx_version = __version__
        ctx.run_metadata.run_id = str(uuid.uuid4())
        ctx.run_metadata.timestamp = datetime.now(timezone.utc).isoformat()
        ctx.run_metadata.config_snapshot = serialize_config(config)
        ctx.run_metadata.compatibility = config.compatibility

        self.run_stages(ctx)
        return ctx

    def run_stages(self, ctx: PipelineContext) -> None:
        """Run this sequence on a prepared context in a caller-owned workspace."""
        total_stages = len(self._stages)
        for stage_index, stage in enumerate(self._stages, start=1):
            if stage.should_skip(ctx):
                log.info("[skip] %s", stage.name)
                if self._observer is not None:
                    self._observer.stage_skip(stage.name)
                continue

            log.info("[start] %s", stage.name)
            if self._observer is not None:
                self._observer.stage_start(stage.name, stage_index, total_stages)
            try:
                stage.run(ctx)
            except KeyboardInterrupt:
                raise
            except HpxError:
                raise  # already typed — propagate as-is
            except Exception as exc:
                raise HpxError(
                    f"Unexpected error in stage '{stage.name}': {exc}",
                    hint="This is likely a bug in heliaPROFILER. "
                    "Please file an issue with the full traceback.",
                ) from exc
            log.info("[done]  %s", stage.name)
            if self._observer is not None:
                self._observer.stage_done(stage.name)

        if self._observer is not None:
            self._observer.pipeline_done()


def _cache_work_key(config: ProfileConfig) -> str:
    return f"{config.target.board}-{config.target.toolchain.value}-{config.engine.type.value}"


def _default_cache_work_dir(config: ProfileConfig) -> Path:
    """Stable cache root; dependency fingerprints isolate incompatible apps."""
    from .hostenv.cache_dirs import hpx_cache_root

    return hpx_cache_root() / "workspaces" / _cache_work_key(config)


def _resolve_work_dir(config: ProfileConfig) -> Path:
    """Return the run's work directory, creating it if needed.

    Resolution order:
    1. Explicit ``--work-dir`` — used as-is, never cleaned up.
    2. Default cache directory under ``<cache root>/workspaces/`` (see
       :func:`helia_profiler.hostenv.cache_dirs.hpx_cache_root`) keyed on
       ``{board}-{toolchain}-{engine}``.  Enables incremental cmake builds
       across runs.  Never cleaned up automatically.
    3. If that cache directory cannot be created (e.g. read-only service
       homes), fall back to ``.hpx-cache/`` under the working directory
       with a warning.  Builds still work; incrementality only lasts as
       long as the directory does.
    """
    if config.work_dir is not None:
        wd = config.work_dir.resolve()
        wd.mkdir(parents=True, exist_ok=True)
        return wd

    wd = _default_cache_work_dir(config)
    try:
        wd.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        fallback = Path.cwd() / ".hpx-cache" / "workspaces" / _cache_work_key(config)
        log.warning(
            "Cache work directory %s is not writable (%s); falling back to %s. "
            "Set HPX_CACHE_DIR to a writable persistent path to keep "
            "incremental builds across runs.",
            wd,
            exc,
            fallback,
        )
        fallback.mkdir(parents=True, exist_ok=True)
        wd = fallback
    return wd.resolve()


def serialize_config(config: ProfileConfig) -> dict[str, Any]:
    """Produce a JSON-safe snapshot of the active configuration.

    Walks the full :class:`ProfileConfig` dataclass tree, coercing
    non-JSON-native leaves (``Path`` \u2192 ``str``, ``Enum`` \u2192 ``.value``,
    ``set``/``tuple`` \u2192 ``list``) so the result round-trips through
    ``json.dumps``. New sub-config fields are picked up automatically \u2014
    no hand-maintained mirror to drift. Fields marked ``omit_empty`` or
    ``omit_default`` preserve identities when an optional setting is unused.
    """
    from dataclasses import fields, is_dataclass
    from enum import Enum
    from types import MappingProxyType

    def _coerce(value: Any) -> Any:
        if is_dataclass(value):
            return {
                field.name: _coerce(getattr(value, field.name))
                for field in fields(value)
                if not (
                    (field.metadata.get("omit_empty") and not getattr(value, field.name))
                    or (
                        field.metadata.get("omit_default")
                        and getattr(value, field.name) == field.default
                    )
                )
            }
        if isinstance(value, (dict, MappingProxyType)):
            return {k: _coerce(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [_coerce(v) for v in value]
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, Path):
            return str(value)
        return value

    return _coerce(config)
