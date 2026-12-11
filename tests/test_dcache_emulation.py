"""profiling.dcache_emulate_kb: a smaller data cache, emulated by a filler between operators."""

import csv
import json
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest

from helia_profiler.capture.parser import parse_firmware_output
from helia_profiler.config import ProfilingConfig, load_config
from helia_profiler.engines.base import HeliaAotArtifacts
from helia_profiler.errors import CaptureError, ConfigError, FirmwareError
from helia_profiler.firmware.context import FirmwareRenderContext
from helia_profiler.modelcost import LayerAttributor, manifest_constant_bytes
from helia_profiler.pipeline import PipelineContext
from helia_profiler.report.csv_writer import _write_csv
from helia_profiler.report.summary import _DEVICE_TIMING_FIELDS
from helia_profiler.results import DeploymentRecord, FirmwareMeta, LayerResult, PmuResult
from helia_profiler.results.models import Conditions
from helia_profiler.stages.resolve_platform import ResolvePlatformStage
from tests.contracts.conftest import make_pmu_ctx
from tests.contracts.test_firmware_render_snapshots import _render
from tests.pipeline_context_helpers import set_profile_firmware

_DATA = Path(__file__).parents[1] / "src/helia_profiler/data"
_EMULATED = {
    "dcache_emulate_bytes": 32768,
    "dcache_bytes": 65536,
    "clean_window_timer": "dwt",
    "gate_debug_domain_in_window": False,
}


def _config(tmp_path, profiling, *, engine="helia-aot", board="apollo510_evb", power=False):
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


def _aot_ctx(tmp_path, *, per_layer=True, emulate_kb=32, manifest=None):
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
    def tensor(tid, kind, nbytes):
        return {"id": tid, "kind": kind, "nbytes": nbytes}

    return [
        {"idx": 0, "id": 0, "inputs": [tensor(1, "input", 64), tensor(2, "constant", 19200)]},
        {
            "idx": 1,
            "id": 1,
            "inputs": [tensor(3, "scratch", 64), tensor(4, "constant", 36864)],
            "local_tensors": [tensor(5, "constant", 768), tensor(4, "constant", 36864)],
        },
        {"idx": 2, "id": 2, "inputs": [tensor(6, "scratch", 64)]},
        {"idx": 3, "id": 3, "inputs": [tensor(7, "constant", "many")]},
    ]


def test_constant_bytes_sum_each_constant_once_and_skip_malformed_entries():
    assert manifest_constant_bytes(_manifest()) == {0: 19200, 1: 37632, 2: 0}
    assert LayerAttributor(None, _manifest()).attribute(1, "CONV_2D:1").constant_bytes == 37632


def _pmu(dcache):
    layers = [
        LayerResult(id=i, op=f"CONV_2D:{i}", counters={"ARM_PMU_CPU_CYCLES": 10}, cycles=10)
        for i in range(4)
    ]
    return PmuResult(meta=FirmwareMeta(dcache=dcache), layers=layers)


def test_csv_flags_each_operator_whose_constants_exceed_the_emulated_cache(tmp_path, caplog):
    path = _write_csv(_pmu("emulated:32768"), tmp_path, aot_op_manifest=_manifest())
    rows = list(csv.DictReader(path.open()))
    assert [r["constant_bytes"] for r in rows] == ["19200", "37632", "0", ""]
    assert [r["exceeds_emulated_cache"] for r in rows] == ["False", "True", "False", ""]
    assert "CONV_2D:1" in caplog.text
    plain = _write_csv(_pmu("on"), tmp_path, aot_op_manifest=_manifest())
    header = next(csv.reader(plain.open()))
    assert "constant_bytes" in header and "exceeds_emulated_cache" not in header


def test_summary_reports_the_filler_cycles_taken_out():
    assert {"clean_filler_cycles", "profiled_filler_cycles"} <= set(_DEVICE_TIMING_FIELDS)
    meta = replace(FirmwareMeta(), clean_filler_cycles=1, profiled_filler_cycles=2)
    assert all(getattr(meta, name) is not None for name in _DEVICE_TIMING_FIELDS[-2:])
