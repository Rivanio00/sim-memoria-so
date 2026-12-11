import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

from benchmarks.bench_hugepages import run_benchmark_suite
from cli.main import MemoryCLI, main as cli_main
from core.arena import (
    ArenaError,
    BackingMode,
    HugePagesUnavailableError,
    MemoryArena,
    align_up,
    get_hugepage_size,
    get_hugepage_system_info,
    get_system_page_size,
)
from core.manager import MemoryManager
from core.models import DefragOption, FitAlg

MIB = 1024 * 1024


@unittest.skipUnless(sys.platform == "linux", "Backing via mmap/HugePages requer Linux")
class TestMemoryArena(unittest.TestCase):
    def test_align_up_and_system_info(self):
        self.assertEqual(align_up(1, 4096), 4096)
        self.assertEqual(align_up(4096, 4096), 4096)
        self.assertEqual(align_up(4097, 4096), 8192)
        self.assertGreaterEqual(get_system_page_size(), 4096)
        self.assertGreaterEqual(get_hugepage_size(), 2 * MIB)

        sys_info = get_hugepage_system_info()
        self.assertIn("hugepages_total", sys_info)
        self.assertIn("thp_enabled", sys_info)

    def test_standard_arena_rw_move_and_smaps(self):
        with MemoryArena(4 * MIB, BackingMode.STANDARD) as arena:
            self.assertEqual(arena.effective_mode, BackingMode.STANDARD)
            self.assertEqual(arena.mapped_size, 4 * MIB)

            arena.fill(0, 4 * MIB, 0x33)
            arena.write(100, b"Sistemas Operacionais")
            self.assertEqual(arena.read(100, 21), b"Sistemas Operacionais")

            # Teste de sobreposição à direita e à esquerda via memmove
            arena.move(100, 105, 21)
            self.assertEqual(arena.read(105, 21), b"Sistemas Operacionais")
            arena.move(105, 100, 21)
            self.assertEqual(arena.read(100, 21), b"Sistemas Operacionais")

            # memoryview sem cópia reflete diretamente a arena
            mv = arena.as_memoryview()
            mv[0] = 0x7F
            self.assertEqual(arena.read(0, 1), b"\x7f")

            # Limites inválidos
            with self.assertRaises(IndexError):
                arena.read(4 * MIB, 1)
            with self.assertRaises(IndexError):
                arena.write(-1, b"x")

            smaps = arena.smaps_stats()
            self.assertGreaterEqual(smaps["rss_kb"], 4096)
            self.assertEqual(smaps["anon_hugepages_kb"], 0)

        # Após sair do contexto, a arena está fechada
        self.assertTrue(arena.is_closed)
        arena.close()  # idempotente
        with self.assertRaises(ArenaError):
            arena.read(0, 1)

    def test_thp_arena_alignment_and_promotion(self):
        with MemoryArena(4 * MIB, BackingMode.THP) as arena:
            self.assertEqual(arena.effective_mode, BackingMode.THP)
            self.assertEqual(arena.base_addr % arena.hugepage_size, 0)
            self.assertEqual(arena.mapped_size, 4 * MIB)

            arena.fill(0, 4 * MIB, 0xAB)
            self.assertEqual(arena.read(0, 4), b"\xab\xab\xab\xab")

            sys_info = get_hugepage_system_info()
            smaps = arena.smaps_stats()
            self.assertGreaterEqual(smaps["rss_kb"], 4096)
            if "[never]" not in sys_info["thp_enabled"]:
                self.assertGreater(smaps["anon_hugepages_kb"], 0)

    def test_auto_mode_succeeds(self):
        with MemoryArena(2 * MIB, BackingMode.AUTO) as arena:
            self.assertIn(arena.effective_mode, (BackingMode.HUGETLB, BackingMode.THP))
            arena.touch_stride(0, 2 * MIB, stride=4096, byte_value=0x11)
            self.assertEqual(arena.read(0, 1), b"\x11")

    def test_hugetlb_mode_allocates_or_explains_missing_pages(self):
        sys_info = get_hugepage_system_info()
        if sys_info["hugepages_free"] >= 1:
            with MemoryArena(2 * MIB, BackingMode.HUGETLB) as arena:
                self.assertEqual(arena.effective_mode, BackingMode.HUGETLB)
                arena.fill(0, 2 * MIB, 0x55)
                self.assertGreaterEqual(arena.smaps_stats()["hugetlb_kb"], 2048)
        else:
            with self.assertRaises(HugePagesUnavailableError) as ctx:
                MemoryArena(2 * MIB, BackingMode.HUGETLB)
            self.assertIn("vm.nr_hugepages", str(ctx.exception))


@unittest.skipUnless(sys.platform == "linux", "Backing via mmap/HugePages requer Linux")
class TestBackedMemoryManager(unittest.TestCase):
    def _verify_defrag_preserves_bytes(self, mode: BackingMode, option: DefragOption):
        with MemoryManager(backing_mode=mode, touch_on_alloc=True) as mm:
            mm.init(8 * MIB)
            # Cria 6 blocos de 1 MiB e libera os blocos 2 e 4 para fragmentar
            for _ in range(6):
                res = mm.alloc(MIB, FitAlg.FIRST)
                self.assertIsNone(res.event.error)

            # Grava cabeçalhos/rodapés únicos em cada bloco sobrevivente
            payloads = {}
            for bid in (1, 3, 5, 6):
                head = f"HEAD-{bid:02d}".encode()
                tail = f"TAIL-{bid:02d}".encode()
                mm.write_block(bid, head, offset=0)
                mm.write_block(bid, tail, offset=MIB - len(tail))
                payloads[bid] = (head, tail)

            mm.free_id(2)
            mm.free_id(4)

            defrag_res = mm.defrag(option)
            self.assertIsNone(defrag_res.event.error)
            self.assertGreater(defrag_res.event.moved_blocks_count, 0)

            for bid, (head, tail) in payloads.items():
                self.assertEqual(mm.read_block(bid, len(head), offset=0), head)
                self.assertEqual(mm.read_block(bid, len(tail), offset=MIB - len(tail)), tail)
                # Verifica também byte interno preenchido automaticamente no alloc
                mid = mm.read_block(bid, 1, offset=MIB // 2)[0]
                self.assertEqual(mid, mm.block_tag_byte(bid))

    def test_defrag_preserves_real_memory_bytes_all_modes(self):
        for mode in (BackingMode.STANDARD, BackingMode.THP):
            for opt in (DefragOption.END, DefragOption.INIT, DefragOption.OPT):
                with self.subTest(mode=mode.value, option=opt.value):
                    self._verify_defrag_preserves_bytes(mode, opt)

    def test_logical_mode_rejects_raw_rw(self):
        mm = MemoryManager(backing_mode=BackingMode.LOGICAL)
        mm.init(64)
        mm.alloc(16, FitAlg.FIRST)
        with self.assertRaises(RuntimeError):
            mm.write_block(1, b"abc")
        with self.assertRaises(RuntimeError):
            mm.read_block(1)

    def test_reinit_replaces_arena_cleanly(self):
        with MemoryManager(backing_mode=BackingMode.THP) as mm:
            mm.init(2 * MIB)
            first_arena = mm.arena
            self.assertIsNotNone(first_arena)
            mm.init(4 * MIB)
            self.assertTrue(first_arena.is_closed)
            self.assertIsNotNone(mm.arena)
            self.assertEqual(mm.arena.logical_size, 4 * MIB)

    def test_cli_backing_command_and_scaled_map(self):
        out = io.StringIO()
        with MemoryManager(backing_mode=BackingMode.THP) as mm:
            cli = MemoryCLI(manager=mm, out=out)
            cli.execute_line(f"init {4 * MIB}")
            cli.execute_line(f"alloc {2 * MIB} first")
            cli.execute_line("backing")
            cli.execute_line("show")

        text = out.getvalue()
        self.assertIn("backing=thp", text)
        self.assertIn("== Backing de Memória (Linux mmap / HugePages) ==", text)
        self.assertIn("escala reduzida: 64 colunas", text)
        self.assertIn("Backing físico: thp", text)

    def test_cli_main_flags_with_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "hp.cmd"
            script.write_text(
                f"init {4 * MIB}\nalloc {2 * MIB} first\nbacking\nEOF\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--hugepages", "--no-echo", str(script)])
            self.assertEqual(rc, 0)
            self.assertIn("Modo solicitado: auto", buf.getvalue())

    def test_benchmark_suite_smoke(self):
        payload = run_benchmark_suite(
            sizes_mib=[4],
            modes=[BackingMode.STANDARD, BackingMode.THP],
            workloads=["alloc_touch", "defrag_compaction"],
            rounds=1,
        )
        self.assertEqual(len(payload["results"]), 4)
        self.assertEqual(len(payload["comparisons"]), 2)


if __name__ == "__main__":
    unittest.main()
