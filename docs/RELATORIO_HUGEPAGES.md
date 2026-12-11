# Relatório Técnico: Alocação de Memória com HugePages e Análise de Desempenho

**Disciplina:** Sistemas Operacionais  
**Projeto:** Simulador de Gerência de Memória (`sim-memoria-so`)  
**Extensão:** Backing em Memória Real (`mmap`/`madvise`) com HugePages (2 MiB) e Comparativo de Desempenho  

---

## 1. Introdução e Objetivo

Na primeira etapa deste projeto, o simulador de gerência de memória contígua (`sim-memoria-so`) operava apenas de forma lógica: a classe `MemoryManager` mantinha uma lista de blocos (`start`, `size`, `free`, `id`) em Python para simular os algoritmos **First Fit**, **Best Fit**, **Worst Fit**, **Next Fit**, coalescência de buracos e compactação (`defrag` nos modos `init`, `end` e `opt`), sem reservar nem ler/escrever memória contígua real no sistema operacional.

O objetivo desta nova etapa é:

1. Estender o simulador mantendo o código em **Python puro (sem dependências externas)**, respaldando o `MemoryManager` com uma **arena de memória real** mapeada diretamente via `libc` (`mmap`, `madvise`, `munmap`, `memset` e `memmove`) através de `ctypes`.
2. Suportar tanto **páginas padrão de 4 KiB** quanto **HugePages de 2 MiB** — contemplando **Transparent Huge Pages (THP)** via `MADV_HUGEPAGE` e **HugeTLB explícito** via `MAP_HUGETLB`.
3. Comparar experimentalmente o desempenho com e sem HugePages em cargas reais de alocação, tratamento de *page faults*, compactação (`defrag` com movimentação real de bytes) e acesso aleatório sob pressão na TLB, comprovando o uso efetivo de páginas grandes pelos contadores do kernel Linux (`/proc/self/smaps` e `resource.getrusage`).

---

## 2. Páginas Padrão (4 KiB) vs HugePages (2 MiB) no Linux

Na arquitetura `x86_64`, a paginação padrão divide a memória virtual e física em páginas de **4 KiB** (`4096` bytes). Para acelerar a tradução de endereços virtuais em físicos sem percorrer as tabelas de páginas na RAM a cada acesso, a CPU mantém um cache especializado chamado **TLB (*Translation Lookaside Buffer*)**.

Quando uma aplicação manipula regiões de dezenas ou centenas de megabytes com páginas de 4 KiB:

- **Explosão de *page faults*:** tocar 256 MiB pela primeira vez gera `256 MiB / 4 KiB = 65.536` faltas de página menores (*minor page faults*), cada uma exigindo troca de contexto para o kernel, alocação de quadro físico, zeramento e atualização de entrada na tabela de páginas.
- **Baixo alcance da TLB (*TLB reach*):** uma L2 STLB típica com 1.024 a 1.536 entradas de 4 KiB cobre apenas **4 a 6 MiB** de memória simultaneamente. Acessos espalhados acima disso causam *TLB misses* e *page table walks* em múltiplos níveis.

Com **HugePages de 2 MiB** (`2.097.152` bytes — 512 vezes maiores):

- Os mesmos 256 MiB cabem em apenas **128 páginas**, reduzindo os *minor page faults* em um fator exato de **512x**.
- As mesmas entradas de TLB passam a cobrir centenas de megabytes ou gigabytes, reduzindo drasticamente as falhas de tradução e diminuindo o tamanho das tabelas de páginas mantidas pelo kernel.

No Linux, existem duas formas principais de usar HugePages em memória anônima, ambas suportadas pelo simulador:

| Mecanismo | Chamada / Flag | Requer `sudo`? | Comportamento |
| :--- | :--- | :--- | :--- |
| **Padrão (4 KiB)** | `mmap` + `madvise(MADV_NOHUGEPAGE)` | Não | Linha de base: impede promoção automática para THP e força páginas de 4 KiB. |
| **THP (2 MiB)** | `mmap` alinhado em 2 MiB + `madvise(MADV_HUGEPAGE)` | Não (em modo `madvise`/`always`) | O kernel promove a região para páginas anônimas de 2 MiB (`AnonHugePages` em `smaps`). |
| **HugeTLB (2 MiB)** | `mmap(..., MAP_HUGETLB \| MAP_HUGE_2MB)` | Sim, para reservar `vm.nr_hugepages` | Usa o pool pré-alocado de HugePages fixas do kernel (`Hugetlb` em `smaps`), sem *swap*. |

---

## 3. Arquitetura e Implementação

A implementação preserva integralmente o contrato existente entre `core/`, `cli/`, `web/` e os 28 testes originais. O modo padrão do `MemoryManager()` continua sendo `logical` (sem `mmap`), e o respaldo físico é ativado sob demanda.

### 3.1 Arena Física via `ctypes` (`core/arena.py`)

O novo módulo `core/arena.py` encapsula a interação direta com a `libc` no Linux:

- **`BackingMode`:** enum com os modos `logical`, `standard`, `thp`, `hugetlb` e `auto` (tenta `MAP_HUGETLB` e, se o kernel não tiver páginas reservadas, faz *fallback* automático para `THP`).
- **Alinhamento exato de 2 MiB no modo `thp`:** para garantir que 100% da arena seja elegível à promoção imediata pelo kernel, `MemoryArena._map_thp()` faz um mapeamento temporário com folga de 2 MiB, calcula o endereço base alinhado (`aligned_addr`), libera as bordas não alinhadas via `munmap` e aplica `madvise(aligned_addr, mapped_size, MADV_HUGEPAGE)`. O resultado é um único VMA alinhado a 2 MiB sem desperdício de endereço virtual.
- **Operações em velocidade nativa:** `fill()` usa `libc.memset`, `move()` usa `libc.memmove`, `read()`/`write()` copiam bytes reais e `as_memoryview()` expõe um `memoryview` sem cópia (`cast("B")`) sobre o endereço mapeado.
- **Verificação real no kernel:** `read_vma_smaps()` consulta `/proc/self/smaps` filtrando exatamente o intervalo `[base_addr, base_addr + mapped_size)` para reportar `Rss`, `AnonHugePages`, `Hugetlb` e `KernelPageSize`. `get_hugepage_system_info()` lê `/proc/meminfo` e `/sys/kernel/mm/transparent_hugepage/`.

### 3.2 Integração no `MemoryManager` (`core/manager.py`)

- `MemoryManager(backing_mode=..., touch_on_alloc=True, zero_on_free=False)` cria e gerencia uma instância de `MemoryArena` a cada `init(size)`, liberando a anterior via `munmap`.
- No `alloc(size, alg)`, além de atualizar os metadados do bloco escolhido, o gerenciador preenche o trecho físico `[start, start + size)` com um byte determinístico não-nulo (`block_tag_byte(id)`) quando `touch_on_alloc=True`. Isso força a materialização real das páginas em RAM e permite validar integridade dos dados.
- No `defrag(option)`, quando há arena física ativa, os bytes reais dos blocos movidos são deslocados com `libc.memmove` em ordem segura contra sobreposição:
  - blocos movidos para a esquerda (`new_start < old_start`) são copiados da esquerda para a direita;
  - blocos movidos para a direita (`new_start > old_start`) são copiados da direita para a esquerda.
  Essa ordem garante ausência total de corrupção nos três modos (`INIT`, `END` e `OPT`), o que é validado pelos testes automatizados.
- Novos métodos utilitários: `write_block()`, `read_block()`, `backing_info()` e `close()` (com suporte a `with MemoryManager(...) as mm:`).

### 3.3 Extensões na CLI (`cli/main.py`)

- **Novas flags:** `--backing {logical,standard,thp,hugetlb,auto}`, `--hugepages` (atalho para `--backing auto`) e `--no-touch` (desativa o preenchimento no `alloc` para testar paginação sob demanda).
- **Novo comando `backing`:** exibe o modo solicitado e efetivo, endereço base, alinhamento em 2 MiB, estatísticas reais de `/proc/self/smaps` e o estado de HugePages/THP do sistema.
- **Mapa em escala reduzida:** para arenas acima de 256 bytes (como 64 MiB), `show` e `defrag` renderizam automaticamente uma barra proporcional de 64 colunas, mantendo o mapa exato de 1 caractere por byte para os exemplos didáticos pequenos.

---

## 4. Ambiente Experimental e Metodologia

Os experimentos foram conduzidos com a suíte automatizada `benchmarks/bench_hugepages.py` (5 rodadas por combinação de carga, tamanho e modo), registrando a **mediana** do tempo de relógio (`time.perf_counter`), tempo de CPU em modo kernel (`ru_stime`), faltas de página menores (`ru_minflt` via `resource.getrusage`) e cobertura real de páginas grandes via `/proc/self/smaps`.

### Especificações do Ambiente

- **Processador:** Intel Core i7-8700 @ 3,20 GHz (6 núcleos / 12 threads, cache L3 de 12 MiB)
- **Memória RAM:** 62,72 GiB
- **Sistema Operacional:** Linux `7.3.6-17-omarchy` (`x86_64`)
- **Interpretador:** Python 3.14.10 (biblioteca padrão + `libc.so.6` via `ctypes`)
- **Configuração de HugePages no kernel:** `PageSize = 4 KiB`, `Hugepagesize = 2048 KiB`, `THP = always [madvise] never`, `HugePages_Total = 0` (sem páginas estáticas pré-reservadas, portanto a comparação medida avalia `standard` 4 KiB contra `thp` 2 MiB; o modo `hugetlb` é suportado pelo mesmo código assim que `vm.nr_hugepages` é configurado).

### Cargas de Trabalho Avaliadas (Arenas de 64, 128 e 256 MiB)

1. **`alloc_touch`:** inicializa a arena e aloca blocos contíguos de 2 MiB até preencher 100% da capacidade, gravando todos os bytes com `libc.memset` dentro de `MemoryManager.alloc`.
2. **`page_fault_stride`:** aloca a arena sem pré-preenchimento (`touch_on_alloc=False`) e toca exatamente 1 byte a cada 4 KiB (`stride = 4096`), isolando o custo puro de tratamento de *page faults* no kernel.
3. **`defrag_compaction`:** aloca blocos de 2 MiB, libera metade deles intercaladamente (50% de fragmentação externa) e cronometra a execução sequencial de `defrag END`, `defrag INIT` e `defrag OPT` com movimentação real de bytes (`libc.memmove`) e checagem de integridade, com a memória já residente (0 *page faults*).
4. **`random_tlb_probe`:** com a arena já inteiramente residente (0 *page faults*), executa 120.000 leituras e escritas em offsets pseudoaleatórios alinhados a 4 KiB, pressionando a TLB em regime permanente.
5. **`mixed_algorithms`:** executa o fluxo completo do simulador alternando **First**, **Best**, **Worst** e **Next Fit** (alocação até 80%, liberação aleatória de 40% dos blocos, realocação nos buracos e compactação `defrag OPT`).

---

## 5. Resultados Experimentais

Em todas as execuções medidas em `/proc/self/smaps`, o modo `standard` manteve exatamente **0,0% de HugePages** (`AnonHugePages = 0 kB`), enquanto o modo `thp` alcançou **100,0% de cobertura em páginas de 2 MiB** (`AnonHugePages == Rss`).

### 5.1 Tabela Completa de Resultados (Mediana de 5 Rodadas)

| Workload | Arena | Modo | Mediana (ms) | Sys CPU (ms) | Minor Faults | Huge% (`smaps`) | Vazão | Speedup |
| :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `alloc_touch` | 64 MiB | `standard` | 30,85 | 22,77 | 16.384 | 0,0% | 2,03 GiB/s | 1,00x |
| `alloc_touch` | 64 MiB | `thp` | **7,22** | **3,60** | **32** | 100,0% | **8,66 GiB/s** | **4,28x** |
| `alloc_touch` | 128 MiB | `standard` | 61,51 | 45,70 | 32.768 | 0,0% | 2,03 GiB/s | 1,00x |
| `alloc_touch` | 128 MiB | `thp` | **12,13** | **6,89** | **64** | 100,0% | **10,30 GiB/s** | **5,07x** |
| `alloc_touch` | 256 MiB | `standard` | 118,28 | 76,50 | 65.536 | 0,0% | 2,11 GiB/s | 1,00x |
| `alloc_touch` | 256 MiB | `thp` | **25,60** | **9,85** | **128** | 100,0% | **9,77 GiB/s** | **4,62x** |
| `page_fault_stride` | 64 MiB | `standard` | 28,61 | 18,58 | 16.384 | 0,0% | 572,61 k-pág/s | 1,00x |
| `page_fault_stride` | 64 MiB | `thp` | **6,13** | **2,08** | **32** | 100,0% | **2674,23 k-pág/s** | **4,67x** |
| `page_fault_stride` | 128 MiB | `standard` | 54,62 | 35,76 | 32.768 | 0,0% | 599,91 k-pág/s | 1,00x |
| `page_fault_stride` | 128 MiB | `thp` | **10,08** | **6,85** | **64** | 100,0% | **3251,33 k-pág/s** | **5,42x** |
| `page_fault_stride` | 256 MiB | `standard` | 104,21 | 73,31 | 65.536 | 0,0% | 628,90 k-pág/s | 1,00x |
| `page_fault_stride` | 256 MiB | `thp` | **18,37** | **11,85** | **128** | 100,0% | **3567,95 k-pág/s** | **5,67x** |
| `defrag_compaction` | 64 MiB | `standard` | 9,61 | 0,95 | 0 | 0,0% | 6,30 GiB/s | 1,00x |
| `defrag_compaction` | 64 MiB | `thp` | 9,84 | 0,16 | 0 | 100,0% | 6,15 GiB/s | 0,98x |
| `defrag_compaction` | 128 MiB | `standard` | 20,08 | 2,06 | 0 | 0,0% | 6,13 GiB/s | 1,00x |
| `defrag_compaction` | 128 MiB | `thp` | **16,46** | **1,03** | 0 | 100,0% | **7,47 GiB/s** | **1,22x** |
| `defrag_compaction` | 256 MiB | `standard` | 34,33 | 3,04 | 0 | 0,0% | 7,23 GiB/s | 1,00x |
| `defrag_compaction` | 256 MiB | `thp` | **30,65** | **1,21** | 0 | 100,0% | **8,09 GiB/s** | **1,12x** |
| `random_tlb_probe` | 64 MiB | `standard` | 23,49 | 1,95 | 0 | 0,0% | 5,11 M-ops/s | 1,00x |
| `random_tlb_probe` | 64 MiB | `thp` | **20,22** | **1,09** | 0 | 100,0% | **5,93 M-ops/s** | **1,16x** |
| `random_tlb_probe` | 128 MiB | `standard` | 24,88 | 0,93 | 0 | 0,0% | 4,82 M-ops/s | 1,00x |
| `random_tlb_probe` | 128 MiB | `thp` | **22,14** | 1,01 | 0 | 100,0% | **5,42 M-ops/s** | **1,12x** |
| `random_tlb_probe` | 256 MiB | `standard` | 26,21 | 2,20 | 0 | 0,0% | 4,58 M-ops/s | 1,00x |
| `random_tlb_probe` | 256 MiB | `thp` | **21,59** | **1,26** | 0 | 100,0% | **5,56 M-ops/s** | **1,21x** |
| `mixed_algorithms` | 64 MiB | `standard` | 27,03 | 15,92 | 12.288 | 0,0% | 1073,00 ops/s | 1,00x |
| `mixed_algorithms` | 64 MiB | `thp` | **8,64** | **1,85** | **24** | 100,0% | **3355,23 ops/s** | **3,13x** |
| `mixed_algorithms` | 128 MiB | `standard` | 60,93 | 35,51 | 27.648 | 0,0% | 1148,89 ops/s | 1,00x |
| `mixed_algorithms` | 128 MiB | `thp` | **18,96** | **3,62** | **54** | 100,0% | **3692,10 ops/s** | **3,21x** |
| `mixed_algorithms` | 256 MiB | `standard` | 119,76 | 73,24 | 58.368 | 0,0% | 1219,09 ops/s | 1,00x |
| `mixed_algorithms` | 256 MiB | `thp` | **41,25** | **11,04** | **114** | 100,0% | **3539,61 ops/s** | **2,90x** |

### 5.2 Análise Crítica dos Resultados

1. **Redução drástica de *page faults* e tempo de kernel (`alloc_touch` e `page_fault_stride`):**
   - Em 256 MiB, `alloc_touch` caiu de **118,28 ms** para **25,60 ms** (**4,62x** mais rápido, redução de **78,4%** no tempo), enquanto `page_fault_stride` caiu de **104,21 ms** para **18,37 ms** (**5,67x** mais rápido, redução de **82,4%**).
   - O motivo principal fica evidente na coluna *Minor Faults* e *Sys CPU*: os *minor page faults* despencaram exatamente **512x** (de `65.536` para `128`), e o tempo gasto dentro do kernel caiu de **76,50 ms** para **9,85 ms** (cerca de **7,8x** menos tempo em modo supervisor). A taxa de escrita efetiva saltou de ~2,1 GiB/s para ~9,8–10,3 GiB/s.

2. **Fluxo realista do simulador (`mixed_algorithms`):**
   - Combinando First, Best, Worst, Next Fit, liberações parciais, realocações e compactação `defrag OPT`, o uso de HugePages acelerou o ciclo completo entre **2,90x e 3,21x** (de 119,76 ms para 41,25 ms em 256 MiB), reduzindo as faltas de página de 58.368 para 114.

3. **Compactação em regime permanente (`defrag_compaction`):**
   - Quando a memória já está toda materializada em RAM (`MinFlt = 0`) e o acesso é sequencial (`libc.memmove` copiando ~254 MiB em 256 MiB), o ganho das HugePages é bem mais modesto: praticamente empatado em 64 MiB (`0,98x`) e ganho de **1,22x** em 128 MiB e **1,12x** em 256 MiB.
   - Esse resultado é esperado: cópias sequenciais grandes são limitadas pela largura de banda da RAM (~7–8 GiB/s) e o *hardware prefetcher* do processador antecipa endereços consecutivos, escondendo boa parte da latência das traduções de 4 KiB.

4. **Acesso aleatório e pressão na TLB (`random_tlb_probe`):**
   - Mesmo com o custo fixo do laço interpretado em Python sobre `memoryview`, o impacto da TLB aparece claramente na tendência de escala: com 4 KiB, o tempo cresce à medida que a arena se afasta do alcance da L2 STLB (`23,49 ms` → `24,88 ms` → `26,21 ms`), enquanto com THP 2 MiB o tempo permanece estável (`20,22 ms` → `22,14 ms` → `21,59 ms`), mantendo **1,12x a 1,21x** de vantagem mesmo sem qualquer *page fault*. Em um laço C puro (sem overhead do interpretador), a diferença percentual em acessos aleatórios puros tende a ser ainda maior.

### 5.3 Trade-offs e Cuidados no Uso de HugePages

Apesar dos ganhos claros em arenas grandes, HugePages não são gratuitas para qualquer cenário:

- **Fragmentação interna no nível de página:** toda arena em `thp` ou `hugetlb` tem seu mapeamento arredondado para múltiplos de 2 MiB. Para simulações minúsculas (como 64 bytes), mapear 2 MiB gera desperdício proporcional elevado se a página inteira for tocada.
- **Reserva estática no `MAP_HUGETLB`:** páginas reservadas via `vm.nr_hugepages` ficam fora do pool normal de páginas de 4 KiB do sistema operacional e não vão para *swap*; reservar em excesso pode causar falta de memória para outros processos.
- **Custo de *copy-on-write* e desfragmentação do kernel:** em processos que fazem `fork()` frequente ou sob forte fragmentação física de RAM, montar uma página contígua de 2 MiB pode exigir compactação interna pelo kernel (`khugepaged` / *compaction*), o que motiva o Linux a adotar `THP = [madvise]` como política padrão em diversas distribuições.

---

## 6. Como Reproduzir e Executar

### 6.1 Executar a CLI com e sem HugePages

```bash
# Modo padrão de 4 KiB (MADV_NOHUGEPAGE)
python3 -m cli.main --backing standard scripts/exemplo_hugepages.cmd

# Modo Transparent Huge Pages 2 MiB (MADV_HUGEPAGE, não requer sudo)
python3 -m cli.main --backing thp scripts/exemplo_hugepages.cmd

# Atalho automático (usa MAP_HUGETLB se houver reserva; caso contrário, THP)
python3 -m cli.main --hugepages scripts/exemplo_hugepages.cmd
```

### 6.2 Executar a Suíte de Benchmarks

```bash
python3 -m benchmarks.bench_hugepages --sizes 64,128,256 --rounds 5 --json benchmarks/results.json
```

### 6.3 Testar Também com HugeTLB Explícito (`MAP_HUGETLB`)

Caso deseje incluir `MAP_HUGETLB` lado a lado na mesma tabela (ex.: 140 hugepages de 2 MiB = 280 MiB, suficiente para a arena de 256 MiB):

```bash
# 1. Reservar 140 hugepages temporariamente
sudo sysctl -w vm.nr_hugepages=140

# 2. Rodar o benchmark incluindo standard, thp e hugetlb
python3 -m benchmarks.bench_hugepages --sizes 64,128,256 --modes standard,thp,hugetlb --rounds 5

# 3. Liberar a reserva ao terminar
sudo sysctl -w vm.nr_hugepages=0
```

### 6.4 Executar os Testes Automatizados

```bash
python3 -m unittest discover -s tests -v
```

Os 39 testes cobrem todos os requisitos originais (First, Best, Worst, Next Fit, `defrag` INIT/END/OPT e CLI) e os novos testes em `tests/test_hugepages.py` (alinhamento em 2 MiB, verificação em `/proc/self/smaps`, integridade byte a byte após `defrag` real, tratamento de indisponibilidade de `MAP_HUGETLB` e integração na CLI).

---

## 7. Conclusão

A extensão do `sim-memoria-so` com uma arena real baseada em `mmap`/`madvise` via `ctypes` permitiu sair da simulação puramente abstrata para observar, na prática, o comportamento da hierarquia de memória virtual do Linux. Os resultados confirmaram os fundamentos teóricos de Sistemas Operacionais:

- Em operações sujeitas a materialização de páginas (`alloc_touch`, `page_fault_stride` e `mixed_algorithms`), HugePages de 2 MiB reduziram os *minor page faults* em **512x**, derrubaram o tempo gasto em modo kernel em até **7,8x** e aceleraram a execução entre **2,9x e 5,7x**.
- Em operações já residentes na RAM (`defrag_compaction` e `random_tlb_probe`), o ganho depende do padrão de acesso: modesto em cópias sequenciais limitadas por banda de memória (`1,12x–1,22x`), mas consistente e crescente em acessos aleatórios conforme o tamanho da arena ultrapassa o alcance da TLB para páginas de 4 KiB (`1,16x–1,21x`).
