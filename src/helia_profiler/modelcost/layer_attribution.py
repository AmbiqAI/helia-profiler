"""Attribute costs by the analysis index space; retain original IDs as provenance."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .model_analysis import LayerOps, ModelAnalysis

__all__ = [
    "LayerAttribution",
    "LayerAttributor",
    "manifest_cached_bytes",
    "manifest_kernel_calls",
    "manifest_source_map",
    "source_index_from_op",
]


def source_index_from_op(op: str) -> int | None:
    """Original tflite operator index from an op label's ``:N`` suffix.

    helia-aot firmware labels layers ``"<TYPE>:<original tflite index>"``
    (``"FULLY_CONNECTED:43"``). Only a strict integer suffix counts —
    ExecuTorch's chain/instruction suffix (``"aten::add.out:c3i12"``, or
    ``"OPERATOR_CALL:c3i12"`` in older artifacts) names no tflite operator
    and must stay ``None`` (#218: never guess a source index).
    """
    _, sep, suffix = str(op).rpartition(":")
    if not sep or not suffix.isdigit():
        return None
    return int(suffix)


@dataclass(frozen=True)
class LayerAttribution:
    """Resolved analysis facts for one measured layer.

    ``explicit`` records that ``source_index`` came from an authoritative
    carrier (manifest or op-label suffix) rather than the sequential-engine
    identity fallback — only explicit sources are worth persisting into
    artifacts, where an implicit one would merely duplicate the id column.
    """

    source_index: int | None
    explicit: bool
    macs: int | None = None
    ops: int | None = None
    #: The compiler's recorded CORE calls as ``(role, symbol)`` pairs sorted by
    #: role: ``()`` for an operator that calls none, ``None`` when unrecorded or
    #: when the run has no compiler record. Not analysis: a compiler fact.
    kernel_calls: tuple[tuple[str, str], ...] | None = None
    #: Bytes of the operator's tensors in cached memory (SRAM, MRAM, PSRAM),
    #: from the compiler's operator manifest; ``None`` when not recorded.
    cached_bytes: int | None = None


def manifest_source_map(manifest: Sequence[Any]) -> dict[int, int]:
    """Execution position -> original tflite index, from the AOT op manifest.

    Tolerant of malformed entries (skipped, never guessed): the manifest is
    an artifact that may come from other tool versions.
    """
    mapping: dict[int, int] = {}
    for entry in manifest:
        if not isinstance(entry, Mapping):
            continue
        idx = entry.get("idx")
        source = entry.get("id")
        if isinstance(idx, bool) or isinstance(source, bool):
            continue
        if isinstance(idx, int) and isinstance(source, int):
            mapping.setdefault(idx, source)
    return mapping


def manifest_kernel_calls(manifest: Sequence[Any]) -> dict[int, tuple[tuple[str, str], ...]]:
    """Execution position -> ``(role, symbol)`` pairs sorted by role, for recorded entries.

    The first entry naming a position decides it, as in :func:`manifest_source_map`.
    A ``kernel_calls`` value that is absent, ``None`` or malformed is not a
    recorded fact; ``{}`` records that the operator calls no CORE entry.
    """
    calls: dict[int, tuple[tuple[str, str], ...]] = {}
    seen: set[int] = set()
    for entry in manifest:
        if not isinstance(entry, Mapping):
            continue
        idx, recorded = entry.get("idx"), entry.get("kernel_calls")
        if isinstance(idx, bool) or not isinstance(idx, int) or idx in seen:
            continue
        seen.add(idx)
        if isinstance(recorded, Mapping) and all(
            isinstance(role, str)
            and role
            and not set(role) & {";", "="}
            and isinstance(symbol, str)
            and symbol.isidentifier()
            for role, symbol in recorded.items()
        ):
            calls[idx] = tuple(sorted(recorded.items()))
    return calls


#: heliaAOT memory types the Cortex-M55 data cache serves, and the TCMs that
#: bypass it; any other name leaves the operator unsized.
_CACHED_MEMORIES = frozenset({"sram", "dram", "mram", "psram"})
_UNCACHED_MEMORIES = frozenset({"dtcm", "itcm"})


def manifest_cached_bytes(manifest: Sequence[Any]) -> dict[int, int]:
    """Execution position -> bytes of the operator's tensors in cached memory.

    Sums ``nbytes`` over the entry's inputs, outputs and local tensors placed
    in cached memory, each tensor id once; TCM placements bypass the data
    cache. The first entry naming a position decides it. An entry with a
    tensor whose id, size or a known memory is not recorded is left out
    rather than guessed.
    """
    sizes: dict[int, int] = {}
    seen_positions: set[int] = set()
    for entry in manifest:
        if not isinstance(entry, Mapping):
            continue
        idx = entry.get("idx")
        if isinstance(idx, bool) or not isinstance(idx, int) or idx in seen_positions:
            continue
        seen_positions.add(idx)
        tensors = [
            tensor
            for role in ("inputs", "outputs", "local_tensors")
            for tensor in entry.get(role) or ()
        ]
        if not all(_placed_size(tensor) for tensor in tensors):
            continue
        cached = {t["id"]: t["nbytes"] for t in tensors if t["memory"] in _CACHED_MEMORIES}
        sizes[idx] = sum(cached.values())
    return sizes


def _placed_size(tensor: Any) -> bool:
    """Whether a manifest tensor records an id, a byte size and a known memory."""
    if not isinstance(tensor, Mapping) or tensor.get("id") is None:
        return False
    nbytes = tensor.get("nbytes")
    return (
        isinstance(nbytes, int)
        and not isinstance(nbytes, bool)
        and nbytes >= 0
        and tensor.get("memory") in _CACHED_MEMORIES | _UNCACHED_MEMORIES
    )


def _analysis_by_source(analysis: ModelAnalysis) -> dict[int, LayerOps]:
    """Analysis layers keyed by original tflite index.

    Engine-specific analysers set ``LayerOps.original_id``; the generic
    tflite analyser numbers ``id`` by original graph position, so it is the
    same key. First entry wins on a (malformed) duplicate.
    """
    by_source: dict[int, LayerOps] = {}
    for layer in analysis.layers:
        key = layer.original_id if layer.original_id is not None else layer.id
        by_source.setdefault(key, layer)
    return by_source


class LayerAttributor:
    """Resolves per-layer analysis attribution for one run's layers."""

    def __init__(
        self,
        analysis: ModelAnalysis | None,
        aot_op_manifest: Sequence[Any] | None = None,
    ) -> None:
        self._by_position = (
            {layer.id: layer for layer in analysis.layers}
            if analysis is not None and analysis.index_space == "execution"
            else None
        )
        self._by_source = _analysis_by_source(analysis) if analysis is not None else {}
        self._source_map = (
            manifest_source_map(aot_op_manifest) if aot_op_manifest is not None else None
        )
        self._kernel_calls = (
            manifest_kernel_calls(aot_op_manifest) if aot_op_manifest is not None else {}
        )
        self._cached_bytes = (
            manifest_cached_bytes(aot_op_manifest) if aot_op_manifest is not None else {}
        )

    def attribute(
        self, layer_id: int | str, op: str, source_index: int | None = None
    ) -> LayerAttribution:
        """``source_index`` is a caller-carried original index (e.g.
        ``LayerResult.source_index``); it outranks re-parsing the label but
        never the manifest."""
        position = (
            layer_id if isinstance(layer_id, int) and not isinstance(layer_id, bool) else None
        )
        suffix = source_index if source_index is not None else source_index_from_op(op)
        explicit = True
        if self._source_map is not None:
            # The manifest is authoritative for the whole run: a position it
            # does not name stays unresolved even if a label suffix exists —
            # a disagreement between the two is not a licence to guess.
            source = self._source_map.get(position) if position is not None else None
        elif suffix is not None:
            source = suffix
        elif ":" not in str(op):
            # Sequential engines (litert, helia-rt): execution order is the
            # original graph order, so the id IS the source index.
            source = position
            explicit = False
        else:
            # A non-integer suffix (e.g. ExecuTorch "aten::add.out:c3i12")
            # names no tflite operator.
            source = None
        if self._by_position is not None:
            found = self._by_position.get(position) if position is not None else None
        else:
            found = self._by_source.get(source) if source is not None else None
        return LayerAttribution(
            source_index=source,
            explicit=explicit,
            macs=found.macs if found is not None else None,
            ops=found.ops if found is not None else None,
            kernel_calls=self._kernel_calls.get(position) if position is not None else None,
            cached_bytes=self._cached_bytes.get(position) if position is not None else None,
        )
