"""Contract: every rendered firmware TU compiles under host GNU g++ (#187 Tier 1).

The snapshot suite (``test_firmware_render_snapshots.py``) pins renders by
sha256, which cannot see whether a render *compiles* — an undeclared
identifier in one render arm, a printf format/arg mismatch, or an orphaned
variable all render fine and stay invisible until a bench build. This gate
closes that hole: it renders the snapshot module's full scenario matrix
(every SoC x transport x engine, including the power_only and busy_loop
variants), the wire census matrix (``test_wire_protocol._MATRIX`` — every
condition-variant override set), the ``hpx_pmu_profiler.cc`` second TU per
SoC, and a full-resolver-plan TU, then syntax-checks each unique TU with
host ``g++ -fsyntax-only -std=gnu++17 -Wall -Werror -Wformat`` against an
hpx-owned stub include tree (``tests/fixtures/compile_stubs/``): one
minimal header per vendor include, declaring exactly the symbols the
templates use.

Stub maintenance rule (#187): a template that starts using a new vendor
fails this gate until the stub declares it — loud by construction, and the
stub diff rides the template PR (same discipline as the wire census). See
maintainers/compile-gate.md.

``hpx_printf`` has no format attribute in the templates (the vendor printf
path is variadic), so the harness force-includes a per-case prelude that
declares it with ``__attribute__((format(printf, 1, 2)))`` before the TU's
own definition — that is what arms ``-Wformat`` for the profiler's actual
output path.

The three ``test_gate_fails_on_*`` self-tests each doctor a rendered TU at
string level (no template edits) and assert the SAME harness invocation
goes red, proving the gate can see each observed bug class.

Scope / CI wiring: the gate runs only where a REAL GNU g++ exists (probed —
never trusted by name: on macOS ``g++`` is clang, whose ``-Wall`` implies
extra warnings (-Wunused-const-variable and friends) this flag set is not
tuned for, and a MinGW g++ on Windows brings the ms_printf format archetype).
Linux/GNU-on-ELF hosts run it as part of the normal suite; macOS and Windows
skip. A clang lane with its own flag set is possible future work; Tier 2
(real arm-none-eabi-g++ against a dependency workspace) is a separate
bench-marked concern.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import pytest


def _find_gnu_gxx() -> str | None:
    """First candidate that is a REAL GNU g++ — probed, not trusted by name.

    macOS installs clang as ``g++``; MSYS/MinGW puts a Windows-targeting g++
    on PATH.  Both advertise the right name and fail this flag set for
    reasons that have nothing to do with the templates, so the probe rejects
    them: ``--version`` must not mention clang, ``-dumpmachine`` must not
    mention mingw.
    """
    for candidate in ("g++", "g++-14", "g++-13"):
        path = shutil.which(candidate)
        if path is None:
            continue
        try:
            version = subprocess.run([path, "--version"], capture_output=True, text=True)
            machine = subprocess.run([path, "-dumpmachine"], capture_output=True, text=True)
        except OSError:
            continue
        if version.returncode != 0 or machine.returncode != 0:
            continue
        if "clang" in version.stdout.lower():
            continue
        if "mingw" in machine.stdout.lower():
            continue
        return path
    return None


@cache
def _gnu_gxx() -> str:
    compiler = _find_gnu_gxx()
    if compiler is None:
        pytest.skip("no GNU g++ found (clang and MinGW rejected)")
    return compiler


@pytest.fixture(autouse=True, scope="module")
def _require_gnu_gxx():
    _gnu_gxx()


from helia_profiler.firmware import _jinja_env  # noqa: E402
from helia_profiler.firmware.op_resolver import _ALL_REGISTRATIONS  # noqa: E402

from .fixture_compile_cases import (  # noqa: E402
    FIXTURE_ENGINES,
    FIXTURE_KIND_ENGINES,
    FIXTURE_SCOPES,
    aot_model_stub,
    aot_transfer_headers,
    render_fixture,
)

# Reuse the render machinery and both scenario matrices wholesale: the
# snapshot module's matrix is the canonical "every arm renders" enumeration
# (#187 D2) and the wire census matrix carries every condition-variant
# Plain package imports (tests/contracts is a package), the
# same way test_wire_protocol imports the snapshot module — an importlib
# re-execution would re-run the snapshot module's _maybe_regenerate() and,
# under HPX_UPDATE_SNAPSHOTS=1, rewrite the snapshot JSON as a side effect.
from .test_firmware_render_snapshots import (  # noqa: E402
    _POWER_BUSY_LOOP_PROBE,
    _SNAPSHOTS,
    _all_combos,
    _common_kwargs,
    _key,
    _npu_combos,
    _npu_overrides,
    _power_busy_loop_combos,
    _power_combos,
    _profile_busy_loop_combos,
    _render,
)
from .test_wire_protocol import _MATRIX as _CENSUS_MATRIX  # noqa: E402

pytestmark = pytest.mark.host_integration

_STUB_DIR = Path(__file__).parent.parent / "fixtures" / "compile_stubs"


@dataclass
class _CompileCase:
    case_id: str
    text: str
    vars: dict
    is_main_tu: bool = True
    aliases: list[str] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)


def _render_pmu_profiler_header(vars: dict) -> str:
    """Render hpx_pmu_profiler.h with the vars production hands it.

    Mirrors firmware/__init__.py (the hpx_pmu_profiler.h render site): the
    header's variables are sourced from the SoC exactly as
    FirmwareRenderContext sources them.
    """
    return _jinja_env.get_template("hpx_pmu_profiler.h.j2").render(
        cmsis_device_header=vars["cmsis_device_header"],
        has_armv8m_pmu=vars["has_armv8m_pmu"],
        has_ethos_u=vars.get("has_ethos_u", False),
        pmu_max_ops=vars["pmu_max_ops"],
    )


def _render_pmu_profiler_cc(vars: dict) -> str:
    """Render hpx_pmu_profiler.cc exactly as firmware/__init__.py does."""
    return _jinja_env.get_template("hpx_pmu_profiler.cc.j2").render(
        has_armv8m_pmu=vars["has_armv8m_pmu"],
    )


def _snapshot_cases() -> list[tuple[str, tuple]]:
    """(case id, _render args) per snapshot-matrix scenario.

    Mirrors ``_build_all()`` in the snapshot module: the transport matrix,
    the power_only matrix, both busy_loop matrices, and the atomiq110 NPU
    matrix (whose overrides ride as the sixth arg-tuple element).
    """
    cases: list[tuple[str, tuple]] = []
    for soc, transport, engine in _all_combos():
        cases.append((_key(soc, transport, engine), (soc, transport, engine, False, "infer", None)))
    for soc, transport, engine in _power_combos():
        cases.append(
            (
                _key(soc, transport, engine, power_only=True),
                (soc, transport, engine, True, "infer", None),
            )
        )
    for soc, transport, engine in _power_busy_loop_combos():
        cases.append(
            (
                _key(
                    soc,
                    transport,
                    engine,
                    power_only=True,
                    clean_window_probe=_POWER_BUSY_LOOP_PROBE,
                ),
                (soc, transport, engine, True, _POWER_BUSY_LOOP_PROBE, None),
            )
        )
    for soc, transport, engine in _profile_busy_loop_combos():
        cases.append(
            (
                _key(soc, transport, engine, clean_window_probe=_POWER_BUSY_LOOP_PROBE),
                (soc, transport, engine, False, _POWER_BUSY_LOOP_PROBE, None),
            )
        )
    for soc, transport, engine in _npu_combos():
        cases.append(
            (
                _key(soc, transport, engine),
                (soc, transport, engine, False, "infer", _npu_overrides()),
            )
        )
    return cases


def test_compile_matrix_covers_every_snapshot_case():
    """The snapshot half of the compile matrix is the snapshot set, exactly.

    Set equality against the committed snapshot keys — not a count floor —
    so a case silently dropped from (or invented in) this harness's
    enumeration is named, not absorbed.
    """
    assert _SNAPSHOTS, "no firmware render snapshot committed"
    assert {case_id for case_id, _ in _snapshot_cases()} == set(_SNAPSHOTS)


#: One extra TU with the FULL mode="all" resolver plan: every
#: firmware/op_resolver.py _ALL_REGISTRATIONS line rendered into
#: get_resolver().  The stub resolver declares each Add* explicitly, so a
#: renamed production entry fails the gate (no catch-all).
_FULL_RESOLVER_ID = "apollo510|rtt|litert|full-resolver"


def _build_cases() -> list[_CompileCase]:
    cases: list[_CompileCase] = []

    for case_id, (soc, transport, engine, power_only, probe, overrides) in _snapshot_cases():
        case_vars = _common_kwargs(soc, transport)
        if overrides and overrides.get("has_ethos_u"):
            case_vars["has_ethos_u"] = True
        cases.append(
            _CompileCase(
                case_id=case_id,
                text=_render(
                    soc,
                    transport,
                    engine,
                    power_only=power_only,
                    clean_window_probe=probe,
                    overrides=overrides,
                ),
                vars=case_vars,
            )
        )

    # Wire census matrix carries every condition-variant override set.
    # _render appends hpx_pmu_profiler.cc to the TFLM/heliaRT text for its
    # token census; strip that back off — the .cc is compiled as its own TU
    # below, as production builds it.
    for render in _CENSUS_MATRIX:
        text = render.text
        if render.engine.value in ("litert", "helia-rt"):
            cc = _render_pmu_profiler_cc(render.vars)
            assert text.endswith(cc), (
                f"[{render.label}] census text does not end with the "
                "hpx_pmu_profiler.cc render — the census assembly changed; "
                "update this harness's strip logic"
            )
            text = text[: -len(cc)]
        cases.append(
            _CompileCase(
                case_id=f"census:{render.label}",
                text=text,
                vars=render.vars,
                headers=aot_transfer_headers(
                    observer=render.vars.get("transfer_diagnostics") == "trace"
                    or bool(render.vars.get("transfer_costs"))
                )
                if render.vars.get("transfer_diagnostics", "off") != "off"
                or render.vars.get("transfer_costs")
                else {},
            )
        )

    # Full resolver plan (mode="all"): every registration, max_ops sized to
    # match, so every Add* call the production plan can emit is compiled.
    registrations = [code for _, code in _ALL_REGISTRATIONS]
    cases.append(
        _CompileCase(
            case_id=_FULL_RESOLVER_ID,
            text=_render(
                "apollo510",
                "rtt",
                "litert",
                overrides={
                    "resolver_registrations": registrations,
                    "resolver_max_ops": len(registrations),
                },
            ),
            vars=_common_kwargs("apollo510", "rtt"),
        )
    )

    # Ethos-U NPU path (atomiq110): has_ethos_u gates _npu_init.j2 and
    # _npu_pmu.j2 in both engine mains; an ethos_npu pass exercises the
    # NPU-PMU program/accumulate/overflow/CSV blocks.
    npu_pass = {
        "name": "EthosNpu",
        "event_ids": ["0x0000", "0x0000", "0x0000", "0x0000"],
        "counter_names": [
            "ETHOSU_PMU_CYCLE",
            "ETHOSU_PMU_NPU_ACTIVE",
            "ETHOSU_PMU_MAC_ACTIVE",
            "ETHOSU_PMU_SRAM_RD_DATA_BEAT_RECEIVED",
        ],
        "num_counters": 4,
        "group": "ethos_npu",
    }
    npu_overrides = {
        "has_ethos_u": True,
        "npu_tolerate_power_ack": True,
        # The production plan appends AddEthosU last (op_resolver.py) — the
        # one new vendor symbol on the dispatch path must compile too (#187).
        "resolver_registrations": ["r.AddConv2D();", "r.AddEthosU();"],
        "resolver_max_ops": 2,
        "pmu_passes": [npu_pass],
        "pmu_pass_names": ["EthosNpu"],
    }
    for engine in ("helia-rt", "helia-aot"):
        cases.append(
            _CompileCase(
                case_id=f"atomiq110|rtt|{engine}|ethos-u",
                text=_render("atomiq110", "rtt", engine, overrides=dict(npu_overrides)),
                vars={**_common_kwargs("atomiq110", "rtt"), "has_ethos_u": True},
            )
        )

    # PSRAM weights invalidate the D-cache after the host upload. The stub
    # declares that API only for M55 parts, as CMSIS does, so a call that
    # reaches a Cortex-M4 render fails here (#464).
    for soc in ("apollo3p", "apollo4p", "apollo510"):
        cases.append(
            _CompileCase(
                case_id=f"{soc}|rtt|helia-rt|psram-weights",
                text=_render(soc, "rtt", "helia-rt", overrides={"weights_region": "psram"}),
                vars=_common_kwargs(soc, "rtt"),
            )
        )

    # A module that emitted its transfer provider: every heliaAOT render above
    # compiles without the provider header, these with it, so the bind, the
    # evidence, the provider-aware checks and the stream pool's per-run poison
    # and constant invalidate reach the gate (#676).
    transfer_regions = [
        {
            "region_id": 0,
            "placement": "tcm",
            "alignment": 64,
            "size": 4096,
            "blob_filename": None,
            "role": "scratch",
        },
        {
            "region_id": 1,
            "placement": "psram",
            "alignment": 64,
            "size": 8192,
            "blob_filename": "constants.bin",
            "role": "constant",
        },
        {
            "region_id": 2,
            "placement": "tcm",
            "alignment": 4096,
            "size": 8192,
            "blob_filename": None,
            "role": "pool",
        },
    ]
    # (soc, transport, power_only, probe, stream_evidence). apollo4p: the plain
    # transfer render compiles on a part without per-range D-cache upkeep;
    # stream_evidence is refused there at configuration.
    for soc, transport, power_only, probe, evidence in (
        ("apollo510", "rtt", False, False, False),
        ("apollo510", "swo", False, False, False),
        ("apollo510", "rtt", True, False, False),
        ("apollo510", "rtt", False, True, False),
        ("apollo510", "rtt", False, False, True),
        ("apollo4p", "rtt", False, False, False),
    ):
        cases.append(
            _CompileCase(
                case_id=f"{soc}|{transport}|helia-aot|transfer"
                + ("|power" if power_only else "")
                + ("|probe" if probe else "")
                + ("|stream-evidence" if evidence else ""),
                text=_render(
                    soc,
                    transport,
                    "helia-aot",
                    power_only=power_only,
                    overrides={
                        "arena_regions": transfer_regions,
                        "transfer_timeout_probe": probe,
                        "stream_evidence": evidence,
                        "sweep_evidence": not power_only,
                    },
                ),
                vars=_common_kwargs(soc, transport),
                headers=aot_transfer_headers(),
            )
        )

    # The cost matrix alone, and in a sweep-evidence image, whose counter
    # reads a transfer capture shares with sweep calibrations.
    for sweep in (False, True):
        cases.append(
            _CompileCase(
                case_id="apollo510|rtt|helia-aot|transfer|costs"
                + ("|sweep-evidence" if sweep else ""),
                text=_render(
                    "apollo510",
                    "rtt",
                    "helia-aot",
                    overrides={
                        "arena_regions": transfer_regions,
                        "transfer_costs": True,
                        "sweep_evidence": sweep,
                    },
                ),
                vars=_common_kwargs("apollo510", "rtt"),
                headers=aot_transfer_headers(observer=True),
            )
        )

    for mode in ("timing", "overlap", "trace"):
        cases.append(
            _CompileCase(
                case_id=f"apollo510|rtt|helia-aot|transfer|{mode}",
                text=_render(
                    "apollo510",
                    "rtt",
                    "helia-aot",
                    overrides={
                        "arena_regions": transfer_regions,
                        "transfer_costs": mode == "trace",
                        "transfer_diagnostics": mode,
                        "transfer_diagnostic_iterations": 2,
                        "transfer_trace_max_pieces": 4,
                    },
                ),
                vars=_common_kwargs("apollo510", "rtt"),
                headers=aot_transfer_headers(observer=mode == "trace"),
            )
        )

    for power, probe in ((False, False), (True, False), (False, True)):
        cases.append(
            _CompileCase(
                case_id=f"apollo510|rtt|helia-aot|transfer|model-only|power={power}|probe={probe}",
                text=_render(
                    "apollo510",
                    "rtt",
                    "helia-aot",
                    power_only=power,
                    overrides={
                        "arena_regions": transfer_regions,
                        "per_layer_profiling": False,
                        "sweep_evidence": True,
                        "pmu_passes": [],
                        "pmu_pass_names": [],
                        "transfer_timeout_probe": probe,
                    },
                ),
                vars=_common_kwargs("apollo510", "rtt"),
                headers=aot_transfer_headers(),
            )
        )

    # profiling.stream_evidence on an unstreamed module (the reference capture):
    # PSRAM constants and no pool, so no stream facts and no provider header.
    cases.append(
        _CompileCase(
            case_id="apollo510|rtt|helia-aot|stream-evidence-unstreamed",
            text=_render(
                "apollo510",
                "rtt",
                "helia-aot",
                overrides={"arena_regions": transfer_regions[:2], "stream_evidence": True},
            ),
            vars=_common_kwargs("apollo510", "rtt"),
        )
    )

    cases.append(
        _CompileCase(
            case_id="apollo510|rtt|helia-aot|mram-in-place",
            text=_render(
                "apollo510",
                "rtt",
                "helia-aot",
                overrides={
                    "allocate_arenas": False,
                    "arena_regions": [{**transfer_regions[1], "placement": "mram", "size": 1}],
                },
            ),
            vars=_common_kwargs("apollo510", "rtt"),
        )
    )

    # profiling.input_fill: lcg refills every input from the fixed-seed LCG in
    # both binaries.
    for power_only in (False, True):
        cases.append(
            _CompileCase(
                case_id="apollo510|rtt|helia-aot|lcg" + ("|power" if power_only else ""),
                text=_render(
                    "apollo510",
                    "rtt",
                    "helia-aot",
                    power_only=power_only,
                    overrides={"input_fill": "lcg"},
                ),
                vars=_common_kwargs("apollo510", "rtt"),
            )
        )

    # profiling.dcache_emulate_kb, with the window timing it resolves to.
    cases.append(
        _CompileCase(
            case_id="apollo510|rtt|helia-aot|dcache-emulated",
            text=_render(
                "apollo510",
                "rtt",
                "helia-aot",
                overrides={
                    "dcache_emulate_bytes": 32768,
                    "dcache_bytes": 65536,
                    "clean_window_timer": "dwt",
                    "gate_debug_domain_in_window": False,
                },
            ),
            vars=_common_kwargs("apollo510", "rtt"),
        )
    )

    # hpx_pmu_profiler.cc: the second TU of every TFLM/heliaRT app
    # (CMakeLists.txt.j2 compiles it into both binaries), rendered per SoC
    # exactly as firmware/__init__.py renders it.
    for soc in ("apollo3p", "apollo4p", "apollo510"):
        vars = _common_kwargs(soc, "rtt")
        cases.append(
            _CompileCase(
                case_id=f"{soc}|hpx_pmu_profiler.cc",
                text=_render_pmu_profiler_cc(vars),
                vars=vars,
                is_main_tu=False,
            )
        )

    for kind, engine in FIXTURE_KIND_ENGINES:
        for scope in FIXTURE_SCOPES:
            text, headers = render_fixture(kind, engine, scope)
            cases.append(
                _CompileCase(
                    case_id=f"fixture:{kind}|{engine}|{scope}",
                    text=text,
                    vars=_common_kwargs("apollo510", "rtt"),
                    headers=headers,
                )
            )
    return cases


def _dedup(cases: list[_CompileCase]) -> list[_CompileCase]:
    """One compile per unique TU text (the census base matrix re-renders the
    snapshot matrix byte-identically); duplicate ids ride as aliases so a
    failure names every scenario it covers."""
    by_digest: dict[str, _CompileCase] = {}
    for case in cases:
        unit = case.text + "".join(
            f"\0{name}\0{text}" for name, text in sorted(case.headers.items())
        )
        digest = hashlib.sha256(unit.encode("utf-8")).hexdigest()
        if digest in by_digest:
            by_digest[digest].aliases.append(case.case_id)
        else:
            by_digest[digest] = case
    return list(by_digest.values())


# The snapshot matrix pins weights_region="mram" (see _common_kwargs), and
# firmware/__init__.py's _model_to_header emits `static const` for mram —
# so the generated stand-in matches the const-ness the renders expect. Like
# the generator, it stores a 1-byte model word-padded with a literal length.
_MODEL_DATA_STUB = """\
// hpx compile-check generated model_data.h stand-in (#187)
#pragma once
alignas(16) static const unsigned char model_data[] = {
    0x00, 0x00, 0x00, 0x00,
};
static const unsigned int model_data_len = 1;
"""

# heliaAOT engine header ({{engine_header}}): the matrix renders with
# aot_prefix="fake" (see the snapshot module's _render), so the generated
# model API is fake_model.h/fake_common.h.  Declares exactly the model API
# symbols main_aot.cc.j2 references, including the external-arena binding
# the census arena variants call.
_AOT_COMMON_STUB = """\
// hpx compile-check generated AOT engine-header stand-in (#187)
#pragma once
"""

# Constant-arena sidecar blobs: firmware/__init__.py generates one
# hpx_const_blob_<region_id>.h per blob-carrying arena region (via
# _blob_to_header); the stand-in mirrors its shape: a 1-byte blob stored
# word-padded, with a literal logical length.
_CONST_BLOB_INCLUDE = re.compile(r'#include\s+"hpx_const_blob_(\d+)\.h"')


def _const_blob_stub(region_id: str) -> str:
    return (
        "// hpx compile-check generated const-blob stand-in (#187)\n"
        "#pragma once\n"
        "#include <stddef.h>\n"
        f"alignas(16) static const unsigned char hpx_const_blob_{region_id}[] = {{\n"
        "    0x00, 0x00, 0x00, 0x00,\n"
        "};\n"
        f"static const size_t hpx_const_blob_{region_id}_len = 1;\n"
    )


def _part_define(vars: dict) -> str:
    """The part macro for this render's SoC — from the REGISTRY's c_define.

    Production gets the part macro from the toolchain command line (CMake),
    sourced from SocDef.c_define — NOT reconstructed from the header name:
    atomiq110 declares c_define="PART_atomiq110" because it has no
    AM_PART_* macro, so reconstructing ``AM_PART_{STEM.upper()}`` would
    define a macro production never defines. Keying on the registry keeps
    the gate's part gates (burst, debug domain, SRAM config, cache
    capabilities) aligned with the real build for every current and future
    part.
    """
    header_stem = Path(str(vars["cmsis_device_header"])).stem
    for soc in _socs_by_header.get(header_stem, ()):
        return soc.c_define
    # Unregistered header (future part in a render override): fall back to
    # the old reconstruction rather than failing the whole gate.
    return f"AM_PART_{header_stem.upper()}"


def _build_socs_by_header() -> dict:
    from helia_profiler.platform import list_socs

    by_header: dict[str, list] = {}
    for soc in list_socs():
        by_header.setdefault(Path(soc.cmsis_header).stem, []).append(soc)
    return by_header


_socs_by_header = _build_socs_by_header()


def _prepare_case_dir(case: _CompileCase, base: Path) -> Path:
    case_dir = base / re.sub(r"[^A-Za-z0-9_.-]+", "_", case.case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "main.cc").write_text(case.text, encoding="utf-8")
    for name, text in case.headers.items():
        (case_dir / name).write_text(text, encoding="utf-8")
    if '#include "hpx_pmu_profiler.h"' in case.text or not case.is_main_tu:
        (case_dir / "hpx_pmu_profiler.h").write_text(
            _render_pmu_profiler_header(case.vars), encoding="utf-8"
        )
    if '#include "model_data.h"' in case.text:
        (case_dir / "model_data.h").write_text(_MODEL_DATA_STUB)
    if '#include "fake_model.h"' in case.text:
        if "fake_model.h" not in case.headers:
            # A render that requires the stream facts gets a module that has them.
            (case_dir / "fake_model.h").write_text(
                aot_model_stub(
                    external_arenas="deployment_psram_weights" in case.text,
                    transfer="#ifndef fake_num_dma_units" in case.text,
                )
            )
        (case_dir / "fake_common.h").write_text(_AOT_COMMON_STUB)
    for region_id in set(_CONST_BLOB_INCLUDE.findall(case.text)):
        (case_dir / f"hpx_const_blob_{region_id}.h").write_text(_const_blob_stub(region_id))
    # Arm -Wformat for the profiler's own printf: a prior declaration with the
    # format attribute merges into the TU's later definition.  Linkage must
    # match the render's printf_linkage ("static " on the heliaAOT template);
    # `unused` keeps a static declaration warning-free on any TU that never
    # defines it (hpx_pmu_profiler.cc only declares it extern).
    linkage = "static " if "static void hpx_printf" in case.text else ""
    (case_dir / "hpx_prelude.h").write_text(
        "#pragma once\n"
        f"{linkage}void hpx_printf(const char *fmt, ...) "
        "__attribute__((format(printf, 1, 2), unused));\n",
        encoding="utf-8",
    )
    return case_dir


def _compile(case_dir: Path, part_define: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            _gnu_gxx(),
            "-fsyntax-only",
            "-std=gnu++17",
            "-Wall",
            "-Werror",
            "-Wformat",
            f"-D{part_define}",
            "-include",
            str(case_dir / "hpx_prelude.h"),
            "-I",
            str(_STUB_DIR),
            "-I",
            str(case_dir),
            str(case_dir / "main.cc"),
        ],
        capture_output=True,
        text=True,
    )


#: Known render bugs — pre-existing template defects, recorded here as
#: STRICT expected failures rather than fixed, because the templates are
#: out of this contract's write scope. Each entry keeps its case
#: red-with-reason; fixing the template makes the case compile and this
#: test then FAILS until the entry is removed (strict-xfail semantics), so
#: the ledger cannot go stale.
_EXPECTED_RENDER_BUGS: dict[str, str] = {
    # Empty: no known unfixed render bugs. An entry whose case starts
    # compiling fails the gate until removed, so fixes cannot leave stale
    # expectations.
}


def test_every_rendered_firmware_tu_compiles(tmp_path):
    """Every unique rendered TU syntax-checks clean under -Wall -Werror.

    One aggregated test rather than a parametrize: every failing case is
    reported together (first 30 stderr lines each), so a stub-tree gap that
    breaks a whole SoC family reads as one diff-shaped report instead of
    dozens of identical first-fail truncations.
    """
    cases = _dedup(_build_cases())
    for case in cases:
        # An empty or truncated render must not pass vacuously: every main
        # TU has an entry point, and the profiler TU defines the class.
        marker = "int main(" if case.is_main_tu else "HpxPmuProfiler::"
        assert marker in case.text, f"[{case.case_id}] render has no {marker!r} — vacuous TU"

    prepared = [(case, _prepare_case_dir(case, tmp_path)) for case in cases]

    workers = min(16, os.cpu_count() or 1)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(
            pool.map(lambda item: _compile(item[1], _part_define(item[0].vars)), prepared)
        )

    failures = []
    stale_expectations = []
    for (case, _), result in zip(prepared, results):
        ids = [case.case_id, *case.aliases]
        expected = [i for i in ids if i in _EXPECTED_RENDER_BUGS]
        if result.returncode != 0 and not expected:
            head = "\n".join(result.stderr.splitlines()[:30])
            failures.append(f"[{', '.join(ids)}]\n{head}")
        elif result.returncode == 0 and expected:
            stale_expectations.append(", ".join(expected))
    assert not failures, (
        f"{len(failures)}/{len(cases)} rendered TUs do not compile under "
        "g++ -fsyntax-only -Wall -Werror -Wformat.  If the template legitimately "
        "started using a new vendor symbol, declare it in "
        "tests/fixtures/compile_stubs/ in this same PR (#187 stub maintenance "
        "rule).\n\n" + "\n\n".join(failures)
    )
    assert not stale_expectations, (
        "these cases now compile clean — the template defect was fixed, so "
        "remove their _EXPECTED_RENDER_BUGS entries: " + "; ".join(stale_expectations)
    )


# Self-tests: each doctors ONE rendered TU at string level and asserts the
# identical harness invocation fails with the expected diagnostic.
# apollo510|rtt|litert is an arbitrary representative case.

_SELFTEST_SOC = "apollo510"
# The boot call sequence in every render — a stable, code-context anchor for
# injecting statements into main() (the definition line spells
# "hpx_sync_init(void)", so the indented call is unambiguous).
_INJECT_ANCHOR = "\n    hpx_sync_init();"


def _compile_doctored(tmp_path: Path, doctor) -> subprocess.CompletedProcess[str]:
    rendered = _render(_SELFTEST_SOC, "rtt", "litert")
    doctored = doctor(rendered)
    assert doctored != rendered, "self-test injection did not change the TU"
    case = _CompileCase(
        case_id="selftest", text=doctored, vars=_common_kwargs(_SELFTEST_SOC, "rtt")
    )
    case_dir = _prepare_case_dir(case, tmp_path)
    return _compile(case_dir, _part_define(case.vars))


def test_gate_fails_on_an_undeclared_identifier(tmp_path):
    """The #171 bug class: a render arm referencing a name nothing declares."""
    anchor = _INJECT_ANCHOR

    def doctor(rendered: str) -> str:
        assert anchor in rendered
        return rendered.replace(anchor, anchor + "\n    clean_warm_min_cyc += 1U;", 1)

    result = _compile_doctored(tmp_path, doctor)
    assert result.returncode != 0, "gate passed a TU with an undeclared identifier"
    assert "clean_warm_min_cyc" in result.stderr
    assert "not declared" in result.stderr or "was not declared" in result.stderr


def test_gate_fails_on_a_printf_format_mismatch(tmp_path):
    """The #110-era hazard: a conversion that does not match its argument."""
    original = 'hpx_printf("HPX_VERSION=1\\n");'
    doctored_call = 'hpx_printf("HPX_VERSION=%u\\n", "one");'

    def doctor(rendered: str) -> str:
        assert original in rendered
        return rendered.replace(original, doctored_call, 1)

    result = _compile_doctored(tmp_path, doctor)
    assert result.returncode != 0, "gate passed a printf format/argument mismatch"
    assert "-Wformat" in result.stderr or "format" in result.stderr


def test_gate_fails_on_an_unused_local_variable(tmp_path):
    """The (void)x bug class: dropping a printf arg orphans its variable."""
    anchor = _INJECT_ANCHOR

    def doctor(rendered: str) -> str:
        assert anchor in rendered
        return rendered.replace(anchor, anchor + "\n    int hpx_orphaned_by_injection = 0;", 1)

    result = _compile_doctored(tmp_path, doctor)
    assert result.returncode != 0, "gate passed a TU with an unused local variable"
    assert "hpx_orphaned_by_injection" in result.stderr
    assert "-Wunused-variable" in result.stderr or "unused" in result.stderr


@pytest.mark.parametrize("size", [37, 40])
def test_mram_sidecar_padding_cannot_cover_logical_arena_bytes(tmp_path, size):
    from helia_profiler.firmware.headers import _blob_to_header

    region = {
        "region_id": 1,
        "placement": "mram",
        "size": size,
        "alignment": 16,
        "role": "constant",
        "blob_filename": "weights.bin",
    }
    case = _CompileCase(
        case_id="mram_length",
        text=_render(
            "apollo510",
            "rtt",
            "helia-aot",
            overrides={"allocate_arenas": False, "arena_regions": [region]},
        ),
        vars=_common_kwargs("apollo510", "rtt"),
    )
    case_dir = _prepare_case_dir(case, tmp_path / "app")
    blob = tmp_path / "weights.bin"
    blob.write_bytes(bytes(37))
    (case_dir / "hpx_const_blob_1.h").write_text(_blob_to_header(blob, "hpx_const_blob_1"))
    result = _compile(case_dir, _part_define(case.vars))
    if size == 37:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "MRAM sidecar must cover its entire arena" in result.stderr


@pytest.mark.parametrize("power_only", [False, True])
def test_transfer_cases_compile_the_provider_code(tmp_path, power_only):
    """The transfer cases reach the code under __has_include, so a provider
    header missing what that code calls fails them (#676)."""
    (case,) = [
        case
        for case in _build_cases()
        if case.case_id == "apollo510|rtt|helia-aot|transfer" + ("|power" if power_only else "")
    ]
    restored = _compile(_prepare_case_dir(case, tmp_path / "ok"), _part_define(case.vars))
    assert restored.returncode == 0, restored.stderr
    declaration = (
        "int32_t fake_nsx_transfer_bind("
        if power_only
        else "bool fake_nsx_transfer_can_sleep(void);"
    )
    header = case.headers["fake_nsx_transfer.h"]
    assert declaration in header
    case.headers = {
        **case.headers,
        "fake_nsx_transfer.h": header.replace(declaration, "int32_t hpx_removed_for_test("),
    }
    broken = _compile(_prepare_case_dir(case, tmp_path / "broken"), _part_define(case.vars))
    assert broken.returncode != 0
    assert ("fake_nsx_transfer_bind" if power_only else "fake_nsx_transfer_can_sleep") in (
        broken.stderr
    )


def test_stream_evidence_refuses_a_module_without_its_stream_facts(tmp_path):
    """profiling.stream_evidence fails closed on a context header without
    <p>_num_dma_units instead of silently skipping the poison and invalidate."""
    (case,) = [
        case
        for case in _build_cases()
        if case.case_id == "apollo510|rtt|helia-aot|transfer|stream-evidence"
    ]
    model = case.headers["fake_model.h"]
    assert "#define fake_num_dma_units" in model
    restored = _compile(_prepare_case_dir(case, tmp_path / "ok"), _part_define(case.vars))
    assert restored.returncode == 0, restored.stderr
    case.headers = {
        **case.headers,
        "fake_model.h": model.replace("#define fake_num_dma_units 3\n", ""),
    }
    broken = _compile(_prepare_case_dir(case, tmp_path / "broken"), _part_define(case.vars))
    assert broken.returncode != 0
    assert "profiling.stream_evidence binds a stream pool" in broken.stderr


@pytest.mark.parametrize("engine", FIXTURE_ENGINES)
def test_fixture_gate_rejects_missing_output_storage(tmp_path, engine):
    """The same compiler rejects a fixture-only undeclared output buffer."""
    text, headers = render_fixture("tcn", engine)
    case = _CompileCase(
        "fixture-regression", text, _common_kwargs("apollo510", "rtt"), headers=headers
    )
    declaration = "volatile uint8_t deployment_output[480];"
    assert declaration in case.text
    case.text = text.replace(declaration, "", 1)
    directory = _prepare_case_dir(case, tmp_path)
    broken = _compile(directory, _part_define(case.vars))
    assert broken.returncode != 0
    assert "deployment_output" in broken.stderr and "not declared" in broken.stderr
    case.text = text
    directory = _prepare_case_dir(case, tmp_path)
    restored = _compile(directory, _part_define(case.vars))
    assert restored.returncode == 0, restored.stderr


def test_compile_matrix_covers_fixture_render_arms():
    cases = [case for case in _build_cases() if case.case_id.startswith("fixture:")]
    assert {case.case_id for case in cases} == {
        f"fixture:{kind}|{engine}|{scope}"
        for kind, engine in FIXTURE_KIND_ENGINES
        for scope in FIXTURE_SCOPES
    }

    for case in cases:
        if not case.case_id.startswith("fixture:typed|"):
            continue
        assert "int main(" in case.text
        assert "static const uint8_t fixed_input_2[]" in case.text
        assert "std::memcpy(input_data_2, fixed_input_2, sizeof(fixed_input_2))" in case.text
        if "|helia-aot|" not in case.case_id:
            assert "kTfLiteInt32" in case.text and "data.i32" in case.text


@pytest.mark.parametrize("layout", ["legacy", "micro", "missing"])
@pytest.mark.parametrize("consumer", ["profile", "fixture"])
def test_schema_header_layouts(tmp_path, monkeypatch, layout, consumer):
    import sys

    stubs = tmp_path / "stubs"
    shutil.copytree(_STUB_DIR, stubs)
    legacy = "tensorflow/lite/schema/schema_generated.h"
    current = "tensorflow/lite/micro/schema/schema_generated.h"
    if layout != "legacy":
        source = stubs / legacy
        target = stubs / current
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        for header in stubs.rglob("*.h"):
            text = header.read_text()
            if legacy in text:
                header.write_text(text.replace(legacy, current))
        if layout == "missing":
            target.unlink()
    monkeypatch.setattr(sys.modules[__name__], "_STUB_DIR", stubs)
    if consumer == "profile":
        text, headers = _render("apollo510", "rtt", "litert"), {}
    else:
        text, headers = render_fixture("kws", "litert", "restore_and_invoke")
    case = _CompileCase(consumer, text, _common_kwargs("apollo510", "rtt"), headers=headers)
    result = _compile(_prepare_case_dir(case, tmp_path), _part_define(case.vars))
    if layout == "missing":
        assert result.returncode != 0
        assert "schema_generated.h" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("mode", ["timing", "overlap"])
def test_transfer_diagnostics_refuse_a_missing_provider_header(tmp_path, mode):
    case = next(
        c for c in _build_cases() if c.case_id == f"apollo510|rtt|helia-aot|transfer|{mode}"
    )
    directory = _prepare_case_dir(case, tmp_path)
    (directory / "fake_nsx_transfer.h").unlink()
    result = _compile(directory, _part_define(case.vars))
    assert result.returncode != 0
    assert "profiling.transfer_diagnostics requires the emitted DMA provider" in result.stderr
