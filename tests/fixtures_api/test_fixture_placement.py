"""Explicit paired placements keep the configured and rendered regions aligned."""

import json
from dataclasses import replace

import pytest

from helia_profiler import Placement
from helia_profiler.engines import EngineType, get_adapter
from helia_profiler.engines.base import ArenaRegion
from helia_profiler.errors import ConfigError
from helia_profiler.firmware.fixture import fixture_template_vars
from helia_profiler.firmware.render import _jinja_env
from helia_profiler.fixtures.build import _validate
from helia_profiler.fixtures.types import FixtureRenderSpec
from helia_profiler.pipeline import PipelineContext
from helia_profiler.placement import ArenaRole
from tests.fixtures_api.requests import FixturePlacement
from tests.fixtures_api.test_fixture_request import _request
from tests.fixtures_api.test_typed_fixture import METHOD, analysis_of, config_for, typed


def test_paired_tcm_placement_reaches_the_config(tmp_path):
    sram = _request(tmp_path)
    tcm = replace(sram, placement=FixturePlacement(Placement.TCM, Placement.TCM))
    config = tcm.to_config()
    assert config.model.arena_location == config.model.weights_location == Placement.TCM
    _validate(config, tcm.fixture)


@pytest.mark.parametrize("policy", [{"dcache": "off"}, {"dcache_emulate_kb": 32}])
def test_fixture_refuses_an_unimplemented_cache_policy(tmp_path, policy):
    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    config = replace(config, profiling=replace(config.profiling, **policy))
    with pytest.raises(ConfigError, match="Fixed fixture.*dcache=off.*dcache_emulate_kb"):
        _validate(config, fixture)


@pytest.mark.parametrize("board", ["apollo510_evb", "apollo510b_evb"])
@pytest.mark.parametrize("engine", [EngineType.LITERT, EngineType.HELIA_AOT])
@pytest.mark.parametrize("placement", [Placement.SRAM, Placement.TCM])
def test_complete_fixture_render_uses_requested_regions(tmp_path, engine, placement, board):
    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, engine)
    config = replace(
        config,
        target=replace(config.target, board=board),
        model=replace(
            config.model,
            arena_location=placement,
            weights_location=Placement.MRAM if placement is Placement.SRAM else Placement.TCM,
        ),
    )
    ctx = PipelineContext(config=config, work_dir=tmp_path)
    ctx.fixture = FixtureRenderSpec(fixture, METHOD, analysis_of(fixture))
    regions = [
        ArenaRegion(
            0,
            "scratch",
            4096,
            16,
            ArenaRole.SCRATCH,
            "dtcm" if placement is Placement.TCM else "sram",
            placement,
        )
    ]
    variables = fixture_template_vars(ctx, regions if engine is EngineType.HELIA_AOT else [])
    source = _jinja_env.get_template("fixed_fixture.cc.j2").render(
        **variables,
        aot_prefix="m",
        allocate_arenas=True,
        arena_regions=[],
    )
    for suffix in ("", "_1"):
        restore = (
            f"std::memcpy(input_data{suffix}, fixed_input{suffix}, sizeof(fixed_input{suffix}));"
        )
        assert source.count(restore) == 2
    assert "deployment_output_1[8]" in source
    if engine is EngineType.LITERT:
        macro = "NSX_MEM_FAST_BSS" if placement is Placement.TCM else "NSX_MEM_SRAM_BSS"
        assert f"{macro} alignas(16) static uint8_t arena[262144];" in source


@pytest.mark.parametrize(
    "arena,weights",
    [
        (Placement.MRAM, Placement.MRAM),
        (Placement.PSRAM, Placement.MRAM),
        (None, Placement.MRAM),
    ],
)
def test_other_placement_pairs_stop_before_pipeline(tmp_path, arena, weights):
    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture)
    with pytest.raises(ConfigError, match="arena_location|placement"):
        config = replace(
            config, model=replace(config.model, arena_location=arena, weights_location=weights)
        )
        _validate(config, fixture)


@pytest.mark.parametrize("fault", ["wrong_placement", "wrong_bank", "writable_mram"])
def test_aot_region_drift_is_rejected(tmp_path, fault):
    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    config = replace(
        config,
        model=replace(config.model, arena_location=Placement.TCM, weights_location=Placement.TCM),
    )
    ctx = PipelineContext(config=config, work_dir=tmp_path)
    ctx.fixture = FixtureRenderSpec(fixture, METHOD, analysis_of(fixture))
    region = ArenaRegion(0, "scratch", 4096, 16, ArenaRole.SCRATCH, "dtcm", Placement.TCM)
    if fault == "wrong_placement":
        region = replace(region, placement=Placement.SRAM)
    elif fault == "wrong_bank":
        region = replace(region, memory="sram")
    else:
        region = replace(region, placement=Placement.MRAM, memory="mram")
    with pytest.raises(ConfigError):
        fixture_template_vars(ctx, [region])


def test_aot_stream_pool_with_internal_arenas_is_refused_by_prepare(tmp_path, monkeypatch):
    """A pool with internal arenas is refused by prepare() before any fixture
    stage, so it never reaches model_init unbound; the hint says a fixture does
    not take a stream pool."""
    pytest.importorskip("helia_aot")
    from helia_profiler.errors import EngineError
    from helia_profiler.fixtures import build as builder
    from tests.aot_views import RegionView, Result
    from tests.test_helia_aot_adapter import _fake_converter

    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    config = replace(
        config,
        model=replace(config.model, arena_location=Placement.TCM, weights_location=Placement.TCM),
        work_dir=tmp_path / "work",
    )
    monkeypatch.setattr(
        builder, "analyze_typed_fixture_model_for_engine", lambda *a, **kw: analysis_of(fixture)
    )
    _fake_converter(monkeypatch, Result(regions=(RegionView(0, "DTCM", "DTCM", "pool", 0, 64),)))
    with pytest.raises(EngineError, match="stream pool") as raised:
        builder.build_fixed_fixture(config, fixture, method=METHOD, compile=False)
    assert raised.value.hint == (
        "Set engine.config.aot_args.memory.allocate_arenas: false so the firmware "
        "allocates and binds every arena, the stream pool included. A fixed fixture "
        "does not take a stream pool: profile the module with hpx profile."
    )


_STREAMED_FIXTURE_HINT = (
    "The fixture firmware binds neither a transfer provider nor a stream pool. "
    "Profile this module with hpx profile, or convert it without streaming for a fixture."
)


def _emit_transfer_provider(_config, output_dir):
    """What heliaAOT's nsx module writes beside a module with dma units."""
    module = output_dir / "hpx_model"
    (module / "includes-api").mkdir(parents=True)
    (module / "includes-api" / "hpx_nsx_transfer.h").write_text("#pragma once\n")
    (module / "CMakeLists.txt").write_text(
        "add_library(nsx::hpx_model_nsx_transfer ALIAS hpx_model_nsx_transfer)\n"
    )


def test_aot_module_with_a_transfer_provider_is_refused_on_the_fixture_path(tmp_path, monkeypatch):
    """The fixture firmware binds no transfer provider, so heliaAOT's model_init
    would return 300 on the board; the profile path binds it and is not refused."""
    pytest.importorskip("helia_aot")
    from helia_profiler.engines.base import HeliaAotArtifacts
    from helia_profiler.fixtures import build as builder
    from helia_profiler.stages import PrepareEngineStage
    from tests.test_helia_aot_adapter import _fake_converter

    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    config = replace(
        config,
        model=replace(config.model, arena_location=Placement.TCM, weights_location=Placement.TCM),
        work_dir=tmp_path / "work",
    )
    monkeypatch.setattr(
        builder, "analyze_typed_fixture_model_for_engine", lambda *a, **kw: analysis_of(fixture)
    )
    _fake_converter(monkeypatch, compiler_hook=_emit_transfer_provider)
    with pytest.raises(ConfigError, match="streams") as raised:
        builder.build_fixed_fixture(config, fixture, method=METHOD, compile=False)
    assert raised.value.hint == _STREAMED_FIXTURE_HINT

    ctx = PipelineContext(config=config, work_dir=tmp_path / "profile")
    PrepareEngineStage().run(ctx)
    artifacts = ctx.engine_artifacts
    assert isinstance(artifacts, HeliaAotArtifacts)
    assert artifacts.aot_transfer_cmake_target == "nsx::hpx_model_nsx_transfer"


@pytest.mark.parametrize("alignment", [64, 4096])
def test_aot_cpu_stream_pool_is_refused_on_the_fixture_path(tmp_path, monkeypatch, alignment):
    """A cpu-unit module ships no provider but still has a stream pool, which the
    fixture does not take; the profile path binds it and is not refused."""
    pytest.importorskip("helia_aot")
    from helia_profiler.engines.base import HeliaAotArtifacts
    from helia_profiler.fixtures import build as builder
    from helia_profiler.stages import PrepareEngineStage
    from tests.aot_views import RegionView, Result
    from tests.test_helia_aot_adapter import _fake_converter

    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    config = replace(
        config,
        model=replace(config.model, arena_location=Placement.TCM, weights_location=Placement.PSRAM),
        work_dir=tmp_path / "work",
    )
    monkeypatch.setattr(
        builder, "analyze_typed_fixture_model_for_engine", lambda *a, **kw: analysis_of(fixture)
    )

    def emit_blob(_config, output_dir):
        (output_dir / "hpx_model" / "hpx_arena_1.bin").write_bytes(b"abcd")

    regions = (
        RegionView(0, "DTCM", "DTCM", "scratch", 0, 256),
        RegionView(1, "PSRAM", "PSRAM", "constant", 0, 4, 64, sidecar_file="hpx_arena_1.bin"),
        RegionView(2, "DTCM", "DTCM", "pool", 0, 16384, alignment),
    )
    _fake_converter(monkeypatch, Result(regions=regions), compiler_hook=emit_blob)
    with pytest.raises(ConfigError, match="streams") as raised:
        builder.build_fixed_fixture(config, fixture, method=METHOD, compile=False)
    assert raised.value.hint == _STREAMED_FIXTURE_HINT

    ctx = PipelineContext(
        config=get_adapter(EngineType.HELIA_AOT).placement_config(config),
        work_dir=tmp_path / "profile",
    )
    PrepareEngineStage().run(ctx)
    artifacts = ctx.engine_artifacts
    assert isinstance(artifacts, HeliaAotArtifacts)
    assert [r.role for r in artifacts.aot_arena_regions][-1] is ArenaRole.POOL


@pytest.mark.parametrize("placement,memory", [(Placement.SRAM, "dtcm"), (Placement.TCM, "sram")])
@pytest.mark.parametrize("role", [ArenaRole.SCRATCH, ArenaRole.PERSISTENT, ArenaRole.CONSTANT])
def test_aot_physical_bank_cannot_be_hidden_by_logical_override(tmp_path, placement, memory, role):
    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    weights = Placement.MRAM if placement is Placement.SRAM else Placement.TCM
    config = replace(
        config, model=replace(config.model, arena_location=placement, weights_location=weights)
    )
    ctx = PipelineContext(config=config, work_dir=tmp_path)
    ctx.fixture = FixtureRenderSpec(fixture, METHOD, analysis_of(fixture))
    reported = weights if role is ArenaRole.CONSTANT else placement
    region = ArenaRegion(
        0,
        "region",
        4096,
        16,
        role,
        memory,
        reported,
        "weights.bin" if role is ArenaRole.CONSTANT else None,
    )
    with pytest.raises(ConfigError, match="physical memory differs"):
        fixture_template_vars(ctx, [region])


def mixed_context(tmp_path):
    from helia_profiler.engines.base import HeliaAotArtifacts
    from helia_profiler.placement import MemoryRegion
    from helia_profiler.results import MemoryPlan, MemoryRegionUsage

    fixture = typed(tmp_path)
    config = config_for(tmp_path, fixture, EngineType.HELIA_AOT)
    config = replace(
        config,
        engine=replace(
            config.engine,
            config={
                "aot_args": {
                    "memory": {
                        "tensors": [
                            {"type": "scratch", "attributes": {"memory": "dtcm"}},
                            {"type": "scratch", "id": "slow", "attributes": {"memory": "sram"}},
                        ]
                    }
                }
            },
        ),
    )
    regions = [
        ArenaRegion(0, "fast", 256, 16, ArenaRole.SCRATCH, "dtcm", Placement.TCM),
        ArenaRegion(1, "slow", 512, 16, ArenaRole.SCRATCH, "sram", Placement.SRAM),
        ArenaRegion(2, "weights", 128, 16, ArenaRole.CONSTANT, "mram", Placement.MRAM, "c.bin"),
    ]
    plan = MemoryPlan(
        engine=EngineType.HELIA_AOT,
        regions=tuple(
            MemoryRegionUsage(MemoryRegion(bank), 0, size)
            for bank, size in (("DTCM", 256), ("SRAM", 512), ("MRAM", 128))
        ),
    )
    ctx = PipelineContext(config=config, work_dir=tmp_path)
    ctx.fixture = FixtureRenderSpec(fixture, METHOD, analysis_of(fixture))
    ctx.memory_plan = plan
    ctx.engine_artifacts = HeliaAotArtifacts(
        engine_header="m.h",
        aot_prefix="m",
        aot_module_name="m",
        aot_cmake_target="m",
        helia_aot_version="test",
        aot_user_memory_config=True,
        aot_memory_intent_json=json.dumps(config.engine.config["aot_args"]["memory"]),
        aot_arena_regions=regions,
        memory_plan=plan,
    )
    return ctx, regions


def test_explicit_mixed_aot_regions_keep_emitted_banks(tmp_path):
    ctx, regions = mixed_context(tmp_path)
    fixture_template_vars(ctx, regions)
    assert [r.memory for r in regions] == ["dtcm", "sram", "mram"]


def test_internal_aot_constant_mram_needs_no_sidecar_file(tmp_path):
    ctx, regions = mixed_context(tmp_path)
    regions[2] = replace(regions[2], blob_filename=None)
    fixture_template_vars(ctx, regions)


def test_writable_aot_region_cannot_use_mram(tmp_path):
    ctx, regions = mixed_context(tmp_path)
    regions[2] = replace(regions[2], role=ArenaRole.SCRATCH)
    with pytest.raises(ConfigError, match="Writable AOT region cannot use MRAM"):
        fixture_template_vars(ctx, regions)


@pytest.mark.parametrize(
    "fault",
    [
        "coarse",
        "missing_plan",
        "missing_region",
        "wrong_bank",
        "writable_mram",
        "oversized",
        "zero_size",
        "bad_alignment",
        "external",
    ],
)
def test_mixed_regions_preserve_admission_guards(tmp_path, fault):
    ctx, regions = mixed_context(tmp_path)
    if fault == "coarse":
        ctx.engine_artifacts = replace(ctx.engine_artifacts, aot_memory_intent_json="{}")
    elif fault == "missing_plan":
        ctx.memory_plan = None
    elif fault == "missing_region":
        regions = regions[:-1]
    elif fault == "external":
        ctx.engine_artifacts = replace(ctx.engine_artifacts, aot_allocate_arenas=False)
    else:
        changes = {
            "wrong_bank": {"memory": "sram"},
            "writable_mram": {"memory": "mram", "placement": Placement.MRAM},
            "oversized": {"size": 10_000_000},
            "zero_size": {"size": 0},
            "bad_alignment": {"alignment": 3},
        }
        regions[0] = replace(regions[0], **changes[fault])
    with pytest.raises(ConfigError):
        fixture_template_vars(ctx, regions)


def test_mixed_region_evidence_survives_record_and_rejects_tampering(tmp_path):
    from helia_profiler.fixtures.placement import validate_fixture_regions
    from helia_profiler.fixtures.record import (
        compiled_fixture_identity,
        dump_fixture_build,
        load_fixture_build,
    )
    from tests.fixtures_api.test_fixture_record import _build, _pin

    ctx, regions = mixed_context(tmp_path)
    evidence = validate_fixture_regions(ctx, regions)
    assert evidence is not None
    assert [r["memory"] for r in evidence["regions"]] == ["dtcm", "sram", "mram"]
    assert evidence["memory_intent"]["tensors"][1]["id"] == "slow"
    pinned = _pin(tmp_path / "fixture-aot-regions.json", json.dumps(evidence).encode())
    build = replace(_build(tmp_path), aot_outputs=(pinned,), planned_memory=ctx.memory_plan)
    build = replace(build, build_identity=compiled_fixture_identity(build))
    record = dump_fixture_build(build, roots={"run": tmp_path})
    assert load_fixture_build(record, roots={"run": tmp_path}) == build
    pinned.path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        load_fixture_build(record, roots={"run": tmp_path})


def test_mixed_evidence_does_not_reread_config_path(tmp_path):
    from helia_profiler.fixtures.placement import validate_fixture_regions

    ctx, regions = mixed_context(tmp_path)
    ctx.config = replace(
        ctx.config,
        engine=replace(
            ctx.config.engine, config_path=tmp_path / "no-longer-present.yaml", config={}
        ),
    )
    evidence = validate_fixture_regions(ctx, regions)
    assert evidence is not None
    assert evidence["memory_intent"]["tensors"][0]["attributes"]["memory"] == "dtcm"
