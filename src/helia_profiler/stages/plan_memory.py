"""Plan memory: choose placement and validate against capacity.

Two responsibilities:

1. **Resolve placement** — translate optional ``model.arena_location`` /
    ``model.weights_location`` controls plus the SoC memory layout into
    concrete ``arena_region`` and ``weights_region``
   values written to ``ctx``.  These drive the section attributes the
   firmware template applies to ``model_data[]`` and ``g_arena[]``.

2. **Build / validate the memory plan** — produce a ``MemoryPlan`` on
   ``ctx.memory_plan`` describing how much of each SoC memory region will
   be consumed.  Engines that know their layout (heliaAOT) supply the
   plan directly via ``EngineArtifacts.memory_plan``; otherwise we
   synthesise a single-arena plan from arena/model sizes and the
   resolved placement.  Each region is then sized against the SoC's
   ``MemoryLayout`` and any overflow raises ``PlatformError`` with an
   actionable hint *before* firmware is built. An overflow of MRAM alone
   in an otherwise valid plan raises ``ImageTooLargeError`` instead, so
   ``hpx validate`` skips the case.

Auto policy (greedy fastest-fit, arena prioritized over weights):

* both fit in TCM → both in TCM
* arena fits in TCM, weights fit in SRAM → arena=TCM, weights=SRAM
* arena fits in TCM, weights need MRAM → arena=TCM, weights=MRAM
* arena needs SRAM → arena=SRAM, weights=MRAM
* arena needs MRAM → arena=MRAM, weights=MRAM (rare; arena cannot be
  truly placed in non-volatile MRAM, so this case fails validation)

ExecuTorch normalizes an automatic MRAM arena choice to its firmware's TCM
fallback. Its per-buffer overrides still take precedence.

``auto`` never falls back to PSRAM; PSRAM requires explicit opt-in
because of the runtime upload handshake.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from ..config import DEFAULT_ARENA_SIZE_BYTES, Transport
from ..engines import EngineType
from ..engines.base import ExecutorchArtifacts, HeliaAotArtifacts
from ..errors import ImageTooLargeError, PlatformError
from ..firmware.headers import word_padded
from ..pipeline import PipelineContext
from ..placement import (
    ArenaRole,
    MemoryRegion,
    Placement,
    admit_memory_plan,
    placement_capacities,
    resolve_fastest_fit_placement,
)
from ..platform import MemoryLayout, PmuTier, SocDef, SocFamily
from ..platform.catalog import dcache_kib
from ..results import ConsumerKind, MemoryConsumer, MemoryPlan, MemoryRegionUsage

if TYPE_CHECKING:
    from ..platform.linker.model import LinkerInput

log = logging.getLogger("hpx")


# Mapping of MemoryPlan region names to MemoryLayout fields.
_REGION_FIELDS: dict[MemoryRegion, str] = {
    MemoryRegion.MRAM: "mram_kb",
    MemoryRegion.SRAM: "sram_kb",
    MemoryRegion.DTCM: "dtcm_kb",
    MemoryRegion.ITCM: "itcm_kb",
    MemoryRegion.PSRAM: "psram_kb",
}


class PlanMemoryStage:
    @property
    def name(self) -> str:
        return "plan_memory"

    def should_skip(self, ctx: PipelineContext) -> bool:
        return False

    def run(self, ctx: PipelineContext) -> None:
        # 1. Resolve logical placement first (used by both AOT and
        #    interpreter paths for downstream firmware rendering).
        arena_region, weights_region = _resolve_placement(ctx)
        ctx.arena_region = arena_region
        ctx.weights_region = weights_region
        log.info(
            "Placement: arena=%s, weights=%s",
            arena_region,
            weights_region,
        )

        # Include HPX-owned firmware storage before checking capacity.
        plan = self._select_plan(ctx)
        plan = _add_hpx_owned_consumers(plan, ctx)
        plan = self._apply_capacities(plan, ctx)
        platform = ctx.run_metadata.platform_provenance
        self._validate(plan, expected=platform.expected_linker if platform is not None else None)

        ctx.memory_plan = plan
        ctx.declared_memory_plan = plan
        ctx.run_metadata.memory_plan = plan

        log.info("Memory plan (%s):", plan.engine)
        for r in plan.regions:
            if r.capacity > 0 or r.used > 0:
                pct = (r.used * 100 / r.capacity) if r.capacity else 0
                log.info(
                    "  %-6s %7d / %7d B (%5.1f%%)",
                    r.region,
                    r.used,
                    r.capacity,
                    pct,
                )

    def _select_plan(self, ctx: PipelineContext) -> MemoryPlan:
        """Prefer the engine-supplied plan; synthesise one otherwise.

        A FAILED heliaAOT extraction gets a capacities-only plan (#133): a
        TFLM-shaped synthesis would book a ``tensor_arena`` and a
        ``model_flatbuffer`` no AOT binary has. Wrong numbers with no
        warning are worse than none.
        """
        artifacts = ctx.engine_artifacts
        if artifacts is not None and artifacts.memory_plan is not None:
            return artifacts.memory_plan
        if ctx.config.engine.type is EngineType.HELIA_AOT:
            log.warning(
                "heliaAOT did not supply a memory plan (extraction failed "
                "or fields were missing); the plan records capacities and "
                "hpx-owned consumers only — no arena/weights figures."
            )
            return MemoryPlan(engine=ctx.config.engine.type)
        return self._synthesise_plan(ctx)

    def _synthesise_plan(self, ctx: PipelineContext) -> MemoryPlan:
        """Build a single-arena plan for engines (litert/heliaRT) that don't
        expose per-region allocations themselves.

        Uses the resolved ``ctx.arena_region`` and ``ctx.weights_region``
        for placement, so the plan reflects what the firmware template
        will actually emit.
        """
        engine_type = ctx.config.engine.type
        artifacts = ctx.engine_artifacts
        arena = int(ctx.config.model.arena_size or DEFAULT_ARENA_SIZE_BYTES)

        try:
            model_bytes = int(ctx.config.model.path.stat().st_size)
        except OSError:
            model_bytes = 0

        weight_phys = (ctx.weights_region or Placement.MRAM).region
        arena_phys = (ctx.arena_region or Placement.TCM).region

        region_map: dict[MemoryRegion, list[MemoryConsumer]] = {}

        def add(region: MemoryRegion, name: str, size: int, kind: str) -> None:
            if size > 0:
                region_map.setdefault(region, []).append(
                    MemoryConsumer(name=name, size=size, kind=ConsumerKind(kind))
                )

        if model_bytes > 0:
            # model_data[] and the fixture's PSRAM copy are word-padded; a
            # host-uploaded PSRAM image is the model's exact bytes.
            uploaded = weight_phys is MemoryRegion.PSRAM and ctx.fixture is None
            stored = model_bytes if uploaded else word_padded(model_bytes)
            add(
                weight_phys,
                "pte_program" if engine_type is EngineType.EXECUTORCH else "model_flatbuffer",
                stored,
                "weights",
            )
            if ctx.fixture is not None and weight_phys is MemoryRegion.PSRAM:
                add(MemoryRegion.MRAM, "fixture_model_staging", stored, "weights")

        if engine_type is EngineType.EXECUTORCH and isinstance(artifacts, ExecutorchArtifacts):
            # The generated ExecuTorch runner owns several explicit buffers in
            # addition to the PTE memory-planned arena. Each buffer follows
            # the run's arena region unless its engine.config *_location
            # override places it elsewhere; account them where the firmware
            # actually puts them.
            def executorch_region(override: str | None) -> MemoryRegion:
                if override == "tcm":
                    return MemoryRegion.DTCM
                if override == "sram":
                    return MemoryRegion.SRAM
                return arena_phys

            # Every size below is a required positive int on
            # ExecutorchArtifacts (the adapter resolves each through
            # _positive_int), so none of them needs a fallback.
            add(
                executorch_region(artifacts.executorch_planned_arena_region),
                "planned_arena",
                artifacts.executorch_planned_arena_size,
                "arena",
            )
            add(
                executorch_region(artifacts.executorch_method_arena_region),
                "method_arena",
                artifacts.executorch_method_arena_size,
                "other",
            )
            add(
                executorch_region(artifacts.executorch_temporary_arena_region),
                "temporary_arena",
                artifacts.executorch_temporary_arena_size,
                "other",
            )
            add(
                executorch_region(artifacts.executorch_io_region),
                "input_buffer",
                artifacts.executorch_input_size,
                "other",
            )
            add(
                executorch_region(artifacts.executorch_io_region),
                "output_buffer",
                artifacts.executorch_output_size,
                "other",
            )
            # pmu_layer_records is booked by _add_hpx_owned_consumers (#133):
            # every engine reserves the array, not just this one.
        else:
            add(arena_phys, "tensor_arena", arena, "arena")

        regions = tuple(
            MemoryRegionUsage(
                region=name,
                capacity=0,  # filled by _apply_capacities
                used=sum(c.size for c in consumers),
                consumers=tuple(consumers),
            )
            for name, consumers in region_map.items()
        )

        return MemoryPlan(
            engine=engine_type,
            regions=regions,
            model_weight_bytes=model_bytes,
        )

    def _apply_capacities(
        self,
        plan: MemoryPlan,
        ctx: PipelineContext,
    ) -> MemoryPlan:
        """Fill in per-region capacities from the resolved SoC layout."""
        if ctx.soc is None:
            return plan

        layout: MemoryLayout = ctx.soc.memory

        by_region = {r.region.upper(): r for r in plan.regions}

        rebuilt: list[MemoryRegionUsage] = []
        for region_name, field in _REGION_FIELDS.items():
            cap_kb = int(getattr(layout, field, 0))
            cap_bytes = cap_kb * 1024
            existing = by_region.pop(region_name, None)
            if existing is not None:
                if existing.capacity not in (0, cap_bytes):
                    # An engine-supplied capacity (heliaAOT's own view of
                    # the part) disagrees with SocDef.memory. hpx's table
                    # wins, but silently resolving the disagreement hid a
                    # real signal (#133 survey).
                    log.warning(
                        "%s capacity: engine says %d B, SoC layout says "
                        "%d B — using the SoC layout.",
                        region_name,
                        existing.capacity,
                        cap_bytes,
                    )
                rebuilt.append(
                    MemoryRegionUsage(
                        region=region_name,
                        capacity=cap_bytes,
                        used=existing.used,
                        consumers=existing.consumers,
                    )
                )
            elif cap_bytes > 0:
                rebuilt.append(
                    MemoryRegionUsage(
                        region=region_name,
                        capacity=cap_bytes,
                        used=0,
                    )
                )

        for leftover in by_region.values():
            rebuilt.append(leftover)

        return MemoryPlan(
            engine=plan.engine,
            regions=tuple(rebuilt),
            model_weight_bytes=plan.model_weight_bytes,
            has_overflow=any(r.overflow for r in rebuilt),
        )

    def _validate(self, plan: MemoryPlan, *, expected: LinkerInput | None = None) -> None:
        mram = plan.region(MemoryRegion.MRAM)
        if mram is not None and any(
            c.kind is ConsumerKind.ARENA and c.size > 0 for c in mram.consumers
        ):
            raise PlatformError(
                "Mutable tensor arenas cannot be placed in MRAM.",
                hint="Reduce --arena-size or select a RAM placement with sufficient capacity.",
            )
        for r in plan.regions:
            if r.capacity == 0 and r.used > 0:
                # overflow cannot fire on a 0-capacity region (custom SoC
                # declared without this memory); say so instead of
                # validating clean and failing at link (#179).
                log.warning(
                    "%s: %d B planned into a region with no declared "
                    "capacity — the overflow check cannot see this.",
                    r.region,
                    r.used,
                )
        offenders = [r for r in plan.regions if r.overflow]
        if not offenders:
            return

        lines = [
            f"  {r.region}: {r.used} B used > {r.capacity} B capacity "
            f"(over by {r.used - r.capacity} B)"
            for r in offenders
        ]
        detail = "\n".join(lines)
        first = offenders[0]

        hint = (
            f"{first.region} is over capacity.  Try one of:\n"
            "  * shrink the tensor arena (--arena-size);\n"
            "  * pick a less-aggressive placement\n"
            "    (--weights-location mram);\n"
            "  * move weights to PSRAM (--weights-location psram) if the\n"
            "    board has PSRAM;\n"
            "  * reduce model size (quantise / prune); or\n"
            "  * pick a larger-memory board."
        )
        too_large = all(r.region == MemoryRegion.MRAM for r in offenders)
        if too_large and expected is not None:
            # A skip must not bypass known RAM budgets or reservations checked before linking.
            ram_regions = tuple(r for r in plan.regions if r.region is not MemoryRegion.MRAM)
            admit_memory_plan(replace(plan, regions=ram_regions, has_overflow=False), expected)
        raise (ImageTooLargeError if too_large else PlatformError)(
            f"Memory plan does not fit:\n{detail}",
            hint=hint,
        )


# hpx-owned consumers (#133)
#
# Sizes the firmware reserves that hpx decides HOST-SIDE, a priori — they
# belong in the PLAN (the decision record) so the overflow check accounts
# for them. Every constant below mirrors a template/vendor fact;
# tests/test_plan_memory.py pins the values so drift is a reviewed edit.

#: sizeof of the per-layer record each engine's firmware reserves,
#: kMaxLayers (= soc.pmu_max_ops) times over. 32-bit target ABI:
#:   TFLM/heliaRT: {const char* tag; uint32 counters[4]; bool} -> 24
#:     (hpx_pmu_profiler.h.j2:78-82)
#:   heliaAOT:     {uint32 counters[4]; bool} padded          -> 20
#:     (main_aot.cc.j2:61-64)
#:   ExecuTorch:   {20-byte OperatorEvent; uint32[4]; bool}   -> 40
#:     (main_executorch.cc.j2:73-77; nsx_executorch.h OperatorEvent =
#:     kind + chain_index + instruction_index + two const char* (#301))
PMU_RECORD_SIZE_BYTES: dict[EngineType, int] = {
    EngineType.LITERT: 24,
    EngineType.HELIA_RT: 24,
    EngineType.HELIA_AOT: 20,
    EngineType.EXECUTORCH: 40,
}

#: Per-layer bytes of the Ethos-U accumulation tables the shared
#: ``_npu_pmu.j2`` declares under ``NSX_MEM_SRAM_BSS``, HPX_NPU_MAX_LAYERS
#: (= soc.pmu_max_ops) times over: g_npu_acc uint32[kNpuMaxEvents=4]
#: (16) + g_npu_hit uint8 (1) + g_npu_ovf uint8 (1) — _npu_pmu.j2:39-43.
NPU_PMU_TABLE_BYTES_PER_LAYER = 4 * 4 + 1 + 1

#: TFLM/heliaRT reserve the records INSIDE the HpxPmuProfiler object
#: (g_profiler) — the linked symbol is the whole object, records plus a
#: fixed header. ARMV8M_PMU parts: vptr 4 + nsx_pmu_config_t 196 +
#: counter-name pointers and state 52 = 252. DWT_ONLY parts render the
#: class WITHOUT the config struct or its include (hpx_pmu_profiler.h.j2's
#: has_armv8m_pmu gate), leaving vptr 4 + state 52 = 56 (#180).
_PROFILER_OBJECT_OVERHEAD: dict[PmuTier, int] = {
    PmuTier.ARMV8M_PMU: 252,
    PmuTier.DWT_ONLY: 56,
}

#: SEGGER RTT statics beyond the up buffer itself: the 16-byte default
#: down buffer (SEGGER_RTT_ConfDefaults.h BUFFER_SIZE_DOWN) plus the
#: control block (SEGGER_RTT.h: acID[16] + 2 ints + 3 up + 3 down ring
#: descriptors of 24 B each = 168). hpx never overrides MAX_NUM_*_BUFFERS.
RTT_FIXED_OVERHEAD_BYTES = 16 + 168

#: usb_cdc transport statics: usb_tx_buf[4096] + usb_rx_buf[1024]
#: (_usb_config.j2:2-3; NSX_USB_MIN_CDC_RX_BUFSIZE). The small config
#: struct is deliberately ignored as noise.
USB_CDC_BUFFER_BYTES = 4096 + 1024

#: Boot stack, keyed on the STARTUP DECLARATION, not STACK_SIZE: AP4/AP5
#: startup files declare g_pui32Stack[STACK_SIZE] as uint32 (4096 words =
#: 16 KB); the AP3 family hardcodes g_pui32Stack[1024] = 4 KB and ignores
#: STACK_SIZE entirely (nsx-core startup_gcc.c per part; #133
#: survey). armlink reserves the same amounts as fixed scatter regions.
_BOOT_STACK_BYTES: dict[SocFamily, int] = {
    SocFamily.AP3: 4_096,
    SocFamily.AP4: 16_384,
    SocFamily.AP5: 16_384,
}


def _default_bss_region(family: SocFamily) -> MemoryRegion:
    """Where an unattributed static (plain ``.bss``) lands per family.

    AP3 is the exception (#179 B-1): its gcc script sends ``.bss``
    to RWMEM — main SRAM at 0x10011000 — because TCM is only 64 KB
    (apollo3p/gcc/linker_script.ld). AP4/AP5 default ``.bss`` into
    MCU_TCM (DTCM)."""
    return MemoryRegion.SRAM if family is SocFamily.AP3 else MemoryRegion.DTCM


#: Parts whose nsx_mem.h sets NSX_MEM__HAS_SRAM_BSS=0 within a family
#: that otherwise has it: AM_PART_APOLLO5A/5B (nsx_mem.h:92-99) — their
#: linker scripts have no .sram_bss, so THAT macro expands to nothing and
#: falls to plain .bss -> MCU_TCM (DTCM). NB apollo5b still HAS
#: NSX_MEM_SRAM (".shared" -> SRAM): the two macros diverge on exactly
#: this part, which is why the records region is keyed on which macro the
#: ENGINE's template uses (#180).
_NO_SRAM_BSS_SOCS = frozenset({"apollo5b"})


def _nsx_mem_sram_region(soc: SocDef) -> MemoryRegion:
    """Where ``NSX_MEM_SRAM`` (initialized ``.shared``) lands — the macro
    TFLM/heliaRT's g_profiler uses. SRAM on every registered part: AP4/AP5
    (incl. apollo5b) via ``.shared``; AP3 via the documented fallback to
    the default data region, which on AP3 IS main SRAM."""
    return MemoryRegion.SRAM


def _nsx_mem_sram_bss_region(soc: SocDef) -> MemoryRegion:
    """Where ``NSX_MEM_SRAM_BSS`` lands — the macro heliaAOT/ExecuTorch's
    g_layers uses. ``.sram_bss`` -> SRAM on AP4 and most AP5 parts; the
    fallbacks diverge: AP3's plain ``.bss`` is main SRAM, apollo5b's is
    MCU_TCM -> DTCM."""
    if soc.name in _NO_SRAM_BSS_SOCS:
        return MemoryRegion.DTCM
    return MemoryRegion.SRAM


def _usb_region(family: SocFamily) -> MemoryRegion:
    """USB CDC buffers carry no NSX_MEM attribute -> plain ``.bss``."""
    return _default_bss_region(family)


def _rtt_region(family: SocFamily) -> MemoryRegion:
    """Predict nsx-segger-rtt placement: SRAM on M4, non-cached DTCM on M55."""
    return MemoryRegion.SRAM if family in (SocFamily.AP3, SocFamily.AP4) else MemoryRegion.DTCM


def _stack_region(family: SocFamily) -> MemoryRegion:
    """gcc's ``.stack`` goes to MCU_TCM (DTCM) everywhere except the AP3
    family, whose STACKMEM slot at 0x10010000 sits inside the verified
    SRAM window (platform/memory_map.py)."""
    return MemoryRegion.SRAM if family is SocFamily.AP3 else MemoryRegion.DTCM


def _add_hpx_owned_consumers(plan: MemoryPlan, ctx: PipelineContext) -> MemoryPlan:
    """Append the firmware consumers HPX itself configures.

    Additive and idempotent-by-name: a consumer name already present in
    the plan (e.g. a future engine-supplied records entry) is left alone.
    """
    soc = ctx.soc
    if soc is None:
        return plan
    family = soc.family
    engine_type = ctx.config.engine.type
    artifacts = ctx.engine_artifacts
    per_layer_profiling = artifacts is None or artifacts.per_layer_profiling

    additions: list[tuple[MemoryRegion, MemoryConsumer]] = []

    fixture = ctx.fixture
    if fixture is None and ctx.config.profiling.transfer_costs:
        from ..transfers.matrix import DESTINATION_ALIGNMENT, FOREGROUND_WORDS, SIZES

        # The linker decides the preceding section offset. Allow the maximum
        # padding for the 4 KiB boundary required by the DMA destination.
        for name, size, symbol in (
            ("transfer_destination", max(SIZES), "cost_dst"),
            ("transfer_foreground_data", 4 * FOREGROUND_WORDS, "cost_data"),
            ("transfer_alignment_allowance", DESTINATION_ALIGNMENT - 1, None),
        ):
            additions.append(
                (
                    MemoryRegion.DTCM,
                    MemoryConsumer(name=name, size=size, kind=ConsumerKind.OTHER, symbol=symbol),
                )
            )
    if fixture is not None:
        # The fixed-input wrapper exposes terminals instead of allocating
        # the ordinary PMU/transport objects. Its unannotated RAM statics
        # follow the target's default data region, not the tensor arena.
        static_region = _default_bss_region(family)
        sizes = {
            "fixture_output": fixture.model.output_bytes,
            "fixture_status": 4,
            "fixture_checksum": 4,
            "fixture_timing": 7 * 4,
            "fixture_timer_state": 4,
        }
        if fixture.observe_ram:
            sizes["fixture_ram"] = 8 * 4
        if engine_type is not EngineType.HELIA_AOT:
            sizes["fixture_memory"] = 8 * 4
        if ctx.weights_region is Placement.PSRAM:
            from ..firmware.fixture import fixture_psram_payloads

            regions = (
                artifacts.aot_arena_regions if isinstance(artifacts, HeliaAotArtifacts) else []
            )
            payloads = fixture_psram_payloads(ctx, regions)
            sizes["fixture_psram_terminal"] = 4 * (8 + 4 * len(payloads))
            # Three uint32_t statics: base, capacity and next allocation offset.
            sizes["fixture_psram_state"] = 12
            if isinstance(artifacts, HeliaAotArtifacts):
                mram = plan.region(MemoryRegion.MRAM)
                existing = {c.name: c for c in mram.consumers} if mram else {}
                # The PSRAM arena consumers book the logical sizes; the
                # padding consumer holds the 64-byte alignment gaps and each
                # payload's word padding.
                offset = padding = 0
                for payload in payloads:
                    alignment = (-offset) % 64
                    stored = word_padded(payload.size)
                    padding += alignment + stored - payload.size
                    offset += alignment + stored
                    name = f"mram_constant_source_{payload.region_id}"
                    if name in existing and existing[name].size != payload.size:
                        raise PlatformError("AOT PSRAM staging plan differs from pinned payload")
                    additions.append(
                        (
                            MemoryRegion.MRAM,
                            MemoryConsumer(
                                name=f"fixture_aot_constant_staging_{payload.region_id}",
                                size=stored,
                                kind=ConsumerKind.WEIGHTS,
                                symbol=f"hpx_const_blob_{payload.region_id}",
                            ),
                        )
                    )
                additions.append(
                    (
                        MemoryRegion.PSRAM,
                        MemoryConsumer(
                            name="fixture_psram_padding", size=padding, kind=ConsumerKind.OTHER
                        ),
                    )
                )
        if fixture.observe_aot_arenas and isinstance(artifacts, HeliaAotArtifacts):
            scanned = [r for r in artifacts.aot_arena_regions if r.role is ArenaRole.SCRATCH]
            if scanned:
                sizes["fixture_arena_scan"] = 8 * len(scanned)
        additions.extend(
            (static_region, MemoryConsumer(name=name, size=size, kind=ConsumerKind.OTHER))
            for name, size in sizes.items()
        )
        additions.append(
            (
                MemoryRegion.MRAM,
                MemoryConsumer(
                    name="fixture_input",
                    size=fixture.model.input_bytes,
                    kind=ConsumerKind.OTHER,
                ),
            )
        )

    record_size = (
        PMU_RECORD_SIZE_BYTES.get(engine_type) if fixture is None and per_layer_profiling else None
    )
    if record_size is not None:
        records_bytes = int(soc.pmu_max_ops) * record_size
        if engine_type in (EngineType.LITERT, EngineType.HELIA_RT):
            # The records live inside g_profiler (NSX_MEM_SRAM); book the
            # whole object — both tier headers are derivable. NB the plan
            # describes the PROFILE binary (the power binary's records
            # fall to plain .bss under power_only=1) — same scope as
            # binary_sections and memory_regions.
            records_bytes += _PROFILER_OBJECT_OVERHEAD.get(soc.pmu_tier, 0)
            records_region = _nsx_mem_sram_region(soc)
        else:
            # AOT/ET declare g_layers under NSX_MEM_SRAM_BSS.
            records_region = _nsx_mem_sram_bss_region(soc)
        additions.append(
            (
                records_region,
                MemoryConsumer(
                    name="pmu_layer_records",
                    size=records_bytes,
                    kind=ConsumerKind.OTHER,
                ),
            )
        )

    emulate_kb = ctx.config.profiling.dcache_emulate_kb
    cache_kb = dcache_kib(ctx.config.platform_registry.selections.get(ctx.config.target.board))
    if fixture is None and emulate_kb and cache_kb and emulate_kb < cache_kb:
        # _aot_layer_profiler.j2 declares the filler under NSX_MEM_SRAM_BSS.
        additions.append(
            (
                _nsx_mem_sram_bss_region(soc),
                MemoryConsumer(
                    name="dcache_filler",
                    size=(cache_kb - emulate_kb) * 1024,
                    kind=ConsumerKind.OTHER,
                    symbol="g_hpx_dcache_filler",
                ),
            )
        )

    # Ethos-U profile builds render _npu_pmu.j2's per-layer tables under
    # NSX_MEM_SRAM_BSS (same has_ethos_u predicate as firmware/context.py;
    # the power binary excludes them). NB the plan describes the PROFILE
    # binary — same scope as pmu_layer_records above.
    if (
        fixture is None
        and per_layer_profiling
        and artifacts is not None
        and artifacts.resolved_backend == "ethos_u"
    ):
        additions.append(
            (
                _nsx_mem_sram_bss_region(soc),
                MemoryConsumer(
                    name="npu_pmu_tables",
                    size=int(soc.pmu_max_ops) * NPU_PMU_TABLE_BYTES_PER_LAYER,
                    kind=ConsumerKind.OTHER,
                ),
            )
        )

    transport = ctx.config.target.transport
    if fixture is None and transport == Transport.RTT:
        from ..firmware import rtt_buffer_size_up

        up = rtt_buffer_size_up(
            ctx.config.target.toolchain,
            transport,
            ctx.config.target.rtt_buffer_size_up,
        )
        additions.append(
            (
                _rtt_region(family),
                MemoryConsumer(
                    name="rtt_buffers",
                    size=up + RTT_FIXED_OVERHEAD_BYTES,
                    kind=ConsumerKind.OTHER,
                ),
            )
        )
    elif fixture is None and transport == Transport.USB_CDC:
        additions.append(
            (
                _usb_region(family),
                MemoryConsumer(
                    name="usb_buffers", size=USB_CDC_BUFFER_BYTES, kind=ConsumerKind.OTHER
                ),
            )
        )

    # SWO/UART transports reserve no comparable static buffers — their
    # absence here is deliberate scope, not an oversight.
    additions.append(
        (
            _stack_region(family),
            MemoryConsumer(
                # Loud KeyError if a new SocFamily appears unkeyed — that
                # is a characterization task, not a default.
                name="boot_stack",
                size=_BOOT_STACK_BYTES[family],
                kind=ConsumerKind.STACK,
            ),
        )
    )

    existing_names = {c.name for r in plan.regions for c in r.consumers}
    by_region: dict[MemoryRegion, MemoryRegionUsage] = {
        MemoryRegion(str(r.region).upper()): r for r in plan.regions
    }
    for region, consumer in additions:
        if consumer.name in existing_names or consumer.size <= 0:
            continue
        current = by_region.get(region)
        if current is None:
            by_region[region] = MemoryRegionUsage(
                region=region,
                capacity=0,
                used=consumer.size,
                consumers=(consumer,),
            )
        else:
            by_region[region] = MemoryRegionUsage(
                region=current.region,
                capacity=current.capacity,
                used=current.used + consumer.size,
                consumers=current.consumers + (consumer,),
            )

    return MemoryPlan(
        engine=plan.engine,
        regions=tuple(by_region.values()),
        model_weight_bytes=plan.model_weight_bytes,
        has_overflow=plan.has_overflow,
    )


def _resolve_placement(ctx: PipelineContext) -> tuple[Placement, Placement]:
    """Resolve ``(arena_region, weights_region)`` from the requested
    placement policy and any explicit per-object overrides.

    Returns a pair of :class:`Placement` members.

    Raises ``PlatformError`` if the user requested a region the SoC
    doesn't have (e.g. ``tcm`` on a board with no DTCM, or ``psram`` on a
    board without PSRAM).
    """
    cfg = ctx.config
    soc = ctx.soc

    platform = ctx.run_metadata.platform_provenance
    expected = platform.expected_linker if platform is not None else None
    capacities = placement_capacities(soc, expected)

    if (
        soc is not None
        and soc.memory.psram_kb > 0
        and capacities.psram == 0
        and Placement.PSRAM in (cfg.model.arena_location, cfg.model.weights_location)
    ):
        entry = (
            next((r for r in expected.regions if r.region is MemoryRegion.PSRAM), None)
            if expected is not None
            else None
        )
        if entry is None or entry.allowed is None:
            raise PlatformError(
                "PSRAM is declared, but its address/application admission is unavailable.",
                hint="A supported core-address range is required for this PSRAM placement.",
            )
        raise PlatformError(
            "PSRAM is declared, but no usable application interval remains.",
            hint="Select another explicit placement; reserved space is not available capacity.",
        )

    arena_size = int(cfg.model.arena_size or DEFAULT_ARENA_SIZE_BYTES)
    try:
        model_size = int(cfg.model.path.stat().st_size)
    except OSError:
        model_size = 0

    arena_region, weights_region = resolve_fastest_fit_placement(
        arena_size=arena_size,
        weights_size=model_size,
        tcm_cap=capacities.tcm,
        sram_cap=capacities.sram,
    )

    if cfg.engine.type is EngineType.EXECUTORCH and arena_region is Placement.MRAM:
        # Match the firmware's TCM fallback for automatic ExecuTorch runtime buffers.
        arena_region = Placement.TCM

    arena_region, weights_region = _apply_explicit_overrides(
        cfg,
        arena_region,
        weights_region,
        tcm_cap=capacities.tcm,
        psram_cap=capacities.psram,
    )

    return (arena_region, weights_region)


def _apply_explicit_overrides(
    cfg,
    arena_region: Placement,
    weights_region: Placement,
    *,
    tcm_cap: int,
    psram_cap: int,
) -> tuple[Placement, Placement]:
    requested_arena = cfg.model.arena_location
    requested_weights = cfg.model.weights_location

    if requested_arena == Placement.TCM and tcm_cap == 0:
        raise PlatformError(
            f"model.arena_location=tcm requested, but board {cfg.target.board} has no DTCM.",
            hint="Use --arena-location sram, or pick a board with DTCM.",
        )

    if requested_arena == Placement.PSRAM and psram_cap == 0:
        raise PlatformError(
            f"model.arena_location=psram requested, but board {cfg.target.board} has no PSRAM.",
            hint="Use --arena-location tcm | sram, or pick a PSRAM-capable board.",
        )

    if requested_weights == Placement.TCM and tcm_cap == 0:
        raise PlatformError(
            f"model.weights_location=tcm requested, but board {cfg.target.board} has no DTCM.",
            hint="Use --weights-location sram | mram, or pick a board with DTCM.",
        )

    if requested_weights == Placement.PSRAM and psram_cap == 0:
        raise PlatformError(
            f"model.weights_location=psram requested, but board {cfg.target.board} has no PSRAM.",
            hint="Use --weights-location tcm | sram | mram, or pick a PSRAM-capable board.",
        )

    arena_region = requested_arena or arena_region
    weights_region = requested_weights or weights_region

    return arena_region, weights_region
