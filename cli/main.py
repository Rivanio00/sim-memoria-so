"""Interface de linha de comando (CLI) do simulador de memória.

A CLI é apenas uma camada de apresentação: toda a lógica de alocação,
coalescência e desfragmentação fica em ``core/``. Este módulo cuida de:

* ler comandos do teclado (modo interativo) ou de um roteiro ``.cmd``;
* chamar ``core.runner.execute_command_line`` para os comandos mutadores;
* formatar o mapa, os blocos ativos, as estatísticas e o resumo do defrag.

Uso:
    .venv/bin/python -m cli.main                  # modo interativo
    .venv/bin/python -m cli.main roteiro.cmd      # executa um roteiro
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, TextIO

from core.arena import BackingMode, get_hugepage_system_info
from core.manager import MemoryManager
from core.models import StepResult
from core.runner import execute_command_line

MAX_EXACT_MAP_BYTES = 256
SCALED_MAP_WIDTH = 64


class MemoryCLI:
    """Sessão de CLI com um ``MemoryManager`` e um fluxo de saída."""

    def __init__(
        self,
        manager: Optional[MemoryManager] = None,
        out: Optional[TextIO] = None,
    ) -> None:
        self.manager = manager if manager is not None else MemoryManager()
        self.out = out if out is not None else sys.stdout
        self.echo_commands = True

    # ------------------------------------------------------------------
    # Saída formatada
    # ------------------------------------------------------------------
    def _usage_line(self) -> str:
        """Linha de uso físico: '#' para cada byte ocupado, '.' para livre."""
        cells = []
        for block in self.manager.blocks:
            cells.append(("." if block.free else "#") * block.size)
        return "[" + "".join(cells) + "]"

    def _ids_line(self) -> str:
        """
        Linha de identificadores, com um caractere por byte.

        Como a linha tem exatamente um caractere por byte, ids com mais de um
        dígito são representados pelo seu último dígito (ex.: id=12 -> '2').
        Os blocos livres continuam representados por '.'.
        """
        cells = []
        for block in self.manager.blocks:
            if block.free:
                cells.append("." * block.size)
            else:
                cells.append(str(block.id)[-1] * block.size)
        return "[" + "".join(cells) + "]"

    def _scaled_map_lines(self, width: int = SCALED_MAP_WIDTH) -> tuple[str, str]:
        """Resumo proporcional para arenas grandes (ex.: dezenas/centenas de MiB)."""
        total = self.manager.total_size
        usage_chars = []
        id_chars = []
        for col in range(width):
            seg_start = (col * total) // width
            seg_end = ((col + 1) * total) // width
            if seg_end <= seg_start:
                seg_end = seg_start + 1
            best_block = None
            best_overlap = 0
            for block in self.manager.blocks:
                if block.free:
                    continue
                overlap = min(block.end, seg_end) - max(block.start, seg_start)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_block = block
            if best_block is None:
                usage_chars.append(".")
                id_chars.append(".")
            else:
                usage_chars.append("#")
                id_chars.append(str(best_block.id)[-1])
        return "[" + "".join(usage_chars) + "]", "[" + "".join(id_chars) + "]"

    def print_map(self) -> None:
        total = self.manager.total_size
        if total <= MAX_EXACT_MAP_BYTES:
            separator = "-" * (total + 2)
            print(f"Mapa de Memória ({total} bytes)", file=self.out)
            print(separator, file=self.out)
            print(self._usage_line(), file=self.out)
            print(self._ids_line(), file=self.out)
            print(separator, file=self.out)
            return

        usage_line, ids_line = self._scaled_map_lines(SCALED_MAP_WIDTH)
        separator = "-" * (SCALED_MAP_WIDTH + 2)
        bytes_per_col = total / SCALED_MAP_WIDTH
        print(
            f"Mapa de Memória ({total} bytes — escala reduzida: "
            f"{SCALED_MAP_WIDTH} colunas, ~{bytes_per_col:,.0f} B/coluna)",
            file=self.out,
        )
        print(separator, file=self.out)
        print(usage_line, file=self.out)
        print(ids_line, file=self.out)
        print(separator, file=self.out)

    def print_active_blocks(self) -> None:
        active = [b for b in self.manager.blocks if not b.free]
        if not active:
            print("Blocos ativos: (nenhum)", file=self.out)
            return
        parts = [
            f"[id={b.id}] @{b.start} +{b.size}B (usado={b.size}B)"
            for b in active
        ]
        print("Blocos ativos: " + " | ".join(parts), file=self.out)

    def print_stats(self) -> None:
        st = self.manager.stats()
        print("== Estatísticas ==", file=self.out)
        print(f"Tamanho total: {st.total_size} bytes", file=self.out)
        print(
            f"Ocupado: {st.used_bytes} bytes | Livre: {st.free_bytes} bytes",
            file=self.out,
        )
        print(f"Buracos (fragmentação externa): {st.holes_count}", file=self.out)
        print(f"Maior buraco livre: {st.largest_hole} bytes", file=self.out)
        print(f"Uso efetivo: {st.effective_usage:.2f}%", file=self.out)
        if self.manager.arena is not None:
            info = self.manager.backing_info()
            smaps = info["smaps"]
            print(
                f"Backing físico: {info['effective_mode']} "
                f"(solicitado={info['requested_mode']}, "
                f"mapeado={info['mapped_size'] / (1024 * 1024):.2f} MiB, "
                f"RSS={smaps['rss_kb'] / 1024:.2f} MiB, "
                f"AnonHugePages={smaps['anon_hugepages_kb'] / 1024:.2f} MiB, "
                f"Hugetlb={smaps['hugetlb_kb'] / 1024:.2f} MiB)",
                file=self.out,
            )

    def print_backing(self) -> None:
        """Exibe o estado detalhado do backing físico (mmap/HugePages) e do kernel."""
        info = self.manager.backing_info()
        sys_info = get_hugepage_system_info()
        print("== Backing de Memória (Linux mmap / HugePages) ==", file=self.out)
        print(
            f"Modo solicitado: {info['requested_mode']} | "
            f"Modo efetivo: {info['effective_mode']}",
            file=self.out,
        )
        if info["active"]:
            smaps = info["smaps"]
            print(
                f"Endereço base: {info['base_addr']} "
                f"(alinhado 2 MiB: {'sim' if info['aligned_2mb'] else 'não'})",
                file=self.out,
            )
            print(
                f"Tamanho lógico: {info['logical_size']} bytes | "
                f"Mapeado no kernel: {info['mapped_size']} bytes",
                file=self.out,
            )
            print(
                f"smaps -> RSS: {smaps['rss_kb']} kB | "
                f"AnonHugePages: {smaps['anon_hugepages_kb']} kB | "
                f"Hugetlb: {smaps['hugetlb_kb']} kB | "
                f"KernelPageSize: {smaps['kernel_page_size_kb']} kB",
                file=self.out,
            )
        else:
            print("Arena física: inativa (modo lógico ou memória ainda não inicializada).", file=self.out)
        print(
            f"Sistema -> PageSize: {sys_info['page_size_bytes']} B | "
            f"Hugepagesize: {sys_info['hugepage_size_bytes'] // 1024} kB | "
            f"HugePages livres/total: {sys_info['hugepages_free']}/{sys_info['hugepages_total']} | "
            f"THP: {sys_info['thp_enabled']}",
            file=self.out,
        )

    def print_show(self) -> None:
        """Mapa + blocos ativos + estatísticas (formato do exemplo do PDF)."""
        self.print_map()
        print(file=self.out)
        self.print_active_blocks()
        self.print_stats()

    def print_help(self) -> None:
        print("Comandos disponíveis:", file=self.out)
        print("  init <tamanho>                 Inicializa/reinicia a memória.", file=self.out)
        print("  alloc <tamanho> <algoritmo>    Aloca usando first, best, worst ou next.", file=self.out)
        print("  freeid <id>                    Libera o bloco com o id informado.", file=self.out)
        print("  freeaddr <endereço>            Libera o bloco que inicia no endereço.", file=self.out)
        print("  show                           Exibe mapa, blocos ativos e estatísticas.", file=self.out)
        print("  stats                          Exibe apenas as estatísticas.", file=self.out)
        print("  backing                        Exibe o estado do backing físico (mmap/HugePages).", file=self.out)
        print("  defrag <init|end|opt>          Compacta a memória e mostra o resumo.", file=self.out)
        print("  help                           Exibe esta ajuda.", file=self.out)
        print("  exit | quit | sair             Encerra a CLI.", file=self.out)

    # ------------------------------------------------------------------
    # Mensagens de resultado
    # ------------------------------------------------------------------
    def _print_error(self, exc: BaseException) -> None:
        message = str(exc)
        if not message.startswith(("Erro:", "Uso:")):
            message = f"Erro: {message}"
        print(message, file=self.out)

    def _require_initialized(self) -> bool:
        if self.manager.total_size <= 0:
            print(
                "Erro: memória não inicializada. Execute 'init <tamanho>' primeiro.",
                file=self.out,
            )
            return False
        return True

    def _print_alloc(self, result: StepResult) -> None:
        block = result.event.affected_blocks[0]
        alg = result.command.split()[-1]
        line = f"Alocado [id={block['id']}] @{block['start']} +{block['size']}B ({alg})."
        if alg == "next":
            line += f" Ponteiro Next Fit -> @{result.snapshot.next_fit_ptr}."
        print(line, file=self.out)

    def _print_free(self, result: StepResult) -> None:
        freed = next(
            (b for b in result.event.affected_blocks if not b.get("coalesced")),
            None,
        )
        coalesced = next(
            (b for b in result.event.affected_blocks if b.get("coalesced")),
            None,
        )
        if freed is None:
            print("Bloco liberado.", file=self.out)
            return

        line = f"Liberado [id={freed['id']}] @{freed['start']} +{freed['size']}B."
        if coalesced is not None:
            line += (
                f" Buracos unidos em @{coalesced['start']} "
                f"+{coalesced['size']}B."
            )
        print(line, file=self.out)

    def _print_defrag(self, result: StepResult) -> None:
        event = result.event
        option = result.command.split()[-1].upper()
        moved_count = event.moved_blocks_count
        displaced = event.displaced_bytes

        block_word = "bloco" if moved_count == 1 else "blocos"
        moved_word = "movido" if moved_count == 1 else "movidos"
        byte_word = "byte" if displaced == 1 else "bytes"
        displaced_word = "deslocado" if displaced == 1 else "deslocados"
        print(
            f"Defrag {option}: {moved_count} {block_word} {moved_word}, "
            f"{displaced} {byte_word} {displaced_word}.",
            file=self.out,
        )

        if event.affected_blocks:
            print("Blocos movidos:", file=self.out)
            for block in event.affected_blocks:
                print(
                    f"  [id={block['id']}] @{block['old_start']} -> "
                    f"@{block['new_start']} ({block['size']}B)",
                    file=self.out,
                )

        # Mostra o resultado compactado, como o 'show' faria.
        print(file=self.out)
        self.print_show()

    # ------------------------------------------------------------------
    # Execução de comandos
    # ------------------------------------------------------------------
    def execute_line(self, raw_line: str) -> bool:
        """
        Executa uma linha de comando e devolve ``False`` quando a CLI deve
        encerrar (comando exit/quit/sair), ou ``True`` para continuar.

        Comentários iniciados por '#' são ignorados. Erros de sintaxe, de
        argumentos e de simulação são impressos sem interromper a sessão.
        """
        clean = raw_line.split("#", 1)[0].strip()
        if not clean:
            return True

        parts = clean.split()
        op = parts[0].lower()

        if op in ("exit", "quit", "sair"):
            if len(parts) != 1:
                print("Uso: exit", file=self.out)
                return True
            return False

        if op == "help":
            if len(parts) != 1:
                print("Uso: help", file=self.out)
            else:
                self.print_help()
            return True

        if op == "show":
            if len(parts) != 1:
                print("Uso: show", file=self.out)
            elif self._require_initialized():
                self.print_show()
            return True

        if op == "stats":
            if len(parts) != 1:
                print("Uso: stats", file=self.out)
            elif self._require_initialized():
                self.print_stats()
            return True

        if op == "backing":
            if len(parts) != 1:
                print("Uso: backing", file=self.out)
            else:
                self.print_backing()
            return True

        try:
            result = execute_command_line(self.manager, clean)
        except (ValueError, RuntimeError) as exc:
            self._print_error(exc)
            return True

        if result.event.error:
            print(result.event.error, file=self.out)
            return True

        if result.event.action == "init":
            if self.manager.arena is not None:
                info = self.manager.backing_info()
                print(
                    f"Memória inicializada com {self.manager.total_size} bytes "
                    f"(backing={info['effective_mode']}, mapeado={info['mapped_size']} bytes).",
                    file=self.out,
                )
            else:
                print(
                    f"Memória inicializada com {self.manager.total_size} bytes.",
                    file=self.out,
                )
        elif result.event.action == "alloc":
            self._print_alloc(result)
        elif result.event.action in ("freeid", "freeaddr"):
            self._print_free(result)
        elif result.event.action == "defrag":
            self._print_defrag(result)

        return True

    # ------------------------------------------------------------------
    # Modos de execução
    # ------------------------------------------------------------------
    def run_script(self, path: str | Path) -> bool:
        """
        Executa um roteiro ``.cmd`` na CLI.

        Linhas em branco e comentários são ignorados; ``EOF`` encerra o
        roteiro. ``show`` e ``stats`` são executados normalmente (ao contrário
        da simulação visual, que os ignora). Devolve ``False`` apenas quando o
        arquivo não pode ser lido.
        """
        script_path = Path(path)
        try:
            text = script_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(
                f"Erro: não foi possível ler o roteiro '{script_path}': {exc}",
                file=self.out,
            )
            return False

        for line in text.splitlines():
            clean = line.split("#", 1)[0].strip()
            if not clean:
                continue
            if clean.lower() == "eof":
                break
            if self.echo_commands:
                print(f"> {clean}", file=self.out)
            if not self.execute_line(clean):
                break

        return True

    def interactive(self) -> None:
        """Loop interativo com o prompt '> '."""
        print("Simulador de Memória — CLI", file=self.out)
        print(
            "Digite 'help' para listar os comandos ou 'exit' para sair.",
            file=self.out,
        )
        while True:
            try:
                raw_line = input("> ")
            except (EOFError, KeyboardInterrupt):
                print(file=self.out)
                break
            if not self.execute_line(raw_line):
                break


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m cli.main",
        description="Simulador de gerência de memória (First, Best, Worst e Next Fit).",
    )
    parser.add_argument(
        "roteiro",
        nargs="?",
        help="Arquivo .cmd a executar; se omitido, abre o modo interativo.",
    )
    parser.add_argument(
        "--no-echo",
        action="store_true",
        help="Não ecoa os comandos ao executar um roteiro.",
    )
    parser.add_argument(
        "--backing",
        choices=[m.value for m in BackingMode],
        default=None,
        help=(
            "Modo de respaldo real em RAM: logical (padrão, sem mmap), "
            "standard (4 KiB com MADV_NOHUGEPAGE), thp (2 MiB via MADV_HUGEPAGE), "
            "hugetlb (2 MiB via MAP_HUGETLB) ou auto (tenta hugetlb e cai para thp)."
        ),
    )
    parser.add_argument(
        "--hugepages",
        action="store_true",
        help="Atalho para --backing auto (usa MAP_HUGETLB se reservado ou THP 2 MiB).",
    )
    parser.add_argument(
        "--no-touch",
        action="store_true",
        help="Não preenche a memória física durante alloc (paginação sob demanda).",
    )
    args = parser.parse_args(argv)

    if args.backing is not None:
        backing_mode = BackingMode(args.backing)
    elif args.hugepages:
        backing_mode = BackingMode.AUTO
    else:
        backing_mode = BackingMode.LOGICAL

    manager = MemoryManager(
        backing_mode=backing_mode,
        touch_on_alloc=not args.no_touch,
    )
    cli = MemoryCLI(manager=manager)
    try:
        if args.roteiro:
            cli.echo_commands = not args.no_echo
            return 0 if cli.run_script(args.roteiro) else 1

        cli.interactive()
        return 0
    finally:
        manager.close()


if __name__ == "__main__":
    raise SystemExit(main())
