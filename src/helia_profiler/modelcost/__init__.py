"""Model-cost core: rough FLOPS/MACs/memory estimation and layer attribution.

The contained, extractable heart of "what does this network cost" (#229 D4):

* :mod:`.model_analysis` — per-op MAC/OPS formulas over litert or AIR
  graphs, degrading to ``None`` when the optional readers are absent.
* :mod:`.layer_attribution` — joins measured layers using the analysis
  index space (source operator or compiled execution position).
* :mod:`.softmax_preflight` — the no-extras int8/uint8 softmax scale check,
  built on the dependency-free :mod:`._tflite_reader`.

Deliberately free of engine, config, pipeline, and I/O imports — the
boundary is contract-tested, and engine dispatch lives in
:mod:`helia_profiler.evaluation.engine_analysis`.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from .layer_attribution import (
    LayerAttribution,
    LayerAttributor,
    manifest_constant_bytes,
    manifest_kernel_calls,
    manifest_source_map,
    source_index_from_op,
)
from .model_analysis import (
    ETHOS_U_OP_NAME,
    LayerOps,
    ModelAnalysis,
    analyze_aot_operators,
    analyze_model,
    is_aot_available,
    is_available,
    vela_accelerator_config,
)

if TYPE_CHECKING:
    from .softmax_preflight import aot_softmax_verdict, scan_softmax_scaling


def __getattr__(name: str) -> Any:
    if name in {"aot_softmax_verdict", "scan_softmax_scaling"}:
        value = getattr(import_module(".softmax_preflight", __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(name)


__all__ = [
    "ETHOS_U_OP_NAME",
    "LayerAttribution",
    "LayerAttributor",
    "LayerOps",
    "ModelAnalysis",
    "analyze_aot_operators",
    "analyze_model",
    "aot_softmax_verdict",
    "is_aot_available",
    "is_available",
    "manifest_constant_bytes",
    "manifest_kernel_calls",
    "manifest_source_map",
    "scan_softmax_scaling",
    "source_index_from_op",
    "vela_accelerator_config",
]
