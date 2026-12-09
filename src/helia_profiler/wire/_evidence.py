"""Specs for the per-run evidence heliaAOT prints: output and input digests and
the transfer provider's lines."""

from __future__ import annotations

from ._model import (
    AOT_ENGINES,
    GATE_LAYER_PROFILE,
    GATE_NOT_POWER_ONLY,
    GATE_PMU_PROFILE,
    GATE_STREAM_EVIDENCE,
    GATE_SWEEP_EVIDENCE,
    GATE_TRANSFER_DIAGNOSTIC,
    GATE_TRANSFER_OVERLAP,
    GATE_TRANSFER_PROBE,
    GATE_TRANSFER_TIMING,
    GATE_TRANSFER_TRACE,
    WireConsumer,
    WireCriticality,
    WireKey,
    WireKind,
    WireSpec,
    _spec,
)

RUN_EVIDENCE_SPECS: tuple[WireSpec, ...] = (
    *(
        _spec(
            key.wire,
            WireKind.KEY_VALUE,
            description,
            WireConsumer.TRANSFER_EVIDENCE,
            WireCriticality.METRIC,
            key=key,
            engines=AOT_ENGINES,
            condition="transfer_costs and not power_only",
            value_shape=shape,
        )
        for key, description, shape in (
            (
                WireKey.XFER_START,
                "Transfer probe clocks and capacities.",
                "<cpu_hz>,<psram_hz>,<queue>,<slots>,<bracket>,<observer_call>,<foreground_address>,<data_address>",
            ),
            (
                WireKey.XFER_SAMPLE,
                "One verified transfer trial.",
                "<cell>,<rep>,<issue>,<complete>,<wait>,<arrival>,<ready_wait>,<loops>,<alone>,<active>,<memory_alone>,<memory_active>[,<callback>...]",
            ),
            (
                WireKey.XFER_FAIL,
                "Failed cell, including the provider status when available.",
                "<cell>,<status>,<detail>",
            ),
            (WireKey.XFER_END, "End of transfer matrix.", "<cell_count>"),
        )
    ),
    *(
        _spec(
            key.wire,
            WireKind.KEY_VALUE,
            description,
            WireConsumer.TRANSFER_EVIDENCE,
            WireCriticality.METRIC,
            key=key,
            engines=AOT_ENGINES,
            condition=GATE_TRANSFER_TRACE,
            runtime_gate="transfer_diagnostics is trace; inside its standalone diagnostic frame",
            value_shape=shape,
        )
        for key, description, shape in (
            (
                WireKey.TRANSFER_TRACE_BEGIN,
                "Begin bounded chronological trace detail.",
                "<version>,<binding_epoch>,<sequence_start>,<capacity>,<storage_bytes>,<operators>",
            ),
            (
                WireKey.TRANSFER_TRACE_SPAN,
                "One recorded software-call or operator interval.",
                "<issue|wait|operator>,<id>,<start_cycles|x>,<end_cycles|x>,<status|x>",
            ),
            (
                WireKey.TRANSFER_TRACE_PIECE,
                "One delivered completion notification, not bus service time.",
                "<sequence>,<ticket>,<bytes>,<status>,<cycles>",
            ),
            (
                WireKey.TRANSFER_TRACE_END,
                "End trace with explicit loss and qualification flags.",
                "<observed>,<dropped>,<clock_valid:0|1>,<quiescent:0|1>",
            ),
        )
    ),
    _spec(
        WireKey.TRANSFER_DIAGNOSTIC_BEGIN.wire,
        WireKind.KEY_VALUE,
        "Begin a standalone transfer observation iteration, outside PMU presets.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_DIAGNOSTIC_BEGIN,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_DIAGNOSTIC,
        runtime_gate="transfer_diagnostics is timing, overlap or trace; the module emits a DMA provider",
        value_shape="<purpose>,<iteration>,<cpu_hz>,<configured|cold>,<units>,<dma_units>",
    ),
    _spec(
        WireKey.TRANSFER_TIMING.wire,
        WireKind.KEY_VALUE,
        "One unit's observed issue/wait call durations in an event-only timing iteration.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_TIMING,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_TIMING,
        runtime_gate="transfer_diagnostics is timing; emitted inside a diagnostic frame",
        value_shape="<unit>,<issue_cycles|x>,<issue_status|x>,<wait_cycles|x>,<wait_status|x>",
        note="x is an unobserved call. Durations are qualified only when the frame is complete; "
        "they include call bookkeeping and are not physical bus service times.",
    ),
    _spec(
        WireKey.TRANSFER_DIAGNOSTIC_END.wire,
        WireKind.KEY_VALUE,
        "End a standalone transfer observation; retain status and clock/callback completeness.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_DIAGNOSTIC_END,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_DIAGNOSTIC,
        runtime_gate="transfer_diagnostics is timing, overlap or trace",
        value_shape="<elapsed_cycles>,<run_status>,<complete:0|1>",
    ),
    _spec(
        WireKey.TRANSFER_DIAGNOSTIC_STATS.wire,
        WireKind.KEY_VALUE,
        "Transfer-provider counts for one standalone diagnostic iteration.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_DIAGNOSTIC_STATS,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_DIAGNOSTIC,
        runtime_gate="transfer_diagnostics is timing, overlap or trace; inside its diagnostic frame",
        value_shape="<issues>,<waits>,<aborts>,<peak_in_flight>,<wait_checks_max>,<unsampled>",
        note="Issues, waits and aborts are per run; peak and wait maxima are since binding.",
    ),
    _spec(
        WireKey.TRANSFER_DIAGNOSTIC_OVERLAP.wire,
        WireKind.KEY_VALUE,
        "Both-end DMA and pending observations in a separate sampled diagnostic iteration.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_DIAGNOSTIC_OVERLAP,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_OVERLAP,
        runtime_gate="transfer_diagnostics is overlap; inside its diagnostic frame",
        value_shape="<unit>:<dma>/<pending>,...;<op>:<dma>/<pending>,...",
        note="The flags preserve sampled both-end meaning; they do not prove continuous overlap.",
    ),
    _spec(
        WireKey.OUTPUT_INDEXED_FNV1A64.wire,
        WireKind.KEY_VALUE_INDEXED,
        "FNV-1a 64 of output <i> after one instrumented run.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.OUTPUT_INDEXED_FNV1A64,
        engines=AOT_ENGINES,
        condition=GATE_NOT_POWER_ONLY,
        value_shape="<16 hex digits>",
        note="One line per output after every instrumented run, so two "
        "captures of one model can be compared run by run.",
    ),
    _spec(
        WireKey.INPUT_INDEXED_FNV1A64.wire,
        WireKind.KEY_VALUE_INDEXED,
        "FNV-1a 64 of input <i> as every run received it.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.INPUT_INDEXED_FNV1A64,
        engines=AOT_ENGINES,
        condition=GATE_NOT_POWER_ONLY,
        value_shape="<16 hex digits>",
        note="Once, after the last pass; profiling.input_fill decides the bytes.",
    ),
    _spec(
        WireKey.OUTPUT_INDEXED_HEX.wire,
        WireKind.KEY_VALUE_INDEXED,
        "The bytes of output <i> after the last instrumented run.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.OUTPUT_INDEXED_HEX,
        engines=AOT_ENGINES,
        condition=GATE_NOT_POWER_ONLY,
        runtime_gate="the output is at most 1024 bytes",
        value_shape="<2 hex digits per byte>",
        note="Once, after the last pass.",
    ),
    _spec(
        WireKey.TRANSFER_REFILLS.wire,
        WireKind.KEY_VALUE,
        "L1D cache refills per transfer unit over its issue window, and per "
        "operator over its run window, in one instrumented run.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_REFILLS,
        engines=AOT_ENGINES,
        condition=GATE_PMU_PROFILE,
        runtime_gate="the module ships <prefix>_nsx_transfer.h and the pass counts "
        "ARM_PMU_L1D_CACHE_REFILL",
        value_shape="<unit>:<refills>,...;<op>:<refills>,...",
        note="Shows whether the run's reads of PSRAM reached the MSPI controller "
        "rather than the D-cache.",
    ),
    _spec(
        WireKey.TRANSFER_OVERLAP.wire,
        WireKind.KEY_VALUE,
        "Per transfer unit's issue and per operator's run in one instrumented "
        "run: whether the MSPI controller's DMA was in progress, and whether "
        "nsx-psram had reads pending, at both ends.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_OVERLAP,
        emitted_by_firmware=False,
        engines=AOT_ENGINES,
        condition=GATE_LAYER_PROFILE,
        runtime_gate="legacy saved evidence only; current firmware emits diagnostic overlap separately",
        value_shape="<unit>:<dma>/<pending>,...;<op>:<dma>/<pending>,...",
        note="Each flag is 1 only when set at both ends. <dma> is x when the "
        "DMA-in-progress bit could not be read at an end: no evidence either way.",
    ),
    _spec(
        WireKey.TRANSFER_STATS.wire,
        WireKind.KEY_VALUE,
        "The transfer provider's counts for one instrumented run.",
        WireConsumer.TRANSFER_EVIDENCE,
        WireCriticality.METRIC,
        key=WireKey.TRANSFER_STATS,
        engines=AOT_ENGINES,
        condition=GATE_LAYER_PROFILE,
        runtime_gate="the module ships <prefix>_nsx_transfer.h",
        value_shape="<issues>,<waits>,<aborts>,<peak_in_flight>,<wait_checks_max>,<unsampled>",
        note="Issues, waits and aborts are the run's own; the peak pieces in "
        "flight and the most checks a wait used are the provider's since it "
        "was bound; unsampled counts the run's failed DMA-in-progress reads.",
    ),
    _spec(
        WireKey.TRANSFER_PROBE.wire,
        WireKind.KEY_VALUE,
        "profiling.transfer_timeout_probe: what the probe run returned.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.TRANSFER_PROBE,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_PROBE,
        runtime_gate="the module ships <prefix>_nsx_transfer.h",
        value_shape="<status>,<provider>",
        note="Once, before the first pass: an extra run outside the counted "
        "iterations whose waits give up after two checks. 301 with provider 321 is a "
        "timeout; 0 means nothing was still in flight at its waits. Any other "
        "status, a 301 with another provider code included, fails the capture "
        "as model_run_failed with the provider fields, before any recovery.",
    ),
    _spec(
        WireKey.TRANSFER_RECOVERY.wire,
        WireKind.KEY_VALUE,
        "profiling.transfer_timeout_probe: how the module recovered after the probe run.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.TRANSFER_RECOVERY,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_PROBE,
        runtime_gate="the module ships <prefix>_nsx_transfer.h",
        value_shape="<bind>,<init>,<run>,<pending>",
        note="The rebind with the default budget, model_init and one more run "
        "(the pool poisoned again), and nsx_psram_pending() sampled the moment "
        "the probe run returned. Each step is checked before the next and a "
        "step not taken reports -1: a non-zero bind fails the capture as "
        "transfer_bind_failed, init as model_init_failed, run as model_run_failed.",
    ),
    _spec(
        WireKey.TRANSFER_RECOVERY_OUTPUT_INDEXED_FNV1A64.wire,
        WireKind.KEY_VALUE_INDEXED,
        "FNV-1a 64 of output <i> after the probe's recovery run.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.TRANSFER_RECOVERY_OUTPUT_INDEXED_FNV1A64,
        engines=AOT_ENGINES,
        condition=GATE_TRANSFER_PROBE,
        runtime_gate="the module ships <prefix>_nsx_transfer.h",
        value_shape="<16 hex digits>",
        note="Once, after HPX_TRANSFER_RECOVERY: equal to the reference capture's "
        "output digests when the recovery run read the right bytes. Never printed "
        "as HPX_OUTPUT_<i>_FNV1A64, so no counted run's digest is confused with it.",
    ),
    _spec(
        WireKey.AOT_RUN_EVIDENCE.wire,
        WireKind.KEY_VALUE,
        "Instrumented inference cycles, DMA provider error (zero without a provider), and cache preparation.",
        WireConsumer.DIAGNOSTIC,
        WireCriticality.METRIC,
        key=WireKey.AOT_RUN_EVIDENCE,
        engines=AOT_ENGINES,
        condition=GATE_SWEEP_EVIDENCE,
        value_shape="<cycles>,<provider error>,cold|warm|unknown",
        note="Zero cycles means STIMER could not validate the DWT interval. "
        "The provider retains its last error until a successful bind; a nonzero "
        "status does not count failures.",
    ),
    _spec(
        WireKey.STREAM_EVIDENCE.wire,
        WireKind.KEY_VALUE,
        "profiling.stream_evidence is on: every instrumented run starts from a "
        "poisoned stream pool and cold PSRAM and MRAM constants; DTCM constants bypass the "
        "D-cache.",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.STREAM_EVIDENCE,
        engines=AOT_ENGINES,
        condition=GATE_STREAM_EVIDENCE,
        value_shape="1",
        note="The cache regime of the per-layer figures and HPX_PROFILED_INFER_*: "
        "before each instrumented run the pool is filled with 0x5A and the D-cache "
        "is cleaned and invalidated over each PSRAM and MRAM constant arena (a module "
        "without a pool gets the invalidate alone). The warm-ups and the clean "
        "window keep a warm cache. Without the setting no capture does either.",
    ),
    _spec(
        WireKey.INPUT_FILL.wire,
        WireKind.KEY_VALUE,
        "What fills the inputs before every run (profiling.input_fill).",
        WireConsumer.UNCONSUMED,
        WireCriticality.DIAGNOSTIC,
        key=WireKey.INPUT_FILL,
        engines=AOT_ENGINES,
        value_shape="zero | lcg",
        note="The refill runs inside the clean (and power-gated) window, as zero "
        "always has, so under lcg the clean latency and energy include the LCG "
        "fill, a few cycles per input byte, and the capture records no clean "
        "workload.",
    ),
)
