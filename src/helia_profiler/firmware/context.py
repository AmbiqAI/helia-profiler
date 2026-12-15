"""Typed firmware template render context."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..config import DEFAULT_ARENA_SIZE_BYTES, CleanWindowProbe, Transport
from ..engines import EngineType
from ..engines.base import ExecutorchArtifacts, HeliaAotArtifacts
from ..errors import ConfigError, FirmwareError, PipelineError
from ..placement import INVALIDATED_CONSTANTS, ArenaRole, Placement
from ..platform.catalog import dcache_kib
from ..platform.counters import (
    plan_passes,
    resolve_counters,
    supported_groups_for_domains,
    validate_group_selection,
)
from ..target.lifecycle import resolve_power_lockstep
from ..transfers.matrix import Cell, schedule_cells
from ..transfers.provider import converted_plan, provider_schedule
from ..transport.usb_identity import USB_MARKER_PRODUCT, usb_marker_serial
from .op_resolver import build_resolver_plan

if TYPE_CHECKING:
    from ..config import ProfileConfig
    from ..engines.base import ArenaRegion
    from ..pipeline import PipelineContext


@dataclass(frozen=True)
class PmuPassContext:
    name: str
    event_ids: tuple[str, ...]
    counter_names: tuple[str, ...]
    num_counters: int
    group: str


@dataclass(frozen=True)
class AotOpContext:
    id: int
    op_type: str


@dataclass(frozen=True)
class SyncContext:
    power_sync_enabled: bool
    sync_gpio_pin: int
    lockstep: bool
    state_gpio_pin: int
    go_gpio_pin: int

    @classmethod
    def from_pipeline_context(cls, ctx: "PipelineContext") -> "SyncContext":
        wiring = ctx.fixture.method.power_sync if ctx.fixture is not None else None
        if wiring is not None:
            return cls(True, wiring.sync_gpio_pin, True, wiring.state_gpio_pin, wiring.go_gpio_pin)
        power = ctx.config.power
        return cls(
            power.gated_external_capture,
            power.sync_gpio_pin,
            resolve_power_lockstep(ctx),
            power.state_gpio_pin,
            power.go_gpio_pin,
        )


@dataclass(frozen=True)
class PowerMonitorContext:
    """On-target power monitor (INA228) render inputs.

    ``power_monitor`` is ``None`` for every run without a ``power.ina228``
    config block, and all template content is gated on it — non-monitor
    renders stay byte-identical. Physical quantities are carried as
    scaled integers so the rendered C literals are exact and the render
    digest is stable across float formatting.
    """

    power_monitor: str | None
    # True when the monitor is the measurement of record (driver: ina228):
    # a setup failure is then terminal. False makes it a bystander — a
    # missing or mis-wired chip logs a diagnostic and the run continues
    # without a monitor payload, because the actual measurement belongs to
    # an external instrument.
    ina228_required: bool = False
    ina228_i2c_iom: int = 0
    ina228_i2c_address: int = 0
    ina228_i2c_speed_hz: int = 0
    ina228_shunt_micro_ohms: int = 0
    ina228_max_current_ma: int = 0
    ina228_conversion_time_us: int = 0
    ina228_averaging_count: int = 0
    ina228_adc_range: int = 0
    # SHUNT_CAL = 13107.2e6 * CURRENT_LSB * R_shunt (x4 at ADCRANGE=1), so
    # firmware recovers the effective CURRENT_LSB as SHUNT_CAL / this. Kept
    # as a rendered double literal so the scaling tracks the register that is
    # actually programmed rather than the nominal configuration.
    ina228_current_lsb_divisor: str = "1.0"
    ina228_calibration_id: str = ""

    @classmethod
    def from_config(cls, config: "ProfileConfig") -> "PowerMonitorContext":
        power = config.power
        # The presence of a power.ina228 block — not the driver name — decides
        # whether firmware talks to a monitor. `driver` selects who *measures*
        # (on-device vs host instrument), so `driver: joulescope` with an
        # ina228 block builds identical firmware and lets an external
        # instrument observe the monitor's own cost. This must stay in step
        # with the module-selection gate in firmware/__init__.py (#99): a
        # mismatch silently builds no monitor while appearing configured.
        ina = power.ina228
        if not power.monitor_selected or ina is None:
            return cls(power_monitor=None)
        shunt_ohms = ina.resolved_shunt_ohms
        shunt_micro_ohms = round(shunt_ohms * 1_000_000)
        max_current_ma = round(ina.max_current_a * 1_000)
        # ADCRANGE=1 quarters the shunt full scale (±163.84 mV -> ±40.96 mV)
        # for 4x resolution; select it whenever the configured worst-case
        # shunt drop fits, otherwise stay on the wide range.
        adc_range = 1 if ina.max_current_a * shunt_ohms <= 0.04096 else 0
        # SHUNT_CAL = 13107.2e6 * CURRENT_LSB * R_shunt (x4 when ADCRANGE=1),
        # CURRENT_LSB = max_current / 2^19. 15-bit register.
        current_lsb = ina.max_current_a / (1 << 19)
        current_lsb_divisor = 13107.2e6 * shunt_ohms * (4 if adc_range else 1)
        shunt_cal = round(13107.2e6 * current_lsb * shunt_ohms) * (4 if adc_range else 1)
        if not 0 < shunt_cal <= 0x7FFF:
            raise FirmwareError(
                f"INA228 SHUNT_CAL {shunt_cal} out of range for "
                f"shunt={shunt_ohms} ohm, max_current={ina.max_current_a} A; "
                "adjust power.ina228.max_current_a."
            )
        board_tag = f":{ina.board}" if ina.board is not None else ""
        calibration_id = ina.calibration_id or (
            f"ina228{board_tag}:r{shunt_micro_ohms}uohm:i{max_current_ma}ma:adc{adc_range}"
        )
        return cls(
            power_monitor="ina228",
            ina228_required=power.driver == "ina228",
            ina228_i2c_iom=ina.i2c_iom,
            ina228_i2c_address=ina.resolved_i2c_address,
            ina228_i2c_speed_hz=ina.i2c_speed_hz,
            ina228_shunt_micro_ohms=shunt_micro_ohms,
            ina228_max_current_ma=max_current_ma,
            ina228_conversion_time_us=ina.conversion_time_us,
            ina228_averaging_count=ina.averaging_count,
            ina228_adc_range=adc_range,
            ina228_current_lsb_divisor=repr(current_lsb_divisor),
            ina228_calibration_id=calibration_id,
        )


@dataclass(frozen=True)
class TransportContext:
    transport: Transport
    usb_serial_marker: str | None
    usb_serial_product: str
    printf_linkage: str


@dataclass(frozen=True)
class MemoryContext:
    arena_region: Placement
    weights_region: Placement
    arena_size: int
    model_size: int
    arena_regions: tuple["ArenaRegion", ...]
    allocate_arenas: bool
    has_dcache: bool
    manages_shared_ssram_power: bool
    ssram_full_power_enum: str
    force_shared_sram: bool
    psram_clock_hz: int
    dcache: str = "on"
    #: ``profiling.dcache_emulate_kb`` in bytes; 0 when the full cache runs.
    dcache_emulate_bytes: int = 0
    #: The catalog's data-cache size in bytes, which the firmware checks
    #: against CCSIDR before emulating; 0 when not emulating.
    dcache_bytes: int = 0


@dataclass(frozen=True)
class PmuContext:
    pmu_passes: tuple[PmuPassContext, ...]
    pmu_pass_names: tuple[str, ...]
    has_armv8m_pmu: bool
    cmsis_device_header: str
    perf_mode_symbol: str
    perf_mode_mhz: int
    apollo3_burst: bool
    #: ``soc.pmu_max_ops`` — sizes the per-layer instrumentation storage in
    #: every engine's firmware (kMaxLayers / kMaxOps).
    pmu_max_ops: int
    per_layer_profiling: bool = True


@dataclass(frozen=True)
class PowerWindowContext:
    iterations: int
    warmup: int
    clean_warmup: int
    clean_iters: int
    window_mode: str
    window_target_ms: int
    window_min: int
    window_max: int
    clean_window_probe: str
    clean_window_trace: bool
    extreme_mode: bool
    heartbeat_enabled: bool
    heartbeat_every_n_ops: int
    heartbeat_every_ms: int
    clean_window_timer: str
    #: Effective timer for the dedicated power binary's measured window —
    #: ``SocCapabilities.power_window_timer``, which owns the predicate.  The
    #: templates select between this and ``clean_window_timer`` on
    #: ``power_only`` alone and carry no policy of their own.
    power_window_timer: str
    #: ``SocCapabilities.clean_window_needs_probe_attach`` — the profile
    #: binary's DWT-timed window only advances while a debugger holds the core
    #: debug power domain up, so it must not open before the host attach
    #: completes.  The capability owns the predicate; the templates combine it
    #: with the transport (only RTT exposes a host-attach signal) and
    #: ``power_only``, exactly as they do for the two window timers above.
    clean_window_needs_probe_attach: bool
    gate_debug_domain_in_window: bool
    broad_peripheral_shutdown: bool
    crypto_otp_shutdown: bool
    has_radio_subsystem: bool
    ble_reset_gpio_pin: int | None


@dataclass(frozen=True)
class EngineContext:
    engine_type: EngineType
    engine_header: str
    resolver_mode: str
    resolver_max_ops: int
    resolver_registrations: tuple[str, ...]
    resource_variable_count: int
    aot_prefix: str
    aot_op_manifest: tuple[AotOpContext, ...]
    executorch_method_arena_size: int
    executorch_planned_arena_size: int
    executorch_temporary_arena_size: int
    executorch_input_size: int
    executorch_output_size: int
    # Resolved per-buffer regions, always "tcm" or "sram".
    executorch_planned_arena_region: str
    executorch_method_arena_region: str
    executorch_temporary_arena_region: str
    executorch_io_region: str
    has_ethos_u: bool = False
    npu_tolerate_power_ack: bool = False
    #: ``profiling.input_fill``; only heliaAOT renders read it.
    input_fill: str = "zero"
    #: ``profiling.transfer_timeout_probe``; only for a heliaAOT module with
    #: its emitted transfer provider.
    transfer_timeout_probe: bool = False
    #: ``profiling.stream_evidence``; only for a heliaAOT module that binds a
    #: stream pool, on a part with an explicit D-cache.
    stream_evidence: bool = False
    sweep_evidence: bool = False
    transfer_diagnostics: str = "off"
    transfer_diagnostic_iterations: int = 1
    transfer_trace_max_pieces: int = 256
    transfer_costs: bool = False
    companion_provider: bool = False
    transfer_geometry: tuple[Cell, ...] = ()


@dataclass(frozen=True)
class FirmwareRenderContext:
    sync: SyncContext
    transport: TransportContext
    memory: MemoryContext
    pmu: PmuContext
    power_window: PowerWindowContext
    power_monitor: PowerMonitorContext
    engine: EngineContext

    @classmethod
    def from_pipeline_context(
        cls,
        ctx: "PipelineContext",
        *,
        arena_regions: list["ArenaRegion"] | None = None,
    ) -> "FirmwareRenderContext":
        config = ctx.config
        soc = ctx.resolved_soc
        board = ctx.resolved_board
        artifacts = ctx.prepared_artifacts
        if config.profiling.transfer_diagnostics != "off" or config.profiling.transfer_costs:
            if (
                not isinstance(artifacts, HeliaAotArtifacts)
                or not artifacts.per_layer_profiling
                or not config.profiling.per_layer
                or (
                    artifacts.aot_transfer_cmake_target is None
                    and config.profiling.transfer_diagnostics != "off"
                )
                or artifacts.resolved_backend == "ethos_u"
                or soc.capabilities.clock.clean_window_timer != "stimer"
            ):
                raise FirmwareError(
                    "Transfer diagnostics need an AOT table schedule with per-layer callbacks, "
                    "an emitted DMA provider and a supported CPU/STIMER target.",
                    hint="Use a supported CPU module or set profiling.transfer_diagnostics: off.",
                )
        geometry = ()
        if config.profiling.transfer_costs:
            assert isinstance(artifacts, HeliaAotArtifacts)
            sources = [
                r
                for r in arena_regions or ()
                if r.role is ArenaRole.CONSTANT and r.placement is Placement.PSRAM
            ]
            if len(sources) != 1:
                raise FirmwareError(
                    "Transfer calibration requires one PSRAM constant source arena; found "
                    + str(len(sources))
                )
            if provider_schedule(config, artifacts) == "model":
                plan = converted_plan(artifacts.report_files, artifacts.aot_prefix)
                geometry = schedule_cells(json.loads(plan.read_bytes()))
        if config.profiling.transfer_diagnostics == "trace" or config.profiling.transfer_costs:
            from ..runtime.records import runtime

            assert isinstance(artifacts, HeliaAotArtifacts)
            record = runtime("helia-aot", artifacts.helia_aot_version)
            if record is None or not record.transfer_observer:
                raise FirmwareError(
                    "Transfer traces require a recorded released AOT completion observer.",
                    hint="Use timing/overlap diagnostics until an observer-bearing runtime is adopted.",
                )
            manifest = artifacts.aot_op_manifest
            # Table callback IDs are positions: github.com/AmbiqAI/helia-aot/blob/main/helia_aot/views.py.
            if (
                manifest is None
                or len(manifest) > soc.pmu_max_ops
                or any(op.get("idx") != index for index, op in enumerate(manifest))
            ):
                raise FirmwareError(
                    "Transfer traces require a bounded operator manifest with consecutive "
                    "execution positions matching AOT table callbacks.",
                )
        emulate_kb = config.profiling.dcache_emulate_kb
        cache_kb = dcache_kib(config.platform_registry.selections.get(config.target.board))
        if emulate_kb is not None and (
            not isinstance(artifacts, HeliaAotArtifacts)
            or not artifacts.per_layer_profiling
            or artifacts.resolved_backend == "ethos_u"
            or cache_kb is None
        ):
            raise FirmwareError(
                "profiling.dcache_emulate_kb needs a heliaAOT CPU module with per-layer "
                "callbacks on a target with a recorded data-cache size.",
                hint="Use a CPU module with module.schedule: table on a built-in Apollo5 "
                "board, or leave profiling.dcache_emulate_kb unset.",
            )
        if (
            emulate_kb is not None
            and isinstance(artifacts, HeliaAotArtifacts)
            and artifacts.aot_transfer_cmake_target is not None
        ):
            # DMA pieces in flight keep moving while the filler runs, and the
            # subtraction would take that overlapped time out of the latency.
            raise FirmwareError(
                "profiling.dcache_emulate_kb cannot time a module with dma transfer "
                "units: the filler cycles it subtracts can overlap their transfers.",
                hint="Convert with cpu transfer units, or leave profiling.dcache_emulate_kb unset.",
            )
        if not artifacts.per_layer_profiling and config.profiling.stream_evidence:
            raise FirmwareError(
                "profiling.stream_evidence requires per-layer callbacks.",
                hint="Use module.schedule: table for instrumented transfer evidence.",
            )
        engine_type = artifacts.engine_type
        arena_region = ctx.arena_region or Placement.TCM
        weights_region = ctx.weights_region or Placement.MRAM
        aot_arena_regions = tuple(arena_regions or ())
        clock = ctx.run_metadata.platform
        if clock is None:
            # A sub-field of the (non-optional) run_metadata, so no
            # PipelineContext accessor covers it — same stage-ordering
            # precondition, stated the same way.
            raise PipelineError(
                "ctx.run_metadata.platform is not available — ResolvePlatformStage has not run.",
                hint="ResolvePlatformStage must run before firmware render "
                "context construction. This is a bug in heliaPROFILER — "
                "please file an issue.",
            )
        perf_mode_mhz = clock.cpu_clock_mhz
        burst_base_mhz = soc.capabilities.clock.direct_burst_base_mhz
        resolver_plan = build_resolver_plan(
            engine_type=engine_type,
            engine_config=config.engine.config,
            model_analysis=ctx.model_analysis,
            ethos_u=artifacts.resolved_backend == "ethos_u",
        )
        resource_variable_count = sum(
            1
            for layer in (ctx.model_analysis.layers if ctx.model_analysis else ())
            if layer.op == "VAR_HANDLE"
        )
        # Engine-specific render inputs, narrowed once here. EngineContext
        # keeps a field per engine's inputs, so an engine that does not own a
        # given field renders the same neutral value it always has: aot_prefix
        # "", no operator manifest, arenas allocated by the engine, ExecuTorch
        # sizes 0, and every ExecuTorch buffer following the resolved arena
        # region.
        if isinstance(artifacts, HeliaAotArtifacts):
            if (
                config.profiling.transfer_timeout_probe
                and artifacts.aot_transfer_cmake_target is None
            ):
                raise FirmwareError(
                    "profiling.transfer_timeout_probe needs a heliaAOT module with its "
                    "emitted transfer provider, and this module has none.",
                    hint="Convert with dma transfer units and module.type nsx, or turn "
                    "the probe off.",
                )
            aot_prefix = artifacts.aot_prefix
            allocate_arenas = artifacts.aot_allocate_arenas
            if config.profiling.stream_evidence:
                _check_stream_evidence(soc, aot_arena_regions, allocate_arenas=allocate_arenas)
            aot_manifest = tuple(
                AotOpContext(
                    id=-1 if op["id"] is None else int(op["id"]),
                    # A custom operator's key can hold any character; the
                    # firmware prints it inside a C literal and a CSV row.
                    op_type=re.sub(r"[^0-9A-Za-z_]", "_", str(op["op_type"])),
                )
                for op in (artifacts.aot_op_manifest or [])
            )
        else:
            aot_prefix = ""
            allocate_arenas = True
            aot_manifest = ()

        default_executorch_region = _executorch_default_region(arena_region)
        if isinstance(artifacts, ExecutorchArtifacts):
            method_arena_size = artifacts.executorch_method_arena_size
            planned_arena_size = artifacts.executorch_planned_arena_size
            temporary_arena_size = artifacts.executorch_temporary_arena_size
            input_size = artifacts.executorch_input_size
            output_size = artifacts.executorch_output_size
            # Per-buffer overrides win; otherwise every runtime buffer follows
            # the run's resolved arena region (which the memory planner keeps
            # within tcm/sram for ExecuTorch).
            planned_arena_region = (
                artifacts.executorch_planned_arena_region or default_executorch_region
            )
            method_arena_region = (
                artifacts.executorch_method_arena_region or default_executorch_region
            )
            temporary_arena_region = (
                artifacts.executorch_temporary_arena_region or default_executorch_region
            )
            io_region = artifacts.executorch_io_region or default_executorch_region
        else:
            method_arena_size = 0
            planned_arena_size = 0
            temporary_arena_size = 0
            input_size = 0
            output_size = 0
            planned_arena_region = default_executorch_region
            method_arena_region = default_executorch_region
            temporary_arena_region = default_executorch_region
            io_region = default_executorch_region

        per_layer_profiling = artifacts.per_layer_profiling
        pmu_passes = tuple(_resolve_pmu_passes(config, soc)) if per_layer_profiling else ()
        transport = config.target.transport
        printf_linkage = "static " if engine_type is EngineType.HELIA_AOT else ""
        return cls(
            sync=SyncContext.from_pipeline_context(ctx),
            transport=TransportContext(
                transport=transport,
                usb_serial_marker=usb_marker_serial(ctx.effective_jlink_serial),
                usb_serial_product=USB_MARKER_PRODUCT,
                printf_linkage=printf_linkage,
            ),
            memory=MemoryContext(
                arena_region=arena_region,
                weights_region=weights_region,
                arena_size=config.model.arena_size or DEFAULT_ARENA_SIZE_BYTES,
                model_size=config.model.path.stat().st_size if config.model.path.exists() else 0,
                arena_regions=aot_arena_regions,
                allocate_arenas=allocate_arenas,
                has_dcache=soc.capabilities.memory.has_dcache,
                manages_shared_ssram_power=soc.capabilities.memory.has_shared_ssram_power_domain,
                ssram_full_power_enum=soc.ssram_full_power_enum,
                force_shared_sram=config.profiling.force_shared_sram,
                psram_clock_hz=config.target.psram.clock_hz,
                dcache=config.profiling.dcache,
                dcache_emulate_bytes=(emulate_kb or 0) * 1024,
                dcache_bytes=(cache_kb or 0) * 1024 if emulate_kb else 0,
            ),
            pmu=PmuContext(
                per_layer_profiling=per_layer_profiling,
                pmu_passes=pmu_passes,
                pmu_pass_names=tuple(p.name for p in pmu_passes),
                has_armv8m_pmu="armv8m-pmu" in soc.profiling_backends,
                cmsis_device_header=soc.cmsis_header,
                perf_mode_symbol=clock.cpu_perf_tier,
                perf_mode_mhz=perf_mode_mhz,
                apollo3_burst=burst_base_mhz is not None and perf_mode_mhz > burst_base_mhz,
                pmu_max_ops=soc.pmu_max_ops,
            ),
            power_window=PowerWindowContext(
                iterations=config.profiling.iterations,
                warmup=config.profiling.warmup,
                clean_warmup=max(1, config.profiling.warmup),
                clean_iters=max(1, config.profiling.iterations),
                window_mode=config.profiling.window_mode,
                window_target_ms=config.effective_window_target_ms,
                window_min=config.profiling.window_min,
                window_max=config.profiling.window_max,
                clean_window_probe=config.profiling.clean_window_probe,
                clean_window_trace=config.profiling.clean_window_trace,
                extreme_mode=config.profiling.extreme_mode,
                heartbeat_enabled=config.target.heartbeat.enabled,
                heartbeat_every_n_ops=(
                    config.target.heartbeat.every_n_ops if config.target.heartbeat.enabled else 0
                ),
                heartbeat_every_ms=(
                    config.target.heartbeat.every_ms if config.target.heartbeat.enabled else 0
                ),
                # The filler's cycles come from DWT, which needs the debug
                # domain on through the window; power capture is refused.
                clean_window_timer=(
                    "dwt" if emulate_kb else soc.capabilities.clock.clean_window_timer
                ),
                power_window_timer=soc.capabilities.power_window_timer,
                clean_window_needs_probe_attach=(soc.capabilities.clean_window_needs_probe_attach),
                gate_debug_domain_in_window=(
                    not emulate_kb and soc.capabilities.clock.gate_debug_domain_in_window
                ),
                broad_peripheral_shutdown=soc.capabilities.clock.broad_peripheral_shutdown,
                crypto_otp_shutdown=soc.capabilities.clock.crypto_otp_shutdown,
                has_radio_subsystem=soc.has_radio_subsystem,
                ble_reset_gpio_pin=board.ble_reset_gpio_pin,
            ),
            power_monitor=PowerMonitorContext.from_config(config),
            engine=EngineContext(
                engine_type=engine_type,
                engine_header=artifacts.engine_header,
                resolver_mode=resolver_plan.mode,
                resolver_max_ops=resolver_plan.max_ops,
                resolver_registrations=tuple(resolver_plan.registrations),
                resource_variable_count=resource_variable_count,
                aot_prefix=aot_prefix,
                aot_op_manifest=aot_manifest,
                executorch_method_arena_size=method_arena_size,
                executorch_planned_arena_size=planned_arena_size,
                executorch_temporary_arena_size=temporary_arena_size,
                executorch_input_size=input_size,
                executorch_output_size=output_size,
                executorch_planned_arena_region=planned_arena_region,
                executorch_method_arena_region=method_arena_region,
                executorch_temporary_arena_region=temporary_arena_region,
                executorch_io_region=io_region,
                has_ethos_u=artifacts.resolved_backend == "ethos_u",
                npu_tolerate_power_ack=board.is_fpga,
                input_fill=config.profiling.input_fill.value,
                transfer_timeout_probe=config.profiling.transfer_timeout_probe,
                stream_evidence=config.profiling.stream_evidence,
                sweep_evidence=config.profiling.sweep_evidence,
                transfer_costs=config.profiling.transfer_costs,
                transfer_geometry=geometry,
                companion_provider=provider_schedule(config, artifacts) in {"plan", "probe"},
                transfer_diagnostics=config.profiling.transfer_diagnostics,
                transfer_diagnostic_iterations=config.profiling.transfer_diagnostic_iterations,
                transfer_trace_max_pieces=config.profiling.transfer_trace_max_pieces,
            ),
        )

    @property
    def power_binary_needs_gpio(self) -> bool:
        """Whether the dedicated power binary needs the nsx-gpio module.

        Two independent consumers: the GPIO lock-step handshake (external
        mode) and the BLE-controller reset drive on Blue-variant boards
        (see ``_ble_reset.j2``), which is emitted regardless of mode. Both
        the ``nsx_gpio.h`` include and the CMake link line read this single
        property, and ``firmware/__init__.py`` selects the module on the
        same basis — when the link condition was narrower than the include,
        an internal-mode run on a Blue board fetched nsx-gpio, emitted the
        header, and failed to compile with 'nsx_gpio.h: No such file'.
        """
        return self.sync.power_sync_enabled or self.power_window.ble_reset_gpio_pin is not None

    def to_template_vars(self, *, power_only: bool = False) -> dict[str, object]:
        """Flatten typed fields to the legacy Jinja variable names.

        ``power_only`` selects which binary this render produces: the
        transport-attached PMU-phase binary (False, the default) or the
        dedicated free-running power binary (True). It is passed here rather
        than stored on the context because one context renders both binaries
        of a run — and the window-timer resolution below depends on it.
        """
        return {
            "power_only": power_only,
            **resolve_window_timer(
                clean_window_probe=self.power_window.clean_window_probe,
                power_only=power_only,
                power_window_timer=self.power_window.power_window_timer,
                clean_window_timer=self.power_window.clean_window_timer,
            ),
            "power_sync_enabled": self.sync.power_sync_enabled,
            "power_binary_needs_gpio": self.power_binary_needs_gpio,
            "sync_gpio_pin": self.sync.sync_gpio_pin,
            "lockstep": self.sync.lockstep,
            "state_gpio_pin": self.sync.state_gpio_pin,
            "go_gpio_pin": self.sync.go_gpio_pin,
            "transport": self.transport.transport,
            "usb_serial_marker": self.transport.usb_serial_marker,
            "usb_serial_product": self.transport.usb_serial_product,
            "printf_linkage": self.transport.printf_linkage,
            "arena_region": self.memory.arena_region,
            "weights_region": self.memory.weights_region,
            "arena_size": self.memory.arena_size,
            "model_size": self.memory.model_size,
            "arena_regions": self.memory.arena_regions,
            "allocate_arenas": self.memory.allocate_arenas,
            "has_dcache": self.memory.has_dcache,
            "dcache": self.memory.dcache,
            "dcache_emulate_bytes": self.memory.dcache_emulate_bytes,
            "dcache_bytes": self.memory.dcache_bytes,
            "manages_shared_ssram_power": self.memory.manages_shared_ssram_power,
            "ssram_full_power_enum": self.memory.ssram_full_power_enum,
            "force_shared_sram": self.memory.force_shared_sram,
            "psram_clock_hz": self.memory.psram_clock_hz,
            "pmu_passes": self.pmu.pmu_passes,
            "per_layer_profiling": self.pmu.per_layer_profiling,
            "pmu_pass_names": self.pmu.pmu_pass_names,
            "has_armv8m_pmu": self.pmu.has_armv8m_pmu,
            "cmsis_device_header": self.pmu.cmsis_device_header,
            "perf_mode_symbol": self.pmu.perf_mode_symbol,
            "perf_mode_mhz": self.pmu.perf_mode_mhz,
            "apollo3_burst": self.pmu.apollo3_burst,
            "pmu_max_ops": self.pmu.pmu_max_ops,
            "iterations": self.power_window.iterations,
            "warmup": self.power_window.warmup,
            "clean_warmup": self.power_window.clean_warmup,
            "clean_iters": self.power_window.clean_iters,
            "window_mode": self.power_window.window_mode,
            "window_target_ms": self.power_window.window_target_ms,
            "window_min": self.power_window.window_min,
            "window_max": self.power_window.window_max,
            "clean_window_trace": self.power_window.clean_window_trace,
            "extreme_mode": self.power_window.extreme_mode,
            "heartbeat_enabled": self.power_window.heartbeat_enabled,
            "heartbeat_every_n_ops": self.power_window.heartbeat_every_n_ops,
            "heartbeat_every_ms": self.power_window.heartbeat_every_ms,
            "clean_window_needs_probe_attach": (self.power_window.clean_window_needs_probe_attach),
            "gate_debug_domain_in_window": self.power_window.gate_debug_domain_in_window,
            "broad_peripheral_shutdown": self.power_window.broad_peripheral_shutdown,
            "crypto_otp_shutdown": self.power_window.crypto_otp_shutdown,
            "has_radio_subsystem": self.power_window.has_radio_subsystem,
            "ble_reset_gpio_pin": self.power_window.ble_reset_gpio_pin,
            "power_monitor": self.power_monitor.power_monitor,
            "ina228_required": self.power_monitor.ina228_required,
            "ina228_i2c_iom": self.power_monitor.ina228_i2c_iom,
            "ina228_i2c_address": self.power_monitor.ina228_i2c_address,
            "ina228_i2c_speed_hz": self.power_monitor.ina228_i2c_speed_hz,
            "ina228_shunt_micro_ohms": self.power_monitor.ina228_shunt_micro_ohms,
            "ina228_max_current_ma": self.power_monitor.ina228_max_current_ma,
            "ina228_conversion_time_us": self.power_monitor.ina228_conversion_time_us,
            "ina228_averaging_count": self.power_monitor.ina228_averaging_count,
            "ina228_adc_range": self.power_monitor.ina228_adc_range,
            "ina228_current_lsb_divisor": self.power_monitor.ina228_current_lsb_divisor,
            "ina228_calibration_id": self.power_monitor.ina228_calibration_id,
            # Wire-protocol spelling of the engine, emitted as HPX_ENGINE= by
            # every firmware template (_main_base.cc.j2).  The host parser
            # takes any HPX_(\w+)=value line, so the hyphenated EngineType
            # values are underscored here rather than shipped as-is.
            "engine_wire_name": self.engine.engine_type.wire_name,
            "engine_header": self.engine.engine_header,
            "resolver_mode": self.engine.resolver_mode,
            "resolver_max_ops": self.engine.resolver_max_ops,
            "resolver_registrations": self.engine.resolver_registrations,
            "resource_variable_count": self.engine.resource_variable_count,
            "aot_prefix": self.engine.aot_prefix,
            "aot_op_manifest": self.engine.aot_op_manifest,
            "executorch_method_arena_size": self.engine.executorch_method_arena_size,
            "executorch_planned_arena_size": self.engine.executorch_planned_arena_size,
            "executorch_temporary_arena_size": (self.engine.executorch_temporary_arena_size),
            "executorch_input_size": self.engine.executorch_input_size,
            "executorch_output_size": self.engine.executorch_output_size,
            "executorch_planned_arena_region": self.engine.executorch_planned_arena_region,
            "executorch_method_arena_region": self.engine.executorch_method_arena_region,
            "executorch_temporary_arena_region": (self.engine.executorch_temporary_arena_region),
            "executorch_io_region": self.engine.executorch_io_region,
            "has_ethos_u": self.engine.has_ethos_u,
            "npu_tolerate_power_ack": self.engine.npu_tolerate_power_ack,
            "input_fill": self.engine.input_fill,
            "transfer_timeout_probe": self.engine.transfer_timeout_probe,
            "stream_evidence": self.engine.stream_evidence,
            "sweep_evidence": self.engine.sweep_evidence,
            "transfer_costs": self.engine.transfer_costs,
            "transfer_geometry": self.engine.transfer_geometry,
            "companion_provider": self.engine.companion_provider,
            "transfer_diagnostics": self.engine.transfer_diagnostics,
            "transfer_diagnostic_iterations": self.engine.transfer_diagnostic_iterations,
            "transfer_trace_max_pieces": self.engine.transfer_trace_max_pieces,
        }


def _check_stream_evidence(
    soc: Any, regions: tuple["ArenaRegion", ...], *, allocate_arenas: bool
) -> None:
    """profiling.stream_evidence needs per-range D-cache maintenance and something to apply
    it to: a bound stream pool (the poison) or PSRAM or MRAM constant arenas (the invalidate)."""
    if not soc.capabilities.memory.has_dcache:
        raise ConfigError(
            f"profiling.stream_evidence needs a part with an explicit D-cache (Apollo5 "
            f"family); {soc.name} has none.",
            hint="Turn profiling.stream_evidence off for this target.",
        )
    bound = () if allocate_arenas else regions
    if not any(
        region.role is ArenaRole.POOL
        or (region.role is ArenaRole.CONSTANT and region.placement in INVALIDATED_CONSTANTS)
        for region in bound
    ):
        raise ConfigError(
            "profiling.stream_evidence needs a heliaAOT module whose stream pool or "
            "PSRAM or MRAM constant arenas hpx binds, and this module has neither.",
            hint="Convert with memory.allocate_arenas: false and either memory.stream_pool "
            "or constants in PSRAM or MRAM, or turn the setting off.",
        )


def resolve_window_timer(
    *,
    clean_window_probe: str,
    power_only: bool,
    power_window_timer: str,
    clean_window_timer: str,
) -> dict[str, object]:
    """Resolve which clock times the measured window — host-side, once (#118).

    The measured window must not be timed by a clock the binary cannot read.
    ``DWT->CYCCNT`` lives in the CoreSight debug domain, which the dedicated
    power binary either powers down itself or simply has nothing holding up
    (it free-runs with no debugger asserting CDBGPWRUPREQ) — reads are then
    frozen or garbage and the reported window duration is wrong (#106, #107).
    The per-SoC half of that predicate lives in
    ``SocCapabilities.power_window_timer``; this function owns the
    per-render half: pick the power binary's answer under ``power_only``,
    the family preference (``clean_window_timer``, finer DWT resolution
    under an attached debugger) otherwise.

    The opt-in busy_loop probe is pinned to STIMER on every family — a
    deliberate simplification, not a per-family necessity: only Apollo5 and
    the Apollo3/4 power binaries actually lose DWT, but one clock for all
    three trades DWT's cycle resolution for STIMER's ~30.5 us tick,
    negligible on a multi-millisecond window and cheap next to a second
    code path whose only reachable configuration is the one family
    combination that does not need it. The per-family answer would instead
    calibrate against an already-dead DWT on AP3/AP4 power binaries,
    fabricating the reported window duration (#112).

    The templates read the resolved names from
    ``SocCapabilities.power_window_timer`` and carry no policy of their own.
    """
    # ``==`` rather than ``is``: the parameter is annotated ``str`` because
    # this is the render boundary — production passes the config's
    # ``CleanWindowProbe`` member through, while hand-built render contexts
    # pass the bare wire string.  A ``StrEnum`` member compares equal to its
    # value, so one comparison covers both.
    busy_loop_probe = clean_window_probe == CleanWindowProbe.BUSY_LOOP
    window_timer = (
        "stimer" if busy_loop_probe else (power_window_timer if power_only else clean_window_timer)
    )
    return {
        "busy_loop_probe": busy_loop_probe,
        "window_timer": window_timer,
        "use_stimer_window": window_timer == "stimer",
    }


def _executorch_default_region(arena_region: Placement) -> str:
    """RAM region every ExecuTorch runtime buffer follows unless overridden.

    The adapter rejects non-RAM model.arena_location values for ExecuTorch,
    so anything else here is a planner artifact; clamp it to tcm.
    """
    return arena_region.value if arena_region.value in ("tcm", "sram") else "tcm"


def _resolve_pmu_passes(config: Any, soc: Any | None = None) -> list[PmuPassContext]:
    profiling = config.profiling
    if soc is not None:
        supported_groups = supported_groups_for_domains(soc.profiling_domains)
        try:
            validate_group_selection(profiling.pmu_counters, supported_groups=supported_groups)
        except ValueError as exc:
            raise FirmwareError(
                str(exc),
                hint=(
                    f"Target '{soc.name}' supports PMU groups: "
                    f"{', '.join(supported_groups) if supported_groups else 'none'}."
                ),
            ) from exc

    counters = resolve_counters(profiling.pmu_counters)
    passes = plan_passes(counters)
    return [
        PmuPassContext(
            name=p.name,
            event_ids=tuple(f"0x{c.event_id:04X}" for c in p.counters),
            counter_names=tuple(c.name for c in p.counters),
            num_counters=len(p.counters),
            group=p.group,
        )
        for p in passes
    ]
