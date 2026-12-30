"""Declarative validation matrix.

Defines the models, boards, and engines participating in the
``hpx validate`` hardware validation suite, plus the expansion logic
that converts user filters into concrete :class:`CaseSpec` instances.

Designed so adding a board is one entry in ``BOARDS`` and adding a
benchmark is one entry in ``MODELS`` — nothing else needs to change.
"""

from __future__ import annotations

import functools
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from ..config import Toolchain, Transport
from ..deps import nsx as nsx_cli
from ..engines import EngineType
from ..engines.cmsis_nn import has_fp16_kernels
from ..hostenv.toolchains import get_toolchain_spec
from ..modelcost._tflite_reader import (
    TENSOR_TYPE_FLOAT16,
    has_int16_per_channel_fc,
    read_float_compute_types,
    read_tensor_types,
)
from ..placement import placement_capacities
from ..platform import SocFamily, get_soc_for_board
from ..platform.memory_map import link_family_for_toolchain
from ..platform.provenance import platform_snapshot
from ..runtime.records import runtime


class MemoryProfile(StrEnum):
    """Coarse placement profiles exercised by the hardware validation matrix."""

    AUTO = "auto"
    TCM = "tcm"
    SRAM = "sram"
    MRAM = "mram"
    PSRAM = "psram"


class CmsisNNProvider(StrEnum):
    """CMSIS-NN implementation used by a validation case."""

    ARM = "arm"
    NS = "ns"


# Compatibility name retained for callers added with initial ExecuTorch validation.
ExecuTorchBackend = CmsisNNProvider


@dataclass(frozen=True)
class ExecuTorchModelSpec:
    """Runtime contract for one pre-exported ExecuTorch model."""

    fixture_path: str
    planned_arena_size: int
    method_arena_size: int
    temporary_arena_size: int
    input_size: int
    output_size: int
    portable_ops: tuple[str, ...] = ()

    @property
    def runtime_workspace_size(self) -> int:
        """Return all mutable runtime storage required by the PTE."""
        return (
            self.planned_arena_size
            + self.method_arena_size
            + self.temporary_arena_size
            + self.input_size
            + self.output_size
        )


@dataclass(frozen=True, kw_only=True)
class ModelSpec:
    """One canonical benchmark model."""

    id: str  # short stable ID (used on CLI + in reports)
    name: str
    fixture_path: str  # path relative to helia-profiler root
    arena_size: int  # tensor arena in bytes (RT / LiteRT)
    description: str = ""
    comparison_group: str | None = None
    family: str | None = None  # groups precisions of one model
    precision: str | None = None
    source: str | None = None  # where the model came from
    executorch: ExecuTorchModelSpec | None = None
    # (engine, reason) pairs the model skips.
    skips: tuple[tuple[EngineType, str], ...] = ()

    @property
    def decision_group(self) -> str:
        return self.comparison_group or self.id

    def fixture_for(self, engine: EngineType) -> str:
        if engine is EngineType.EXECUTORCH and self.executorch is not None:
            return self.executorch.fixture_path
        return self.fixture_path

    def arena_size_for(self, engine: EngineType) -> int:
        """Return the primary planned-arena size consumed by ``engine``."""
        if engine is EngineType.EXECUTORCH and self.executorch is not None:
            return self.executorch.planned_arena_size
        return self.arena_size


@dataclass(frozen=True)
class BoardSpec:
    """One target board supported by the validation suite."""

    id: str  # CLI-facing ID (e.g. apollo510_evb)
    display_name: str
    jlink_device: str
    has_psram: bool = False
    transports: tuple[Transport, ...] = (Transport.RTT, Transport.SWO, Transport.UART)
    toolchains: tuple[Toolchain, ...] = (
        Toolchain.ARM_NONE_EABI_GCC,
        Toolchain.ARMCLANG,
        Toolchain.ATFE,
    )
    memories: tuple[MemoryProfile, ...] = (
        MemoryProfile.AUTO,
        MemoryProfile.TCM,
        MemoryProfile.SRAM,
        MemoryProfile.MRAM,
    )
    description: str = ""


@dataclass(frozen=True)
class CaseSpec:
    """A single validation case — one run end-to-end."""

    model: ModelSpec
    engine: EngineType
    power: bool  # Joulescope capture enabled
    board: BoardSpec
    toolchain: Toolchain = Toolchain.ARM_NONE_EABI_GCC
    transport: Transport = Transport.RTT
    memory: MemoryProfile = MemoryProfile.AUTO
    cmsis_nn_backend: CmsisNNProvider | None = None
    jlink_serial: str | None = None
    power_serial: str | None = None
    power_gpio_pins: tuple[int, int, int] | None = None
    attempt: int = 1
    repeat_total: int = 1

    @property
    def case_id(self) -> str:
        """Stable slug — used in report tables and output subfolders."""
        suffix = "-power" if self.power else ""
        provider = f"-{self.cmsis_nn_provider.value}"
        base = (
            f"{self.board.id}-{self.model.id}-{self.engine.short_slug}{provider}-"
            f"{self.toolchain.value}-{self.transport.value}-{self.memory.value}{suffix}"
        )
        if self.repeat_total > 1:
            return f"{base}-run{self.attempt:02d}"
        return base

    @property
    def cmsis_nn_provider(self) -> CmsisNNProvider:
        if self.engine is EngineType.EXECUTORCH:
            if self.cmsis_nn_backend is None:
                raise ValueError("ExecuTorch validation case is missing a CMSIS-NN provider")
            return self.cmsis_nn_backend
        if self.engine is EngineType.LITERT:
            return CmsisNNProvider.ARM
        return CmsisNNProvider.NS


def _nsx_toolchain_name(toolchain: Toolchain) -> str:
    """The name NSX uses for *toolchain* in ``nsx.yml`` and module metadata."""
    return get_toolchain_spec(toolchain).nsx_name or Toolchain.ARM_NONE_EABI_GCC.value


@functools.lru_cache(maxsize=None)
def nsx_declared_toolchains(board_id: str) -> tuple[str, frozenset[Toolchain]] | None:
    """Toolchains the packaged NSX board module declares for *board_id*.

    Returns ``(module_name, toolchains)``, or *None* when the module declares
    no contract (unknown board, wildcard, or no packaged metadata).
    """
    declared = nsx_cli.board_module_compatibility(board_id)
    if declared is None:
        return None
    module_name, names = declared
    if "*" in names:
        return None
    return module_name, frozenset(t for t in Toolchain if _nsx_toolchain_name(t) in names)


def _fixture_file(case: CaseSpec) -> Path:
    fixture = Path(case.model.fixture_for(case.engine))
    if fixture.is_absolute():
        return fixture
    # matrix.py lives at src/helia_profiler/validation/ — repo root is
    # three levels up from the package dir.
    return Path(__file__).resolve().parents[3] / fixture


@functools.lru_cache(maxsize=None)
def _reads_float16(path: Path, reader: Callable[[bytes], set[int]]) -> bool:
    """Whether the reader finds FLOAT16; unreadable means no."""
    try:
        return TENSOR_TYPE_FLOAT16 in reader(path.read_bytes())
    except (OSError, struct.error, IndexError):
        return False


@functools.lru_cache(maxsize=None)
def _int16_per_channel_fc(path: Path) -> bool:
    """Whether the model has one; unreadable means no."""
    try:
        return has_int16_per_channel_fc(path.read_bytes())
    except (OSError, struct.error, IndexError):
        return False


def case_validity(case: CaseSpec) -> str | None:
    """Return a skip reason if the case is a known-unsupported combination."""
    for engine, reason in case.model.skips:
        if case.engine is engine:
            return reason
    soc = get_soc_for_board(case.board.id)
    declared = nsx_declared_toolchains(case.board.id)
    if declared is not None and case.toolchain not in declared[1]:
        return (
            f"NSX board module {declared[0]} does not declare the "
            f"{_nsx_toolchain_name(case.toolchain)} toolchain"
        )
    if case.engine is EngineType.EXECUTORCH:
        if case.model.executorch is None:
            return "no ExecuTorch PTE contract is registered for this model"
        if soc.core.value != "cortex-m55":
            return "ExecuTorch validation requires a Cortex-M55 board"
        if case.toolchain is Toolchain.ARMCLANG:
            # gcc and ATfE are validated (nsx-executorch#6); armclang is its
            # own follow-up — Arm libc + scatter loading are unexercised there.
            return "ExecuTorch validation does not yet cover armclang"
    if case.memory is MemoryProfile.PSRAM and case.transport is not Transport.RTT:
        return "psram weights require the rtt transport"
    if case.transport is Transport.USB_CDC and case.transport not in case.board.transports:
        return "usb_cdc not supported on this board"
    if case.engine is EngineType.LITERT and _reads_float16(_fixture_file(case), read_tensor_types):
        record = runtime("litert")
        if record is not None and (reason := record.precisions.get("fp16")):
            return reason
    # CMSIS-NN FC Prepare allows per-channel only for int8.
    if case.engine is EngineType.LITERT and _int16_per_channel_fc(_fixture_file(case)):
        return "LiteRT FC rejects per-channel weights on int16 input"
    if (
        case.engine in (EngineType.HELIA_RT, EngineType.HELIA_AOT)
        and not has_fp16_kernels(soc)
        and _reads_float16(_fixture_file(case), read_float_compute_types)
    ):
        return "fp16 kernels need an MVE (Helium) core"
    # Statically infeasible TCM profile: arena and weights both use DTCM,
    # AND weights into DTCM, which cannot fit when their combined size
    # exceeds it (e.g. KWS's 32 KB arena + ~53 KB weights vs Apollo3's
    # 64 KB DTCM). Weights are approximated by the fixture file size; if the
    # fixture is missing (LFS not pulled) the guard stays silent — the
    # harness already skips missing fixtures with its own reason.
    if case.memory is MemoryProfile.TCM:
        fixture = _fixture_file(case)
        weights = fixture.stat().st_size if fixture.exists() else 0
        workspace = case.model.arena_size_for(case.engine)
        if case.engine is EngineType.EXECUTORCH and case.model.executorch is not None:
            workspace = case.model.executorch.runtime_workspace_size
        needed = workspace + weights
        platform = platform_snapshot(
            case.board.id, link_family=link_family_for_toolchain(case.toolchain.value)
        )
        capacity = placement_capacities(soc, platform.expected_linker).tcm
        if weights and needed > capacity:
            return f"arena+weights (~{needed // 1024} KB) cannot fit {capacity} B application DTCM"
    # Apollo3 EVBs: the power-sync GPIOs (24/25/26, moved off the J-Link VCOM
    # UART pads) sit on the MSPI0 pads that external PSRAM needs, so PSRAM
    # placement and gated power capture are electrically exclusive there.
    if case.power and case.memory is MemoryProfile.PSRAM and soc.family is SocFamily.AP3:
        return "apollo3 power-sync GPIOs share the MSPI0 (PSRAM) pads"
    return None


def _board_spec(board_id: str, display_name: str, description: str = "") -> BoardSpec:
    """Build a validation-board entry from the platform registry."""
    soc = get_soc_for_board(board_id)
    transports = [Transport.RTT, Transport.SWO, Transport.UART]
    if soc.has_usb:
        transports.append(Transport.USB_CDC)
    memories = [MemoryProfile.AUTO, MemoryProfile.TCM, MemoryProfile.SRAM, MemoryProfile.MRAM]
    if soc.memory.psram_kb > 0:
        memories.append(MemoryProfile.PSRAM)
    return BoardSpec(
        id=board_id,
        display_name=display_name,
        jlink_device=soc.jlink_device,
        has_psram=soc.memory.psram_kb > 0,
        transports=tuple(transports),
        memories=tuple(memories),
        description=description,
    )


# Registries below are the single source of truth for what's validated.

ENGINES: tuple[EngineType, ...] = (
    EngineType.HELIA_RT,
    EngineType.HELIA_AOT,
    EngineType.LITERT,
    EngineType.EXECUTORCH,
)


#: Canonical MLPerf Tiny models shipped as LFS fixtures.
MODELS: dict[str, ModelSpec] = {
    "kws": ModelSpec(
        id="kws",
        name="Keyword Spotting (DS-CNN)",
        fixture_path="tests/fixtures/mlperf_tiny/kws/kws_ref_model.tflite",
        # 32 KB covers heliaRT's arena across toolchains with headroom while
        # keeping TCM/SRAM presets viable on small boards (AP3 DTCM is 64 KB).
        arena_size=32768,
        description="MLPerf Tiny keyword spotting — DS-CNN int8",
        executorch=ExecuTorchModelSpec(
            fixture_path=("tests/fixtures/mlperf_tiny/kws/kws_dscnn_random_cortex_m55.pte"),
            planned_arena_size=16000,
            method_arena_size=65536,
            temporary_arena_size=32768,
            input_size=490,
            output_size=12,
            portable_ops=("dim_order_ops::_clone_dim_order.out",),
        ),
    ),
    "vww": ModelSpec(
        id="vww",
        name="Visual Wake Words (MobileNetV1)",
        fixture_path="tests/fixtures/mlperf_tiny/vww/vww_96_int8.tflite",
        arena_size=524288,
        description="MLPerf Tiny visual wake words — MobileNetV1 96x96 int8",
        executorch=ExecuTorchModelSpec(
            fixture_path=("tests/fixtures/mlperf_tiny/vww/vww_mobilenetv1_random_int8.pte"),
            planned_arena_size=73728,
            method_arena_size=65536,
            temporary_arena_size=32768,
            input_size=27648,
            output_size=2,
        ),
    ),
    "ic": ModelSpec(
        id="ic",
        name="Image Classification (ResNet CIFAR-10)",
        fixture_path="tests/fixtures/mlperf_tiny/ic/ic_resnet_int8.tflite",
        arena_size=262144,
        description="MLPerf Tiny image classification — ResNet int8",
        executorch=ExecuTorchModelSpec(
            fixture_path="tests/fixtures/mlperf_tiny/ic/ic_resnet8_random_int8.pte",
            planned_arena_size=49152,
            method_arena_size=65536,
            temporary_arena_size=32768,
            input_size=3072,
            output_size=10,
        ),
    ),
    "ad": ModelSpec(
        id="ad",
        name="Anomaly Detection (DeepAutoEncoder)",
        fixture_path="tests/fixtures/mlperf_tiny/ad/ad01_int8.tflite",
        arena_size=131072,
        description="MLPerf Tiny anomaly detection — DeepAutoEncoder ToyADMX int8",
        executorch=ExecuTorchModelSpec(
            fixture_path=("tests/fixtures/mlperf_tiny/ad/deep_autoencoder_int8_random.pte"),
            planned_arena_size=768,
            method_arena_size=65536,
            temporary_arena_size=32768,
            input_size=640,
            output_size=640,
        ),
    ),
}

_MODEL_ID_RE = re.compile(r"[^a-z0-9]+")
DEFAULT_CUSTOM_ARENA_SIZE = 512 * 1024


def load_model_file(path: Path) -> dict[str, ModelSpec]:
    """Load custom validation models from a YAML registry.

    The document may contain a top-level ``models`` mapping or be the mapping
    itself. Relative model paths are resolved from the YAML file's directory.
    """
    source = path.expanduser().resolve()
    try:
        document = yaml.safe_load(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Model registry not found: {source}") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Cannot read model registry {source}: {exc}") from exc

    raw_models = document.get("models") if isinstance(document, dict) else None
    if raw_models is None and isinstance(document, dict):
        raw_models = document
    if not isinstance(raw_models, dict) or not raw_models:
        raise ValueError(f"Model registry must contain a non-empty 'models' mapping: {source}")

    models: dict[str, ModelSpec] = {}
    for raw_id, raw_spec in raw_models.items():
        model_id = str(raw_id).strip()
        if not model_id or not isinstance(raw_spec, dict):
            raise ValueError(f"Invalid model entry {raw_id!r} in {source}")
        if model_id in MODELS:
            raise ValueError(f"Custom model ID {model_id!r} conflicts with a built-in model")

        raw_path = raw_spec.get("path", raw_spec.get("fixture_path"))
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"Custom model {model_id!r} must define 'path'")
        model_path = Path(raw_path).expanduser()
        if not model_path.is_absolute():
            model_path = source.parent / model_path
        model_path = model_path.resolve()
        if not model_path.is_file():
            raise ValueError(f"Custom model {model_id!r} not found: {model_path}")

        arena_size = _positive_int(
            raw_spec.get("arena_size", DEFAULT_CUSTOM_ARENA_SIZE),
            label=f"arena_size for model {model_id!r}",
        )
        raw_group = raw_spec.get("comparison_group")
        comparison_group = model_id if raw_group is None else str(raw_group).strip()
        if not comparison_group:
            raise ValueError(f"comparison_group for model {model_id!r} cannot be empty")
        models[model_id] = ModelSpec(
            id=model_id,
            name=str(raw_spec.get("name", model_id)),
            fixture_path=str(model_path),
            arena_size=arena_size,
            description=str(raw_spec.get("description", "")),
            comparison_group=comparison_group,
            family=_optional_label(raw_spec, "family", model_id),
            precision=_optional_label(raw_spec, "precision", model_id),
            source=_optional_label(raw_spec, "source", model_id),
            skips=_model_skips(raw_spec.get("skip"), model_id),
        )
    return models


def _model_skips(raw: Any, model_id: str) -> tuple[tuple[EngineType, str], ...]:
    """Validate a model's ``skip`` mapping of engine to reason."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError(f"skip for model {model_id!r} must map engine to reason")
    skips = []
    for engine, reason in raw.items():
        try:
            engine_type = EngineType(str(engine))
        except ValueError:
            raise ValueError(
                f"skip for model {model_id!r} names unknown engine {engine!r}"
            ) from None
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"skip reason for {engine!r} in model {model_id!r} cannot be empty")
        skips.append((engine_type, reason.strip()))
    return tuple(skips)


def _optional_label(raw_spec: dict[str, Any], key: str, model_id: str) -> str | None:
    value = raw_spec.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} for model {model_id!r} must be a non-empty string")
    return value.strip()


def models_from_paths(
    paths: list[Path],
    *,
    arena_size: int = DEFAULT_CUSTOM_ARENA_SIZE,
    comparison_group: str = "custom",
) -> dict[str, ModelSpec]:
    """Create ad hoc validation model specs from command-line paths."""
    arena_size = _positive_int(arena_size, label="custom model arena size")
    group = comparison_group.strip()
    if not group:
        raise ValueError("custom model comparison group cannot be empty")

    models: dict[str, ModelSpec] = {}
    for raw_path in paths:
        model_path = raw_path.expanduser().resolve()
        if not model_path.is_file():
            raise ValueError(f"Custom model not found: {model_path}")
        model_id = _slug_model_id(model_path.stem)
        if model_id in MODELS or model_id in models:
            raise ValueError(
                f"Custom model path {model_path} produces duplicate ID {model_id!r}; "
                "use a YAML model registry to assign explicit IDs"
            )
        models[model_id] = ModelSpec(
            id=model_id,
            name=model_path.stem,
            fixture_path=str(model_path),
            arena_size=arena_size,
            comparison_group=group,
        )
    return models


def _slug_model_id(value: str) -> str:
    slug = _MODEL_ID_RE.sub("-", value.lower()).strip("-")
    if not slug:
        raise ValueError(f"Cannot derive a model ID from {value!r}")
    return slug


def _positive_int(value: Any, *, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive integer, got {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a positive integer, got {value!r}") from exc
    if parsed <= 0:
        raise ValueError(f"{label} must be a positive integer, got {value!r}")
    return parsed


#: Boards supported by the validation harness.
BOARDS: dict[str, BoardSpec] = {
    "apollo3p_evb": _board_spec(
        "apollo3p_evb",
        "Apollo3 Blue Plus EVB",
        description="Ambiq Apollo3 Blue Plus evaluation board (Cortex-M4F)",
    ),
    "apollo4p_blue_kxr_evb": _board_spec(
        "apollo4p_blue_kxr_evb",
        "Apollo4 Blue Plus KXR EVB",
        description="Ambiq Apollo4 Blue Plus KXR evaluation board (Cortex-M4F)",
    ),
    "apollo4l_blue_evb": _board_spec(
        "apollo4l_blue_evb",
        "Apollo4 Blue Lite EVB",
        description="Ambiq Apollo4 Blue Lite evaluation board (Cortex-M4F)",
    ),
    "apollo510_evb": _board_spec(
        "apollo510_evb",
        "Apollo510 EVB",
        description="Ambiq Apollo510 evaluation board (Cortex-M55)",
    ),
    "apollo510b_evb": _board_spec(
        "apollo510b_evb",
        "Apollo510B EVB",
        description="Ambiq Apollo510B evaluation board (Cortex-M55, Bluetooth)",
    ),
    "apollo330mP_evb": _board_spec(
        "apollo330mP_evb",
        "Apollo330mP EVB",
        description="Ambiq Apollo330mP evaluation board (Cortex-M55)",
    ),
    "apollo510dL_evb": _board_spec(
        "apollo510dL_evb",
        "Apollo510 Lite EVB",
        description="Ambiq Apollo510 Lite evaluation board (Cortex-M55)",
    ),
}


def build_matrix(
    models: list[str] | None = None,
    model_registry: dict[str, ModelSpec] | None = None,
    engines: list[str | EngineType] | None = None,
    executorch_backends: list[str | CmsisNNProvider] | None = None,
    power: str = "off",
    boards: list[str] | None = None,
    toolchains: list[str | Toolchain] | None = None,
    transports: list[str | Transport] | None = None,
    memories: list[str | MemoryProfile] | None = None,
    jlink_serials: dict[str, str] | None = None,
    power_boards: list[str] | None = None,
    power_serials: dict[str, str] | None = None,
    power_gpio_pins: dict[str, tuple[int, int, int]] | None = None,
    repeat: int = 1,
) -> list[CaseSpec]:
    """Expand user filters into a concrete list of :class:`CaseSpec`.

    Args:
        models: Model IDs to include (default: all in :data:`MODELS`).
        engines: Engine identifiers to include (string slug or
            :class:`EngineType`; default: all in :data:`ENGINES`).
        executorch_backends: ExecuTorch CMSIS-NN providers to include (``arm``
            and/or ``ns``). Defaults to both. Other engines use their fixed
            validation provider: ARM CMSIS-NN for LiteRT and ns-cmsis-nn for
            heliaRT/heliaAOT.
        power: One of ``"both"``, ``"on"``, ``"off"``.  ``"both"`` runs each
            (model, engine) case twice — with and without Joulescope.
        boards: Board IDs (default: all in :data:`BOARDS`).
        toolchains: Toolchain identifiers to include (default: each board's
            validation toolchains).
        transports: Transport identifiers to include (default: each board's
            supported transports).
        memories: Model placement presets to include (default: each board's
            supported placements).
        jlink_serials: Optional mapping of board ID to J-Link serial number
            for multi-board labs.
        power_boards: Optional board IDs allowed to run powered cases.
            Selected boards not in this list run unpowered even when ``power``
            is ``"on"`` or ``"both"``. When omitted, the power mode applies to
            every selected board.
        power_serials: Optional mapping of board ID to Joulescope serial
            number for powered cases. This permits several instruments to
            remain connected.
        power_gpio_pins: Optional mapping of board ID to ``(gate, state, go)``
            GPIO pins for powered cases on boards without registered
            power-sync wiring.

    Returns:
        Ordered deterministically — by board → model → engine →
        power → attempt.

    Raises:
        ValueError: If any filter value is not a known registry key.
    """
    registry = model_registry or MODELS
    model_ids = models or list(registry.keys())
    board_ids = boards or list(BOARDS.keys())

    if engines is None:
        engine_ids: list[EngineType] = list(ENGINES)
    else:
        engine_ids = []
        unknown: list[str] = []
        for e in engines:
            if isinstance(e, EngineType):
                engine_ids.append(e)
                continue
            try:
                engine_ids.append(EngineType(e))
            except ValueError:
                unknown.append(str(e))
        if unknown:
            raise ValueError(f"Unknown engine(s): {unknown}. Known: {[e.value for e in ENGINES]}")
        out_of_matrix = [e.value for e in engine_ids if e not in ENGINES]
        if out_of_matrix:
            raise ValueError(
                f"Engine(s) not in validation matrix: {out_of_matrix}. "
                f"Known: {[e.value for e in ENGINES]}"
            )

    unknown_m = [m for m in model_ids if m not in registry]
    if unknown_m:
        raise ValueError(f"Unknown model(s): {unknown_m}. Known: {list(registry)}")
    unknown_b = [b for b in board_ids if b not in BOARDS]
    if unknown_b:
        raise ValueError(f"Unknown board(s): {unknown_b}. Known: {list(BOARDS)}")
    unknown_power_boards = [b for b in (power_boards or []) if b not in BOARDS]
    if unknown_power_boards:
        raise ValueError(f"Unknown power board(s): {unknown_power_boards}. Known: {list(BOARDS)}")
    if power not in ("both", "on", "off"):
        raise ValueError(f"power must be 'both'|'on'|'off', got {power!r}")
    if repeat < 1:
        raise ValueError(f"repeat must be >= 1, got {repeat!r}")

    toolchain_filter = _coerce_filter(
        toolchains,
        enum_type=Toolchain,
        known=tuple(Toolchain),
        label="toolchain",
    )
    transport_filter = _coerce_filter(
        transports,
        enum_type=Transport,
        known=tuple(Transport),
        label="transport",
    )
    memory_filter = _coerce_filter(
        memories,
        enum_type=MemoryProfile,
        known=tuple(MemoryProfile),
        label="memory",
    )
    executorch_backend_filter = _coerce_filter(
        executorch_backends,
        enum_type=CmsisNNProvider,
        known=tuple(CmsisNNProvider),
        label="ExecuTorch backend",
    )

    cases: list[CaseSpec] = []
    for board_id in board_ids:
        board = BOARDS[board_id]
        power_allowed = power_boards is None or board_id in power_boards
        if not power_allowed or power == "off":
            power_flags = [False]
        elif power == "both":
            power_flags = [False, True]
        else:
            power_flags = [True]
        board_toolchains = _intersect_or_board_default(toolchain_filter, board.toolchains)
        # The board-default toolchain axis stays inside the NSX board
        # module's declaration. Explicit requests keep their cases so
        # case_validity() records the named skip instead of silently
        # enumerating nothing.
        declared = nsx_declared_toolchains(board_id)
        if toolchain_filter is None and declared is not None:
            board_toolchains = tuple(t for t in board_toolchains if t in declared[1])
        board_transports = _intersect_or_board_default(transport_filter, board.transports)
        board_memories = _intersect_or_board_default(memory_filter, board.memories)
        soc = get_soc_for_board(board_id)
        for model_id in model_ids:
            model = registry[model_id]
            for engine in engine_ids:
                if engine is EngineType.EXECUTORCH and (
                    soc.core.value != "cortex-m55" or model.executorch is None
                ):
                    continue
                providers: tuple[CmsisNNProvider | None, ...] = (None,)
                if engine is EngineType.EXECUTORCH:
                    providers = executorch_backend_filter or tuple(CmsisNNProvider)
                # On the board-default toolchain axis, drop armclang for
                # ExecuTorch so the default matrix contains only runnable
                # cases. When toolchains were requested explicitly, keep the
                # cases and let case_validity() record the armclang skip with
                # its readable reason instead of silently enumerating nothing.
                engine_toolchains = (
                    tuple(
                        toolchain
                        for toolchain in board_toolchains
                        if toolchain is not Toolchain.ARMCLANG
                    )
                    if engine is EngineType.EXECUTORCH and toolchain_filter is None
                    else board_toolchains
                )
                # The dedicated ExecuTorch firmware does not yet implement the
                # GPIO READY/GO/gate protocol required by power capture.
                engine_power_flags = [False] if engine is EngineType.EXECUTORCH else power_flags
                engine_memories = (
                    tuple(memory for memory in board_memories if memory is not MemoryProfile.PSRAM)
                    if engine is EngineType.EXECUTORCH
                    else board_memories
                )
                for provider in providers:
                    for toolchain in engine_toolchains:
                        for transport in board_transports:
                            for memory in engine_memories:
                                for p in engine_power_flags:
                                    for attempt in range(1, repeat + 1):
                                        cases.append(
                                            CaseSpec(
                                                model=model,
                                                engine=engine,
                                                power=p,
                                                board=board,
                                                toolchain=toolchain,
                                                transport=transport,
                                                memory=memory,
                                                cmsis_nn_backend=provider,
                                                jlink_serial=(jlink_serials or {}).get(board_id),
                                                power_serial=(power_serials or {}).get(board_id)
                                                if p
                                                else None,
                                                power_gpio_pins=(power_gpio_pins or {}).get(
                                                    board_id
                                                )
                                                if p
                                                else None,
                                                attempt=attempt,
                                                repeat_total=repeat,
                                            )
                                        )

        if toolchain_filter is not None and not board_toolchains:
            raise ValueError(
                f"No requested toolchains are valid for board {board_id}. "
                f"Known for board: {[t.value for t in board.toolchains]}"
            )
        if transport_filter is not None and not board_transports:
            raise ValueError(
                f"No requested transports are valid for board {board_id}. "
                f"Known for board: {[t.value for t in board.transports]}"
            )
        if memory_filter is not None and not board_memories:
            raise ValueError(
                f"No requested memories are valid for board {board_id}. "
                f"Known for board: {[m.value for m in board.memories]}"
            )
    return cases


def _coerce_filter(raw, *, enum_type, known: tuple, label: str):
    if raw is None:
        return None
    values = []
    unknown = []
    for value in raw:
        if isinstance(value, enum_type):
            if enum_type is Toolchain and value is Toolchain.GCC:
                value = Toolchain.ARM_NONE_EABI_GCC
            values.append(value)
            continue
        try:
            coerced = enum_type(value)
            if enum_type is Toolchain and coerced is Toolchain.GCC:
                coerced = Toolchain.ARM_NONE_EABI_GCC
            values.append(coerced)
        except ValueError:
            unknown.append(str(value))
    if unknown:
        raise ValueError(
            f"Unknown {label}(s): {unknown}. Known: {[value.value for value in known]}"
        )
    return tuple(values)


def _intersect_or_board_default(requested, supported: tuple):
    if requested is None:
        return supported
    return tuple(value for value in requested if value in supported)
