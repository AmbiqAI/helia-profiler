"""Build a probe-only provider without changing the model calibration's AOT settings."""

import copy
import json
import shutil
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from ..config import ProfileConfig
from ..engines.base import HeliaAotArtifacts
from ..engines.helia_aot.adapter import _report_files
from ..engines.helia_aot.compile import _compiler_target, _run_aot_compiler, effective_aot_args
from ..errors import EngineError, FirmwareError
from .matrix import DESTINATION_ALIGNMENT, Cell, schedule_cells

#: Where the transfer probe's provider comes from: the model's own conversion,
#: the caller's ``--provider-plan``, or a probe schedule hpx writes.
ProviderSchedule = Literal["model", "plan", "probe"]
#: The most pieces the matrix issues at once, which a probe schedule aims to hold.
PROBE_PIECES = 8


def provider_schedule(config: ProfileConfig, artifacts: object) -> ProviderSchedule | None:
    """Which provider a transfer capture binds; ``None`` when it measures no transfer costs."""
    if not config.profiling.transfer_costs:
        return None
    if config.profiling.transfer_provider_plan is not None:
        return "plan"
    if isinstance(artifacts, HeliaAotArtifacts) and artifacts.aot_transfer_cmake_target:
        return "model"
    return "probe"


def emit_provider(config: ProfileConfig, directory: Path, plan: Path) -> dict[str, Any]:
    """Compile *plan* into the separate probe provider and return its converted plan."""
    args = effective_aot_args(config)
    args["optimization"] = {**args.get("optimization", {}), "plan": str(plan.resolve())}
    target = _compiler_target(config, args)
    with TemporaryDirectory(dir=directory) as temporary:
        output = Path(temporary)
        _run_aot_compiler(
            config, output, "probe_provider", "costprobe", target.name, args, target=target
        )
        module = output / "probe_provider"
        if not (module / "src/costprobe_nsx_transfer.c").is_file():
            raise FirmwareError("The transfer probe plan did not emit an asynchronous NSX provider")
        converted = converted_plan(_report_files(output, "costprobe"), "costprobe")
        destination = directory / "probe_provider"
        shutil.copytree(module, destination, dirs_exist_ok=True)
        shutil.copyfile(converted, destination / "costprobe_plan.json")
        return json.loads(converted.read_bytes())


def emit_companion_provider(
    config: ProfileConfig, artifacts: object, directory: Path
) -> tuple[Cell, ...] | None:
    """Emit the probe's separate provider when it binds one, and return the units it times.

    ``None`` keeps the model's own units. A probe schedule hpx wrote is no
    schedule the model runs, so none of its units are timed.
    """
    schedule = provider_schedule(config, artifacts)
    if schedule == "plan":
        assert config.profiling.transfer_provider_plan is not None
        return schedule_cells(
            emit_provider(config, directory, config.profiling.transfer_provider_plan)
        )
    if schedule == "probe":
        assert isinstance(artifacts, HeliaAotArtifacts)
        plan = write_probe_plan(artifacts, directory)
        try:
            emit_provider(config, directory, plan)
        except (EngineError, FirmwareError) as exc:
            reason = exc.args[0] if exc.args else type(exc).__name__
            hint = "Pass --provider-plan with a DMA schedule this configuration admits."
            raise FirmwareError(
                f"heliaAOT refused the probe schedule hpx wrote for this model: {reason}",
                hint=f"{hint} {exc.hint}" if exc.hint else hint,
            ) from exc
        return ()
    return None


def converted_plan(files: Iterable[Path], prefix: str) -> Path:
    for path in files:
        if path.name == f"{prefix}_plan.json":
            return path
    raise FirmwareError(f"The conversion did not emit {prefix}_plan.json for transfer calibration")


def probe_plan(plan: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """The converted *plan* with a probe-only schedule that puts PSRAM pieces in flight.

    Each unit holds the stageable PSRAM constants one operator is the first
    to read, in whole 4 KiB windows of a DTCM pool, and issues at the start
    of the run. The units chosen fill as many of :data:`PROBE_PIECES`
    windows as the operators' constants can. Their sizes do not shape the
    matrix; they only give heliaAOT a schedule to emit the provider for.
    heliaAOT checks the schedule as it checks any plan and derives the rest.
    """
    window = DESTINATION_ALIGNMENT
    stored = {
        entry.get("storage_id") or entry["id"]: (index, entry)
        for index, entry in enumerate(plan.get("tensors", ()))
        if str(entry.get("memory")).upper() == "PSRAM"
    }
    groups: list[tuple[list[str], int]] = []
    claimed: set[str] = set()
    for operator in report.get("operators", ()):
        names = sorted(
            {
                name
                for constant in operator.get("constants", ())
                if constant.get("stageable")
                and (name := constant.get("storage_id") or constant["id"]) in stored
                and name not in claimed
            },
            key=lambda name: stored[name][0],
        )
        if not names:
            continue
        claimed.update(names)
        end = 0
        for name in names:
            entry = stored[name][1]
            end = _round_up(end, entry["alignment"]) + entry["bytes"]
        span = _round_up(end, window) // window
        if span <= PROBE_PIECES:
            groups.append((names, span))
    chosen = [groups[i] for i in _fullest([span for _, span in groups])]
    if not chosen:
        raise FirmwareError(
            "No PSRAM constant of the converted model fits a probe transfer unit",
            hint="Pass --provider-plan with a DMA schedule for this model.",
        )
    units: list[dict[str, Any]] = []
    windows = 0
    for names, span in chosen:
        units.append(
            {
                "id": len(units),
                "tensors": names,
                "pool_offset": windows * window,
                "issue_after": None,
                "engine": "dma",
            }
        )
        windows += span
    probe = copy.deepcopy(plan)
    probe["applies"] = sorted({*probe.get("applies", ()), "schedule.pool", "tensors.requested"})
    for names, _ in chosen:
        for name in names:
            probe["tensors"][stored[name][0]]["requested"] = "stream"
    probe["schedule"] = {
        "source": "plan",
        "pool": {"memory": "DTCM", "bytes": PROBE_PIECES * window, "alignment": window},
        "units": units,
    }
    return probe


def _fullest(spans: list[int]) -> list[int]:
    """Indices of the spans that sum closest to :data:`PROBE_PIECES`, earliest first."""
    reach: dict[int, list[int]] = {0: []}
    for index, span in enumerate(spans):
        for total in sorted(reach, reverse=True):
            if total + span <= PROBE_PIECES and total + span not in reach:
                reach[total + span] = [*reach[total], index]
    return reach[max(reach)]


def _round_up(value: int, step: int) -> int:
    return -(-value // step) * step


def write_probe_plan(artifacts: HeliaAotArtifacts, directory: Path) -> Path:
    """Write :func:`probe_plan` for the model's conversion into *directory*."""
    prefix = artifacts.aot_prefix
    report = next(
        (path for path in artifacts.report_files if path.name == f"{prefix}_report.json"), None
    )
    if report is None:
        raise FirmwareError(f"The conversion did not emit {prefix}_report.json for the probe")
    plan = probe_plan(
        json.loads(converted_plan(artifacts.report_files, prefix).read_bytes()),
        json.loads(report.read_bytes()),
    )
    path = directory / "probe_schedule.json"
    path.write_text(json.dumps(plan, indent=1) + "\n", encoding="utf-8")
    return path
