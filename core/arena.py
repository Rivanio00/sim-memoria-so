"""Arena de memória real respaldada por mmap/madvise do Linux via ctypes.

Este módulo implementa a camada de alocação real em RAM usada pelo
``MemoryManager`` quando o simulador opera com backing físico (páginas padrão
de 4 KiB, Transparent Huge Pages via ``MADV_HUGEPAGE`` ou HugeTLB explícito
via ``MAP_HUGETLB``).

Não utiliza nenhuma dependência externa — apenas a biblioteca padrão do Python
(``ctypes``, ``os``, ``resource``) e chamadas diretas à ``libc``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import math
import mmap as _py_mmap
import os
import sys
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

# Constantes Linux (x86_64 / asm-generic)
PROT_READ = getattr(_py_mmap, "PROT_READ", 0x1)
PROT_WRITE = getattr(_py_mmap, "PROT_WRITE", 0x2)
MAP_PRIVATE = getattr(_py_mmap, "MAP_PRIVATE", 0x02)
MAP_ANONYMOUS = getattr(_py_mmap, "MAP_ANONYMOUS", 0x20)
MAP_HUGETLB = 0x40000
MAP_HUGE_SHIFT = 26
MAP_HUGE_2MB = 21 << MAP_HUGE_SHIFT

MADV_NORMAL = getattr(_py_mmap, "MADV_NORMAL", 0)
MADV_RANDOM = getattr(_py_mmap, "MADV_RANDOM", 1)
MADV_SEQUENTIAL = getattr(_py_mmap, "MADV_SEQUENTIAL", 2)
MADV_DONTNEED = getattr(_py_mmap, "MADV_DONTNEED", 4)
MADV_HUGEPAGE = getattr(_py_mmap, "MADV_HUGEPAGE", 14)
MADV_NOHUGEPAGE = getattr(_py_mmap, "MADV_NOHUGEPAGE", 15)

MAP_FAILED = ctypes.c_void_p(-1).value
DEFAULT_HUGEPAGE_SIZE = 2 * 1024 * 1024  # 2 MiB


class BackingMode(str, Enum):
    """Modo de respaldo físico da memória do simulador."""

    LOGICAL = "logical"    # Apenas metadados em Python (sem mmap)
    STANDARD = "standard"  # mmap anônimo com MADV_NOHUGEPAGE (páginas de 4 KiB)
    THP = "thp"            # mmap alinhado em 2 MiB + MADV_HUGEPAGE (Transparent Huge Pages)
    HUGETLB = "hugetlb"    # mmap explícito com MAP_HUGETLB (requer vm.nr_hugepages > 0)
    AUTO = "auto"          # Tenta MAP_HUGETLB; se indisponível, usa THP


class ArenaError(RuntimeError):
    """Erro genérico ao mapear ou manipular uma arena de memória real."""


class HugePagesUnavailableError(ArenaError):
    """Erro lançado quando MAP_HUGETLB não possui páginas reservadas disponíveis."""


def _load_libc() -> ctypes.CDLL:
    if sys.platform != "linux":
        raise ArenaError(
            f"Backing de memória com hugepages via mmap/madvise requer Linux "
            f"(plataforma atual: {sys.platform})."
        )
    libc_name = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(libc_name, use_errno=True)

    libc.mmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    libc.mmap.restype = ctypes.c_void_p

    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.munmap.restype = ctypes.c_int

    libc.madvise.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    libc.madvise.restype = ctypes.c_int

    libc.memset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
    libc.memset.restype = ctypes.c_void_p

    libc.memmove.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    libc.memmove.restype = ctypes.c_void_p

    return libc


_LIBC: Optional[ctypes.CDLL] = None


def _get_libc() -> ctypes.CDLL:
    global _LIBC
    if _LIBC is None:
        _LIBC = _load_libc()
    return _LIBC


def align_up(value: int, alignment: int) -> int:
    """Arredonda ``value`` para cima até o próximo múltiplo de ``alignment``."""
    if alignment <= 0:
        raise ValueError("Alinhamento deve ser positivo.")
    if value <= 0:
        return alignment
    return ((value + alignment - 1) // alignment) * alignment


def get_system_page_size() -> int:
    """Retorna o tamanho padrão da página do sistema em bytes (normalmente 4096)."""
    try:
        return int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, ValueError, OSError):
        return 4096


def get_hugepage_size() -> int:
    """Lê ``Hugepagesize`` em ``/proc/meminfo`` e devolve o valor em bytes."""
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("Hugepagesize:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            pass
    return DEFAULT_HUGEPAGE_SIZE


def get_hugepage_system_info() -> Dict[str, Any]:
    """Coleta informações de HugePages e THP disponíveis no kernel Linux."""
    info: Dict[str, Any] = {
        "page_size_bytes": get_system_page_size(),
        "hugepage_size_bytes": get_hugepage_size(),
        "hugepages_total": 0,
        "hugepages_free": 0,
        "hugepages_rsvd": 0,
        "hugepages_surp": 0,
        "anon_hugepages_kb": 0,
        "hugetlb_kb": 0,
        "thp_enabled": "unknown",
        "thp_defrag": "unknown",
    }

    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        key_map = {
            "HugePages_Total:": "hugepages_total",
            "HugePages_Free:": "hugepages_free",
            "HugePages_Rsvd:": "hugepages_rsvd",
            "HugePages_Surp:": "hugepages_surp",
            "AnonHugePages:": "anon_hugepages_kb",
            "Hugetlb:": "hugetlb_kb",
        }
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                for prefix, target_key in key_map.items():
                    if line.startswith(prefix):
                        parts = line.split()
                        if len(parts) >= 2:
                            info[target_key] = int(parts[1])
                        break
        except (OSError, ValueError):
            pass

    for path_str, target_key in (
        ("/sys/kernel/mm/transparent_hugepage/enabled", "thp_enabled"),
        ("/sys/kernel/mm/transparent_hugepage/defrag", "thp_defrag"),
    ):
        p = Path(path_str)
        if p.exists():
            try:
                info[target_key] = p.read_text(encoding="utf-8").strip()
            except OSError:
                pass

    return info


def read_vma_smaps(base_addr: int, length: int) -> Dict[str, int]:
    """
    Lê ``/proc/self/smaps`` e agrega estatísticas (em KiB) de todos os VMAs que
    intersectam o intervalo ``[base_addr, base_addr + length)``.
    """
    totals: Dict[str, int] = {
        "vma_count": 0,
        "size_kb": 0,
        "rss_kb": 0,
        "pss_kb": 0,
        "anon_hugepages_kb": 0,
        "hugetlb_kb": 0,
        "kernel_page_size_kb": 0,
        "mmu_page_size_kb": 0,
    }
    if base_addr <= 0 or length <= 0:
        return totals

    smaps_path = Path("/proc/self/smaps")
    if not smaps_path.exists():
        return totals

    target_start = base_addr
    target_end = base_addr + length
    in_target = False

    field_map = {
        "Size:": "size_kb",
        "Rss:": "rss_kb",
        "Pss:": "pss_kb",
        "AnonHugePages:": "anon_hugepages_kb",
        "Hugetlb:": "hugetlb_kb",
    }

    try:
        with smaps_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                first_token = line.split(None, 1)[0]
                if "-" in first_token and not first_token.endswith(":"):
                    start_hex, end_hex = first_token.split("-", 1)
                    try:
                        vma_start = int(start_hex, 16)
                        vma_end = int(end_hex, 16)
                    except ValueError:
                        in_target = False
                        continue
                    # Verifica interseção com [target_start, target_end)
                    in_target = vma_start < target_end and vma_end > target_start
                    if in_target:
                        totals["vma_count"] += 1
                    continue

                if not in_target:
                    continue

                if first_token in field_map:
                    parts = line.split()
                    if len(parts) >= 2:
                        totals[field_map[first_token]] += int(parts[1])
                elif first_token == "KernelPageSize:":
                    parts = line.split()
                    if len(parts) >= 2:
                        totals["kernel_page_size_kb"] = max(
                            totals["kernel_page_size_kb"], int(parts[1])
                        )
                elif first_token == "MMUPageSize:":
                    parts = line.split()
                    if len(parts) >= 2:
                        totals["mmu_page_size_kb"] = max(
                            totals["mmu_page_size_kb"], int(parts[1])
                        )
    except (OSError, ValueError):
        pass

    return totals


class MemoryArena:
    """
    Arena contígua em memória real mapeada via ``mmap(2)``.

    Mantém separação explícita entre:
    * ``logical_size``: tamanho solicitado pelo simulador (em bytes);
    * ``mapped_size``: tamanho efetivamente mapeado no kernel (arredondado para
      múltiplo de 4 KiB em ``STANDARD`` ou de 2 MiB em ``THP``/``HUGETLB``).
    """

    def __init__(
        self,
        logical_size: int,
        mode: BackingMode | str = BackingMode.STANDARD,
    ) -> None:
        if logical_size <= 0:
            raise ValueError("Tamanho da arena deve ser maior que zero.")

        if not isinstance(mode, BackingMode):
            try:
                mode = BackingMode(str(mode).lower())
            except ValueError as exc:
                raise ValueError(
                    f"Modo de backing inválido: '{mode}'. "
                    "Use standard, thp, hugetlb ou auto."
                ) from exc

        if mode is BackingMode.LOGICAL:
            raise ValueError("MemoryArena requer um modo físico (standard, thp, hugetlb ou auto).")

        self._libc = _get_libc()
        self.logical_size: int = logical_size
        self.requested_mode: BackingMode = mode
        self.effective_mode: BackingMode = mode
        self.page_size: int = get_system_page_size()
        self.hugepage_size: int = get_hugepage_size()
        self.base_addr: int = 0
        self.mapped_size: int = 0
        self._closed: bool = True

        self._allocate(mode)

    def _allocate(self, mode: BackingMode) -> None:
        if mode is BackingMode.STANDARD:
            self._map_standard()
            self.effective_mode = BackingMode.STANDARD
        elif mode is BackingMode.THP:
            self._map_thp()
            self.effective_mode = BackingMode.THP
        elif mode is BackingMode.HUGETLB:
            self._map_hugetlb()
            self.effective_mode = BackingMode.HUGETLB
        elif mode is BackingMode.AUTO:
            try:
                self._map_hugetlb()
                self.effective_mode = BackingMode.HUGETLB
            except HugePagesUnavailableError:
                self._map_thp()
                self.effective_mode = BackingMode.THP
        self._closed = False

    def _map_standard(self) -> None:
        mapped = align_up(self.logical_size, self.page_size)
        ctypes.set_errno(0)
        ptr = self._libc.mmap(
            None,
            mapped,
            PROT_READ | PROT_WRITE,
            MAP_PRIVATE | MAP_ANONYMOUS,
            -1,
            0,
        )
        if not ptr or ptr == MAP_FAILED:
            err = ctypes.get_errno()
            raise ArenaError(
                f"Falha em mmap (standard, {mapped} bytes): {os.strerror(err)} (errno={err})."
            )

        # Impede promoção automática para THP na linha de base de 4 KiB
        ctypes.set_errno(0)
        rc = self._libc.madvise(ptr, mapped, MADV_NOHUGEPAGE)
        if rc != 0:
            err = ctypes.get_errno()
            if err != errno.EINVAL:
                self._libc.munmap(ptr, mapped)
                raise ArenaError(
                    f"Falha em madvise(MADV_NOHUGEPAGE): {os.strerror(err)} (errno={err})."
                )

        self.base_addr = int(ptr)
        self.mapped_size = mapped

    def _map_thp(self) -> None:
        """
        Mapeia um intervalo alinhado exatamente no limite de 2 MiB e aplica
        ``madvise(MADV_HUGEPAGE)``.

        O over-allocation temporário + ``munmap`` das bordas não alinhadas
        garante um único VMA alinhado a ``hugepage_size``, permitindo promoção
        imediata de 100% da região para Transparent Huge Pages sem desperdício
        de espaço virtual.
        """
        huge = self.hugepage_size
        mapped = align_up(self.logical_size, huge)
        raw_len = mapped + huge

        ctypes.set_errno(0)
        raw_ptr = self._libc.mmap(
            None,
            raw_len,
            PROT_READ | PROT_WRITE,
            MAP_PRIVATE | MAP_ANONYMOUS,
            -1,
            0,
        )
        if not raw_ptr or raw_ptr == MAP_FAILED:
            err = ctypes.get_errno()
            raise ArenaError(
                f"Falha em mmap (thp, {raw_len} bytes): {os.strerror(err)} (errno={err})."
            )

        raw_addr = int(raw_ptr)
        aligned_addr = align_up(raw_addr, huge)
        prefix = aligned_addr - raw_addr
        suffix = (raw_addr + raw_len) - (aligned_addr + mapped)

        if prefix > 0:
            self._libc.munmap(raw_addr, prefix)
        if suffix > 0:
            self._libc.munmap(aligned_addr + mapped, suffix)

        ctypes.set_errno(0)
        rc = self._libc.madvise(aligned_addr, mapped, MADV_HUGEPAGE)
        if rc != 0:
            err = ctypes.get_errno()
            self._libc.munmap(aligned_addr, mapped)
            raise ArenaError(
                f"Falha em madvise(MADV_HUGEPAGE): {os.strerror(err)} (errno={err})."
            )

        self.base_addr = aligned_addr
        self.mapped_size = mapped

    def _map_hugetlb(self) -> None:
        huge = self.hugepage_size
        mapped = align_up(self.logical_size, huge)
        needed_pages = math.ceil(mapped / huge)

        flags = MAP_PRIVATE | MAP_ANONYMOUS | MAP_HUGETLB
        if huge == DEFAULT_HUGEPAGE_SIZE:
            flags |= MAP_HUGE_2MB

        ctypes.set_errno(0)
        ptr = self._libc.mmap(
            None,
            mapped,
            PROT_READ | PROT_WRITE,
            flags,
            -1,
            0,
        )
        if not ptr or ptr == MAP_FAILED:
            err = ctypes.get_errno()
            sys_info = get_hugepage_system_info()
            free_pages = sys_info.get("hugepages_free", 0)
            total_pages = sys_info.get("hugepages_total", 0)
            raise HugePagesUnavailableError(
                f"Não foi possível alocar {mapped} bytes ({needed_pages} hugepages de "
                f"{huge // (1024 * 1024)} MiB) via MAP_HUGETLB: {os.strerror(err)} "
                f"(errno={err}). Disponíveis no kernel: {free_pages}/{total_pages}. "
                f"Reserve com: sudo sysctl -w vm.nr_hugepages={max(needed_pages, total_pages + needed_pages)} "
                "ou use --backing thp."
            )

        self.base_addr = int(ptr)
        self.mapped_size = mapped

    # ------------------------------------------------------------------
    # Validação e operações em memória real
    # ------------------------------------------------------------------
    @property
    def is_closed(self) -> bool:
        return self._closed

    def _check_bounds(self, offset: int, size: int) -> None:
        if self._closed:
            raise ArenaError("Arena de memória já foi liberada (munmap).")
        if offset < 0 or size < 0 or offset + size > self.logical_size:
            raise IndexError(
                f"Intervalo fora dos limites da arena: offset={offset}, size={size}, "
                f"logical_size={self.logical_size}."
            )

    def fill(self, offset: int, size: int, byte_value: int = 0) -> None:
        """Preenche ``[offset, offset + size)`` via ``libc.memset``."""
        self._check_bounds(offset, size)
        if size == 0:
            return
        self._libc.memset(self.base_addr + offset, byte_value & 0xFF, size)

    def move(self, src_offset: int, dst_offset: int, size: int) -> None:
        """Move ``size`` bytes de ``src_offset`` para ``dst_offset`` via ``libc.memmove``."""
        self._check_bounds(src_offset, size)
        self._check_bounds(dst_offset, size)
        if size == 0 or src_offset == dst_offset:
            return
        self._libc.memmove(self.base_addr + dst_offset, self.base_addr + src_offset, size)

    def write(self, offset: int, data: bytes | bytearray | memoryview) -> None:
        """Escreve ``data`` diretamente na arena a partir de ``offset``."""
        raw = bytes(data) if not isinstance(data, (bytes, bytearray)) else data
        size = len(raw)
        self._check_bounds(offset, size)
        if size == 0:
            return
        ctypes.memmove(self.base_addr + offset, raw, size)

    def read(self, offset: int, size: int) -> bytes:
        """Lê ``size`` bytes diretamente da arena a partir de ``offset``."""
        self._check_bounds(offset, size)
        if size == 0:
            return b""
        return ctypes.string_at(self.base_addr + offset, size)

    def as_memoryview(self) -> memoryview:
        """Devolve um ``memoryview`` sem cópia sobre a região lógica da arena."""
        if self._closed:
            raise ArenaError("Arena de memória já foi liberada (munmap).")
        buf_type = ctypes.c_ubyte * self.logical_size
        return memoryview(buf_type.from_address(self.base_addr)).cast("B")

    def touch_stride(
        self,
        offset: int = 0,
        size: Optional[int] = None,
        stride: int = 4096,
        byte_value: int = 0x5A,
    ) -> int:
        """
        Toca 1 byte a cada ``stride`` bytes no intervalo indicado, retornando a
        quantidade de acessos executados. Útil para isolar custo de page faults
        sem saturar banda de escrita sequencial.
        """
        if size is None:
            size = self.logical_size - offset
        self._check_bounds(offset, size)
        if stride <= 0:
            raise ValueError("stride deve ser maior que zero.")
        if size == 0:
            return 0

        mv = self.as_memoryview()
        val = byte_value & 0xFF
        end = offset + size
        count = 0
        for pos in range(offset, end, stride):
            mv[pos] = val
            count += 1
        return count

    def advise(self, advice: int) -> None:
        """Aplica ``madvise(2)`` sobre toda a região mapeada da arena."""
        if self._closed:
            raise ArenaError("Arena de memória já foi liberada (munmap).")
        ctypes.set_errno(0)
        rc = self._libc.madvise(self.base_addr, self.mapped_size, advice)
        if rc != 0:
            err = ctypes.get_errno()
            raise ArenaError(
                f"Falha em madvise({advice}): {os.strerror(err)} (errno={err})."
            )

    def smaps_stats(self) -> Dict[str, int]:
        """Retorna métricas reais do kernel em ``/proc/self/smaps`` para esta arena."""
        if self._closed:
            return read_vma_smaps(0, 0)
        return read_vma_smaps(self.base_addr, self.mapped_size)

    def info(self) -> Dict[str, Any]:
        """Resumo estruturado da arena e do mapeamento no sistema operacional."""
        smaps = self.smaps_stats()
        return {
            "requested_mode": self.requested_mode.value,
            "effective_mode": self.effective_mode.value,
            "logical_size": self.logical_size,
            "mapped_size": self.mapped_size,
            "base_addr": hex(self.base_addr) if self.base_addr else None,
            "page_size": self.page_size,
            "hugepage_size": self.hugepage_size,
            "aligned_2mb": (self.base_addr % self.hugepage_size == 0) if self.base_addr else False,
            "smaps": smaps,
        }

    def close(self) -> None:
        """Libera o mapeamento via ``munmap(2)`` de forma idempotente."""
        if not self._closed and self.base_addr and self.mapped_size:
            self._libc.munmap(self.base_addr, self.mapped_size)
        self.base_addr = 0
        self.mapped_size = 0
        self._closed = True

    def __enter__(self) -> "MemoryArena":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
