"""Suíte de benchmarks comparando páginas padrão (4 KiB) vs HugePages (2 MiB).

Executa cargas reais sobre ``core.manager.MemoryManager`` respaldado por
``core.arena.MemoryArena`` (via ``ctypes`` + ``libc`` ``mmap``/``madvise``),
coletando:

* Tempo de relógio (``time.perf_counter``) e vazão (GiB/s ou ops/s);
* Page faults menores (``ru_minflt``) e tempo de CPU em modo kernel/usuário
  via ``resource.getrusage``;
* Prova de respaldo real no kernel lida diretamente de ``/proc/self/smaps``
  (``Rss``, ``AnonHugePages``, ``Hugetlb``, ``KernelPageSize``).

Uso:
    python -m benchmarks.bench_hugepages
    python -m benchmarks.bench_hugepages --sizes 64,128,256 --rounds 5
    python -m benchmarks.bench_hugepages --modes standard,thp,hugetlb --json benchmarks/results.json
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import random
import resource
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from core.arena import (
    BackingMode,
    HugePagesUnavailableError,
    get_hugepage_system_info,
)
from core.manager import MemoryManager
from core.models import DefragOption, FitAlg

MIB = 1024 * 1024


@dataclass
class TrialMetrics:
    wall_ms: float
    user_ms: float
    sys_ms: float
    minflt: int
    majflt: int
    rss_kb: int
    anon_hugepages_kb: int
    hugetlb_kb: int
    mapped_bytes: int
    extra: Dict[str, Any]


@dataclass
class WorkloadSummary:
    workload: str
    size_mib: int
    mode: str
    effective_mode: str
    rounds: int
    wall_median_ms: float
    wall_mean_ms: float
    wall_stdev_ms: float
    wall_min_ms: float
    wall_max_ms: float
    sys_median_ms: float
    user_median_ms: float
    minflt_median: float
    rss_kb: int
    anon_hugepages_kb: int
    hugetlb_kb: int
    hugepage_coverage_pct: float
    throughput_label: str
    throughput_value: float
    extra: Dict[str, Any]


def _measure_trial(fn: Callable[[], Dict[str, Any]]) -> TrialMetrics:
    gc.collect()
    r0 = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.perf_counter()
    info = fn()
    t1 = time.perf_counter()
    r1 = resource.getrusage(resource.RUSAGE_SELF)

    smaps = info.get("smaps", {})
    return TrialMetrics(
        wall_ms=(t1 - t0) * 1000.0,
        user_ms=(r1.ru_utime - r0.ru_utime) * 1000.0,
        sys_ms=(r1.ru_stime - r0.ru_stime) * 1000.0,
        minflt=max(0, r1.ru_minflt - r0.ru_minflt),
        majflt=max(0, r1.ru_majflt - r0.ru_majflt),
        rss_kb=int(smaps.get("rss_kb", 0)),
        anon_hugepages_kb=int(smaps.get("anon_hugepages_kb", 0)),
        hugetlb_kb=int(smaps.get("hugetlb_kb", 0)),
        mapped_bytes=int(info.get("mapped_bytes", 0)),
        extra={k: v for k, v in info.items() if k not in ("smaps", "mapped_bytes", "effective_mode")},
    )


def _summarize(
    workload: str,
    size_mib: int,
    mode: BackingMode,
    effective_mode: str,
    trials: List[TrialMetrics],
    throughput_fn: Callable[[float, Dict[str, Any]], tuple[str, float]],
) -> WorkloadSummary:
    walls = [t.wall_ms for t in trials]
    wall_med = statistics.median(walls)
    last = trials[-1]
    rss = max(last.rss_kb, 1)
    huge_kb = last.anon_hugepages_kb + last.hugetlb_kb
    coverage = min(100.0, (huge_kb / rss) * 100.0) if last.rss_kb > 0 else 0.0
    tp_label, tp_val = throughput_fn(wall_med, last.extra)

    return WorkloadSummary(
        workload=workload,
        size_mib=size_mib,
        mode=mode.value,
        effective_mode=effective_mode,
        rounds=len(trials),
        wall_median_ms=round(wall_med, 3),
        wall_mean_ms=round(statistics.mean(walls), 3),
        wall_stdev_ms=round(statistics.stdev(walls), 3) if len(walls) > 1 else 0.0,
        wall_min_ms=round(min(walls), 3),
        wall_max_ms=round(max(walls), 3),
        sys_median_ms=round(statistics.median([t.sys_ms for t in trials]), 3),
        user_median_ms=round(statistics.median([t.user_ms for t in trials]), 3),
        minflt_median=round(statistics.median([t.minflt for t in trials]), 1),
        rss_kb=last.rss_kb,
        anon_hugepages_kb=last.anon_hugepages_kb,
        hugetlb_kb=last.hugetlb_kb,
        hugepage_coverage_pct=round(coverage, 2),
        throughput_label=tp_label,
        throughput_value=round(tp_val, 3),
        extra=last.extra,
    )


# ----------------------------------------------------------------------
# Cargas de trabalho (workloads)
# ----------------------------------------------------------------------
def run_alloc_touch(size_mib: int, mode: BackingMode, rounds: int) -> WorkloadSummary:
    """
    Workload 1: Alocação completa + first-touch via MemoryManager.alloc.
    Divide a arena em blocos de 2 MiB e grava em toda a extensão de cada bloco
    (via libc.memset dentro de MemoryManager.alloc).
    """
    total_bytes = size_mib * MIB
    block_size = 2 * MIB
    n_blocks = total_bytes // block_size
    trials: List[TrialMetrics] = []
    effective = mode.value

    for _ in range(rounds):
        def _trial() -> Dict[str, Any]:
            nonlocal effective
            with MemoryManager(backing_mode=mode, touch_on_alloc=True) as mm:
                mm.init(total_bytes)
                for _ in range(n_blocks):
                    res = mm.alloc(block_size, FitAlg.FIRST)
                    assert res.event.error is None
                info = mm.backing_info()
                effective = info["effective_mode"]
                return {
                    "smaps": info["smaps"],
                    "mapped_bytes": info["mapped_size"],
                    "blocks": n_blocks,
                    "bytes_written": total_bytes,
                }
        trials.append(_measure_trial(_trial))

    def _tp(wall_ms: float, extra: Dict[str, Any]) -> tuple[str, float]:
        gib = extra["bytes_written"] / (1024 ** 3)
        return ("GiB/s", gib / (wall_ms / 1000.0) if wall_ms > 0 else 0.0)

    return _summarize("alloc_touch", size_mib, mode, effective, trials, _tp)


def run_page_fault_stride(size_mib: int, mode: BackingMode, rounds: int) -> WorkloadSummary:
    """
    Workload 2: Isolamento de page faults (1 byte a cada 4 KiB).
    Aloca a arena sem pré-preencher (touch_on_alloc=False) e toca exatamente 1
    byte por página de 4 KiB, evidenciando o custo puro de tratamento de faltas
    de página no kernel Linux.
    """
    total_bytes = size_mib * MIB
    trials: List[TrialMetrics] = []
    effective = mode.value

    for _ in range(rounds):
        def _trial() -> Dict[str, Any]:
            nonlocal effective
            with MemoryManager(backing_mode=mode, touch_on_alloc=False) as mm:
                mm.init(total_bytes)
                res = mm.alloc(total_bytes, FitAlg.FIRST)
                assert res.event.error is None
                assert mm.arena is not None
                touches = mm.arena.touch_stride(0, total_bytes, stride=4096, byte_value=0x5A)
                info = mm.backing_info()
                effective = info["effective_mode"]
                return {
                    "smaps": info["smaps"],
                    "mapped_bytes": info["mapped_size"],
                    "pages_touched": touches,
                }
        trials.append(_measure_trial(_trial))

    def _tp(wall_ms: float, extra: Dict[str, Any]) -> tuple[str, float]:
        kops = (extra["pages_touched"] / 1000.0) / (wall_ms / 1000.0) if wall_ms > 0 else 0.0
        return ("k-pages/s", kops)

    return _summarize("page_fault_stride", size_mib, mode, effective, trials, _tp)


def run_defrag_compaction(size_mib: int, mode: BackingMode, rounds: int) -> WorkloadSummary:
    """
    Workload 3: Fragmentação + compactação real (defrag END / INIT / OPT).
    Aloca blocos de 2 MiB, libera metade deles intercaladamente (50% de
    fragmentação externa) e cronometra o ciclo de compactação com cópia física
    real (libc.memmove), validando a integridade dos dados movidos.
    """
    total_bytes = size_mib * MIB
    block_size = 2 * MIB
    n_blocks = total_bytes // block_size
    trials: List[TrialMetrics] = []
    effective = mode.value

    for _ in range(rounds):
        with MemoryManager(backing_mode=mode, touch_on_alloc=True) as mm:
            mm.init(total_bytes)
            for _ in range(n_blocks):
                mm.alloc(block_size, FitAlg.FIRST)
            # Libera blocos pares para criar n_blocks/2 buracos intercalados
            for bid in range(2, n_blocks + 1, 2):
                mm.free_id(bid)

            def _trial() -> Dict[str, Any]:
                nonlocal effective
                r_end = mm.defrag(DefragOption.END)
                r_init = mm.defrag(DefragOption.INIT)
                r_opt = mm.defrag(DefragOption.OPT)
                displaced = (
                    r_end.event.displaced_bytes
                    + r_init.event.displaced_bytes
                    + r_opt.event.displaced_bytes
                )
                # Verifica integridade do primeiro e último byte de cada bloco sobrevivente
                for blk in mm.blocks:
                    if blk.free or blk.id is None:
                        continue
                    tag = mm.block_tag_byte(blk.id)
                    head = mm.read_block(blk.id, size=1, offset=0)[0]
                    tail = mm.read_block(blk.id, size=1, offset=blk.size - 1)[0]
                    if head != tag or tail != tag:
                        raise AssertionError(
                            f"Corrupção detectada no bloco id={blk.id} após defrag!"
                        )
                info = mm.backing_info()
                effective = info["effective_mode"]
                return {
                    "smaps": info["smaps"],
                    "mapped_bytes": info["mapped_size"],
                    "displaced_bytes": displaced,
                    "moved_blocks": (
                        r_end.event.moved_blocks_count
                        + r_init.event.moved_blocks_count
                        + r_opt.event.moved_blocks_count
                    ),
                }

            trials.append(_measure_trial(_trial))

    def _tp(wall_ms: float, extra: Dict[str, Any]) -> tuple[str, float]:
        gib = extra["displaced_bytes"] / (1024 ** 3)
        return ("GiB/s", gib / (wall_ms / 1000.0) if wall_ms > 0 else 0.0)

    return _summarize("defrag_compaction", size_mib, mode, effective, trials, _tp)


def run_random_tlb_probe(
    size_mib: int,
    mode: BackingMode,
    rounds: int,
    accesses: int = 120_000,
) -> WorkloadSummary:
    """
    Workload 4: Acesso pseudoaleatório em páginas de 4 KiB (pressão na TLB).
    Pré-carrega toda a arena (0 page faults na janela medida) e executa
    ``accesses`` leituras/escritas aleatórias espalhadas por toda a arena.
    """
    total_bytes = size_mib * MIB
    n_pages = total_bytes // 4096
    rng = random.Random(42)
    offsets = [rng.randrange(0, n_pages) * 4096 for _ in range(accesses)]
    trials: List[TrialMetrics] = []
    effective = mode.value

    with MemoryManager(backing_mode=mode, touch_on_alloc=True) as mm:
        mm.init(total_bytes)
        mm.alloc(total_bytes, FitAlg.FIRST)
        assert mm.arena is not None
        mv = mm.arena.as_memoryview()

        for _ in range(rounds):
            def _trial() -> Dict[str, Any]:
                nonlocal effective
                acc = 0
                for off in offsets:
                    v = mv[off]
                    mv[off] = (v + 1) & 0xFF
                    acc += v
                info = mm.backing_info()
                effective = info["effective_mode"]
                return {
                    "smaps": info["smaps"],
                    "mapped_bytes": info["mapped_size"],
                    "accesses": accesses,
                    "checksum": acc,
                }

            trials.append(_measure_trial(_trial))

    def _tp(wall_ms: float, extra: Dict[str, Any]) -> tuple[str, float]:
        mops = (extra["accesses"] / 1_000_000.0) / (wall_ms / 1000.0) if wall_ms > 0 else 0.0
        return ("M-ops/s", mops)

    return _summarize("random_tlb_probe", size_mib, mode, effective, trials, _tp)


def run_mixed_algorithms(size_mib: int, mode: BackingMode, rounds: int) -> WorkloadSummary:
    """
    Workload 5: Simulação completa combinando First, Best, Worst, Next Fit e Defrag OPT.
    Exercita o fluxo completo do simulador em escala real (dezenas/centenas de MiB).
    """
    total_bytes = size_mib * MIB
    unit = MIB  # blocos de 1 a 4 MiB
    algs = (FitAlg.FIRST, FitAlg.BEST, FitAlg.WORST, FitAlg.NEXT)
    trials: List[TrialMetrics] = []
    effective = mode.value

    for _ in range(rounds):
        def _trial() -> Dict[str, Any]:
            nonlocal effective
            rng = random.Random(1337)
            with MemoryManager(backing_mode=mode, touch_on_alloc=True) as mm:
                mm.init(total_bytes)
                active_ids: List[int] = []
                ops = 0

                # Fase 1: preenche ~80% da arena alternando os 4 algoritmos
                target_bytes = int(total_bytes * 0.80)
                allocated_so_far = 0
                step = 0
                while allocated_so_far + 4 * unit <= target_bytes:
                    sz = rng.choice((1, 2, 3, 4)) * unit
                    alg = algs[step % len(algs)]
                    res = mm.alloc(sz, alg)
                    ops += 1
                    if res.event.error is None:
                        active_ids.append(res.event.affected_blocks[0]["id"])
                        allocated_so_far += sz
                    step += 1

                # Fase 2: libera 40% dos blocos aleatoriamente (fragmentação)
                to_free = rng.sample(active_ids, k=max(1, len(active_ids) * 2 // 5))
                for bid in to_free:
                    mm.free_id(bid)
                    active_ids.remove(bid)
                    ops += 1

                # Fase 3: realoca com os 4 algoritmos nos buracos criados
                for idx in range(len(to_free)):
                    sz = rng.choice((1, 2)) * unit
                    alg = algs[idx % len(algs)]
                    res = mm.alloc(sz, alg)
                    ops += 1
                    if res.event.error is None:
                        active_ids.append(res.event.affected_blocks[0]["id"])

                # Fase 4: compactação ótima (OPT)
                defrag_res = mm.defrag(DefragOption.OPT)
                ops += 1

                info = mm.backing_info()
                effective = info["effective_mode"]
                return {
                    "smaps": info["smaps"],
                    "mapped_bytes": info["mapped_size"],
                    "operations": ops,
                    "defrag_moved_blocks": defrag_res.event.moved_blocks_count,
                    "defrag_displaced_bytes": defrag_res.event.displaced_bytes,
                }

        trials.append(_measure_trial(_trial))

    def _tp(wall_ms: float, extra: Dict[str, Any]) -> tuple[str, float]:
        ops_s = extra["operations"] / (wall_ms / 1000.0) if wall_ms > 0 else 0.0
        return ("ops/s", ops_s)

    return _summarize("mixed_algorithms", size_mib, mode, effective, trials, _tp)


WORKLOAD_RUNNERS = {
    "alloc_touch": run_alloc_touch,
    "page_fault_stride": run_page_fault_stride,
    "defrag_compaction": run_defrag_compaction,
    "random_tlb_probe": run_random_tlb_probe,
    "mixed_algorithms": run_mixed_algorithms,
}


def _host_metadata() -> Dict[str, Any]:
    cpu_model = "unknown"
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break

    mem_total_kb = 0
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_kb = int(line.split()[1])
                break

    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count(),
        "mem_total_gib": round(mem_total_kb / (1024 * 1024), 2),
        "hugepages_system": get_hugepage_system_info(),
    }


def _print_report(
    summaries: List[WorkloadSummary],
    skipped: List[Dict[str, Any]],
    host: Dict[str, Any],
) -> None:
    print("=" * 108)
    print("BENCHMARK DE MEMÓRIA: PÁGINAS PADRÃO (4 KiB) vs HUGEPAGES (2 MiB)")
    print("=" * 108)
    hp = host["hugepages_system"]
    print(
        f"Host: {host['cpu_model']} ({host['cpu_count']} threads, {host['mem_total_gib']} GiB RAM) | "
        f"Linux {host['kernel']} ({host['arch']}) | Python {host['python']}"
    )
    print(
        f"Kernel HugePages: size={hp['hugepage_size_bytes'] // 1024} kB | "
        f"livres/total={hp['hugepages_free']}/{hp['hugepages_total']} | "
        f"THP={hp['thp_enabled']}"
    )
    print("-" * 108)

    # Índice de linha de base (standard) para calcular speedup
    baseline_map: Dict[tuple[str, int], WorkloadSummary] = {
        (s.workload, s.size_mib): s for s in summaries if s.mode == BackingMode.STANDARD.value
    }

    header = (
        f"{'Workload':<19} {'Arena':>7} {'Modo':<9} "
        f"{'Mediana(ms)':>11} {'Sys(ms)':>8} {'MinFlt':>9} "
        f"{'Huge%':>7} {'Vazão':>16} {'Speedup':>9}"
    )
    print(header)
    print("-" * 108)

    for s in summaries:
        base = baseline_map.get((s.workload, s.size_mib))
        if base is not None and s.wall_median_ms > 0:
            speedup = f"{base.wall_median_ms / s.wall_median_ms:.2f}x"
        else:
            speedup = "-"
        tp_str = f"{s.throughput_value:.2f} {s.throughput_label}"
        print(
            f"{s.workload:<19} {s.size_mib:>4}MiB {s.effective_mode:<9} "
            f"{s.wall_median_ms:>11.2f} {s.sys_median_ms:>8.2f} {s.minflt_median:>9.0f} "
            f"{s.hugepage_coverage_pct:>6.1f}% {tp_str:>16} {speedup:>9}"
        )

    if skipped:
        print("-" * 108)
        print("Modos ignorados por indisponibilidade no kernel:")
        for item in skipped:
            print(f"  * {item['mode']} ({item['size_mib']} MiB): {item['reason']}")
    print("=" * 108)


def run_benchmark_suite(
    sizes_mib: Sequence[int],
    modes: Sequence[BackingMode],
    workloads: Sequence[str],
    rounds: int,
) -> Dict[str, Any]:
    host = _host_metadata()
    summaries: List[WorkloadSummary] = []
    skipped: List[Dict[str, Any]] = []

    for size_mib in sizes_mib:
        for workload_name in workloads:
            runner = WORKLOAD_RUNNERS[workload_name]
            for mode in modes:
                try:
                    summary = runner(size_mib, mode, rounds)
                    summaries.append(summary)
                except HugePagesUnavailableError as exc:
                    if not any(
                        s["mode"] == mode.value and s["size_mib"] == size_mib
                        for s in skipped
                    ):
                        skipped.append({
                            "mode": mode.value,
                            "size_mib": size_mib,
                            "reason": str(exc),
                        })

    baseline_map = {
        (s.workload, s.size_mib): s for s in summaries if s.mode == BackingMode.STANDARD.value
    }
    comparisons: List[Dict[str, Any]] = []
    for s in summaries:
        if s.mode == BackingMode.STANDARD.value:
            continue
        base = baseline_map.get((s.workload, s.size_mib))
        if base is None:
            continue
        speedup = base.wall_median_ms / s.wall_median_ms if s.wall_median_ms > 0 else 0.0
        minflt_ratio = (
            base.minflt_median / s.minflt_median
            if s.minflt_median > 0
            else (float("inf") if base.minflt_median > 0 else 1.0)
        )
        comparisons.append({
            "workload": s.workload,
            "size_mib": s.size_mib,
            "baseline_mode": base.effective_mode,
            "hugepage_mode": s.effective_mode,
            "baseline_wall_ms": base.wall_median_ms,
            "hugepage_wall_ms": s.wall_median_ms,
            "speedup": round(speedup, 3),
            "wall_reduction_pct": round((1.0 - s.wall_median_ms / base.wall_median_ms) * 100.0, 2)
            if base.wall_median_ms > 0
            else 0.0,
            "baseline_minflt": base.minflt_median,
            "hugepage_minflt": s.minflt_median,
            "minflt_reduction_factor": round(minflt_ratio, 1)
            if minflt_ratio != float("inf")
            else None,
            "baseline_sys_ms": base.sys_median_ms,
            "hugepage_sys_ms": s.sys_median_ms,
        })

    return {
        "host": host,
        "config": {
            "sizes_mib": list(sizes_mib),
            "modes": [m.value for m in modes],
            "workloads": list(workloads),
            "rounds": rounds,
        },
        "results": [asdict(s) for s in summaries],
        "comparisons": comparisons,
        "skipped": skipped,
        "_summaries": summaries,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.bench_hugepages",
        description="Compara desempenho do simulador com páginas de 4 KiB vs HugePages de 2 MiB.",
    )
    parser.add_argument(
        "--sizes",
        default="64,128,256",
        help="Tamanhos da arena em MiB separados por vírgula (padrão: 64,128,256).",
    )
    parser.add_argument(
        "--modes",
        default="standard,thp,hugetlb",
        help="Modos de backing separados por vírgula (padrão: standard,thp,hugetlb).",
    )
    parser.add_argument(
        "--workloads",
        default=",".join(WORKLOAD_RUNNERS.keys()),
        help=f"Workloads a executar (opções: {', '.join(WORKLOAD_RUNNERS.keys())}).",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=5,
        help="Número de repetições por teste para mediana/desvio-padrão (padrão: 5).",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="Caminho opcional para salvar o relatório estruturado em JSON.",
    )
    args = parser.parse_args(argv)

    sizes = [int(x.strip()) for x in args.sizes.split(",") if x.strip()]
    modes = [BackingMode(x.strip().lower()) for x in args.modes.split(",") if x.strip()]
    workloads = [x.strip() for x in args.workloads.split(",") if x.strip()]

    for wl in workloads:
        if wl not in WORKLOAD_RUNNERS:
            parser.error(f"Workload desconhecido: '{wl}'. Opções: {', '.join(WORKLOAD_RUNNERS.keys())}.")

    payload = run_benchmark_suite(sizes, modes, workloads, args.rounds)
    summaries = payload.pop("_summaries")
    _print_report(summaries, payload["skipped"], payload["host"])

    if args.json_path:
        out_path = Path(args.json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Resultados salvos em: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
