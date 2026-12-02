"""Which memory a heliaAOT converted plan places a model's constants in."""

from __future__ import annotations

from typing import Any

_MEMORIES = frozenset({"dtcm", "itcm", "sram", "mram", "psram", "nor"})


def _tensor_memory(tensor: dict[str, Any], field: str) -> str:
    value = tensor.get(field)
    if not isinstance(value, str) or value.lower() not in _MEMORIES:
        raise ValueError(f"Converted plan has an unknown constant {field}: {value!r}")
    return value.lower()


def converted_weights_memory(plan: dict[str, Any], *, staged: bool = False) -> str:
    """Return the common memory of the converted constant storage roots.

    That is each root's source memory, or with *staged* a pinned root's
    destination.
    """
    tensors = plan.get("tensors")
    if not isinstance(tensors, list) or not tensors:
        raise ValueError("Converted plan has no constant placement evidence for weights_memory")
    memories = set()
    for tensor in tensors:
        if not isinstance(tensor, dict) or tensor.get("residency") not in (
            "direct",
            "stream",
            "pin",
        ):
            raise ValueError("Converted plan has an unknown constant residency")
        memory = _tensor_memory(tensor, "memory")
        if tensor["residency"] == "pin":
            destination = _tensor_memory(tensor, "destination_memory")
            if staged:
                memory = destination
        memories.add(memory)
    if len(memories) != 1:
        kind = "" if staged else " source"
        raise ValueError(
            f"Converted plan has mixed constant{kind} memories: {', '.join(sorted(memories))}"
        )
    return memories.pop()
