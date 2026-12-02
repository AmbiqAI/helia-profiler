import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from helia_profiler.config import ProfileConfig
from helia_profiler.engines.base import HeliaAotArtifacts
from helia_profiler.errors import FirmwareError
from helia_profiler.transfers import provider
from helia_profiler.transfers.provider import (
    PROBE_PIECES,
    emit_companion_provider,
    probe_plan,
    provider_schedule,
    write_probe_plan,
)

# Not under mlperf_tiny/, which is Git-LFS-tracked and holds pointer files in CI.
FIXTURE = Path(__file__).parents[1] / "fixtures/kws_float_fp16.tflite"


def _tensor(name, size, memory="PSRAM", alignment=16, storage_id=None):
    entry = {"id": name, "bytes": size, "memory": memory, "alignment": alignment}
    entry["residency"] = "direct"
    entry["requested"] = None
    if storage_id:
        entry["storage_id"] = storage_id
    return entry


def _operator(*names, stageable=True):
    return {"constants": [{"id": name, "stageable": stageable} for name in names]}


def _units(plan):
    return [(u["tensors"], u["pool_offset"]) for u in plan["schedule"]["units"]]


def test_probe_units_take_each_constant_once_with_its_first_reader():
    plan = {
        "applies": [],
        "tensors": [
            _tensor("w0", 400),
            _tensor("s0", 32),
            _tensor("w1", 5000),
            _tensor("big", 40000),
            _tensor("w2", 9000),
            _tensor("dtcm", 64, memory="DTCM"),
            _tensor("w3", 2000),
            _tensor("w4", 100),
        ],
        "schedule": {"source": "none", "pool": None, "units": []},
    }
    report = {
        "operators": [
            {"constants": []},
            _operator("s0", "w0"),
            _operator("w1", "dtcm"),
            # Larger than the whole pool: never a unit, and smaller groups still fit.
            _operator("big"),
            # Already taken by the first unit: a constant streams once.
            _operator("w0", "w2"),
            _operator("w3", stageable=False),
            _operator("w4"),
        ]
    }
    probe = probe_plan(plan, report)
    assert _units(probe) == [
        (["w0", "s0"], 0),
        (["w1"], 4096),
        (["w2"], 12288),
        (["w4"], 24576),
    ]
    assert all(
        u["engine"] == "dma" and u["issue_after"] is None for u in probe["schedule"]["units"]
    )
    assert probe["schedule"]["pool"] == {"memory": "DTCM", "bytes": 32768, "alignment": 4096}
    assert probe["applies"] == ["schedule.pool", "tensors.requested"]
    streamed = {t["id"] for t in probe["tensors"] if t["requested"] == "stream"}
    assert streamed == {"w0", "s0", "w1", "w2", "w4"}
    # The input plan is not changed.
    assert plan["schedule"]["units"] == [] and all(t["requested"] is None for t in plan["tensors"])


def test_probe_units_stop_at_eight_pieces_and_name_stored_copies():
    plan = {
        "tensors": [_tensor(f"t{i}", 4000, storage_id=f"copy{i}") for i in range(PROBE_PIECES + 2)]
    }
    report = {"operators": [_operator(f"copy{i}") for i in range(PROBE_PIECES + 2)]}
    units = _units(probe_plan(plan, report))
    assert units == [([f"copy{i}"], 4096 * i) for i in range(PROBE_PIECES)]


def test_probe_units_fill_the_most_windows_the_groups_allow():
    sizes = (100, 100, 100, 6 * 4096 - 64)
    plan = {"tensors": [_tensor(f"t{i}", size) for i, size in enumerate(sizes)]}
    report = {"operators": [_operator(f"t{i}") for i in range(len(sizes))]}
    # Taking the first three would leave five windows; one small group gives way.
    assert _units(probe_plan(plan, report)) == [(["t0"], 0), (["t1"], 4096), (["t3"], 8192)]


def test_probe_unit_spans_count_alignment_padding():
    plan = {"tensors": [_tensor("a", 100), _tensor("b", 100, alignment=4096), _tensor("c", 64)]}
    report = {"operators": [_operator("a", "b"), _operator("c")]}
    # b starts at 4096, so the first unit spans two windows and the next starts after them.
    assert _units(probe_plan(plan, report)) == [(["a", "b"], 0), (["c"], 8192)]


def test_a_model_with_no_streamable_psram_constant_is_refused():
    plan = {"tensors": [_tensor("w", 64, memory="MRAM"), _tensor("x", 64)]}
    report = {"operators": [_operator("w"), _operator("x", stageable=False)]}
    with pytest.raises(FirmwareError, match="--provider-plan"):
        probe_plan(plan, report)


@pytest.mark.parametrize(
    ("plan", "cmake_target", "expected"),
    [
        (Path("scheduled.json"), "nsx::m_nsx_transfer", "plan"),
        (None, "nsx::m_nsx_transfer", "model"),
        (None, None, "probe"),
    ],
)
def test_provider_schedule_prefers_the_callers_plan_then_the_models(plan, cmake_target, expected):
    profiling = SimpleNamespace(transfer_costs=True, transfer_provider_plan=plan)
    config = Mock(spec=ProfileConfig, profiling=profiling)
    artifacts = Mock(spec=HeliaAotArtifacts, aot_transfer_cmake_target=cmake_target)
    assert provider_schedule(config, artifacts) == expected
    profiling.transfer_costs = False
    assert provider_schedule(config, artifacts) is None


def test_heliaaot_emits_an_eight_piece_provider_for_the_probe_schedule(tmp_path, monkeypatch):
    """The schedule hpx writes is one heliaAOT accepts, from a configuration with no stream pool."""
    pytest.importorskip("helia_aot")
    from helia_profiler.config import load_config
    from helia_profiler.engines.helia_aot.adapter import _report_files
    from helia_profiler.engines.helia_aot.compile import (
        _compiler_target,
        _run_aot_compiler,
        effective_aot_args,
    )
    from helia_profiler.transfers.provider import emit_provider

    monkeypatch.delenv("SEGGER_RTT_PATH", raising=False)
    settings = tmp_path / "slow.yml"
    settings.write_text(
        json.dumps(
            {
                "engine": {
                    "type": "helia-aot",
                    "config": {
                        "aot_args": {
                            "memory": {"allocate_arenas": False},
                            "module": {"type": "nsx"},
                        }
                    },
                },
                "model": {"path": str(FIXTURE), "weights_location": "psram"},
                "target": {"board": "apollo510_evb"},
            }
        )
    )
    config = load_config(settings, {})
    args = effective_aot_args(config)
    target = _compiler_target(config, args)
    _run_aot_compiler(config, tmp_path, "model", "m", target.name, args, target=target)
    artifacts = Mock(
        spec=HeliaAotArtifacts, aot_prefix="m", report_files=_report_files(tmp_path, "m")
    )
    plan = write_probe_plan(artifacts, tmp_path)
    assert json.loads(plan.read_text())["schedule"]["units"]
    emit_provider(config, tmp_path, plan)
    headers = "\n".join(p.read_text() for p in (tmp_path / "probe_provider").rglob("*.h"))
    assert f"#define costprobe_transfer_pieces_in_flight {PROBE_PIECES}" in headers


def _converted(*sizes):
    unit = {"engine": "dma", "source_memory": "PSRAM", "issue_after": None}
    units = [
        {**unit, "id": i, "bytes": size, "pool_offset": 4096 * i, "source_offset": 0}
        for i, size in enumerate(sizes)
    ]
    return {"schedule": {"pool": {"memory": "DTCM"}, "units": units}}


def test_the_companion_provider_follows_the_schedule_source(tmp_path, monkeypatch):
    emitted = []

    def emit(config, directory, plan):
        emitted.append(plan)
        # An odd unit length, which the probe never times and a given plan's units refuse.
        return _converted(8) if plan.name == "given.json" else _converted(5)

    monkeypatch.setattr(provider, "emit_provider", emit)
    monkeypatch.setattr(provider, "write_probe_plan", lambda artifacts, d: d / "probe.json")
    profiling = SimpleNamespace(transfer_costs=True, transfer_provider_plan=Path("given.json"))
    config = Mock(spec=ProfileConfig, profiling=profiling)
    artifacts = Mock(spec=HeliaAotArtifacts, aot_transfer_cmake_target=None)
    timed = emit_companion_provider(config, artifacts, tmp_path)
    assert timed is not None and [(c.size, c.pieces) for c in timed] == [(8, 1)]
    profiling.transfer_provider_plan = None
    assert emit_companion_provider(config, artifacts, tmp_path) == ()
    artifacts.aot_transfer_cmake_target = "nsx::m_nsx_transfer"
    assert emit_companion_provider(config, artifacts, tmp_path) is None
    assert emitted == [Path("given.json"), tmp_path / "probe.json"]


@pytest.mark.parametrize(
    ("raised", "hint"),
    [
        (
            "engine",
            "Pass --provider-plan with a DMA schedule this configuration admits. "
            "Raise the DTCM limit.",
        ),
        ("firmware", "Pass --provider-plan with a DMA schedule this configuration admits."),
    ],
)
def test_a_probe_schedule_heliaaot_refuses_points_to_a_plan(tmp_path, monkeypatch, raised, hint):
    from helia_profiler.errors import EngineError

    def refuse(config, directory, plan):
        if raised == "engine":
            raise EngineError("Insufficient memory in DTCM", hint="Raise the DTCM limit.")
        raise FirmwareError("Insufficient memory in DTCM")

    monkeypatch.setattr(provider, "emit_provider", refuse)
    monkeypatch.setattr(provider, "write_probe_plan", lambda artifacts, d: d / "probe.json")
    profiling = SimpleNamespace(transfer_costs=True, transfer_provider_plan=None)
    config = Mock(spec=ProfileConfig, profiling=profiling)
    artifacts = Mock(spec=HeliaAotArtifacts, aot_transfer_cmake_target=None)
    with pytest.raises(FirmwareError, match="probe schedule.*Insufficient memory") as refused:
        emit_companion_provider(config, artifacts, tmp_path)
    assert refused.value.hint == hint


def test_errors_other_than_a_refused_schedule_pass_through(tmp_path, monkeypatch):
    from helia_profiler.errors import ImageTooLargeError

    def too_large(config, directory, plan):
        raise ImageTooLargeError("too large")

    monkeypatch.setattr(provider, "emit_provider", too_large)
    monkeypatch.setattr(provider, "write_probe_plan", lambda artifacts, d: d / "probe.json")
    profiling = SimpleNamespace(transfer_costs=True, transfer_provider_plan=None)
    config = Mock(spec=ProfileConfig, profiling=profiling)
    artifacts = Mock(spec=HeliaAotArtifacts, aot_transfer_cmake_target=None)
    with pytest.raises(ImageTooLargeError):
        emit_companion_provider(config, artifacts, tmp_path)
