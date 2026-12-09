"""The comparability dimension model (#154).

One registry declaring every comparison dimension: its effect on comparison
output, where its value lives in the run artifacts, whether the manifest may
override the artifact-derived value, its metric group, and its display label.
The former hand-synced copies are now views of this registry, each bound to
it by a contract test:

* the comparability code families in ``results/issues.py`` **derive** their
  dimension tuples from the registry by effect class;
* ``evaluation/comparability.py:read_dimensions()`` reads artifacts by each
  spec's source and path;
* ``report/manifest.py:_comparability()`` keeps its typed-context extraction
  (declaring extractors here would couple ``results/`` to the pipeline) but
  a contract test pins its key set to this registry;
* ``evaluation/compare.py``'s config-diff table pulls label and path from
  the specs for the rows that are dimensions.

Wire freeze: dimension names, emitted code strings (including the doubled
``metric.power_power_*`` prefix — decision recorded on #154: frozen
permanently), and every artifact shape are unchanged. Registry entry order
reproduces the historical emission order of the comparability loops.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping

from .run_summary import PowerSection
from .serde import nested_get

#: Settings added after plans were first frozen, with the value that means
#: absent. At that value a setting is left out of the plan, so a plan frozen
#: before it existed keeps its intent; a run recorded before it existed
#: compares as that value.
ABSENT_AT_DEFAULT: Mapping[tuple[str, ...], object] = MappingProxyType(
    {
        ("target", "platform_overlay"): None,
        ("profiling", "input_fill"): "zero",
        ("profiling", "transfer_timeout_probe"): False,
        ("profiling", "stream_evidence"): False,
    }
)


class ComparisonDimension(StrEnum):
    """Comparison dimensions (the vocabulary behind comparability codes).

    Re-exported by ``results/issues.py``. Also covers the two dimensions that participate in comparability
    without appearing inside code strings: ``MODEL_SHA256`` (identity) and
    ``POWER_INTEGRITY`` (metric gate).
    """

    # Identity — a mismatch blocks the whole comparison.
    MODEL_SHA256 = "model_sha256"

    # Power dimensions — a mismatch blocks power metrics.
    POWER_SCOPE = "power_scope"
    POWER_MODE = "power_mode"
    POWER_FIRMWARE = "power_firmware"
    POWER_MONITOR = "power_monitor"
    POWER_LOCKSTEP = "power_lockstep"
    POWER_CLEAN_WINDOW_PROBE = "power_clean_window_probe"
    POWER_CLEAN_WORKLOAD = "power_clean_workload"
    POWER_FIRMWARE_FINGERPRINT = "power_firmware_fingerprint"

    # Metric gate — a non-valid value on either side blocks power metrics.
    POWER_INTEGRITY = "power_integrity"

    # Memory dimensions — a mismatch blocks the per-region memory metrics.
    LINK_FAMILY = "link_family"

    # Informative dimensions — a difference is reported, never blocking.
    HPX_VERSION = "hpx_version"
    ENGINE = "engine"
    BOARD = "board"
    SOC = "soc"
    CPU_CLOCK = "cpu_clock"
    TOOLCHAIN = "toolchain"
    COMPILER_VERSION = "compiler_version"
    SYSTEM_CLOCK_HZ = "system_clock_hz"
    RUN_SUMMARY_SCHEMA_VERSION = "run_summary_schema_version"
    RUN_METADATA_SCHEMA_VERSION = "run_metadata_schema_version"
    TRANSPORT = "transport"
    ARENA_LOCATION = "arena_location"
    WEIGHTS_LOCATION = "weights_location"
    ENGINE_VERSION = "engine_version"
    ARCHITECTURE_FLAGS = "architecture_flags"
    ENGINE_BACKEND = "engine_backend"
    WEIGHTS_MEMORY = "weights_memory"
    WEIGHTS_CACHE = "weights_cache"
    EXTERNAL_MEMORY_CLOCK = "external_memory_clock"
    APPLICATION_LOAD = "application_load"
    STREAM_EVIDENCE = "stream_evidence"


class DimensionEffect(StrEnum):
    """What a dimension does to comparison output."""

    IDENTITY_BLOCKING = "identity_blocking"
    POWER_METRIC_BLOCKING = "power_metric_blocking"
    #: The second metric group (#206). A separate effect class rather than a
    #: reuse of POWER_METRIC_BLOCKING: each class feeds one code family whose
    #: metric group must be uniform (``uniform_metric_group`` raises
    #: otherwise), and the wire prefix names the group.
    MEMORY_METRIC_BLOCKING = "memory_metric_blocking"
    METRIC_GATE = "metric_gate"
    INFORMATIVE = "informative"


class ArtifactSource(StrEnum):
    """Where the reader finds a dimension's value in the run artifacts."""

    #: A path into ``run_metadata.json``.
    RUN_METADATA = "run_metadata"
    #: A path into ``summary.json``'s root.
    SUMMARY = "summary"
    #: A path into ``summary.json``'s ``power`` block (read only when the
    #: block exists).
    SUMMARY_POWER = "summary_power"
    #: No artifact fallback — the value reaches the reader only through the
    #: manifest's comparability record.
    MANIFEST_ONLY = "manifest_only"


@dataclass(frozen=True)
class DimensionSpec:
    """Declaration of one comparison dimension.

    ``manifest_authoritative=False`` preserves observed summary values over
    manifest config intent, including power lockstep and clean workload.
    The manifest writer excludes these dimensions and the reader never
    overrides them; contract tests enforce both rules.

    ``derive`` computes the value from the source dict when a plain path
    cannot express it (``power_monitor``'s manifest-less fallback).
    """

    dimension: ComparisonDimension
    effect: DimensionEffect
    source: ArtifactSource
    path: tuple[str, ...] = ()
    manifest_authoritative: bool = True
    metric_group: str | None = None
    label: str | None = None
    derive: Callable[[dict[str, Any]], Any] | None = None
    #: Optional human sentence for a mismatch issue, replacing the generic
    #: "…because <dimension> differs." — used where the raw values (two
    #: 64-hex digests) tell the user nothing actionable.
    mismatch_hint: str | None = None
    #: Dimensions that must MATCH (present and equal on both sides) before
    #: this one is consulted at all. Declared here so the scoping is registry
    #: data, not comparator special-casing. Used by the firmware fingerprint:
    #: cross-platform renders trivially differ, and board/SoC differences are
    #: documented as visible-not-blocking — a fingerprint mismatch only means
    #: something when the platform and firmware mode agree.
    #: If a scope dimension is absent on either side (a legacy artifact), the
    #: platform match cannot be established and the dimension is skipped —
    #: the same conservative non-blocking rule as an absent value itself.
    scoped_to: tuple[ComparisonDimension, ...] = ()


def derive_architecture_flags(metadata: dict[str, Any]) -> str | None:
    """Summarize configured ISA options, preferring the profile build inventory.

    Public because the manifest writer calls it on the same serialized list
    it publishes: a value computed two ways is a value that can disagree
    with itself (#115). Derived rather than a plain path because the record
    is a list keyed by role, and a comparison wants one string.
    """
    images = metadata.get("build_images")
    if not isinstance(images, list):
        return None
    by_role = {
        image.get("role"): image
        for image in images
        if isinstance(image, dict) and isinstance(image.get("architecture_flags"), dict)
    }
    # The profile image is what produced the cycle counts being compared;
    # a power-only run has no other candidate.
    image = by_role.get("profile") or next(iter(by_role.values()), None)
    if image is None:
        return None
    flags = image["architecture_flags"]
    return " ".join(sorted(flags)) if flags else None


def derive_stream_evidence(metadata: dict[str, Any]) -> bool:
    """``profiling.stream_evidence``, with an absent setting read as off.

    Artifacts made before the setting existed ran warm, so a cold capture
    compared against one must still raise the difference. Public because the
    manifest writer records the same value.
    """
    setting = ("profiling", "stream_evidence")
    value = nested_get(metadata, "config", *setting)
    return (ABSENT_AT_DEFAULT[setting] if value is None else value) is True


def _derive_power_monitor(power: dict[str, Any]) -> str:
    # Manifest-less fallback: a published on-device payload means monitor
    # firmware was live. The manifest's config-derived value (merged after)
    # is authoritative when present.
    return "ina228" if power.get("on_device_summary") else "none"


#: Entry order reproduces the historical emission order of the comparability
#: loops (base dict order, then the power-family loop order), which reaches
#: the compare artifacts.
_DIMENSION_SPECS: tuple[DimensionSpec, ...] = (
    DimensionSpec(
        ComparisonDimension.MODEL_SHA256,
        DimensionEffect.IDENTITY_BLOCKING,
        ArtifactSource.RUN_METADATA,
        ("model", "sha256"),
        label="Model SHA256",
    ),
    DimensionSpec(
        ComparisonDimension.HPX_VERSION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("hpx_version",),
        label="hpx version",
    ),
    DimensionSpec(
        ComparisonDimension.ENGINE,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "engine", "type"),
        label="Engine",
    ),
    DimensionSpec(
        ComparisonDimension.BOARD,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "target", "board"),
        label="Board",
    ),
    DimensionSpec(
        ComparisonDimension.SOC,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("platform", "soc"),
        label="SoC",
    ),
    DimensionSpec(
        ComparisonDimension.CPU_CLOCK,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("platform", "cpu_clock_name"),
        label="CPU clock",
    ),
    DimensionSpec(
        ComparisonDimension.TOOLCHAIN,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "target", "toolchain"),
        label="Toolchain",
    ),
    DimensionSpec(
        ComparisonDimension.COMPILER_VERSION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("toolchain", "compiler_version"),
        label="Compiler version",
    ),
    DimensionSpec(
        ComparisonDimension.SYSTEM_CLOCK_HZ,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("firmware", "system_clock_hz"),
        label="System clock",
    ),
    DimensionSpec(
        ComparisonDimension.RUN_SUMMARY_SCHEMA_VERSION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.SUMMARY,
        ("schema_version",),
        label="Summary schema",
    ),
    DimensionSpec(
        ComparisonDimension.RUN_METADATA_SCHEMA_VERSION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("schema_version",),
        label="Metadata schema",
    ),
    DimensionSpec(
        ComparisonDimension.TRANSPORT,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "target", "transport"),
        label="Transport",
    ),
    DimensionSpec(
        ComparisonDimension.ARENA_LOCATION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "model", "arena_location"),
        label="Arena location",
    ),
    DimensionSpec(
        ComparisonDimension.WEIGHTS_LOCATION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "model", "weights_location"),
        label="Weights location",
    ),
    # Registered LAST in the informative block (#193): entry order is
    # historical emission order, so a new member appends rather than
    # shifting existing dimensions' positions. Reads the resolved engine
    # identity (run_metadata.engine, written by prepare_engine from
    # artifacts.resolved_version) -- a sibling of the config snapshot, not
    # an echo of it. Usually measured (heliaRT source parse, heliaAOT
    # installed wheel); heliaRT falls back to the pinned constant when the
    # dist's version cannot be parsed, so an undetectable dist records the
    # pin, not proof. A runtime promotion (heliaRT 1.16 -> 1.17, #191) is
    # invisible in config but real in the artifact, which is exactly the
    # A/B this dimension exists to surface. Absent for litert/executorch
    # (no resolved version today) and for artifacts predating it -- the
    # comparator's None-skip rule applies, zero migration.
    DimensionSpec(
        ComparisonDimension.ENGINE_VERSION,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("engine", "version"),
        label="Engine version",
    ),
    # Appended after ENGINE_VERSION for the same reason it was registered
    # last (#193). Informative, not blocking: an MVE-vs-+nomve A/B is a
    # comparison someone deliberately ran, so refusing it would break the
    # study this dimension exists to make legible. Absent on artifacts
    # predating #291 -- the comparator's None-skip rule applies.
    DimensionSpec(
        ComparisonDimension.ARCHITECTURE_FLAGS,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        derive=derive_architecture_flags,
        label="Architecture flags",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_SCOPE,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.SUMMARY_POWER,
        ("measurement_scope",),
        metric_group="power",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_MODE,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.MANIFEST_ONLY,
        metric_group="power",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_FIRMWARE,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.SUMMARY_POWER,
        ("power_firmware",),
        metric_group="power",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_MONITOR,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.SUMMARY_POWER,
        metric_group="power",
        derive=_derive_power_monitor,
    ),
    DimensionSpec(
        ComparisonDimension.POWER_LOCKSTEP,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.SUMMARY_POWER,
        ("sync", "lockstep"),
        manifest_authoritative=False,
        metric_group="power",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_CLEAN_WINDOW_PROBE,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.MANIFEST_ONLY,
        metric_group="power",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_CLEAN_WORKLOAD,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.SUMMARY_POWER,
        ("clean_workload",),
        derive=lambda power: PowerSection.from_dict(power).clean_workload,
        metric_group="power",
        manifest_authoritative=False,
        mismatch_hint="Power metrics omitted because clean workload differs or is unknown; input restoration may be included.",
    ),
    DimensionSpec(
        ComparisonDimension.POWER_FIRMWARE_FINGERPRINT,
        DimensionEffect.POWER_METRIC_BLOCKING,
        ArtifactSource.SUMMARY_POWER,
        ("firmware_code_fingerprint",),
        metric_group="power",
        mismatch_hint=(
            "Power metrics omitted because the measured power firmware's "
            "code fingerprint differs — the window's code changed, or the "
            "fingerprint scheme changed across hpx versions. Re-baseline, "
            "or compare the runs side by side knowingly."
        ),
        scoped_to=(
            ComparisonDimension.SOC,
            ComparisonDimension.BOARD,
            ComparisonDimension.POWER_FIRMWARE,
        ),
    ),
    DimensionSpec(
        ComparisonDimension.POWER_INTEGRITY,
        DimensionEffect.METRIC_GATE,
        ArtifactSource.SUMMARY_POWER,
        ("integrity",),
        metric_group="power",
    ),
    # Recorded into run_metadata.platform by ResolvePlatformStage from the
    # same classifier the memory measurer uses (#206). RUN_METADATA-sourced
    # with a label so it can also be a compare Config row -- the first
    # blocking-class dimension with one, so required_dimensions can insist
    # on it.
    DimensionSpec(
        ComparisonDimension.LINK_FAMILY,
        DimensionEffect.MEMORY_METRIC_BLOCKING,
        ArtifactSource.RUN_METADATA,
        ("platform", "link_family"),
        label="Link family",
        metric_group="memory",
        mismatch_hint=(
            "Per-region memory metrics omitted because the runs were linked "
            "by different linker families — GNU ld counts the floating stack "
            "inside the app extent while armlink's fixed reservations sit "
            "outside it, so used/free are not the same quantity. Binary "
            "section sizes remain comparable."
        ),
    ),
    # Appended last, the #193/#291 append-only convention. Informative, not
    # blocking: a cpu-vs-ethos_u A/B on one model is a comparison someone
    # deliberately ran — but without this dimension the two runs compared as
    # IDENTICAL. None on artifacts predating the record and on engines that
    # resolve no backend — the comparator's None-skip rule applies.
    DimensionSpec(
        ComparisonDimension.ENGINE_BACKEND,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("engine", "backend"),
        label="Engine backend",
    ),
    # The recorded conditions (summary.conditions, #648), appended in the
    # same append-only convention. Informative, not blocking, like the
    # placement intent above them: a weights-in-DTCM against weights-in-MRAM
    # comparison is one someone ran on purpose. Each hint says what a
    # difference does to the cycle counts, which the generic "dimension
    # differs" line cannot. The core clock already takes part as CPU_CLOCK
    # and SYSTEM_CLOCK_HZ.
    DimensionSpec(
        ComparisonDimension.WEIGHTS_MEMORY,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.SUMMARY,
        ("conditions", "weights_memory"),
        label="Weights memory",
        mismatch_hint=(
            "The runs keep their constants in different memories, so each "
            "layer's cycle count measures a different memory path; the "
            "deltas say what moving the weights changed, not what the code did."
        ),
    ),
    DimensionSpec(
        ComparisonDimension.WEIGHTS_CACHE,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.SUMMARY,
        ("conditions", "weights_cache"),
        label="Weights cache",
        mismatch_hint=(
            "The runs read their weights through different cache states, so "
            "the cycle counts are not the same measurement."
        ),
    ),
    DimensionSpec(
        ComparisonDimension.EXTERNAL_MEMORY_CLOCK,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.SUMMARY,
        ("conditions", "external_memory_clock"),
        label="External memory clock",
        mismatch_hint=(
            "The runs clocked their PSRAM differently, so every access to it "
            "took a different number of core cycles."
        ),
    ),
    DimensionSpec(
        ComparisonDimension.APPLICATION_LOAD,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.SUMMARY,
        ("conditions", "application_load"),
        label="Application load",
        mismatch_hint=(
            "The runs shared the core with different application loads, so "
            "the cycle counts include different interference."
        ),
    ),
    # heliaAOT's profiling.stream_evidence, appended last: with it every
    # instrumented run reads its PSRAM and MRAM constants cold and starts from a
    # poisoned stream pool. Informative, like the cache condition above.
    DimensionSpec(
        ComparisonDimension.STREAM_EVIDENCE,
        DimensionEffect.INFORMATIVE,
        ArtifactSource.RUN_METADATA,
        ("config", "profiling", "stream_evidence"),
        label="Stream evidence",
        derive=derive_stream_evidence,
        mismatch_hint=(
            "One run read its PSRAM and MRAM constants cold before every instrumented "
            "run (profiling.stream_evidence) and the other did not, so the "
            "per-layer cycles measure different cache regimes."
        ),
    ),
)

DIMENSION_REGISTRY: Mapping[ComparisonDimension, DimensionSpec] = MappingProxyType(
    {spec.dimension: spec for spec in _DIMENSION_SPECS}
)


def dimensions_with_effect(effect: DimensionEffect) -> tuple[ComparisonDimension, ...]:
    """Registry-order dimensions carrying *effect* — the derivation the code
    families are built from, so no second list can drift."""
    return tuple(spec.dimension for spec in _DIMENSION_SPECS if spec.effect is effect)


def uniform_metric_group(dimensions: tuple[ComparisonDimension, ...]) -> str | None:
    """The single metric group shared by *dimensions* (asserted uniform)."""
    groups = {DIMENSION_REGISTRY[dim].metric_group for dim in dimensions}
    if len(groups) != 1:
        raise ValueError(f"Dimensions span multiple metric groups: {sorted(map(str, groups))}")
    return next(iter(groups))
