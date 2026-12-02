"""Tests for firmware generation and build."""

from __future__ import annotations

import json
import os
import re
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from neuralspotx.metadata import registry_entry_for_module
from neuralspotx.models import AppConfig

from helia_profiler.config import load_config
from helia_profiler.engines.base import ArenaRegion, HeliaAotArtifacts
from helia_profiler.engines.helia_aot.adapter import HeliaAOTAdapter
from helia_profiler.errors import BuildError, DependencyError, FirmwareError, ImageTooLargeError
from helia_profiler.firmware import (
    _board_module_name,
    _model_to_header,
    _resolve_module_specs,
    _resolved_aot_arena_regions,
    build_app,
    generate_app,
    render_power_source,
)
from helia_profiler.pipeline import PipelineContext
from helia_profiler.placement import ArenaRole, Placement
from helia_profiler.stages.plan_memory import PlanMemoryStage
from helia_profiler.stages.prepare_engine import PrepareEngineStage
from helia_profiler.stages.resolve_platform import ResolvePlatformStage


def _fake_starter_profiles() -> dict[str, dict]:
    unified_project = "nsx-ambiq-sdk"
    return {
        "apollo510_evb": {
            "modules": [
                "nsx-ambiqsuite-r5",
                "nsx-ambiq-hal-r5",
                "nsx-ambiq-bsp-r5",
                "nsx-soc-hal",
                "nsx-cmsis-startup",
                "nsx-board-apollo510-evb",
                "nsx-cmsis-core",
                "nsx-core",
                "nsx-tooling",
            ],
            "project_overrides": {
                unified_project: {
                    "revision": "r5.3",
                    "metadata": "modules/nsx-ambiqsuite-r5/nsx-module.yaml",
                }
            },
            "module_overrides": {
                "nsx-ambiqsuite-r5": {"project": unified_project},
                "nsx-ambiq-hal-r5": {"project": unified_project},
                "nsx-ambiq-bsp-r5": {"project": unified_project},
                "nsx-ambiq-usb-r5": {"project": unified_project},
                "nsx-cmsis-core": {"project": unified_project},
                "nsx-gpio": {"project": unified_project},
                "nsx-interrupt": {"project": unified_project},
                "nsx-psram": {"project": unified_project},
                "nsx-soc-hal": {"project": unified_project},
                "nsx-cmsis-startup": {"project": unified_project},
                "nsx-core": {"project": unified_project},
                "nsx-usb": {"project": unified_project},
            },
        },
        "apollo510b_evb": {
            "modules": [
                "nsx-ambiqsuite",
                "nsx-ambiq-hal",
                "nsx-ambiq-bsp",
                "nsx-soc-hal",
                "nsx-cmsis-startup",
                "nsx-board-apollo510b-evb",
                "nsx-cmsis-core",
                "nsx-core",
                "nsx-tooling",
            ],
            "project_overrides": {
                unified_project: {
                    "revision": "main",
                    "metadata": "modules/nsx-ambiqsuite/nsx-module.yaml",
                }
            },
            "module_overrides": {
                "nsx-ambiqsuite": {"project": unified_project},
                "nsx-ambiq-hal": {"project": unified_project},
                "nsx-ambiq-bsp": {"project": unified_project},
                "nsx-ambiq-usb": {"project": unified_project},
                "nsx-cmsis-core": {"project": unified_project},
                "nsx-gpio": {"project": unified_project},
                "nsx-interrupt": {"project": unified_project},
                "nsx-psram": {"project": unified_project},
                "nsx-soc-hal": {"project": unified_project},
                "nsx-cmsis-startup": {"project": unified_project},
                "nsx-core": {"project": unified_project},
                "nsx-usb": {"project": unified_project},
            },
        },
        "apollo4p_evb": {
            "modules": [
                "nsx-ambiqsuite-r4",
                "nsx-cmsis-core",
                "nsx-core",
                "nsx-tooling",
                "nsx-board-apollo4p-evb",
            ],
            "project_overrides": {
                unified_project: {
                    "revision": "r4.0",
                    "metadata": "modules/nsx-ambiqsuite-r4/nsx-module.yaml",
                }
            },
            "module_overrides": {
                "nsx-ambiqsuite-r4": {"project": unified_project},
                "nsx-ambiq-usb-r4": {"project": unified_project},
                "nsx-cmsis-core": {"project": unified_project},
                "nsx-core": {"project": unified_project},
                "nsx-gpio": {"project": unified_project},
                "nsx-interrupt": {"project": unified_project},
                "nsx-psram": {"project": unified_project},
                "nsx-usb": {"project": unified_project},
            },
        },
        "apollo3p_evb": {
            "modules": [
                "nsx-ambiqsuite-r3",
                "nsx-cmsis-core",
                "nsx-core",
                "nsx-tooling",
                "nsx-board-apollo3p-evb",
            ],
            "project_overrides": {
                unified_project: {
                    "revision": "r3.0",
                    "metadata": "modules/nsx-ambiqsuite-r3/nsx-module.yaml",
                }
            },
            "module_overrides": {
                "nsx-ambiqsuite-r3": {"project": unified_project},
                "nsx-cmsis-core": {"project": unified_project},
                "nsx-core": {"project": unified_project},
                "nsx-gpio": {"project": unified_project},
                "nsx-interrupt": {"project": unified_project},
                "nsx-psram": {"project": unified_project},
            },
        },
        "atomiq110_fpga_turbo": {
            "modules": [
                "nsx-ambiqsuite",
                "nsx-ambiq-hal",
                "nsx-ambiq-bsp",
                "nsx-soc-hal",
                "nsx-cmsis-startup",
                "nsx-board-atomiq110-fpga-turbo",
                "nsx-cmsis-core",
                "nsx-core",
                "nsx-pmu-armv8m",
                "nsx-tooling",
            ],
            "project_overrides": {
                unified_project: {
                    "revision": "main",
                    "metadata": "modules/nsx-ambiqsuite/nsx-module.yaml",
                }
            },
            "module_overrides": {
                "nsx-ambiqsuite": {"project": unified_project},
                "nsx-ambiq-hal": {"project": unified_project},
                "nsx-ambiq-bsp": {"project": unified_project},
                "nsx-soc-hal": {"project": unified_project},
                "nsx-cmsis-core": {"project": unified_project},
                "nsx-cmsis-startup": {"project": unified_project},
                "nsx-core": {"project": unified_project},
                "nsx-npu": {"project": unified_project},
                "nsx-gpio": {"project": unified_project},
                "nsx-interrupt": {"project": unified_project},
                "nsx-timer": {"project": unified_project},
                "nsx-uart": {"project": unified_project},
            },
        },
    }


@pytest.fixture(autouse=True)
def fake_nsx_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = _fake_starter_profiles()
    module_projects = {
        "nsx-tooling": "neuralspotx",
        "nsx-board-apollo510-evb": "neuralspotx",
        "nsx-board-apollo4p-evb": "neuralspotx",
        "nsx-board-apollo3p-evb": "neuralspotx",
        "nsx-board-atomiq110-fpga-turbo": "neuralspotx",
        "nsx-pmu-armv8m": "nsx-pmu-armv8m",
    }
    projects = {
        "neuralspotx": {
            "name": "neuralspotx",
            "url": "https://github.com/AmbiqAI/neuralspotx.git",
            "revision": "stable-tag",
            "path": "neuralspotx",
        },
        "nsx-ambiq-sdk": {
            "name": "nsx-ambiq-sdk",
            "url": "https://github.com/AmbiqAI/nsx-ambiq-sdk.git",
            "revision": "r5.3",
            "path": "modules/nsx-ambiq-sdk",
        },
    }

    monkeypatch.setattr(
        "helia_profiler.firmware.nsx_cli.starter_profile",
        lambda board: profiles.get(board),
    )
    monkeypatch.setattr(
        "helia_profiler.firmware.nsx_cli.registry_module_project",
        lambda name: module_projects.get(name),
    )
    monkeypatch.setattr(
        "helia_profiler.firmware.nsx_cli.registry_project",
        lambda name: projects.get(name),
    )


def _make_ctx(
    tmp_path: Path,
    fake_dist: Path,
    *,
    engine: str = "helia-rt",
    board: str = "apollo510_evb",
    model_name: str = "model.tflite",
) -> PipelineContext:
    model = tmp_path / model_name
    # Minimal valid-looking TFLite flatbuffer (just bytes for testing)
    model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
    config = load_config(
        None,
        {
            "model": {"path": str(model)},
            "engine": {"type": engine, "config": {"dist_path": str(fake_dist)}},
            "target": {"board": board},
            "work_dir": str(tmp_path / "work"),
        },
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    return PipelineContext(config=config, work_dir=work_dir)


def _stub_locked_dependencies(
    ctx: PipelineContext,
    app_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> list[Path]:
    prepared: list[Path] = []
    # Duck-typed fake: only .root is read from the workspace here.
    ctx.dependency_workspace = SimpleNamespace(  # ty: ignore[invalid-assignment]
        root=app_dir.parent
    )
    monkeypatch.setattr(
        "helia_profiler.deps.dependencies.workspace_mutex",
        lambda _workspace: nullcontext(),
    )
    monkeypatch.setattr(
        "helia_profiler.deps.dependencies.prepare_locked_dependencies",
        lambda inner_ctx: (
            prepared.append(inner_ctx.firmware_dir)
            or SimpleNamespace(lock=SimpleNamespace(mode=SimpleNamespace(value="reused")))
        ),
    )
    return prepared


class TestBoardModuleName:
    def test_apollo510_evb(self):
        assert _board_module_name("apollo510_evb") == "nsx-board-apollo510-evb"

    def test_apollo3p_evb(self):
        assert _board_module_name("apollo3p_evb") == "nsx-board-apollo3p-evb"


class TestResolveModuleSpecs:
    def test_apollo510_profile_modules(self):
        modules = [spec.name for spec in _resolve_module_specs("apollo510_evb")]
        assert "nsx-ambiqsuite-r5" in modules
        assert "nsx-ambiq-hal-r5" in modules
        assert "nsx-ambiq-bsp-r5" in modules
        assert "nsx-core" in modules
        assert "nsx-pmu-armv8m" in modules
        assert "nsx-board-apollo510-evb" in modules
        assert "nsx-harness" not in modules
        assert "nsx-utils" not in modules

    def test_apollo4_profile_modules(self):
        modules = [spec.name for spec in _resolve_module_specs("apollo4p_evb")]
        assert "nsx-ambiqsuite-r4" in modules
        assert "nsx-board-apollo4p-evb" in modules
        assert "nsx-pmu-armv8m" not in modules

    def test_apollo3_profile_modules(self):
        modules = [spec.name for spec in _resolve_module_specs("apollo3p_evb")]
        assert "nsx-ambiqsuite-r3" in modules

    def test_r5_sdk_modules_resolve_to_monorepo_project(self):
        modules = _resolve_module_specs("apollo510_evb")
        by_name = {module.name: module for module in modules}
        assert by_name["nsx-ambiqsuite-r5"].project == "nsx-ambiq-sdk"
        assert by_name["nsx-ambiq-hal-r5"].project == "nsx-ambiq-sdk"
        assert by_name["nsx-ambiq-bsp-r5"].project == "nsx-ambiq-sdk"

    def test_common_modules_resolve_to_monorepo_project(self):
        # Modules hpx still consumes directly from the SDK monorepo must be
        # owned by the unified nsx-ambiq-sdk project rather than legacy
        # standalone same-name projects.
        modules = _resolve_module_specs("apollo510_evb")
        by_name = {module.name: module for module in modules}
        for name in (
            "nsx-cmsis-core",
            "nsx-soc-hal",
            "nsx-cmsis-startup",
            "nsx-core",
        ):
            assert by_name[name].project == "nsx-ambiq-sdk", name

    def test_armv8m_pmu_module_stays_standalone_on_apollo510(self):
        modules = _resolve_module_specs("apollo510_evb")
        by_name = {module.name: module for module in modules}
        assert by_name["nsx-pmu-armv8m"].project == "nsx-pmu-armv8m"

    def test_board_and_tooling_modules_resolve_to_neuralspotx(self):
        modules = _resolve_module_specs("apollo510_evb")
        by_name = {module.name: module for module in modules}
        assert by_name["nsx-board-apollo510-evb"].project == "neuralspotx"
        assert by_name["nsx-tooling"].project == "neuralspotx"

    def test_power_and_perf_are_not_required_modules(self):
        modules = [spec.name for spec in _resolve_module_specs("apollo510_evb")]
        assert "nsx-power" not in modules
        assert "nsx-perf" not in modules

    def test_custom_board_can_reuse_builtin_starter_profile(self):
        modules = _resolve_module_specs("apollo510_lab", profile_board="apollo510_evb")
        by_name = {module.name: module for module in modules}
        assert by_name["nsx-board-apollo510-evb"].project == "neuralspotx"
        assert by_name["nsx-core"].project == "nsx-ambiq-sdk"

    def test_armv8m_pmu_module_uses_config_registry_for_custom_board_soc(self):
        """The PMU-module fallback must resolve the custom board's *own* SoC
        (via ``registry=``), not silently fall through to the built-in
        ``profile_board``'s SoC.

        ``apollo3p`` has no ``armv8m-pmu`` backend while the reused
        ``apollo510_evb`` starter profile's board does. Without threading the
        config's platform registry through, ``get_soc_for_board`` cannot
        resolve the custom board name at all and falls back to
        ``profile_board``'s (apollo510) SoC — wrongly appending
        ``nsx-pmu-armv8m`` for an AP3-family board.
        """
        from helia_profiler.config import load_config

        config = load_config(
            None,
            {
                "model": {"path": "m.tflite"},
                "engine": {"type": "helia-rt"},
                "target": {
                    "board": "apollo3p_custom_board",
                    "custom_socs": {
                        "apollo3p_custom": {"based_on": "apollo3p"},
                    },
                    "custom_boards": {
                        "apollo3p_custom_board": {
                            "soc": "apollo3p_custom",
                            "channel": "dev",
                            "starter_profile_board": "apollo510_evb",
                        }
                    },
                },
            },
        )

        # With the config's platform registry threaded through, the custom
        # board's own (AP3) SoC is used and the PMU module is *not* added.
        modules_with_registry = _resolve_module_specs(
            "apollo3p_custom_board",
            profile_board="apollo510_evb",
            registry=config.platform_registry,
        )
        names_with_registry = {m.name for m in modules_with_registry}
        assert "nsx-pmu-armv8m" not in names_with_registry

        # Without a registry, the custom board name cannot resolve at all and
        # the fallback wrongly picks up the reused apollo510_evb SoC's PMU
        # requirement.
        modules_without_registry = _resolve_module_specs(
            "apollo3p_custom_board", profile_board="apollo510_evb"
        )
        names_without_registry = {m.name for m in modules_without_registry}
        assert "nsx-pmu-armv8m" in names_without_registry


class TestModelToHeader:
    def test_basic(self, tmp_path: Path):
        model = tmp_path / "test.tflite"
        model.write_bytes(bytes(range(24)))
        header = _model_to_header(model)
        assert "model_data[]" in header
        assert "model_data_len = 24" in header
        assert "0x00" in header
        assert "0x17" in header

    def test_alignment(self, tmp_path: Path):
        model = tmp_path / "test.tflite"
        model.write_bytes(b"\xab\xcd")
        header = _model_to_header(model)
        assert "alignas(16)" in header


class TestGenerateApp:
    @pytest.mark.parametrize("model_name", ["model.tflite", "modèle_日本語.tflite"])
    def test_creates_app_structure(self, tmp_path: Path, fake_dist: Path, model_name: str):
        ctx = _make_ctx(tmp_path, fake_dist, model_name=model_name)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        assert app_dir.is_dir()
        assert (app_dir / "CMakeLists.txt").exists()
        assert (app_dir / "nsx.yml").exists()
        assert (app_dir / "cmake" / "nsx" / "modules.cmake").exists()
        assert (app_dir / "src" / "main.cc").exists()
        assert (app_dir / "src" / "model_data.h").exists()
        header = (app_dir / "src" / "model_data.h").read_bytes()
        assert f"// Source: {model_name}" in header.decode("utf-8")
        assert (app_dir / "src" / "hpx_pmu_profiler.h").exists()
        assert (app_dir / "src" / "hpx_pmu_profiler.cc").exists()

    def test_profile_app_maps_out_build_paths(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        assert "file-prefix-map" in (app_dir / "CMakeLists.txt").read_text(encoding="utf-8")

    def test_heliart_wrapper_module_copied(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        heliart_mod = app_dir / "modules" / "helia-rt"
        assert heliart_mod.is_dir()
        assert (heliart_mod / "nsx-module.yaml").exists()
        assert (heliart_mod / "CMakeLists.txt").exists()
        assert (heliart_mod / "nsx" / "CMakeLists.txt").exists()
        heliart_alias = app_dir / "modules" / "nsx-helia-rt"
        assert heliart_alias.is_dir()
        assert (heliart_alias / "nsx-module.yaml").exists()
        assert (heliart_alias / "CMakeLists.txt").exists()
        assert (heliart_alias / "nsx" / "CMakeLists.txt").exists()

    def test_nsx_yml_contains_board(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "apollo510_evb" in nsx_yml
        assert "apollo510" in nsx_yml

    def test_modules_cmake_contains_modules(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        modules_cmake = (app_dir / "cmake" / "nsx" / "modules.cmake").read_text()
        assert "nsx-core" in modules_cmake
        assert "nsx-pmu-armv8m" in modules_cmake

    def test_regenerates_modules_cmake_after_nix_store_copy(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        cmake_nsx_dir = app_dir / "cmake" / "nsx"
        modules_cmake = cmake_nsx_dir / "modules.cmake"
        modules_cmake.chmod(0o444)
        cmake_nsx_dir.chmod(0o555)

        generate_app(ctx)

        assert "nsx-core" in modules_cmake.read_text()
        if os.name != "nt":
            assert modules_cmake.stat().st_mode & 0o600 == 0o600
            assert cmake_nsx_dir.stat().st_mode & 0o700 == 0o700

    def test_source_build_installs_heliart_under_module_name(
        self,
        tmp_path: Path,
        fake_source_tree: Path,
        fake_cmsis_nn: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("CMSIS_NN_PATH", str(fake_cmsis_nn))

        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {
                    "type": "helia-rt",
                    "config": {"source_path": str(fake_source_tree)},
                },
                "target": {"board": "apollo510_evb"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        heliart_module = app_dir / "modules" / "helia-rt"
        heliart_alias = app_dir / "modules" / "nsx-helia-rt"
        assert (heliart_module / "nsx-module.yaml").is_file()
        assert (heliart_module / "CMakeLists.txt").is_file()
        assert (heliart_module / "nsx" / "CMakeLists.txt").is_file()
        assert (heliart_alias / "nsx-module.yaml").is_file()
        assert (heliart_alias / "CMakeLists.txt").is_file()
        assert (heliart_alias / "nsx" / "CMakeLists.txt").is_file()

    def test_ap4_generation_avoids_armv8m_pmu_module_and_link_target(
        self, tmp_path: Path, fake_dist: Path
    ):
        ctx = _make_ctx(tmp_path, fake_dist, board="apollo4p_evb")
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        modules_cmake = (app_dir / "cmake" / "nsx" / "modules.cmake").read_text()
        cmake = (app_dir / "CMakeLists.txt").read_text()
        profiler_h = (app_dir / "src" / "hpx_pmu_profiler.h").read_text(encoding="utf-8")
        assert "nsx-pmu-armv8m" not in modules_cmake
        assert "nsx::pmu_armv8m" not in cmake
        assert "nsx_pmu_utils.h" not in profiler_h

    def test_ap4_generation_rejects_unsupported_mve_group(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo4p_evb"},
                "profiling": {"pmu_counters": {"mve": "default"}},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)

        with pytest.raises(FirmwareError, match="not supported"):
            generate_app(ctx)

    def test_main_cc_contains_profiler(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        profiler_h = (app_dir / "src" / "hpx_pmu_profiler.h").read_text(encoding="utf-8")
        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert "HPX_START" in main_cc
        assert "HPX_END" in main_cc
        assert "HpxPmuProfiler" in main_cc
        assert "ns_ambiqsuite_harness.h" not in main_cc
        assert "am_util_delay_ms" not in main_cc
        assert '#include "nsx_core.h"' in main_cc
        assert '#include "nsx_system.h"' in main_cc
        assert '#include "nsx_core.h"' in profiler_h
        assert "#if !defined(NSX_TRY) && defined(NS_TRY)" in main_cc
        assert "NSX_TRY(nsx_system_init(&sys_cfg)" in main_cc
        assert "nsx_system_development" not in main_cc
        assert "nsx::presets" not in cmake

    def test_cmakelists_links_heliart(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert "nsx::helia_rt" in cmake

    @pytest.mark.parametrize("engine", ["helia-rt", "litert"])
    def test_compile_inventory_enabled_before_module_targets(
        self, tmp_path: Path, fake_dist: Path, engine: str
    ):
        ctx = _make_ctx(tmp_path, fake_dist, engine=engine)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        lines = (app_dir / "CMakeLists.txt").read_text(encoding="utf-8").splitlines()
        export = lines.index("set(CMAKE_EXPORT_COMPILE_COMMANDS ON)")
        first_include = next(i for i, line in enumerate(lines) if line.startswith("include("))
        assert export < first_include

    def test_cmakelists_links_tflite_micro(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist, engine="litert")
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        cmake = (app_dir / "CMakeLists.txt").read_text()
        modules = (app_dir / "cmake" / "nsx" / "modules.cmake").read_text()
        assert "nsx::tflite_micro" in cmake
        assert "nsx-tflite-micro" in modules

    def test_idempotent(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir1 = generate_app(ctx)
        app_dir2 = generate_app(ctx)
        assert app_dir1 == app_dir2
        assert (app_dir2 / "src" / "main.cc").exists()

    def test_model_data_embedded(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        model_h = (app_dir / "src" / "model_data.h").read_text()
        assert "model_data[]" in model_h
        assert "model_data_len" in model_h

    def test_gpio_sync_disabled_by_default(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        assert "kPowerSyncEnabled = false" in main_cc

    def test_gpio_sync_enabled_with_power(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True, "mode": "external", "sync_gpio_pin": 42},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        nsx_yml = (app_dir / "nsx.yml").read_text()
        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert "kPowerSyncEnabled = true" in main_cc
        assert "kSyncGpioPin      = 42" in main_cc
        assert "hpx_sync_window_begin" in main_cc
        assert "hpx_sync_window_end" in main_cc
        assert "nsx_gpio_init" in main_cc
        assert "nsx_gpio_write" in main_cc
        assert "am_hal_gpio_" not in main_cc
        assert "nsx-gpio" in nsx_yml
        assert "nsx-interrupt" in nsx_yml
        assert "nsx::gpio" in cmake

    def test_ina228_monitor_pulls_sensor_modules_and_renders_block(
        self, tmp_path: Path, fake_dist: Path
    ):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {
                    "enabled": True,
                    "driver": "ina228",
                    "mode": "internal",
                    "ina228": {"shunt_ohms": 2.0},
                },
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        cmake = (app_dir / "CMakeLists.txt").read_text()
        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        main_power_cc = (app_dir / "src" / "main_power.cc").read_text(encoding="utf-8")
        # Module graph: the dedicated power binary reads the monitor over I2C.
        assert "nsx-i2c" in nsx_yml
        assert "nsx-sensors" in nsx_yml
        assert "nsx::sensors" in cmake
        # WORKAROUND neuralspotx#218: NSX honours a module's own revision
        # over its project's, so the pin must reach both the module entry
        # and the module_registry's module-level override.
        pinned = "c219a2bc98c62f96819fae20ab6c8911fcea3e25"
        assert pinned in nsx_yml
        modules_block = nsx_yml.split("module_registry:", 1)[1].split("modules:", 1)[1]
        sensors_entry = modules_block.split("nsx-sensors:", 1)[1].split("\n    nsx-", 1)[0]
        assert pinned in sensors_entry, (
            "nsx-sensors needs a module-level revision pin, not only a project one"
        )
        # Monitor code lives only in the power binary, never the profile one.
        assert "hpx_ina228_setup" in main_power_cc
        assert "HPX_POWER_MEASUREMENT_SOURCE=ina228" in main_power_cc
        assert "ina228" not in main_cc
        # Internal mode: no GPIO sync handshake is armed.
        assert "kPowerSyncEnabled = false" in main_power_cc

    def test_ina228_block_builds_monitor_under_a_non_ina228_driver(
        self, tmp_path: Path, fake_dist: Path
    ):
        """driver: joulescope + an ina228 block must drive BOTH firmware
        gates — NSX module selection and render-context derivation.

        This is the configuration that broke: the two gates used different
        predicates, so the manifest pulled nsx-sensors while the render
        produced no monitor code at all. Runs looked configured and measured
        nothing. Neither the driver: ina228 case nor the no-block case
        exercises the decoupled path, so it needs its own end-to-end test.
        """
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {
                    "enabled": True,
                    "driver": "joulescope",
                    "mode": "external",
                    "ina228": {"shunt_ohms": 2.0},
                },
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        cmake = (app_dir / "CMakeLists.txt").read_text()
        main_power_cc = (app_dir / "src" / "main_power.cc").read_text(encoding="utf-8")
        # Gate 1 — module selection.
        assert "nsx-i2c" in nsx_yml
        assert "nsx-sensors" in nsx_yml
        assert "nsx::sensors" in cmake
        # Gate 2 — render context. Both must fire, or the run silently
        # measures nothing while appearing configured.
        assert "hpx_ina228_setup" in main_power_cc
        assert "HPX_POWER_MEASUREMENT_SOURCE=ina228" in main_power_cc
        # Bystander: the Joulescope owns the measurement, so a missing chip
        # must not terminate the run.
        assert 'hpx_power_terminal_fail("ina228_init"' not in main_power_cc
        assert "g_hpx_ina228_bystander_fail_phase" in main_power_cc
        # External mode still arms the GPIO handshake for the instrument.
        assert "kPowerSyncEnabled = true" in main_power_cc

    def test_joulescope_power_run_does_not_pull_sensor_modules(
        self, tmp_path: Path, fake_dist: Path
    ):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        cmake = (app_dir / "CMakeLists.txt").read_text()
        main_power_cc = (app_dir / "src" / "main_power.cc").read_text(encoding="utf-8")
        assert "nsx-sensors" not in nsx_yml
        assert "nsx::sensors" not in cmake
        assert "ina228" not in main_power_cc

    def test_power_binary_generated_when_power_enabled(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_power_cc = (app_dir / "src" / "main_power.cc").read_text(encoding="utf-8")
        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert "hpx_profiler_power" in cmake
        assert "add_executable(hpx_profiler_power EXCLUDE_FROM_ALL" in cmake
        assert "nsx_finalize_app(hpx_profiler_power)" in cmake
        assert "src/main_power.cc" in cmake
        assert cmake.count("    nsx::segger_rtt") == 2
        # RTT diagnostics are configured only after the measured gate closes.
        assert main_power_cc.index("hpx_sync_window_end();") < main_power_cc.rindex(
            "hpx_power_terminal_report("
        )
        assert "NSX_DEBUG_NONE" in main_power_cc
        assert "nsx_uart_printf_enable();" not in main_power_cc
        assert "nsx_itm_printf_enable();" not in main_power_cc

    def _ap4_power_ctx(self, tmp_path: Path, fake_dist: Path) -> PipelineContext:
        """Apollo4 Blue Plus + dedicated power binary.

        AP4 is the board that makes this a real test rather than a tautology:
        ``clean_window_timer`` is ``dwt`` and ``power_window_timer`` is
        ``stimer``, so the two binaries generated from the SAME render context
        MUST resolve to different window clocks. Every other end-to-end power
        test in this file uses apollo510, where both resolve to ``stimer`` and
        a bug that leaks the transport binary's window resolution into the
        power binary is invisible.
        """
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo4p_evb"},
                "power": {"enabled": True, "firmware": "dedicated"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        return PipelineContext(config=config, work_dir=work_dir)

    @staticmethod
    def _measured_window(source: str) -> str:
        """The measured window's span, comments stripped.

        Adapted from ``_clock_dependent_region`` in
        tests/contracts/test_firmware_render_snapshots.py, and for the same two
        reasons:

        * ``//`` comments are dropped first, because the templates *talk* about
          DWT->CYCCNT at length right next to the code that must not read it --
          a naive substring check over the raw render asserts nothing.
        * the span is anchored on the ``hpx_sync_window_begin();`` /
          ``hpx_sync_window_end();`` CALL sites, not on the bare names: both
          appear earlier as no-op ``static inline`` definitions, and slicing on
          those yields an empty (or inverted) region that silently passes.
        """
        import re

        code = "\n".join(re.sub(r"//.*$", "", line) for line in source.splitlines())
        begin = code.index("hpx_sync_window_begin();")
        return code[begin : code.index("hpx_sync_window_end();", begin)]

    def _assert_window_is_stimer_bracketed(self, source: str, label: str) -> None:
        """The measured window reads no DWT and is bracketed by STIMER."""
        import re

        window = self._measured_window(source)
        assert "DWT->CYCCNT" not in window, (
            f"{label}: the measured window is timed by DWT->CYCCNT. DWT lives "
            "in the CoreSight debug power domain, which this binary powers "
            "down (AP4 broad_peripheral_shutdown) and which no attached probe "
            "holds up once it free-runs -- issues #106/#107."
        )
        code = "\n".join(re.sub(r"//.*$", "", line) for line in source.splitlines())
        t0 = code.index("uint32_t clean_stimer_t0 = hpx_stimer_ticks();")
        begin = code.index("hpx_sync_window_begin();")
        end = code.index("hpx_sync_window_end();", begin)
        assert t0 < begin, f"{label}: STIMER t0 is not read before the window opens"
        read_back = code.index("hpx_stimer_ticks() - clean_stimer_t0", end)
        assert read_back > end, f"{label}: the STIMER bracket never closes"

    def test_ap4_power_binary_window_is_not_timed_by_dwt(self, tmp_path: Path, fake_dist: Path):
        """End-to-end guard for the DWT-vs-STIMER window-timing bug class,
        through generate_app.

        ``power_only`` decides whether ``power_window_timer`` or
        ``clean_window_timer`` wins (``resolve_window_timer``), so the power
        binary must be rendered from a context built for ``power_only=True``,
        NOT from the transport binary's resolved variables with ``power_only``
        spliced on top -- that splice yields a DWT-timed power window on AP4.

        Asserts the two binaries from ONE generate_app call resolved
        DIFFERENTLY (power on STIMER, transport on DWT).  Only an AP4 target
        exposes this; the other end-to-end power tests target apollo510, where
        both resolve to stimer.
        """
        ctx = self._ap4_power_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_power_cc = (app_dir / "src" / "main_power.cc").read_text(encoding="utf-8")
        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")

        self._assert_window_is_stimer_bracketed(main_power_cc, "main_power.cc")

        # The other half of the property: the transport binary from the SAME
        # run keeps the family's DWT window. Without this, a change that put
        # every AP4 render on STIMER would satisfy the assertion above while
        # having lost the per-binary resolution entirely.
        transport_window = self._measured_window(main_cc)
        assert "DWT->CYCCNT" in transport_window, (
            "main.cc: the transport binary no longer times its window with "
            "DWT on a family whose clean_window_timer is 'dwt' -- the two "
            "binaries are no longer resolving independently"
        )
        assert "clean_stimer_t0" not in transport_window

    def test_ap4_render_power_source_window_is_not_timed_by_dwt(
        self, tmp_path: Path, fake_dist: Path
    ):
        """Same invariant for the counted-N re-render path.

        ``render_power_source()`` rewrites main_power.cc with a host-selected
        fixed iteration count after the transport pass has run, so it builds
        its own render context -- a second, independent place the power window
        clock can be resolved wrongly. Rendered for real here (no mocks): a
        mocked render cannot show which clock ended up in the file.
        """
        ctx = self._ap4_power_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        ctx.firmware_dir = generate_app(ctx)

        destination = render_power_source(ctx, inference_count=17)
        rendered = destination.read_text()

        assert "const int clean_iters_n = 17;" in rendered
        self._assert_window_is_stimer_bracketed(rendered, "render_power_source")

    def test_power_binary_not_generated_when_power_disabled(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert not (app_dir / "src" / "main_power.cc").exists()
        assert "hpx_profiler_power" not in cmake

    def test_power_binary_not_generated_when_firmware_shared(self, tmp_path: Path, fake_dist: Path):
        """power.firmware=shared skips the dedicated-binary render/build."""
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True, "firmware": "shared"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert not (app_dir / "src" / "main_power.cc").exists()
        assert "hpx_profiler_power" not in cmake

    def test_rtt_generation_flushes_cache_after_buffer_config(
        self, tmp_path: Path, fake_dist: Path
    ):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert "#define HPX_CACHE_FLUSH() ((void)nsx_cache_flush())" in main_cc
        assert "#define HPX_CACHE_PUBLISH_WRITES() ((void)nsx_cache_publish_writes())" in main_cc
        assert (
            "#define HPX_CACHE_INVALIDATE_OBSERVED() ((void)nsx_cache_invalidate_observed_data())"
            in main_cc
        )
        assert "#define HPX_CLEAN_DCACHE() HPX_CACHE_PUBLISH_WRITES()" in main_cc
        assert "#define HPX_INVAL_DCACHE() HPX_CACHE_INVALIDATE_OBSERVED()" in main_cc
        assert '#include "am_hal_cachectrl.h"' not in main_cc
        assert 'SEGGER_RTT_ConfigUpBuffer(0, "HPX", NULL, 0,' in main_cc
        assert (
            "HPX_CLEAN_DCACHE();"
            in main_cc.split('SEGGER_RTT_ConfigUpBuffer(0, "HPX", NULL, 0,', 1)[1]
        )
        assert "static void hpx_rtt_write_lossless(const char *buf, unsigned len)" in main_cc
        assert "SEGGER_RTT_Write(0, buf, len);\n    HPX_CLEAN_DCACHE();" in main_cc
        assert (
            "SEGGER_RTT_Write(0, line_buf, (unsigned)n);\n            HPX_CLEAN_DCACHE();"
            in main_cc
        )
        assert "NSX_SEGGER_RTT_BUFFER_SIZE_UP 32768" in cmake

    def test_apollo4_rtt_generation_avoids_ap5_dcache_calls(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        object.__setattr__(ctx.config.target, "board", "apollo4p_evb")
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        assert "#define HPX_CACHE_FLUSH() ((void)nsx_cache_flush())" in main_cc
        assert "#define HPX_CACHE_PUBLISH_WRITES() ((void)nsx_cache_publish_writes())" in main_cc
        assert "#if NSX_CACHE_HAS_INVALIDATE_OBSERVED" in main_cc
        assert "#define HPX_CLEAN_DCACHE() HPX_CACHE_PUBLISH_WRITES()" in main_cc
        assert "#define HPX_INVAL_DCACHE() HPX_CACHE_INVALIDATE_OBSERVED()" in main_cc

    def test_atfe_rtt_generation_uses_smaller_buffer(self, tmp_path: Path, fake_dist: Path):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        object.__setattr__(ctx.config.target, "toolchain", "atfe")
        object.__setattr__(ctx.config.target, "transport", "rtt")
        app_dir = generate_app(ctx)

        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert "NSX_SEGGER_RTT_BUFFER_SIZE_UP 12288" in cmake

    def test_gpio_sync_not_enabled_for_internal(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True, "mode": "internal"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        nsx_yml = yaml.safe_load((app_dir / "nsx.yml").read_text())
        cmake = (app_dir / "CMakeLists.txt").read_text()
        module_names = {module["name"] for module in nsx_yml["modules"]}
        assert "kPowerSyncEnabled = false" in main_cc
        assert "nsx_gpio_init" not in main_cc
        assert "nsx-gpio" not in module_names
        assert "nsx-interrupt" not in module_names
        assert "nsx::gpio" not in cmake

    def test_weights_psram_override_skips_model_header_and_links_psram_module(
        self, tmp_path: Path, fake_dist: Path
    ):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {
                    "path": str(model),
                    "weights_location": "psram",
                },
                "engine": {
                    "type": "helia-rt",
                    "config": {
                        "dist_path": str(fake_dist),
                    },
                },
                "target": {"board": "apollo510_evb"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        PlanMemoryStage().run(ctx)
        app_dir = generate_app(ctx)

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        cmake = (app_dir / "CMakeLists.txt").read_text()
        assert (app_dir / "src" / "model_data.h").exists() is False
        assert "nsx_psram.h" in main_cc
        assert "nsx::psram" in cmake


class TestBuildApp:
    def test_build_prepares_locked_dependencies_before_compile(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        binary = build_dir / "hpx_profiler.bin"
        binary.write_bytes(b"bin")
        object.__setattr__(ctx, "firmware_dir", app_dir)
        prepared = _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        lock_calls: list[dict] = []
        sync_calls: list[dict] = []

        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.lock",
            lambda *args, **kwargs: lock_calls.append(kwargs),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.sync",
            lambda *args, **kwargs: sync_calls.append(kwargs),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.configure", lambda *args, **kwargs: None
        )
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.build", lambda *args, **kwargs: None)

        out_build_dir, out_binary = build_app(ctx)

        assert prepared == [app_dir]
        assert lock_calls == []
        assert sync_calls == []
        assert out_build_dir == build_dir
        assert out_binary == binary

    def test_build_failure_invalidates_frozen_sync_stamp(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        stamp = app_dir / "hpx-frozen-sync.json"
        stamp.write_text(json.dumps({"lock_sha256": "0" * 64}), encoding="utf-8")

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.lock", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.sync", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.configure", lambda *a, **kw: None)

        def failing_build(*_args, **_kwargs) -> None:
            raise BuildError("ninja failed")

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.build", failing_build)

        with pytest.raises(BuildError):
            build_app(ctx)

        assert not stamp.exists()  # next run must fully re-verify the workspace

    @pytest.mark.parametrize(
        ("output", "error_type", "region", "advice"),
        [
            (
                "ld.lld: error: section '.text' will not fit in region 'MCU_MRAM': overflowed by 434308 bytes",
                ImageTooLargeError,
                "MCU_MRAM",
                "PSRAM",
            ),
            (
                "ld: region `MCU_MRAM' overflowed by 8 bytes\nld: region `MCU_TCM' overflowed by 16 bytes",
                BuildError,
                "MCU_TCM",
                "arena",
            ),
            (
                "ld: region `MCU_TCM' overflowed by 16 bytes\nld: region `MCU_MRAM' overflowed by 8 bytes",
                BuildError,
                "MCU_TCM",
                "arena",
            ),
        ],
    )
    def test_linker_region_overflow_is_reported_as_a_placement_error(
        self, tmp_path: Path, fake_dist: Path, monkeypatch, output, error_type, region, advice
    ):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        (app_dir / "build" / "apollo510_evb").mkdir(parents=True, exist_ok=True)
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)
        for step in ("lock", "sync", "configure"):
            monkeypatch.setattr(f"helia_profiler.firmware.nsx_cli.{step}", lambda *a, **kw: None)

        stamp = app_dir / "hpx-frozen-sync.json"
        stamp.write_text(json.dumps({"lock_sha256": "0" * 64}), encoding="utf-8")
        original = BuildError("nsx build failed", returncode=1, details=output)

        def overflowing_build(*_args, **_kwargs) -> None:
            raise original

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.build", overflowing_build)
        with pytest.raises(error_type, match=f"does not fit in {region}") as exc:
            build_app(ctx)
        assert type(exc.value) is error_type
        assert exc.value.__cause__ is original
        assert exc.value.details == output and exc.value.returncode == 1
        assert advice in (exc.value.hint or "")
        assert not stamp.exists()

    @pytest.mark.parametrize(
        ("output", "advice", "error_type", "overflow"),
        [
            ("ld: region `MCU_MRAM' overflowed by 8 bytes", "PSRAM", ImageTooLargeError, 8),
            ("ld: region `ROMEM' overflowed by 8 bytes", "smaller model", ImageTooLargeError, 8),
            ("ld: region `MCU_TCM' overflowed by 8 bytes", "arena", BuildError, 8),
            (
                "ld.lld: error: section '.bss' will not fit in region 'MCU_TCM': "
                "overflowed by 8 bytes",
                "arena",
                BuildError,
                8,
            ),
            (
                "Error: L6220E: Load region LR_1 size (1600904 bytes) exceeds limit "
                "(1589248 bytes). Region contains 0 bytes of padding and 0 bytes of "
                "veneers (total 0 bytes of linker generated content).",
                "PSRAM",
                ImageTooLargeError,
                11_656,
            ),
            (
                "Error: L6220E: Execution region MCU_MRAM size (1600904 bytes) exceeds "
                "limit (1589248 bytes).",
                "PSRAM",
                ImageTooLargeError,
                11_656,
            ),
            (
                "Error: L6220E: Execution region MCU_TCM size (245760 bytes) exceeds "
                "limit (241664 bytes).",
                "arena",
                BuildError,
                4_096,
            ),
        ],
    )
    def test_region_overflow_advice_follows_the_region(
        self, output: str, advice: str, error_type: type[BuildError], overflow: int
    ):
        from helia_profiler.firmware.build import region_overflow_error

        error = region_overflow_error(BuildError("nsx build failed", returncode=1, details=output))
        assert error is not None and advice in (error.hint or "")
        assert type(error) is error_type
        assert error.returncode == 1
        assert "ROMEM" not in output or "MRAM" not in (error.hint or "")
        assert f"overflowed by {overflow:,} bytes" in str(error)

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("split_fields", [False, True])
    @pytest.mark.parametrize(
        ("flash", "ram", "region", "overflow"),
        [
            (
                "ld: region `MCU_MRAM' overflowed by 8 bytes",
                "ld: region `MCU_TCM' overflowed by 16 bytes",
                "MCU_TCM",
                16,
            ),
            (
                "ld.lld: error: section '.text' will not fit in region 'FLASH': overflowed by 8 bytes",
                "ld.lld: error: section '.bss' will not fit in region 'SRAM': overflowed by 24 bytes",
                "SRAM",
                24,
            ),
            (
                "L6220E: Load region LR_1 size (100 bytes) exceeds limit (80 bytes)",
                "L6220E: Execution region MCU_TCM size (120 bytes) exceeds limit (80 bytes)",
                "MCU_TCM",
                40,
            ),
            (
                "ld: region `ROMEM' overflowed by 8 bytes",
                "L6220E: Execution region WORK size (120 bytes) exceeds limit (80 bytes)",
                "WORK",
                40,
            ),
            (
                "L6220E: Load region LR_1 size (100 bytes) exceeds limit (80 bytes)",
                "ld: region `DTCM' overflowed by 16 bytes",
                "DTCM",
                16,
            ),
        ],
    )
    def test_mixed_overflows_prioritize_ram(
        self, reverse, split_fields, flash, ram, region, overflow
    ):
        from helia_profiler.firmware.build import region_overflow_error

        first, second = (ram, flash) if reverse else (flash, ram)
        details = first if split_fields else first + "\n" + second
        original = BuildError(
            second if split_fields else "nsx build failed", returncode=7, details=details
        )
        error = region_overflow_error(original)
        assert type(error) is BuildError
        assert f"{region}: overflowed by {overflow:,} bytes" in str(error)
        assert "arena" in (error.hint or "")
        assert error.returncode == 7 and error.details == details

    @pytest.mark.parametrize("reverse", [False, True])
    def test_multiple_flash_overflows_remain_skippable(self, reverse):
        from helia_profiler.firmware.build import region_overflow_error

        lines = [
            "ld: region `FLASH' overflowed by 8 bytes",
            "L6220E: Load region LR_1 size (100 bytes) exceeds limit (80 bytes)",
        ]
        error = region_overflow_error(
            BuildError("build failed", details="\n".join(reversed(lines) if reverse else lines))
        )
        assert type(error) is ImageTooLargeError

    @pytest.mark.parametrize(
        "output",
        [
            "compiler error: unknown symbol",
            "region 'FLASH' overflowed",
            "region 'FLASH' overflowed by 0 bytes",
            "L6220E: Load region LR_1 size (80 bytes) exceeds limit (100 bytes)",
        ],
    )
    def test_unrecognized_or_nonpositive_overflow_does_not_skip(self, output):
        from helia_profiler.firmware.build import region_overflow_error

        assert region_overflow_error(BuildError("build failed", details=output)) is None

    def test_missing_binary_invalidates_frozen_sync_stamp(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        """A build that 'succeeds' without producing the expected artifact is
        still a build-stage failure — the stamp must not keep suppressing the
        frozen re-verification/repair on the next run."""
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        # Build dir exists but no hpx_profiler artifact is ever produced.
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        stamp = app_dir / "hpx-frozen-sync.json"
        stamp.write_text(json.dumps({"lock_sha256": "0" * 64}), encoding="utf-8")

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.lock", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.sync", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.configure", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.build", lambda *a, **kw: None)

        with pytest.raises(BuildError, match="binary not found"):
            build_app(ctx)

        assert not stamp.exists()

    def test_configure_failure_invalidates_frozen_sync_stamp(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        """A failed configure must also drop the stamp — otherwise a stamped
        skip keeps suppressing the frozen re-verification/repair that could
        fix the workspace, repeating the same failure every run."""
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        # No build.ninja in the build dir, so build_app takes the configure path.
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        stamp = app_dir / "hpx-frozen-sync.json"
        stamp.write_text(json.dumps({"lock_sha256": "0" * 64}), encoding="utf-8")

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.lock", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.sync", lambda *a, **kw: None)

        def failing_configure(*_args, **_kwargs) -> None:
            raise BuildError("cmake configure failed")

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.configure", failing_configure)
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.build",
            lambda *a, **kw: pytest.fail("build must not run after configure fails"),
        )

        with pytest.raises(BuildError):
            build_app(ctx)

        assert not stamp.exists()

    def test_power_enabled_defers_power_target_until_after_profile(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        binary = build_dir / "hpx_profiler.bin"
        binary.write_bytes(b"bin")
        stale_power_binary = build_dir / "hpx_profiler_power.bin"
        stale_power_binary.write_bytes(b"stale")
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        build_calls: list[dict] = []

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.lock", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.sync", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.configure", lambda *a, **kw: None)
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.build",
            lambda *a, **kw: build_calls.append(kw),
        )

        out_build_dir, out_binary = build_app(ctx)

        assert len(build_calls) == 1
        assert build_calls[0].get("target") is None
        assert out_build_dir == build_dir
        assert out_binary == binary
        assert ctx.power_firmware is None
        assert stale_power_binary.read_bytes() == b"stale"

    def test_power_disabled_does_not_build_power_target(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        binary = build_dir / "hpx_profiler.bin"
        binary.write_bytes(b"bin")
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        build_calls: list[dict] = []

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.lock", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.sync", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.configure", lambda *a, **kw: None)
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.build",
            lambda *a, **kw: build_calls.append(kw),
        )

        build_app(ctx)

        assert len(build_calls) == 1
        assert ctx.power_firmware is None

    def test_power_firmware_shared_does_not_build_power_target(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        """power.firmware=shared skips the second hpx_profiler_power build."""
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "power": {"enabled": True, "firmware": "shared"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        binary = build_dir / "hpx_profiler.bin"
        binary.write_bytes(b"bin")
        object.__setattr__(ctx, "firmware_dir", app_dir)
        _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        build_calls: list[dict] = []

        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.lock", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.sync", lambda *a, **kw: None)
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.configure", lambda *a, **kw: None)
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.build",
            lambda *a, **kw: build_calls.append(kw),
        )

        build_app(ctx)

        assert len(build_calls) == 1
        assert ctx.power_firmware is None


class TestBuildAppFrozen:
    def test_offline_build_still_verifies_dependencies_and_configures_frozen(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        """First frozen build for a board/toolchain (no build.ninja yet):

        still needs one verify-only sync + a real configure, since nothing
        has been materialised here before. See
        test_frozen_with_existing_build_skips_lock_sync_and_configure for
        the fast "offline incremental rebuild" path.
        """
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        binary = build_dir / "hpx_profiler.bin"
        binary.write_bytes(b"bin")
        object.__setattr__(ctx, "firmware_dir", app_dir)
        object.__setattr__(ctx.config, "build", replace(ctx.config.build, offline=True))
        prepared = _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        lock_calls: list[tuple] = []
        sync_calls: list[dict] = []
        configure_calls: list[dict] = []

        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.lock",
            lambda *args, **kwargs: lock_calls.append((args, kwargs)),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.sync",
            lambda *args, **kwargs: sync_calls.append(kwargs),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.configure",
            lambda *args, **kwargs: configure_calls.append(kwargs),
        )
        monkeypatch.setattr("helia_profiler.firmware.nsx_cli.build", lambda *args, **kwargs: None)

        out_build_dir, out_binary = build_app(ctx)

        assert lock_calls == []
        assert sync_calls == []
        assert prepared == [app_dir]
        assert len(configure_calls) == 1
        assert configure_calls[0]["frozen"] is True
        assert out_build_dir == build_dir
        assert out_binary == binary

    def test_existing_build_refreshes_configuration_after_dependency_verification(
        self, tmp_path: Path, fake_dist: Path, monkeypatch
    ):
        ctx = _make_ctx(tmp_path, fake_dist)
        ResolvePlatformStage().run(ctx)
        app_dir = tmp_path / "app"
        build_dir = app_dir / "build" / "apollo510_evb"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "build.ninja").write_text("# pre-existing configured build\n")
        binary = build_dir / "hpx_profiler.bin"
        binary.write_bytes(b"bin")
        object.__setattr__(ctx, "firmware_dir", app_dir)
        object.__setattr__(ctx.config, "build", replace(ctx.config.build, offline=True))
        prepared = _stub_locked_dependencies(ctx, app_dir, monkeypatch)

        lock_calls: list[tuple] = []
        sync_calls: list[dict] = []
        configure_calls: list[dict] = []
        build_calls: list[dict] = []

        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.lock",
            lambda *args, **kwargs: lock_calls.append((args, kwargs)),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.sync",
            lambda *args, **kwargs: sync_calls.append(kwargs),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.configure",
            lambda *args, **kwargs: configure_calls.append(kwargs),
        )
        monkeypatch.setattr(
            "helia_profiler.firmware.nsx_cli.build",
            lambda *args, **kwargs: build_calls.append(kwargs),
        )

        out_build_dir, out_binary = build_app(ctx)

        assert lock_calls == []
        assert sync_calls == []
        assert prepared == [app_dir]
        assert len(configure_calls) == 1
        assert configure_calls[0]["frozen"] is True
        assert len(build_calls) == 1
        assert out_build_dir == build_dir
        assert out_binary == binary


class TestKwsModel:
    """Tests using the real KWS reference model."""

    def test_kws_model_to_header(self, kws_model: Path):
        header = _model_to_header(kws_model)
        assert "model_data[]" in header
        assert "model_data_len = 53936" in header
        assert "kws_ref_model.tflite" in header

    def test_kws_firmware_generation(self, tmp_path: Path, kws_model: Path, fake_dist: Path):
        config = load_config(
            None,
            {
                "model": {"path": str(kws_model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        assert (app_dir / "src" / "model_data.h").exists()
        model_h = (app_dir / "src" / "model_data.h").read_text()
        assert "model_data_len = 53936" in model_h

        main_cc = (app_dir / "src" / "main.cc").read_text(encoding="utf-8")
        assert "MicroMutableOpResolver" in main_cc
        assert "get_resolver" in main_cc


class TestNsxModuleOverrides:
    """Tests for the build.nsx_modules override mechanism."""

    def _make_ctx_with_overrides(
        self,
        tmp_path: Path,
        fake_dist: Path,
        build_overrides: dict,
    ) -> PipelineContext:
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb"},
                "work_dir": str(tmp_path / "work"),
                "build": build_overrides,
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        return PipelineContext(config=config, work_dir=work_dir)

    def test_cmsis_nn_commit_override_reaches_nsx_manifest(self, tmp_path: Path):
        commit = "edc4edbd81af2f3baa9354ea1e30cca50dfcfd99"
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {
                    "type": "helia-rt",
                    "config": {"cmsis_nn_ref": commit},
                },
                "target": {"board": "apollo510_evb"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)

        manifest = yaml.safe_load((generate_app(ctx) / "nsx.yml").read_text())

        cmsis_nn = next(
            module for module in manifest["modules"] if module["name"] == "nsx-cmsis-nn"
        )
        assert cmsis_nn == {
            "name": "nsx-cmsis-nn",
            "project": "ns-cmsis-nn",
            "revision": commit,
        }
        parsed = AppConfig.from_mapping(manifest)
        parsed_cmsis_nn = next(module for module in parsed.modules if module.name == "nsx-cmsis-nn")
        assert parsed_cmsis_nn.revision == commit
        assert manifest["module_registry"]["projects"]["ns-cmsis-nn"]["revision"] == commit
        assert manifest["module_registry"]["modules"]["nsx-cmsis-nn"]["revision"] == commit

    def test_channel_override_in_nsx_yml(self, tmp_path: Path, fake_dist: Path):
        ctx = self._make_ctx_with_overrides(tmp_path, fake_dist, {"channel": "dev"})
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "channel: dev" in nsx_yml

    def test_default_channel_uses_board_channel(self, tmp_path: Path, fake_dist: Path):
        ctx = self._make_ctx_with_overrides(tmp_path, fake_dist, {})
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "channel: stable" in nsx_yml

    def test_default_build_uses_compatibility_baseline_refs(self, tmp_path: Path, fake_dist: Path):
        ctx = self._make_ctx_with_overrides(tmp_path, fake_dist, {})
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        manifest = yaml.safe_load((app_dir / "nsx.yml").read_text())
        projects = manifest["module_registry"]["projects"]
        assert projects["nsx-ambiq-sdk"]["revision"] == "5ee90bf384cf757216bfab688bd6b887017f1f52"
        assert projects["neuralspotx"]["revision"] == "62ca121a73b906f6ca8a82d4146b3c69d9587c5d"

    def test_atomiq110_pins_nsx_core_and_npu_module_entries(self, tmp_path: Path, fake_dist: Path):
        """The sdk baseline pin must reach the module_registry *module* entries.

        NSX resolves a module-level registry revision ahead of the project
        override, and the packaged registry holds nsx-core at a revision
        whose nsx_mem.h has no AM_PART_ATOMIQ110 branch — an unpinned
        nsx-core would silently no-op SRAM placement on this board.
        """
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "atomiq110_fpga_turbo"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        manifest = yaml.safe_load((app_dir / "nsx.yml").read_text())
        registry = manifest["module_registry"]
        sdk_ref = "5ee90bf384cf757216bfab688bd6b887017f1f52"
        assert registry["projects"]["nsx-ambiq-sdk"]["revision"] == sdk_ref
        assert registry["modules"]["nsx-core"]["revision"] == sdk_ref
        assert registry["modules"]["nsx-npu"]["revision"] == sdk_ref

    def test_preview_board_defaults_to_preview_channel(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo4p_evb"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "channel: preview" in nsx_yml

    def test_usb_cdc_adds_provider_usb_module(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb", "transport": "usb_cdc"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "- name: nsx-ambiq-usb-r5" in nsx_yml
        assert "- name: nsx-usb" in nsx_yml

        manifest = yaml.safe_load(nsx_yml)
        registry = manifest["module_registry"]
        assert registry["modules"]["nsx-ambiq-usb-r5"]["project"] == "nsx-ambiq-sdk"
        assert registry["modules"]["nsx-usb"]["project"] == "nsx-ambiq-sdk"

    def test_usb_cdc_adds_suffixless_provider_usb_module(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510b_evb", "transport": "usb_cdc"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "- name: nsx-ambiq-usb" in nsx_yml
        assert "- name: nsx-usb" in nsx_yml

        manifest = yaml.safe_load(nsx_yml)
        registry = manifest["module_registry"]
        assert registry["modules"]["nsx-ambiq-usb"]["project"] == "nsx-ambiq-sdk"
        assert registry["modules"]["nsx-usb"]["project"] == "nsx-ambiq-sdk"

    def test_psram_modules_resolve_through_profile_overrides(self, tmp_path: Path, fake_dist: Path):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {
                    "path": str(model),
                    "arena_location": "sram",
                    "weights_location": "psram",
                },
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb", "transport": "rtt"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        manifest = yaml.safe_load((app_dir / "nsx.yml").read_text())
        registry = manifest["module_registry"]
        assert registry["modules"]["nsx-interrupt"]["project"] == "nsx-ambiq-sdk"
        assert registry["modules"]["nsx-psram"]["project"] == "nsx-ambiq-sdk"
        assert (
            registry["modules"]["nsx-psram"]["revision"]
            == registry["projects"]["nsx-ambiq-sdk"]["revision"]
        )

    def test_power_sync_modules_resolve_through_profile_overrides(
        self, tmp_path: Path, fake_dist: Path
    ):
        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "helia-rt", "config": {"dist_path": str(fake_dist)}},
                "target": {"board": "apollo510_evb", "transport": "rtt"},
                "power": {"enabled": True, "mode": "external"},
                "work_dir": str(tmp_path / "work"),
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        manifest = yaml.safe_load((app_dir / "nsx.yml").read_text())
        registry = manifest["module_registry"]
        assert registry["modules"]["nsx-gpio"]["project"] == "nsx-ambiq-sdk"
        assert registry["modules"]["nsx-interrupt"]["project"] == "nsx-ambiq-sdk"

    def test_ref_override_in_nsx_yml(self, tmp_path: Path, fake_dist: Path):
        ctx = self._make_ctx_with_overrides(
            tmp_path,
            fake_dist,
            {"nsx_modules": {"nsx-core": {"ref": "feat/new-soc"}}},
        )
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "revision: feat/new-soc" in nsx_yml
        assert "project: nsx-ambiq-sdk" in nsx_yml
        # A ref override targets the whole owning project, so every module
        # vendored by nsx-ambiq-sdk receives it.
        sdk_module_count = sum(
            1 for spec in _resolve_module_specs("apollo510_evb") if spec.project == "nsx-ambiq-sdk"
        )
        manifest = yaml.safe_load(nsx_yml)
        direct_overrides = [
            module for module in manifest["modules"] if module.get("revision") == "feat/new-soc"
        ]
        assert len(direct_overrides) == sdk_module_count
        assert (
            manifest["module_registry"]["projects"]["neuralspotx"]["revision"]
            == "62ca121a73b906f6ca8a82d4146b3c69d9587c5d"
        )

    def test_ref_override_aligns_module_registry_revisions(self, tmp_path: Path, fake_dist: Path):
        # Regression: a project ref override must also re-point the per-module
        # `module_registry.modules.<name>.revision` entries. The starter profile
        # pins those independently; NSX's lock resolution honours the
        # module-level revision over the project revision, so stale values can
        # drag the whole SDK monorepo to the wrong commit.
        ctx = self._make_ctx_with_overrides(
            tmp_path,
            fake_dist,
            {"nsx_modules": {"nsx-core": {"ref": "feat/new-soc"}}},
        )
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        registry = yaml.safe_load((app_dir / "nsx.yml").read_text())["module_registry"]
        assert registry["projects"]["nsx-ambiq-sdk"]["revision"] == "feat/new-soc"
        sdk_modules = {
            name
            for name, entry in registry["modules"].items()
            if entry.get("project") == "nsx-ambiq-sdk"
        }
        assert sdk_modules, "expected nsx-ambiq-sdk modules in the registry"
        for name in sdk_modules:
            assert registry["modules"][name]["revision"] == "feat/new-soc", name

    def test_module_registry_emitted_in_nsx_yml(self, tmp_path: Path, fake_dist: Path):
        # The generated manifest must carry the profile's module_registry so the
        # app's effective registry agrees with the per-module project pins and a
        # real `nsx lock` passes alignment validation.
        ctx = self._make_ctx_with_overrides(tmp_path, fake_dist, {})
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        nsx_yml = yaml.safe_load((app_dir / "nsx.yml").read_text())
        registry = nsx_yml["module_registry"]
        assert (
            registry["projects"]["nsx-ambiq-sdk"]["revision"]
            == "5ee90bf384cf757216bfab688bd6b887017f1f52"
        )
        assert (
            registry["projects"]["neuralspotx"]["revision"]
            == "62ca121a73b906f6ca8a82d4146b3c69d9587c5d"
        )
        # WORKAROUND neuralspotx#218: NSX honours a module's own revision
        # over its project's, so standalone baseline-pinned projects need a
        # module-level revision too, not just a project one.
        assert registry["modules"]["nsx-pmu-armv8m"]["revision"] == (
            "5725c065a0c3603132f1064ee2684d1fa8587c88"
        )

    def test_path_override_installs_local_module(self, tmp_path: Path, fake_dist: Path):
        local_module = tmp_path / "my-nsx-core"
        local_module.mkdir()
        (local_module / "nsx-module.yaml").write_text(
            "schema_version: 1\nmodule:\n  name: nsx-core\n"
        )
        (local_module / "CMakeLists.txt").write_text("# custom nsx-core cmake\n")

        ctx = self._make_ctx_with_overrides(
            tmp_path,
            fake_dist,
            {"nsx_modules": {"nsx-core": {"path": str(local_module)}}},
        )
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)
        app_dir = generate_app(ctx)

        installed = app_dir / "modules" / "nsx-core"
        assert installed.is_dir()
        assert (installed / "nsx-module.yaml").is_file()
        assert (installed / "CMakeLists.txt").read_text() == "# custom nsx-core cmake\n"

        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "vendored: true" in nsx_yml

    def test_path_override_missing_yaml_raises(self, tmp_path: Path, fake_dist: Path):
        from helia_profiler.errors import FirmwareError

        bad_dir = tmp_path / "bad-module"
        bad_dir.mkdir()

        ctx = self._make_ctx_with_overrides(
            tmp_path,
            fake_dist,
            {"nsx_modules": {"nsx-core": {"path": str(bad_dir)}}},
        )
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)

        with pytest.raises(FirmwareError, match="nsx-module.yaml"):
            generate_app(ctx)

    def test_unmatched_override_logs_warning(
        self,
        tmp_path: Path,
        fake_dist: Path,
        caplog,
    ):
        import logging

        ctx = self._make_ctx_with_overrides(
            tmp_path,
            fake_dist,
            {"nsx_modules": {"nsx-nonexistent-module": {"ref": "main"}}},
        )
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)

        with caplog.at_level(logging.WARNING):
            generate_app(ctx)

        assert any("nsx-nonexistent-module" in rec.message for rec in caplog.records)

    def test_engine_module_override_logs_engine_config_hint(
        self,
        tmp_path: Path,
        fake_dist: Path,
        caplog,
    ):
        """An override targeting an engine-provided module (e.g. nsx-helia-rt)
        is not a `build.nsx_modules` concern — it must not be silently applied
        and the warning must point the user at `engine.config` instead."""
        import logging

        ctx = self._make_ctx_with_overrides(
            tmp_path,
            fake_dist,
            {"nsx_modules": {"nsx-helia-rt": {"ref": "some-other-ref"}}},
        )
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)

        with caplog.at_level(logging.WARNING):
            app_dir = generate_app(ctx)

        assert any(
            "nsx-helia-rt" in rec.message
            and "engine.config" in rec.message
            # engine.config.source is a real heliaRT override channel
            # (adapter.py's `source_cfg`), distinct from dist_path /
            # source_path / cmsis_nn_path — the hint must mention it too
            # (as its own token, not just as part of "source_path").
            and "/ source /" in rec.message
            for rec in caplog.records
        )
        # The override must not have been applied.
        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "some-other-ref" not in nsx_yml

    def test_litert_extra_module_override_logs_generic_warning(
        self,
        tmp_path: Path,
        fake_dist: Path,
        caplog,
    ):
        """TFLM's extra modules (nsx-tflite-micro, arm-cmsis-nn) are added to
        the build automatically but have no engine.config equivalent — an
        override targeting one must get the generic "unrecognized name"
        warning, not the "use engine.config instead" hint (which only
        applies to engine-owned modules like nsx-helia-rt/nsx-cmsis-nn)."""
        import logging

        model = tmp_path / "model.tflite"
        model.write_bytes(b"\x1c\x00\x00\x00TFL3" + b"\x00" * 100)
        config = load_config(
            None,
            {
                "model": {"path": str(model)},
                "engine": {"type": "litert"},
                "target": {"board": "apollo510_evb"},
                "work_dir": str(tmp_path / "work"),
                "build": {"nsx_modules": {"nsx-tflite-micro": {"ref": "some-other-ref"}}},
            },
        )
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = PipelineContext(config=config, work_dir=work_dir)
        ResolvePlatformStage().run(ctx)
        PrepareEngineStage().run(ctx)

        with caplog.at_level(logging.WARNING):
            app_dir = generate_app(ctx)

        matching = [rec.message for rec in caplog.records if "nsx-tflite-micro" in rec.message]
        assert matching
        assert all("engine.config" not in message for message in matching)
        assert any("did not match any module" in message for message in matching)
        # The override must not have been applied.
        nsx_yml = (app_dir / "nsx.yml").read_text()
        assert "some-other-ref" not in nsx_yml


def test_project_override_order_is_hash_seed_independent():
    """#174: the fallback loop's insertion order reaches yaml.safe_dump
    (sort_keys=False) and becomes nsx.yml's module_registry block order —
    bare set iteration made the rendered BYTES vary with PYTHONHASHSEED
    across processes. (The workspace manifest hash was never affected —
    nsx's hash_manifest canonicalises with sort_keys=True; the #175
    corrected the original claim.) Run the resolver in subprocesses under
    different seeds and require identical ordering."""
    import json
    import subprocess
    import sys

    script = r"""
import json
from helia_profiler.deps.compatibility import load_compatibility_baseline
from helia_profiler.firmware.project import NsxModuleSpec, _resolve_project_overrides

baseline = load_compatibility_baseline()
projects = [q.name for q in baseline.projects][:6]
specs = [
    NsxModuleSpec(name=f"mod-{name}", project=name) for name in projects
]
overrides = _resolve_project_overrides(specs, {}, baseline)
print(json.dumps(list(overrides)))
"""
    orders = []
    for seed in ("0", "1", "2"):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
            check=True,
        )
        orders.append(proc.stdout.strip())
    assert orders[0] == orders[1] == orders[2], orders
    # Vacuity guard (#175): an empty resolver result would pass
    # the equality trivially while asserting nothing.
    assert len(json.loads(orders[0])) >= 2


class TestResolveProjectOverrides:
    """The baseline default ref applies uniformly; only explicit user
    overrides outrank it (the starter-profile branch exception is gone)."""

    @staticmethod
    def _specs():
        from helia_profiler.firmware.project import NsxModuleSpec

        return [NsxModuleSpec("nsx-npu", "nsx-ambiq-sdk")]

    @staticmethod
    def _baseline():
        from helia_profiler.deps.compatibility import load_compatibility_baseline

        return load_compatibility_baseline()

    def test_baseline_ref_applied(self):
        from helia_profiler.firmware.project import _resolve_project_overrides

        baseline = self._baseline()
        overrides = _resolve_project_overrides(self._specs(), {}, baseline)
        assert overrides["nsx-ambiq-sdk"] == baseline.project("nsx-ambiq-sdk").ref

    def test_user_override_outranks_baseline(self):
        from types import SimpleNamespace

        from helia_profiler.firmware.project import _resolve_project_overrides

        user = {"nsx-npu": SimpleNamespace(path=None, ref="my-branch", version=None)}
        overrides = _resolve_project_overrides(self._specs(), user, self._baseline())
        assert overrides["nsx-ambiq-sdk"] == "my-branch"


def test_executorch_power_binary_has_no_main_template():
    from helia_profiler.engines import EngineType
    from helia_profiler.firmware import _main_template

    assert _main_template(EngineType.EXECUTORCH) == "main_executorch.cc.j2"
    with pytest.raises(FirmwareError, match="ExecuTorch"):
        _main_template(EngineType.EXECUTORCH, power_only=True)


@pytest.mark.parametrize(
    ("user_memory_config", "expected"),
    [(False, Placement.TCM), (True, Placement.SRAM)],
    ids=["profiler-override", "user-placement-kept"],
)
def test_resolved_aot_arena_regions_follow_user_memory_config_flag(
    tmp_path, user_memory_config, expected
):
    config = load_config(None, {"model": {"path": "m.tflite"}, "engine": {"type": "helia-aot"}})
    ctx = PipelineContext(config=config, work_dir=tmp_path)
    ctx.engine_adapter = HeliaAOTAdapter()
    ctx.engine_artifacts = HeliaAotArtifacts(
        engine_header="hpx_model.h",
        aot_prefix="hpx",
        aot_module_name="hpx_model",
        aot_cmake_target="nsx::hpx_model",
        helia_aot_version="0.0.0",
        aot_user_memory_config=user_memory_config,
        aot_arena_regions=[
            ArenaRegion(0, "scratch", 64, 16, ArenaRole.SCRATCH, "sram", Placement.SRAM)
        ],
    )
    ctx.arena_region = Placement.TCM

    (region,) = _resolved_aot_arena_regions(ctx)
    assert region.placement is expected


@pytest.mark.parametrize("companion", [False, True])
@pytest.mark.parametrize("transfer", [None, "nsx::hpx_model_nsx_transfer"])
def test_aot_transfer_target_links_after_the_module_in_both_binaries(tmp_path, transfer, companion):
    from helia_profiler.firmware.project import ProjectRenderContext, render_project_files
    from helia_profiler.platform import get_board

    artifacts = HeliaAotArtifacts(
        engine_header="hpx_model.h",
        aot_prefix="hpx",
        aot_module_name="hpx_model",
        aot_cmake_target="nsx::hpx_model",
        aot_transfer_cmake_target=transfer,
        helia_aot_version="0.0.0",
    )
    memory = SimpleNamespace(arena_region=Placement.TCM, weights_region=Placement.MRAM)
    render_context = SimpleNamespace(
        memory=memory,
        pmu=SimpleNamespace(has_armv8m_pmu=True),
        sync=SimpleNamespace(power_sync_enabled=False),
        power_binary_needs_gpio=False,
        power_monitor=SimpleNamespace(power_monitor=None),
        engine=SimpleNamespace(companion_provider=companion),
    )
    config = load_config(None, {"model": {"path": "m.tflite"}, "engine": {"type": "helia-aot"}})
    render_project_files(
        ProjectRenderContext(
            app_dir=tmp_path,
            board=get_board("apollo510_evb"),
            config=config,
            artifacts=artifacts,
            modules=[],
            module_registry_yaml="",
            render_context=render_context,  # ty: ignore[invalid-argument-type]
            arena_regions=[],
            compiler_launcher="",
            channel="stable",
            rtt_buffer_size_up=4096,
            power_binary_enabled=True,
        )
    )
    cmake = (tmp_path / "CMakeLists.txt").read_text()
    assert cmake.count("    nsx::hpx_model\n") == 2
    # A separate probe provider, from a plan or a probe schedule, is compiled into the app.
    assert ("probe_provider/src/costprobe_nsx_transfer.c" in cmake) is companion
    if transfer is None:
        assert "nsx::hpx_model_nsx_transfer" not in cmake
    else:
        linked = re.findall(r"    nsx::hpx_model\n\s*    (\S+)\n", cmake)
        assert linked == [transfer, transfer]


@pytest.mark.parametrize("transport", ["rtt", "uart", "swo", "usb_cdc"])
def test_rtt_module_is_selected_only_for_rtt(tmp_path, fake_dist, transport):
    ctx = _make_ctx(tmp_path, fake_dist)
    ctx.config = replace(ctx.config, target=replace(ctx.config.target, transport=transport))
    ResolvePlatformStage().run(ctx)
    PrepareEngineStage().run(ctx)
    app = generate_app(ctx)
    manifest = yaml.safe_load((app / "nsx.yml").read_text())
    registry = manifest["module_registry"]
    names = {module["name"] for module in manifest["modules"]}
    cmake = (app / "CMakeLists.txt").read_text()
    assert ("nsx-segger-rtt" in names) == (transport == "rtt")
    assert ("nsx-segger-rtt" in registry["projects"]) == (transport == "rtt")
    assert ("nsx::segger_rtt" in cmake) == (transport == "rtt")
    assert not (app / "src" / "rtt").exists()
    if transport == "rtt":
        pin = ctx.config.compatibility_baseline.project("nsx-segger-rtt")
        assert registry["projects"]["nsx-segger-rtt"] == {
            "name": "nsx-segger-rtt",
            "url": pin.url,
            "path": "modules/nsx-segger-rtt",
            "revision": pin.ref,
        }
        assert registry["modules"]["nsx-segger-rtt"] == {
            "project": "nsx-segger-rtt",
            "metadata": "modules/nsx-segger-rtt/nsx-module.yaml",
            "revision": pin.ref,
        }
        assert ctx.config.compatibility_baseline.module("nsx-segger-rtt").ref == pin.ref
        parsed = AppConfig.from_mapping(manifest)
        parsed_rtt = next(m for m in parsed.modules if m.name == "nsx-segger-rtt")
        assert parsed_rtt.revision == pin.ref
        effective_registry = parsed.registry_overrides.merge_into({"projects": {}, "modules": {}})
        assert registry_entry_for_module(effective_registry, "nsx-segger-rtt").revision == pin.ref
        assert cmake.index("set(NSX_SEGGER_RTT_BUFFER_SIZE_UP") < cmake.index("nsx_bootstrap_app(")
        assert '32768 CACHE STRING "RTT up buffer bytes" FORCE)' in cmake
        assert '16 CACHE STRING "RTT down buffer bytes" FORCE)' in cmake


@pytest.mark.parametrize("value", ["feature/rtt", "v0.1.3"])
def test_rtt_ref_override_reaches_nsx_registry(tmp_path, fake_dist, value):
    from helia_profiler.config import NsxModuleOverride

    ctx = _make_ctx(tmp_path, fake_dist)
    ctx.config = replace(
        ctx.config,
        build=replace(
            ctx.config.build, nsx_modules={"nsx-segger-rtt": NsxModuleOverride(ref=value)}
        ),
    )
    ResolvePlatformStage().run(ctx)
    PrepareEngineStage().run(ctx)
    app = generate_app(ctx)
    manifest = yaml.safe_load((app / "nsx.yml").read_text())
    module = next(m for m in manifest["modules"] if m["name"] == "nsx-segger-rtt")
    assert module["revision"] == value
    parsed = AppConfig.from_mapping(manifest)
    parsed_rtt = next(module for module in parsed.modules if module.name == "nsx-segger-rtt")
    assert parsed_rtt.revision == value
    assert ctx.config.compatibility is not None
    assert ctx.config.compatibility.qualification.value == "development-overrides"
    registry = manifest["module_registry"]
    assert registry["projects"]["nsx-segger-rtt"]["url"].endswith("/nsx-segger-rtt.git")
    effective_registry = parsed.registry_overrides.merge_into({"projects": {}, "modules": {}})
    assert registry_entry_for_module(effective_registry, "nsx-segger-rtt").revision == value
    assert registry["projects"]["nsx-segger-rtt"]["revision"] == value


@pytest.mark.parametrize("exists", [False, True])
def test_rtt_raw_or_missing_module_override_fails(tmp_path, fake_dist, exists):
    from helia_profiler.config import NsxModuleOverride

    root = tmp_path / "raw-rtt"
    if exists:
        root.mkdir()
        (root / "SEGGER_RTT.c").write_text("/* raw tree is not an NSX module */")
    ctx = _make_ctx(tmp_path, fake_dist)
    ctx.config = replace(
        ctx.config,
        build=replace(
            ctx.config.build,
            nsx_modules={
                "nsx-segger-rtt": NsxModuleOverride(path=root),
            },
        ),
    )
    ResolvePlatformStage().run(ctx)
    PrepareEngineStage().run(ctx)
    error = FirmwareError if exists else DependencyError
    message = "nsx-module.yaml" if exists else "does not exist"
    with pytest.raises(error, match=message):
        generate_app(ctx)


@pytest.mark.parametrize("transport", ["rtt", "uart"])
def test_rtt_version_override_is_rejected_during_config_resolution(tmp_path, transport):
    from helia_profiler.errors import ConfigError

    with pytest.raises(
        ConfigError, match="NsxModuleOverride.version is no longer supported"
    ) as error:
        load_config(
            None,
            {
                "model": {"path": str(tmp_path / "model.tflite")},
                "target": {"transport": transport},
                "build": {"nsx_modules": {"nsx-segger-rtt": {"version": "0.1.3"}}},
            },
        )
    assert "Use ref" in str(error.value)
    assert "actual Git tag or commit SHA" in str(error.value)


def test_rtt_local_override_reaches_nsx_parser(tmp_path, fake_dist):
    from helia_profiler.config import NsxModuleOverride

    module_root = tmp_path / "rtt-module"
    module_root.mkdir()
    metadata = "module:\n  name: nsx-segger-rtt\n"
    (module_root / "nsx-module.yaml").write_text(metadata)
    ctx = _make_ctx(tmp_path, fake_dist)
    ctx.config = replace(
        ctx.config,
        build=replace(
            ctx.config.build,
            nsx_modules={
                "nsx-segger-rtt": NsxModuleOverride(path=module_root),
            },
        ),
    )
    ResolvePlatformStage().run(ctx)
    PrepareEngineStage().run(ctx)
    app = generate_app(ctx)
    manifest = yaml.safe_load((app / "nsx.yml").read_text())
    parsed = AppConfig.from_mapping(manifest)
    parsed_rtt = next(module for module in parsed.modules if module.name == "nsx-segger-rtt")
    assert parsed_rtt.source.vendored
    assert (app / "modules" / "nsx-segger-rtt" / "nsx-module.yaml").read_text() == metadata


@pytest.mark.host_integration
@pytest.mark.parametrize("selection", ["default", "sha", "tag", "missing"])
def test_module_ref_reaches_nsx_parser_and_resolver(tmp_path, fake_dist, monkeypatch, selection):
    import subprocess

    from neuralspotx.metadata import registry_entry_for_module
    from neuralspotx.models import AppConfig
    from neuralspotx.nsx_lock import _resolution
    from neuralspotx.operations._lock import _effective_registry

    from helia_profiler.deps import nsx as nsx_cli

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init")
    git(
        "-c",
        "user.name=HPX Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "first",
    )
    first = git("rev-parse", "HEAD")
    git("tag", "sdk-release")
    git(
        "-c",
        "user.name=HPX Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "second",
    )
    second = git("rev-parse", "HEAD")
    assert first != second
    refs = {"sha": second, "tag": "sdk-release", "missing": "absent-project-ref"}
    overrides = (
        {} if selection == "default" else {"nsx_modules": {"nsx-core": {"ref": refs[selection]}}}
    )
    ctx = TestNsxModuleOverrides()._make_ctx_with_overrides(tmp_path, fake_dist, overrides)
    ResolvePlatformStage().run(ctx)
    PrepareEngineStage().run(ctx)
    manifest = yaml.safe_load((generate_app(ctx) / "nsx.yml").read_text())
    parsed = AppConfig.from_mapping(manifest)
    registry = _effective_registry(nsx_cli.load_registry(), manifest)
    expected = refs.get(selection, ctx.config.compatibility_baseline.project("nsx-ambiq-sdk").ref)
    for module in parsed.modules:
        if module.project == "nsx-ambiq-sdk":
            assert module.revision == expected
            assert registry["modules"][module.name]["revision"] == expected
            assert "version" not in (module.extra or {})
    assert registry_entry_for_module(registry, "nsx-core").revision == expected
    if selection == "default":
        return

    # NSX forbids file transports; substitute only transport with a local Git fixture.
    def local_remote(url, *patterns):
        assert url == registry["projects"]["nsx-ambiq-sdk"]["url"]
        return subprocess.run(
            ["git", "ls-remote", str(repo), *patterns], check=True, capture_output=True, text=True
        )

    monkeypatch.setattr(_resolution, "git_ls_remote", local_remote)
    monkeypatch.setattr("neuralspotx._resolve_cache.put", lambda *args: None)
    entry = registry_entry_for_module(registry, "nsx-core")
    if selection == "missing":
        with pytest.raises(_resolution.ResolutionError, match="absent-project-ref"):
            _resolution.resolve_ref(
                registry["projects"][entry.project]["url"], entry.revision, bypass_cache=True
            )
    else:
        commit, kind = _resolution.resolve_ref(
            registry["projects"][entry.project]["url"], entry.revision, bypass_cache=True
        )
        assert commit == (first if selection == "tag" else second)
        assert kind == selection
