"""What the pairing digest leaves out of heliaAOT's arguments.

Two captures pair when they differ only in where the constants sit, the plan
the compiler read and the memories' size limits; the digest of what the
compiler received less those settings says so (``calibration.setup`` holds it,
beside where each arena landed).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .compile import effective_config_digest
from .target import CompilerTarget

#: The attributes of a ``memory.tensors[]`` rule that say where constants live.
_CONSTANT_PLACEMENT_ATTRIBUTES = frozenset({"memory", "constant_destination_memory", "residency"})
_CONSTANT_KIND = "constant"


def without_constant_placement(aot_args: Mapping[str, Any]) -> dict[str, Any]:
    """heliaAOT arguments less every placement of the constants, as a fresh dict.

    In ``memory.tensors[]``, a rule whose ``type`` is ``constant`` (compared
    ignoring case, as heliaAOT and :func:`.compile.user_wildcard_kinds` compare it)
    and whose ``attributes`` hold nothing but ``memory``,
    ``constant_destination_memory`` and ``residency`` is removed; a constant
    rule that sets other attributes keeps them and loses only those three.
    ``scratch`` and ``persistent`` rules are untouched, as is a rule whose
    ``attributes`` is not a mapping, so heliaAOT's ``ConvertArgs`` refuses it
    as it does for the ordinary digest. Two runs that differ only in where
    the weights sit therefore give the same arguments.
    """
    data = copy.deepcopy(dict(aot_args))
    memory = data.get("memory")
    rules = memory.get("tensors") if isinstance(memory, dict) else None
    if not isinstance(memory, dict) or not isinstance(rules, list):
        return data
    kept: list[Any] = []
    for rule in rules:
        kind = rule.get("type") if isinstance(rule, dict) else None
        if not (isinstance(kind, str) and kind.casefold() == _CONSTANT_KIND):
            kept.append(rule)
            continue
        attributes = rule.get("attributes", {})
        if not isinstance(attributes, dict):
            kept.append(rule)
            continue
        rest = {
            key: value
            for key, value in attributes.items()
            if key not in _CONSTANT_PLACEMENT_ATTRIBUTES
        }
        if rest:
            kept.append({**rule, "attributes": rest})
    memory["tensors"] = kept
    return data


def without_pairing_exempt(aot_args: Mapping[str, Any]) -> dict[str, Any]:
    """heliaAOT arguments less the constants' placement, ``optimization.plan``
    and each ``memory.constraints[]`` entry's ``max_size``, as a fresh dict.

    A plan input changes only the paths heliaAOT lists as applied
    (``helia_aot.optimization.schema.APPLIED_PATHS``): the schedule,
    placement, kernel entries and knob values. Of these the pairing digest
    holds only a pool the plan declares in place of ``memory.stream_pool``,
    through the pool arena. The pairing basis holds where each arena landed
    in place of the size limits (``calibration.setup``).
    """
    data = without_constant_placement(aot_args)
    optimization = data.get("optimization")
    if isinstance(optimization, dict):
        optimization.pop("plan", None)
    memory = data.get("memory")
    constraints = memory.get("constraints") if isinstance(memory, dict) else None
    if isinstance(memory, dict) and isinstance(constraints, list):
        # An entry stays without its limit: it says which memories heliaAOT may use.
        memory["constraints"] = [
            {k: v for k, v in c.items() if k != "max_size"} if isinstance(c, dict) else c
            for c in constraints
        ]
    return data


def effective_config_pairing_digest(
    aot_args: Mapping[str, Any],
    *,
    module_name: str,
    prefix: str,
    aot_platform: str,
    target: CompilerTarget | None = None,
) -> tuple[str, tuple[str, ...]]:
    """:func:`effective_config_digest` of :func:`without_pairing_exempt` of the arguments.

    Raises:
        EngineError: as :func:`.compile.without_knob_values` raises it.
    """
    return effective_config_digest(
        without_pairing_exempt(aot_args),
        module_name=module_name,
        prefix=prefix,
        aot_platform=aot_platform,
        target=target,
    )


def keeps_aot_arena_placement(config_path: object, aot_args: object) -> bool:
    """Whether hpx keeps heliaAOT's arena placement instead of moving the
    scratch arenas itself: a file supplied the arguments, or they set
    ``memory.tensors`` rules. The pairing basis holds it, since a bundle's
    ``memory_plan`` records heliaAOT's placement either way.
    """
    if config_path is not None:
        return True
    memory = aot_args.get("memory") if isinstance(aot_args, dict) else None
    return isinstance(memory, dict) and bool(memory.get("tensors"))
