from copy import deepcopy
from dataclasses import replace

import pytest

from helia_profiler.calibration.setup import _setup
from helia_profiler.evaluation.compare import load_run_artifacts
from tests.calibration_bundles import pair

pytest.importorskip("helia_aot")


def test_probe_only_settings_pair_but_hardware_and_toolchain_are_held(tmp_path):
    slow, fast = pair(tmp_path, "psram")
    run = load_run_artifacts(slow)
    digest = _setup(run, str(slow)).pairing_digest
    assert digest and digest == _setup(load_run_artifacts(fast), str(fast)).pairing_digest
    metadata = deepcopy(run.metadata)
    metadata["config"].setdefault("profiling", {}).update(
        transfer_costs=True, transfer_provider_plan="probe.json"
    )
    assert _setup(replace(run, metadata=metadata), str(slow)).pairing_digest == digest

    for path, value in (
        (("config", "target", "clock", "cpu"), "lp"),
        (("config", "target", "psram", "clock_hz"), 96000000),
        # Another configuration reached the compiler (another stream pool, say).
        (("engine", "effective_config_pairing_sha256"), "0" * 64),
        (("toolchain", "compiler_version"), "different compiler"),
    ):
        changed = deepcopy(metadata)
        parent = changed
        for key in path[:-1]:
            parent = parent.setdefault(key, {})
        parent[path[-1]] = value
        assert _setup(replace(run, metadata=changed), str(slow)).pairing_digest != digest, path


def test_retains_the_model_providers_resolved_module_and_prefix(tmp_path):
    from unittest.mock import Mock

    from helia_profiler.engines.base import HeliaAotArtifacts
    from helia_profiler.pipeline import PipelineContext
    from helia_profiler.transfers.capture import _RetainProvider

    module = tmp_path / "modules" / "custom_model"
    (module / "src").mkdir(parents=True)
    (module / "src/custom_nsx_transfer.c").write_text("provider")
    plan = tmp_path / "custom_plan.json"
    plan.write_text("{}")
    ctx = Mock(spec=PipelineContext)
    ctx.prepared_artifacts = Mock(
        spec=HeliaAotArtifacts,
        aot_module_name="custom_model",
        aot_prefix="custom",
        report_files=(plan,),
    )
    ctx.resolved_firmware_dir = tmp_path
    ctx.config = Mock()
    ctx.config.profiling.transfer_provider_plan = None
    evidence = _RetainProvider(tmp_path / "retained")
    evidence.run(ctx)
    assert evidence.source.read_text() == "provider"
    assert evidence.plan.read_text() == "{}"


def test_companion_uses_one_source_and_needs_no_primary_plan(tmp_path):
    from helia_profiler.engines.base import ArenaRegion
    from helia_profiler.errors import FirmwareError
    from helia_profiler.firmware.context import FirmwareRenderContext
    from helia_profiler.placement import ArenaRole, Placement
    from tests.test_model_only import _ctx

    ctx = _ctx(tmp_path, per_layer=True)
    ctx.config = replace(
        ctx.config,
        profiling=replace(
            ctx.config.profiling,
            transfer_costs=True,
            transfer_provider_plan=tmp_path / "scheduled.json",
        ),
    )
    ctx.engine_artifacts = replace(
        ctx.prepared_artifacts,
        helia_aot_version="1.11.0",
        aot_op_manifest=[{"idx": 0, "id": 4, "op_type": "ADD"}],
        report_files=(),
    )
    region = ArenaRegion(0, "weights", 65536, 4, ArenaRole.CONSTANT, "PSRAM", Placement.PSRAM)
    with pytest.raises(FirmwareError, match="one PSRAM constant source"):
        FirmwareRenderContext.from_pipeline_context(
            ctx, arena_regions=[region, replace(region, region_id=1)]
        )
    view = FirmwareRenderContext.from_pipeline_context(ctx, arena_regions=[region])
    assert view.engine.companion_provider and not view.engine.transfer_geometry


def test_a_model_without_its_own_provider_measures_through_the_probe(tmp_path):
    from helia_profiler.engines.base import ArenaRegion
    from helia_profiler.errors import FirmwareError
    from helia_profiler.firmware.context import FirmwareRenderContext
    from helia_profiler.placement import ArenaRole, Placement
    from tests.test_model_only import _ctx

    ctx = _ctx(tmp_path, per_layer=True)
    ctx.config = replace(ctx.config, profiling=replace(ctx.config.profiling, transfer_costs=True))
    ctx.engine_artifacts = replace(
        ctx.prepared_artifacts,
        helia_aot_version="1.11.0",
        aot_op_manifest=[{"idx": 0, "id": 4, "op_type": "ADD"}],
        aot_transfer_cmake_target=None,
        report_files=(),
    )
    region = ArenaRegion(0, "weights", 65536, 4, ArenaRole.CONSTANT, "PSRAM", Placement.PSRAM)
    view = FirmwareRenderContext.from_pipeline_context(ctx, arena_regions=[region])
    assert view.engine.companion_provider and not view.engine.transfer_geometry
    # A diagnostic still needs the model's own provider.
    ctx.config = replace(
        ctx.config, profiling=replace(ctx.config.profiling, transfer_diagnostics="timing")
    )
    with pytest.raises(FirmwareError, match="emitted DMA provider"):
        FirmwareRenderContext.from_pipeline_context(ctx, arena_regions=[region])


def test_retains_the_probe_provider_and_its_schedule(tmp_path):
    from unittest.mock import Mock

    from helia_profiler.engines.base import HeliaAotArtifacts
    from helia_profiler.pipeline import PipelineContext
    from helia_profiler.transfers.capture import _RetainProvider

    probe = tmp_path / "probe_provider"
    (probe / "src").mkdir(parents=True)
    (probe / "src/costprobe_nsx_transfer.c").write_text("probe provider")
    (probe / "costprobe_plan.json").write_text('{"probe": true}')
    ctx = Mock(spec=PipelineContext)
    ctx.prepared_artifacts = Mock(
        spec=HeliaAotArtifacts, aot_transfer_cmake_target=None, aot_prefix="m"
    )
    ctx.resolved_firmware_dir = tmp_path
    ctx.config = Mock()
    ctx.config.profiling.transfer_provider_plan = None
    ctx.config.profiling.transfer_costs = True
    evidence = _RetainProvider(tmp_path / "retained")
    evidence.run(ctx)
    assert evidence.schedule == "probe"
    assert evidence.source.read_text() == "probe provider"
    assert evidence.plan.read_text() == '{"probe": true}'
    assert evidence.scheduled_units() == ()
