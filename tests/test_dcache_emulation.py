"""profiling.dcache_emulate_kb: a smaller data cache, emulated by a filler between operators."""

import csv
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest

from helia_profiler.capture.parser import parse_firmware_output
from helia_profiler.config import ProfilingConfig, load_config
from helia_profiler.engines import EngineType
from helia_profiler.engines.base import ArenaRegion, HeliaAotArtifacts
from helia_profiler.errors import CaptureError, ConfigError, FirmwareError
from helia_profiler.firmware.context import FirmwareRenderContext
from helia_profiler.lifecycle import InstanceBoundary
from helia_profiler.modelcost import LayerAttribution, LayerAttributor, manifest_cached_bytes
from helia_profiler.pipeline import PipelineContext
from helia_profiler.placement import ArenaRole, Placement
from helia_profiler.profile_identity import _observation_hash, _timing_clock
from helia_profiler.report.conditions import run_conditions
from helia_profiler.report.csv_writer import _layer_to_flat_dict, _write_csv
from helia_profiler.report.summary import _DEVICE_TIMING_FIELDS
from helia_profiler.results import (
    DeploymentRecord,
    FirmwareMeta,
    LayerResult,
    MemoryPlan,
    PmuResult,
)
from helia_profiler.results.models import Conditions
from helia_profiler.results.run_summary import LatencySection
from helia_profiler.stages.plan_memory import _add_hpx_owned_consumers
from helia_profiler.stages.resolve_platform import ResolvePlatformStage
from tests.contracts.conftest import make_pmu_ctx
from tests.contracts.test_firmware_render_snapshots import _render
from tests.pipeline_context_helpers import set_profile_firmware, set_profile_result

_DATA = Path(__file__).parents[1] / "src/helia_profiler/data"
_EMULATED = {
    "dcache_emulate_bytes": 32768,
    "dcache_bytes": 65536,
    "clean_window_timer": "dwt",
    "gate_debug_domain_in_window": False,
}


def _config(
    tmp_path, profiling, *, engine="helia-aot", board="apollo510_evb", power=False, fmt="csv"
):
    model = tmp_path / "model.tflite"
    model.write_bytes((Path(__file__).parent / "fixtures/kws_ref_model.tflite").read_bytes())
    return load_config(
        None,
        {
            "model": {"path": str(model)},
            "engine": {"type": engine},
            "target": {"board": board},
            "profiling": profiling,
            "power": {"enabled": power},
            "output": {"format": fmt},
        },
    )


@pytest.mark.parametrize("value", [0, -16, 1.5, "32", True])
def test_size_must_be_a_positive_whole_number_of_kib(value):
    with pytest.raises(ValueError, match="dcache_emulate_kb"):
        ProfilingConfig(dcache_emulate_kb=value)


@pytest.mark.parametrize(
    "conflict",
    [
        {"dcache": "off"},
        {"sweep_evidence": True},
        {"transfer_diagnostics": "timing"},
        {"transfer_costs": True},
        {"per_layer": False},
    ],
)
def test_modes_the_filler_does_not_cover_are_refused(conflict):
    with pytest.raises(ValueError, match="dcache_emulate_kb cannot be combined"):
        ProfilingConfig(dcache_emulate_kb=32, **conflict)


def test_power_capture_and_other_engines_are_refused(tmp_path):
    with pytest.raises(ConfigError, match="power capture disabled"):
        _config(tmp_path, {"dcache_emulate_kb": 32}, power=True)
    with pytest.raises(ConfigError, match="busy_loop|infer"):
        _config(tmp_path, {"dcache_emulate_kb": 32, "clean_window_probe": "busy_loop"})
    with pytest.raises(ConfigError, match="helia-aot only"):
        _config(tmp_path, {"dcache_emulate_kb": 32}, engine="litert")
    with pytest.raises(ConfigError, match="output.format csv"):
        _config(tmp_path, {"dcache_emulate_kb": 32}, fmt="json")
    _config(tmp_path, {}, fmt="json")


@pytest.mark.parametrize(
    "board,size,ok",
    [
        ("apollo510_evb", 32, True),
        ("apollo510_evb", 48, True),
        ("apollo510_evb", 64, False),
        ("apollo510_evb", 128, False),
        ("apollo330mP_evb", 16, True),
        ("apollo330mP_evb", 32, False),
        ("apollo4p_evb", 8, False),
    ],
)
def test_the_size_must_be_below_the_targets_recorded_cache(tmp_path, board, size, ok):
    ctx = PipelineContext(
        config=_config(tmp_path, {"dcache_emulate_kb": size}, board=board),
        work_dir=tmp_path / "work",
    )
    if ok:
        ResolvePlatformStage().run(ctx)
    else:
        with pytest.raises(ConfigError, match="smaller size"):
            ResolvePlatformStage().run(ctx)


def _aot_ctx(tmp_path, *, per_layer=True, emulate_kb=32, manifest=None, transfer_target=None):
    ctx = make_pmu_ctx(
        tmp_path,
        board="apollo510_evb",
        transport="rtt",
        engine="helia-aot",
        extra={
            "profiling": {"dcache_emulate_kb": emulate_kb} if emulate_kb else {},
            "output": {"dir": str(tmp_path / "bundle")},
        },
    )
    ctx.engine_artifacts = HeliaAotArtifacts(
        aot_platform_name="apollo510_evb",
        engine_header="fake_model.h",
        aot_prefix="fake",
        aot_module_name="fake_module",
        aot_cmake_target="nsx::fake",
        helia_aot_version="0.33.0",
        per_layer_profiling=per_layer,
        aot_op_manifest=manifest,
        aot_transfer_cmake_target=transfer_target,
    )
    return ctx


def test_render_context_times_the_window_by_dwt_with_debug_on(tmp_path):
    plain = FirmwareRenderContext.from_pipeline_context(_aot_ctx(tmp_path, emulate_kb=None))
    emulated = FirmwareRenderContext.from_pipeline_context(_aot_ctx(tmp_path))
    assert plain.to_template_vars()["use_stimer_window"] is True
    assert plain.to_template_vars()["dcache_emulate_bytes"] == 0
    tv = emulated.to_template_vars()
    assert tv["use_stimer_window"] is False
    assert tv["gate_debug_domain_in_window"] is False
    assert (tv["dcache_emulate_bytes"], tv["dcache_bytes"]) == (32768, 65536)


def test_render_context_refuses_a_module_without_per_layer_callbacks(tmp_path):
    with pytest.raises(FirmwareError, match="dcache_emulate_kb"):
        FirmwareRenderContext.from_pipeline_context(_aot_ctx(tmp_path, per_layer=False))


def test_render_context_refuses_a_module_with_dma_transfer_units(tmp_path):
    plain = _aot_ctx(tmp_path, emulate_kb=None, transfer_target="nsx::fake_nsx_transfer")
    FirmwareRenderContext.from_pipeline_context(plain)
    with pytest.raises(FirmwareError, match="dma transfer units"):
        FirmwareRenderContext.from_pipeline_context(
            _aot_ctx(tmp_path, transfer_target="nsx::fake_nsx_transfer")
        )


def test_filler_runs_outside_the_operator_bracket_and_every_timing_subtracts_it():
    source = _render("apollo510", "rtt", "helia-aot", overrides=_EMULATED)
    assert "static constexpr uint32_t kHpxDcacheFillerBytes = 32768U;" in source
    callback = source[source.index("static void model_operator_cb(") :]
    assert callback.index("hpx_dcache_fill();") < callback.index("if (!g_profiler_enabled)")
    assert callback.index("hpx_dcache_fill();") < callback.index("hpx_pmu_restart();")
    # The callback stays installed through the clean window.
    window = source[source.index('hpx_printf("HPX_HEARTBEAT phase=clean_window_begin') :]
    assert "fake_model_ctx.callback = nullptr;" not in window.split("HPX_CLEAN_INFER_COUNT")[0]
    assert "clean_cycles += clean_iter_cyc - clean_iter_fill;" in source
    assert "(uint32_t)(DWT->CYCCNT - infer_start_cyc) - infer_fill;" in source
    assert "am_hal_debug_disable();" not in source
    check = source.index("hpx_dcache_emulation_check();")
    begin = source.index('hpx_printf("HPX_HEARTBEAT phase=clean_window_begin')
    assert check < source.index("HPX_DCACHE=emulated:32768") < begin
    for key in ("HPX_CLEAN_FILLER_CYCLES", "HPX_PROFILED_FILLER_CYCLES"):
        assert key in source


def test_ordinary_renders_carry_no_filler():
    source = _render("apollo510", "rtt", "helia-aot")
    assert "hpx_dcache_fill" not in source
    assert "FILLER_CYCLES" not in source


def _stream(mode, *extra):
    return [
        "--- HPX_START ---",
        f"HPX_DCACHE={mode}",
        *extra,
        "--- HPX_PRESET cpu ---",
        "--- HPX_ITER 0 ---",
        '"Layer","Op","ARM_PMU_CPU_CYCLES","overflow"',
        "0,ADD,10,0",
        "--- HPX_END ---",
    ]


def test_parser_reads_the_emulated_policy_and_filler_cycles():
    meta = parse_firmware_output(
        _stream("emulated:32768", "HPX_CLEAN_FILLER_CYCLES=4100", "HPX_PROFILED_FILLER_CYCLES=820")
    ).meta
    assert meta.dcache == "emulated:32768"
    assert (meta.clean_filler_cycles, meta.profiled_filler_cycles) == (4100, 820)


@pytest.mark.parametrize("mode", ["emulated:", "emulated:0", "emulated:-1", "emulated:32k"])
def test_parser_refuses_a_malformed_emulated_policy(mode):
    with pytest.raises(CaptureError, match="HPX_DCACHE"):
        parse_firmware_output(_stream(mode))


@pytest.mark.parametrize(
    "reported,valid", [("emulated:32768", True), ("emulated:16384", False), ("on", False)]
)
def test_capture_must_report_the_requested_emulation(tmp_path, reported, valid):
    ctx = PipelineContext(
        config=_config(tmp_path, {"dcache_emulate_kb": 32}), work_dir=tmp_path / "work"
    )
    ResolvePlatformStage().run(ctx)
    set_profile_firmware(ctx)
    assert ctx.profile_run is not None
    ctx.publish_profile_deployment(
        DeploymentRecord(firmware=ctx.profile_run.firmware, target_id="test", deployed_at="test")
    )
    result = PmuResult(meta=FirmwareMeta(dcache=reported))
    if valid:
        ctx.publish_profile_result(result)
    else:
        with pytest.raises(CaptureError, match="data-cache"):
            ctx.publish_profile_result(result)


def test_conditions_keep_the_regime_under_emulation_and_the_schemas_accept_it():
    conditions = Conditions(target="apollo510", weights_cache="emulated:32768", cache_regime="cold")
    data = conditions.to_dict()
    assert Conditions.from_dict(data) == conditions
    with pytest.raises(ValueError, match="cache_regime"):
        Conditions.from_dict({**data, "weights_cache": "off"})
    for name in ("run_summary.schema.v1.json", "calibration.schema.v2.json"):
        schema = json.loads((_DATA / name).read_text())
        block = schema["properties"]["conditions"]
        jsonschema.validate({**data, "weights_memory": "mram"}, block)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**data, "weights_memory": "mram", "weights_cache": "off"}, block)


def _manifest():
    def tensor(tid, memory, nbytes):
        return {"id": tid, "kind": "constant", "nbytes": nbytes, "memory": memory}

    return [
        {"idx": 0, "id": 0, "inputs": [tensor(1, "dtcm", 64), tensor(2, "mram", 19200)]},
        {
            "idx": 1,
            "id": 1,
            "inputs": [tensor(3, "sram", 64), tensor(4, "mram", 36864)],
            "outputs": [tensor(8, "dtcm", 4096)],
            "local_tensors": [tensor(5, "psram", 768), tensor(4, "mram", 36864)],
        },
        {"idx": 2, "id": 2, "inputs": [tensor(6, "dtcm", 40000), tensor(9, "itcm", 512)]},
        {"idx": 3, "id": 3, "inputs": [tensor(7, "mram", "many")]},
        {"idx": 4, "id": 4, "inputs": [{"id": 10, "nbytes": 64}]},
        {"idx": 5, "id": 5, "inputs": [{"nbytes": 20000, "memory": "mram"}]},
        {"idx": 6, "id": 6, "inputs": [tensor(11, "hbram", 64)]},
    ]


def test_cached_bytes_count_each_cached_tensor_once_and_skip_unrecorded_entries():
    assert manifest_cached_bytes(_manifest()) == {0: 19200, 1: 37696, 2: 0}
    assert LayerAttributor(None, _manifest()).attribute(1, "CONV_2D:1").cached_bytes == 37696


def _pmu(dcache):
    layers = [
        LayerResult(id=i, op=f"CONV_2D:{i}", counters={"ARM_PMU_CPU_CYCLES": 10}, cycles=10)
        for i in range(7)
    ]
    return PmuResult(meta=FirmwareMeta(dcache=dcache), layers=layers)


def test_csv_flags_each_operator_whose_cached_bytes_exceed_the_emulated_cache(tmp_path, caplog):
    path = _write_csv(_pmu("emulated:32768"), tmp_path, aot_op_manifest=_manifest())
    rows = list(csv.DictReader(path.open()))
    assert [r["cached_bytes"] for r in rows] == ["19200", "37696", "0", "", "", "", ""]
    assert [r["exceeds_emulated_cache"] for r in rows] == ["False", "True", "False"] + [""] * 4
    assert "CONV_2D:1" in caplog.text and "CONV_2D:2" not in caplog.text
    plain = _write_csv(_pmu("on"), tmp_path, aot_op_manifest=_manifest())
    header = next(csv.reader(plain.open()))
    assert "cached_bytes" in header and "exceeds_emulated_cache" not in header


def test_summary_latency_carries_the_filler_cycles():
    latency = {"device_clean_filler_cycles": 4100, "device_profiled_filler_cycles": 820}
    section = LatencySection.from_dict(latency)
    assert section.device_clean_filler_cycles == 4100
    assert section.to_dict() == latency
    assert {"clean_filler_cycles", "profiled_filler_cycles"} <= set(_DEVICE_TIMING_FIELDS)


@pytest.mark.parametrize("cache", ["emulated:0", "OFF", "emulated:", "off"])
def test_a_regime_needs_a_cache_the_reader_and_schemas_agree_on(cache):
    data = {"target": "apollo510", "weights_cache": cache, "cache_regime": "warm"}
    with pytest.raises(ValueError, match="cache_regime"):
        Conditions.from_dict(data)
    schema = json.loads((_DATA / "run_summary.schema.v1.json").read_text())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**data, "weights_memory": "mram"}, schema["properties"]["conditions"])


def test_the_memory_plan_books_the_filler_in_shared_sram(tmp_path):
    plan = _add_hpx_owned_consumers(MemoryPlan(engine=EngineType.HELIA_AOT), _aot_ctx(tmp_path))
    filler = [c for r in plan.regions for c in r.consumers if c.name == "dcache_filler"]
    assert [(c.size, c.symbol) for c in filler] == [(32768, "g_hpx_dcache_filler")]
    plain = _add_hpx_owned_consumers(
        MemoryPlan(engine=EngineType.HELIA_AOT), _aot_ctx(tmp_path, emulate_kb=None)
    )
    assert not [c for r in plain.regions for c in r.consumers if c.name == "dcache_filler"]


def test_the_identity_names_the_cycle_counter_as_the_emulated_window_clock(tmp_path):
    assert _timing_clock(_aot_ctx(tmp_path, emulate_kb=None), InstanceBoundary.BOOT)[0] == "stimer"
    assert _timing_clock(_aot_ctx(tmp_path), InstanceBoundary.BOOT)[0] == "cpu"


def test_the_emulated_render_keeps_the_core_clock_probe():
    source = _render("apollo510", "rtt", "helia-aot", overrides=_EMULATED)
    assert "HPX_MEASURED_CLOCK_HZ=" in source
    assert "static inline uint32_t hpx_stimer_init(void)" in source


_HOST_HARNESS = """
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#define NSX_MEM_SRAM_BSS
struct { volatile uint32_t CSSELR; volatile uint32_t CCSIDR; } g_scb;
#define SCB (&g_scb)
struct { volatile uint32_t CYCCNT; } g_dwt;
#define DWT (&g_dwt)
static inline void __ISB(void) {}
// Each barrier advances the stub cycle counter, so a fill costs 7 cycles.
static inline void __DSB(void) { g_dwt.CYCCNT += 7U; }
%s
int main(int argc, char **argv) {
    (void)argc;
    g_scb.CCSIDR = (uint32_t)strtoul(argv[1], nullptr, 0);
    const uint32_t check = hpx_dcache_emulation_check();
    hpx_dcache_fill();
    hpx_dcache_fill();
    printf("%%lu %%lu %%llu\\n", (unsigned long)check, (unsigned long)g_hpx_dcache_line,
           (unsigned long long)g_hpx_dcache_filler_cycles);
    return 0;
}
"""
#: CCSIDR of the Apollo510 (64 KiB, 4 ways of 16 KiB, 32-byte lines) and Apollo330P (32 KiB).
_AP510_CCSIDR = 0xF03FE019
_AP330_CCSIDR = 0xF01FE019


@pytest.mark.parametrize(
    "keep,cache,ccsidr,accepted",
    [
        (32768, 65536, _AP510_CCSIDR, True),
        (49152, 65536, _AP510_CCSIDR, True),
        (16384, 65536, _AP510_CCSIDR, True),
        (40960, 65536, _AP510_CCSIDR, False),  # leaves part of a way
        (16384, 65536, _AP330_CCSIDR, False),  # not the catalog's cache
        (16384, 32768, _AP330_CCSIDR, True),
        (16384, 65536, 0, False),
    ],
)
def test_the_firmware_check_and_filler_run_on_the_host(tmp_path, keep, cache, ccsidr, accepted):
    from tests.contracts.test_render_compile import _gnu_gxx

    overrides = {**_EMULATED, "dcache_emulate_bytes": keep, "dcache_bytes": cache}
    source = _render("apollo510", "rtt", "helia-aot", overrides=overrides)
    block = source[
        source.index("static constexpr uint32_t kHpxDcacheBytes") : source.index(
            "static int g_num_layers"
        )
    ]
    assert f"kHpxDcacheFillerBytes = {cache - keep}U;" in block
    program = tmp_path / "filler.cc"
    program.write_text(_HOST_HARNESS % block)
    binary = tmp_path / "filler"
    build = subprocess.run(
        [
            _gnu_gxx(),
            "-std=gnu++17",
            "-Wall",
            "-Werror",
            "-o",
            binary,
            program,
        ],
        capture_output=True,
        text=True,
    )
    assert build.returncode == 0, build.stderr
    check, line, cycles = subprocess.run(
        [binary, hex(ccsidr)], capture_output=True, text=True, check=True
    ).stdout.split()
    assert (check == "0") is accepted
    if accepted:
        assert line == "32"
    else:
        assert int(check) == (ccsidr or 1)
    assert cycles == "14"


@pytest.mark.parametrize("cached,exceeds", [(32767, False), (32768, False), (32769, True)])
def test_an_operator_that_exactly_fills_the_emulated_cache_is_represented(cached, exceeds):
    layer = LayerResult(id=0, op="CONV_2D:0", counters={}, cycles=1)
    attribution = LayerAttribution(source_index=0, explicit=True, cached_bytes=cached)
    row = _layer_to_flat_dict(layer, attribution, emulated_cache_bytes=32768)
    assert row["exceeds_emulated_cache"] is exceeds


@pytest.mark.parametrize("stream_evidence,regime", [(False, "warm"), (True, "cold")])
def test_the_run_conditions_keep_the_regime_under_emulation(tmp_path, stream_evidence, regime):
    ctx = _aot_ctx(tmp_path)
    ctx.config = replace(
        ctx.config, profiling=replace(ctx.config.profiling, stream_evidence=stream_evidence)
    )
    artifacts = ctx.engine_artifacts
    assert isinstance(artifacts, HeliaAotArtifacts)
    ctx.engine_artifacts = replace(
        artifacts,
        aot_allocate_arenas=False,
        aot_arena_regions=[
            ArenaRegion(
                region_id=0,
                name="constants",
                size=64,
                alignment=16,
                role=ArenaRole.CONSTANT,
                memory="MRAM",
                placement=Placement.MRAM,
            )
        ],
    )
    set_profile_result(ctx, PmuResult(meta=FirmwareMeta(dcache="emulated:32768")))
    conditions = run_conditions(ctx)
    assert (conditions.weights_cache, conditions.cache_regime) == ("emulated:32768", regime)


def test_the_cached_memories_follow_the_heliaaot_memory_mapping():
    from helia_profiler.engines.helia_aot.manifest import _AOT_MEMORY_TO_PLACEMENT
    from helia_profiler.modelcost import layer_attribution

    cached = layer_attribution._CACHED_MEMORIES
    uncached = layer_attribution._UNCACHED_MEMORIES
    assert cached | uncached == set(_AOT_MEMORY_TO_PLACEMENT)
    assert uncached == {m for m, p in _AOT_MEMORY_TO_PLACEMENT.items() if p is Placement.TCM}


def test_ordinary_observations_keep_their_hash_and_filler_cycles_enter_it():
    plain = FirmwareMeta(clean_infer_total_cycles=1000, dcache="on")
    # The hashes these results had before the filler fields existed.
    assert _observation_hash(PmuResult(meta=FirmwareMeta())) == (
        "hpx.observation/1:sha256:7d214a342c71373cc431ff98db0575862b53e40c537dece5573546fb6528791a"
    )
    assert _observation_hash(PmuResult(meta=plain)) == (
        "hpx.observation/1:sha256:76e40ee705eb492e697333da40c438a6cc146439639422476e3da78c0d40ce0c"
    )
    hashes = {
        _observation_hash(PmuResult(meta=replace(plain, **fields)))
        for fields in ({}, {"clean_filler_cycles": 5}, {"profiled_filler_cycles": 5})
    }
    assert len(hashes) == 3
