"""Resolve platform: resolve board/SoC and enrich context."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from ..config.platform import config_platform
from ..errors import ConfigError, PlatformError
from ..pipeline import PipelineContext
from ..platform import PmuTier, get_board, get_soc_for_board, link_family_for_toolchain
from ..platform.catalog import dcache_kib
from ..results import ModelInfo, PlatformInfo
from ..results.serde import sha256_file_with_size

log = logging.getLogger("hpx")


def read_model_info(path: Path) -> ModelInfo:
    digest, size = sha256_file_with_size(path)
    return ModelInfo(name=path.name, size_bytes=size, sha256=digest)


class ResolvePlatformStage:
    def __init__(self, *, model_info: ModelInfo | None = None) -> None:
        self._model_info = model_info

    @property
    def name(self) -> str:
        return "resolve_platform"

    def should_skip(self, ctx: PipelineContext) -> bool:
        return False

    def run(self, ctx: PipelineContext) -> None:
        board_name = ctx.config.target.board
        board = get_board(board_name, registry=ctx.config.platform_registry)
        soc = get_soc_for_board(board_name, registry=ctx.config.platform_registry)
        ctx.run_metadata.platform_provenance = config_platform(ctx.config)
        ctx.board = board
        ctx.soc = soc

        if ctx.config.profiling.dcache == "off" and not soc.capabilities.memory.has_dcache:
            raise ConfigError(
                f"profiling.dcache=off is unsupported on {soc.name}.",
                hint="Data-cache control requires an Apollo5 target with a data cache.",
            )

        emulate_kb = ctx.config.profiling.dcache_emulate_kb
        cache_kb = dcache_kib(ctx.config.platform_registry.selections.get(board_name))
        if emulate_kb is not None and (cache_kb is None or emulate_kb >= cache_kb):
            raise ConfigError(
                f"profiling.dcache_emulate_kb={emulate_kb} needs a smaller size than "
                f"{soc.name}'s recorded data cache ({cache_kb or 'none'} KiB).",
                hint="Emulate a cache smaller than the target's, in whole cache ways.",
            )

        selection = ctx.config.target.clock

        cpu_domain = soc.cpu_clock
        cpu_name = selection.cpu or cpu_domain.default
        cpu_speed = cpu_domain.speed(cpu_name)
        if cpu_speed is None:
            raise ConfigError(
                f"Board '{board_name}' does not support cpu clock '{cpu_name}'.",
                hint=(f"Supported cpu speeds for {soc.name}: {', '.join(cpu_domain.speed_names)}."),
            )
        if cpu_speed.perf_tier is None:
            raise PlatformError(
                f"cpu clock '{cpu_name}' on {soc.name} has no NSX perf tier.",
                hint="This is likely a bug in the platform registry.",
            )

        log.info(
            "Board: %s  SoC: %s (%s, backends=%s)",
            board.name,
            soc.name,
            soc.core.value,
            ", ".join(soc.profiling_backends),
        )
        log.info(
            "Clock: cpu=%s (%d MHz, %s)",
            cpu_speed.name,
            cpu_speed.mhz,
            cpu_speed.perf_tier.value,
        )

        if soc.pmu_tier is PmuTier.DWT_ONLY:
            log.warning(
                "%s has DWT-only profiling (no Armv8-M PMU). "
                "Per-layer PMU breakdowns will be limited to cycle counts.",
                soc.name,
            )

        ctx.run_metadata.platform = PlatformInfo(
            board=board.name,
            soc=soc.name,
            core=soc.core.value,
            pmu_tier=soc.pmu_tier.value,
            has_mve=soc.has_mve,
            profiling_backends=list(soc.profiling_backends),
            profiling_domains=list(soc.profiling_domains),
            cpu_clock_name=cpu_speed.name,
            cpu_clock_mhz=cpu_speed.mhz,
            cpu_perf_tier=cpu_speed.perf_tier.value,
            link_family=str(link_family_for_toolchain(ctx.config.target.toolchain.value)),
        )

        model_path = ctx.config.model.path
        if not model_path.exists():
            raise ConfigError(
                f"Model file not found: {model_path}",
                hint="Check the 'model.path' in your config or positional argument.",
            )

        ctx.run_metadata.model = (
            replace(self._model_info)
            if self._model_info is not None
            else read_model_info(model_path)
        )
        ctx.report_progress(
            f"{board.name} at {cpu_speed.mhz} MHz · {model_path.name}",
            kind="checkpoint",
            min_verbosity=1,
        )
