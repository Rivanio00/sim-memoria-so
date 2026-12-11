from __future__ import annotations
from typing import Any, Dict, List, Optional
from .arena import BackingMode, MemoryArena
from .models import (
    Block,
    DefragOption,
    FitAlg,
    MemoryStats,
    Snapshot,
    StepEvent,
    StepResult,
)


class MemoryManager:
    def __init__(
        self,
        backing_mode: BackingMode | str = BackingMode.LOGICAL,
        *,
        touch_on_alloc: bool = True,
        zero_on_free: bool = False,
    ) -> None:
        if not isinstance(backing_mode, BackingMode):
            try:
                backing_mode = BackingMode(str(backing_mode).lower())
            except ValueError as exc:
                raise ValueError(
                    f"Modo de backing inválido: '{backing_mode}'. "
                    "Use logical, standard, thp, hugetlb ou auto."
                ) from exc

        self.backing_mode: BackingMode = backing_mode
        self.touch_on_alloc: bool = touch_on_alloc
        self.zero_on_free: bool = zero_on_free
        self.arena: Optional[MemoryArena] = None

        self.total_size: int = 0
        self.blocks: List[Block] = []
        self.next_id: int = 1
        self.next_fit_ptr: int = 0

    def close(self) -> None:
        """Libera a arena física associada (munmap), se existir."""
        if self.arena is not None:
            self.arena.close()
            self.arena = None

    def __enter__(self) -> "MemoryManager":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def backing_info(self) -> Dict[str, Any]:
        """Retorna metadados do backing físico (ou indica modo puramente lógico)."""
        if self.arena is None:
            return {
                "active": False,
                "requested_mode": self.backing_mode.value,
                "effective_mode": self.backing_mode.value,
                "logical_size": self.total_size,
                "mapped_size": 0,
            }
        return {"active": True, **self.arena.info()}

    @staticmethod
    def block_tag_byte(block_id: int) -> int:
        """Byte determinístico não-nulo usado para preencher e validar blocos."""
        return ((block_id - 1) % 251) + 1

    def _find_allocated_block(self, block_id: int) -> Block:
        self._ensure_initialized()
        block = next(
            (b for b in self.blocks if not b.free and b.id == block_id),
            None,
        )
        if block is None:
            raise KeyError(f"Erro: bloco com id={block_id} não encontrado.")
        return block

    def write_block(self, block_id: int, data: bytes | bytearray | memoryview, offset: int = 0) -> None:
        """Escreve bytes reais dentro do bloco alocado na arena física."""
        if self.arena is None:
            raise RuntimeError("Erro: escrita real requer backing físico (standard, thp, hugetlb ou auto).")
        block = self._find_allocated_block(block_id)
        size = len(data)
        if offset < 0 or offset + size > block.size:
            raise IndexError(
                f"Escrita fora dos limites do bloco id={block_id} (tamanho={block.size}, "
                f"offset={offset}, len={size})."
            )
        self.arena.write(block.start + offset, data)

    def read_block(self, block_id: int, size: Optional[int] = None, offset: int = 0) -> bytes:
        """Lê bytes reais de um bloco alocado na arena física."""
        if self.arena is None:
            raise RuntimeError("Erro: leitura real requer backing físico (standard, thp, hugetlb ou auto).")
        block = self._find_allocated_block(block_id)
        if size is None:
            size = block.size - offset
        if offset < 0 or size < 0 or offset + size > block.size:
            raise IndexError(
                f"Leitura fora dos limites do bloco id={block_id} (tamanho={block.size}, "
                f"offset={offset}, size={size})."
            )
        return self.arena.read(block.start + offset, size)

    def _ensure_initialized(self) -> None:
        if self.total_size <= 0 or not self.blocks:
            raise RuntimeError("Erro: memória não inicializada. Execute 'init <tamanho>' primeiro.")

    def stats(self) -> MemoryStats:
        used = sum(b.size for b in self.blocks if not b.free)
        holes = [b for b in self.blocks if b.free]
        free = sum(h.size for h in holes)
        largest = max((h.size for h in holes), default=0)
        usage = (used / self.total_size * 100.0) if self.total_size > 0 else 0.0
        return MemoryStats(
            total_size=self.total_size,
            used_bytes=used,
            free_bytes=free,
            holes_count=len(holes),
            largest_hole=largest,
            effective_usage=round(usage, 2),
        )

    def snapshot(self) -> Snapshot:
        copied_blocks = [
            Block(id=b.id, start=b.start, size=b.size, free=b.free)
            for b in self.blocks
        ]
        return Snapshot(
            total_size=self.total_size,
            next_fit_ptr=self.next_fit_ptr,
            next_id=self.next_id,
            blocks=copied_blocks,
            stats=self.stats(),
        )

    def init(self, size: int) -> StepResult:
        if size <= 0:
            raise ValueError("Erro: tamanho da memória deve ser maior que zero.")

        new_arena: Optional[MemoryArena] = None
        if self.backing_mode is not BackingMode.LOGICAL:
            new_arena = MemoryArena(size, mode=self.backing_mode)

        self.close()
        self.arena = new_arena
        self.total_size = size
        self.blocks = [Block(id=None, start=0, size=size, free=True)]
        self.next_id = 1
        self.next_fit_ptr = 0

        event = StepEvent(
            action="init",
            affected_blocks=[self.blocks[0].to_dict()],
        )
        return StepResult(command=f"init {size}", snapshot=self.snapshot(), event=event)

    def alloc(self, size: int, alg: FitAlg) -> StepResult:
        self._ensure_initialized()
        cmd = f"alloc {size} {alg.value}"

        if size <= 0:
            err = f"Erro: tamanho inválido ({size} bytes)."
            return StepResult(cmd, self.snapshot(), StepEvent(action="alloc", error=err))

        holes_with_idx = [(idx, b) for idx, b in enumerate(self.blocks) if b.free]
        examined: List[Block] = []
        chosen_idx: Optional[int] = None
        chosen_hole: Optional[Block] = None

        if alg == FitAlg.FIRST:
            for idx, hole in holes_with_idx:
                examined.append(hole)
                if hole.size >= size:
                    chosen_idx, chosen_hole = idx, hole
                    break

        elif alg == FitAlg.BEST:
            best_size = None
            for idx, hole in holes_with_idx:
                examined.append(hole)
                if hole.size >= size and (best_size is None or hole.size < best_size):
                    best_size = hole.size
                    chosen_idx, chosen_hole = idx, hole

        elif alg == FitAlg.WORST:
            worst_size = None
            for idx, hole in holes_with_idx:
                examined.append(hole)
                if hole.size >= size and (worst_size is None or hole.size > worst_size):
                    worst_size = hole.size
                    chosen_idx, chosen_hole = idx, hole

        elif alg == FitAlg.NEXT:
            if holes_with_idx:
                start_pos = next(
                    (i for i, (_, h) in enumerate(holes_with_idx) if h.end > self.next_fit_ptr),
                    0,
                )
                ordered = holes_with_idx[start_pos:] + holes_with_idx[:start_pos]
                for idx, hole in ordered:
                    examined.append(hole)
                    if hole.size >= size:
                        chosen_idx, chosen_hole = idx, hole
                        break

        if chosen_idx is None or chosen_hole is None:
            st = self.stats()
            err = (
                f"Erro: sem espaço contíguo para {size} bytes "
                f"(livre total: {st.free_bytes}, maior buraco: {st.largest_hole})"
            )
            event = StepEvent(
                action="alloc",
                examined_holes=[h.to_dict() for h in examined],
                error=err,
            )
            return StepResult(cmd, self.snapshot(), event)

        chosen_dict = chosen_hole.to_dict()
        allocated_block = Block(
            id=self.next_id,
            start=chosen_hole.start,
            size=size,
            free=False,
        )
        self.next_id += 1

        remainder_size = chosen_hole.size - size
        new_slice: List[Block] = [allocated_block]
        if remainder_size > 0:
            new_slice.append(
                Block(
                    id=None,
                    start=chosen_hole.start + size,
                    size=remainder_size,
                    free=True,
                )
            )

        self.blocks[chosen_idx : chosen_idx + 1] = new_slice

        if self.arena is not None and self.touch_on_alloc and allocated_block.id is not None:
            self.arena.fill(
                allocated_block.start,
                allocated_block.size,
                self.block_tag_byte(allocated_block.id),
            )

        if alg == FitAlg.NEXT:
            self.next_fit_ptr = allocated_block.end

        event = StepEvent(
            action="alloc",
            examined_holes=[h.to_dict() for h in examined],
            chosen_hole=chosen_dict,
            affected_blocks=[allocated_block.to_dict()],
        )
        return StepResult(cmd, self.snapshot(), event)

    def free_id(self, block_id: int) -> StepResult:
        self._ensure_initialized()
        cmd = f"freeid {block_id}"
        target_idx = next(
            (i for i, b in enumerate(self.blocks) if not b.free and b.id == block_id),
            None,
        )
        if target_idx is None:
            err = f"Erro: bloco com id={block_id} não encontrado."
            return StepResult(cmd, self.snapshot(), StepEvent(action="freeid", error=err))
        return self._free_at_index(target_idx, cmd, "freeid")

    def free_addr(self, addr: int) -> StepResult:
        self._ensure_initialized()
        cmd = f"freeaddr {addr}"
        target_idx = next(
            (i for i, b in enumerate(self.blocks) if not b.free and b.start == addr),
            None,
        )
        if target_idx is None:
            err = f"Erro: nenhum bloco alocado inicia no endereço {addr}."
            return StepResult(cmd, self.snapshot(), StepEvent(action="freeaddr", error=err))
        return self._free_at_index(target_idx, cmd, "freeaddr")

    def _free_at_index(self, idx: int, cmd: str, action: str) -> StepResult:
        target = self.blocks[idx]
        freed_info = target.to_dict()
        if self.arena is not None and self.zero_on_free:
            self.arena.fill(target.start, target.size, 0)
        target.id = None
        target.free = True

        # Coalescência com vizinhos livres
        start_merge = idx
        end_merge = idx
        if start_merge > 0 and self.blocks[start_merge - 1].free:
            start_merge -= 1
        if end_merge + 1 < len(self.blocks) and self.blocks[end_merge + 1].free:
            end_merge += 1

        merged_start = self.blocks[start_merge].start
        merged_size = sum(self.blocks[i].size for i in range(start_merge, end_merge + 1))
        coalesced_block = Block(id=None, start=merged_start, size=merged_size, free=True)
        self.blocks[start_merge : end_merge + 1] = [coalesced_block]

        affected = [freed_info]
        if end_merge > start_merge:
            affected.append({**coalesced_block.to_dict(), "coalesced": True})

        event = StepEvent(action=action, affected_blocks=affected)
        return StepResult(cmd, self.snapshot(), event)

    def defrag(self, option: DefragOption) -> StepResult:
        """
        Compacta a memória mantendo a ordem relativa e os ids dos blocos.

        INIT: blocos alocados colados no fim, buraco no início.
        END:  blocos alocados colados no início, buraco no fim.
        OPT:  escolhe o corte k que minimiza os bytes deslocados, deixando os
              k primeiros blocos no início e os demais no fim. Em empate,
              vence o maior k.

        O ponteiro do Next Fit volta para 0 em qualquer opção. Um bloco só é
        contabilizado como movido quando seu endereço inicial realmente muda.
        """
        self._ensure_initialized()
        if not isinstance(option, DefragOption):
            try:
                option = DefragOption(option)
            except ValueError as exc:
                raise ValueError(
                    f"Opção de defrag inválida: '{option}'. Use init, end ou opt."
                ) from exc

        allocated = [b for b in self.blocks if not b.free]
        old_starts = {b.id: b.start for b in allocated}

        if option is DefragOption.INIT:
            new_blocks = self._layout_init(allocated, self.total_size)
        elif option is DefragOption.END:
            new_blocks = self._layout_end(allocated, self.total_size)
        else:
            new_blocks = self._layout_opt(allocated, self.total_size)

        moved = []
        for block in new_blocks:
            if block.free:
                continue
            old_start = old_starts[block.id]
            if old_start != block.start:
                moved.append({
                    "id": block.id,
                    "old_start": old_start,
                    "new_start": block.start,
                    "size": block.size,
                })

        # Se há arena física, move os bytes reais em ordem segura contra sobreposição:
        # blocos que vão para a esquerda (new_start < old_start) da esquerda para a direita;
        # blocos que vão para a direita (new_start > old_start) da direita para a esquerda.
        if self.arena is not None and moved:
            left_moves = sorted(
                (m for m in moved if m["new_start"] < m["old_start"]),
                key=lambda m: m["old_start"],
            )
            right_moves = sorted(
                (m for m in moved if m["new_start"] > m["old_start"]),
                key=lambda m: m["old_start"],
                reverse=True,
            )
            for item in left_moves:
                self.arena.move(item["old_start"], item["new_start"], item["size"])
            for item in right_moves:
                self.arena.move(item["old_start"], item["new_start"], item["size"])

        self.blocks = new_blocks
        self.next_fit_ptr = 0

        event = StepEvent(
            action="defrag",
            affected_blocks=moved,
            moved_blocks_count=len(moved),
            displaced_bytes=sum(item["size"] for item in moved),
        )
        return StepResult(
            command=f"defrag {option.value}",
            snapshot=self.snapshot(),
            event=event,
        )

    @staticmethod
    def _layout_end(allocated: List[Block], total: int) -> List[Block]:
        """Blocos colados no início e um único buraco no fim."""
        blocks: List[Block] = []
        cursor = 0
        for block in allocated:
            blocks.append(Block(id=block.id, start=cursor, size=block.size, free=False))
            cursor += block.size
        if cursor < total:
            blocks.append(Block(id=None, start=cursor, size=total - cursor, free=True))
        return blocks

    @staticmethod
    def _layout_init(allocated: List[Block], total: int) -> List[Block]:
        """Blocos colados no fim e um único buraco no início."""
        placed: List[Block] = []
        cursor = total
        for block in reversed(allocated):
            cursor -= block.size
            placed.append(Block(id=block.id, start=cursor, size=block.size, free=False))
        placed.reverse()

        blocks: List[Block] = []
        if cursor > 0:
            blocks.append(Block(id=None, start=0, size=cursor, free=True))
        blocks.extend(placed)
        return blocks

    @staticmethod
    def _layout_opt(allocated: List[Block], total: int) -> List[Block]:
        """
        Para cada corte k, calcula os bytes deslocados supondo:
          * blocos 0..k-1 colados no início: start = prefix[i];
          * blocos k..n-1 colados no fim: start = total - (used - prefix[i]).

        O buraco único fica entre os dois grupos. Escolhe o menor custo e,
        em caso de empate, o maior k (a iteração é crescente e usa <=).
        """
        n = len(allocated)
        prefix = [0] * (n + 1)
        for i, block in enumerate(allocated):
            prefix[i + 1] = prefix[i] + block.size
        used = prefix[n]
        hole_size = total - used

        best_k = 0
        best_cost: Optional[int] = None
        for k in range(n + 1):
            cost = 0
            for i in range(k):
                if prefix[i] != allocated[i].start:
                    cost += allocated[i].size
            for i in range(k, n):
                new_start = total - (used - prefix[i])
                if new_start != allocated[i].start:
                    cost += allocated[i].size
            if best_cost is None or cost <= best_cost:
                best_cost = cost
                best_k = k

        blocks: List[Block] = []
        for i in range(best_k):
            blocks.append(
                Block(id=allocated[i].id, start=prefix[i], size=allocated[i].size, free=False)
            )
        if hole_size > 0:
            blocks.append(Block(id=None, start=prefix[best_k], size=hole_size, free=True))
        for i in range(best_k, n):
            new_start = total - (used - prefix[i])
            blocks.append(
                Block(id=allocated[i].id, start=new_start, size=allocated[i].size, free=False)
            )
        return blocks
