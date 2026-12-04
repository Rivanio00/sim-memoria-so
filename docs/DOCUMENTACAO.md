# Documentação do Simulador de Alocação de Memória

**Disciplina:** Sistemas Operacionais  
**Atividade Prática:** Alocação de Memória  

---

## 1. Visão Geral

Este projeto é um simulador de gerência de memória contígua feito para a prática de Sistemas Operacionais. A ideia é representar como o sistema operacional aloca e libera blocos de memória, permitindo comparar na prática os algoritmos First Fit, Best Fit, Worst Fit e Next Fit, além de observar coalescência de buracos livres, compactação de memória (`defrag`) e métricas de fragmentação externa.

O simulador tem duas interfaces de uso que compartilham o mesmo núcleo em Python:

- Uma interface de linha de comando (CLI), que funciona tanto de forma interativa no terminal quanto lendo roteiros prontos (arquivos `.cmd`).
- Uma simulação visual passo a passo no navegador, onde dá para carregar um roteiro `.cmd` e avançar, voltar, reiniciar ou deixar rodando sozinho com intervalo configurável.

Todo o código do backend e da CLI usa apenas a biblioteca padrão do Python 3 (não precisa instalar nada pelo `pip`), e a parte visual foi feita com HTML, CSS e JavaScript puro.

---

## 2. Estrutura do Projeto

O repositório foi dividido em pastas separando a lógica da memória, a CLI, a interface visual, os roteiros de teste e os testes unitários. O papel de cada parte principal é o seguinte:

- `core/models.py`: define as dataclasses e enums usadas no simulador inteiro (`FitAlg`, `DefragOption`, `Block`, `MemoryStats`, `Snapshot`, `StepEvent` e `StepResult`).
- `core/manager.py`: concentra toda a lógica de gerenciamento de memória na classe `MemoryManager`. É aqui que ficam os quatro algoritmos de busca, a divisão de buracos, a liberação por id e por endereço, a coalescência e os três modos de compactação.
- `core/runner.py`: faz o parsing de cada linha de comando em `execute_command_line` e também gera a lista completa de passos em `build_simulation_trace` para a interface visual.
- `cli/main.py`: implementa a classe `MemoryCLI`, que lê os comandos digitados ou vindos de um arquivo `.cmd`, chama o `core/` quando o comando altera a memória e imprime o mapa ASCII, a lista de blocos ativos, as estatísticas e o resumo do `defrag`.
- `server.py`: sobe um servidor HTTP simples na porta 8000 usando `http.server` do próprio Python. Ele serve os arquivos da pasta `web/` e responde na rota `POST /api/simulate`, recebendo o texto de um roteiro e devolvendo os passos em JSON.
- `web/`: contém o frontend da simulação visual. O `app.js` não implementa nenhuma regra de alocação; ele só envia o roteiro pro servidor, guarda o array de passos retornado e desenha o estado correspondente ao passo atual.

A árvore completa de pastas e arquivos fica assim:

```text
sim-memoria-so/
├── core/                        # Núcleo de simulação (regras de memória)
│   ├── __init__.py
│   ├── models.py                # Estruturas de dados (Block, Snapshot, StepResult, etc.)
│   ├── manager.py               # Classe MemoryManager com alocação, liberação e defrag
│   └── runner.py                # Leitura/interpretação de comandos e geração de trace
├── cli/                         # Interface de linha de comando
│   ├── __init__.py
│   ├── __main__.py              # Ponto de entrada para rodar com "python -m cli"
│   └── main.py                  # Loop interativo, execução de .cmd e impressão do mapa
├── web/                         # Interface visual passo a passo
│   ├── index.html               # Estrutura da página e controles
│   ├── styles.css               # Estilos do mapa, régua, cartões e linha do tempo
│   ├── app.js                   # Lógica de navegação, reprodução e desenho da memória
│   └── sample_trace.json        # Trace pronto do exemplo de Next Fit
├── scripts/                     # Roteiros de teste e script de ambiente
│   ├── exemplo_geral.cmd        # Exemplo básico do enunciado (init, alloc, freeid, show)
│   ├── exemplo_nextfit.cmd      # Roteiro do exemplo de Next Fit (32 bytes)
│   ├── exemplo_defrag.cmd       # Comparação de defrag INIT, END e OPT (64 bytes)
│   └── setup_venv.sh            # Script para criar a .venv, checar sintaxe e rodar testes
├── tests/                       # Testes unitários com unittest
│   ├── __init__.py
│   ├── test_core.py             # Testes de Next Fit e falha de alocação
│   ├── test_defrag.py           # Testes de defrag (INIT, END, OPT e casos de borda)
│   └── test_cli.py              # Testes da saída da CLI, parsing e roteiros
├── docs/                        # Documentação do projeto
│   ├── CONTRATOS.md             # Contrato interno entre core, CLI e web
│   ├── DECISOES_PROJETO.md      # Resumo das decisões técnicas
│   ├── DOCUMENTACAO.md          # Este documento em Markdown
│   └── DOCUMENTACAO.pdf         # Versão exportada em PDF
├── server.py                    # Servidor HTTP local que liga a página web ao core
└── README.md                    # Resumo rápido de instalação e uso
```

---

## 3. Decisões de Projeto e Implementação

### 3.1 Separação em camadas

A principal escolha de organização foi deixar toda a regra de negócio dentro de `core/`. Nem a CLI nem o JavaScript do navegador implementam busca de buraco, coalescência ou compactação.

A vantagem disso é simples: se a lógica está num lugar só, a CLI e a simulação visual nunca vão divergir nos resultados. Além disso, o grupo conseguiu trabalhar em paralelo (uma pessoa no `core`, outra na interface visual e outra na CLI e no `defrag`) seguindo um contrato fixo de entrada e saída descrito em `docs/CONTRATOS.md`.

### 3.2 Estruturas de dados e classes principais

#### Estrutura de controle de bloco (`Block`)

Em vez de simular a memória física como um vetor gigante com uma posição por byte (onde cada busca e cada coalescência teria que varrer byte por byte), optamos por representar a memória como uma **lista ordenada de descritores de blocos contíguos** (`List[Block]`).

Cada elemento da lista é uma instância da dataclass `Block` (`core/models.py`), que guarda os dados de controle daquela região:

| Campo / Propriedade | Tipo | Função |
| :--- | :--- | :--- |
| `id` | `Optional[int]` | Identificador sequencial do bloco (começa em 1). Fica `None` quando o bloco é um buraco livre. |
| `start` | `int` | Endereço inicial (em bytes) do bloco na memória. |
| `size` | `int` | Tamanho do bloco em bytes. |
| `free` | `bool` | `True` se for um buraco livre, `False` se estiver alocado. |
| `end` | `int` (property) | Retorna `start + size`, indicando o endereço imediatamente após o fim do bloco. |

Essa lista segue duas regras o tempo todo:

1. Os blocos ficam sempre ordenados por `start` e cobrem exatamente o intervalo de `0` até `total_size`, sem lacunas e sem sobreposição.
2. Nunca existem dois blocos com `free=True` lado a lado, porque toda liberação já faz a coalescência na hora.

Como o simulador trabalha sem alinhamento e sem paginação, não existe fragmentação interna: o espaço ocupado por um bloco alocado é exatamente o `size` pedido.

#### Gerenciador de memória (`MemoryManager`)

A classe `MemoryManager` (`core/manager.py`) mantém o estado atual da memória:

- `total_size`: tamanho total definido no `init`.
- `blocks`: a lista de objetos `Block`.
- `next_id`: contador inteiro que começa em `1` e só aumenta quando uma alocação dá certo (nunca reaproveita id de bloco liberado). Só volta para `1` se `init` for chamado de novo.
- `next_fit_ptr`: guarda o endereço usado pelo algoritmo Next Fit. Começa em `0` no `init` e também volta para `0` depois de qualquer `defrag`.

Os métodos implementados seguem o que foi pedido na especificação:

- `init(size)` - cria a memória com um único `Block` livre de `0` até `size` e reseta `next_id` e `next_fit_ptr`.
- `alloc(size, alg)` - escolhe um buraco livre conforme o `FitAlg` (`FIRST`, `BEST`, `WORST` ou `NEXT`), divide o buraco se sobrar espaço e registra o novo bloco.
- `free_id(block_id)` - procura o bloco alocado pelo `id`, marca como livre e une com vizinhos livres.
- `free_addr(addr)` - faz o mesmo, mas buscando pelo endereço inicial `start`.
- `stats()` - calcula `used_bytes`, `free_bytes`, `holes_count`, `largest_hole` e `effective_usage` (em porcentagem com duas casas decimais) e retorna um `MemoryStats`.
- `snapshot()` - monta uma cópia independente do estado atual da memória.
- `defrag(option)` - compacta os blocos alocados conforme `DefragOption` (`INIT`, `END` ou `OPT`).

A exibição textual `show()` ficou na classe `MemoryCLI` (`cli/main.py`) como `print_show()`, porque é formatação específica de terminal, enquanto o cálculo dos dados continua no `core/`.

#### Modelos de histórico e evento (`Snapshot`, `StepEvent` e `StepResult`)

Todos os métodos que alteram a memória em `MemoryManager` devolvem um `StepResult`, que junta:

- `command`: texto do comando executado (por exemplo, `"alloc 6 next"`).
- `snapshot` (`Snapshot`): uma cópia profunda manual da lista de blocos, do `next_fit_ptr`, do `next_id` e do `MemoryStats` logo após o comando.
- `event` (`StepEvent`): guarda informações extras do que aconteceu naquele passo, como `action`, `examined_holes` (lista na ordem em que os buracos foram testados), `chosen_hole`, `affected_blocks` (bloco alocado, bloco liberado/coalescido ou blocos movidos pelo `defrag`), `moved_blocks_count`, `displaced_bytes` e `error` (caso tenha falhado).

Todas essas classes têm método `to_dict()`, o que deixa bem direto serializar tudo para JSON na rota HTTP da interface visual.

### 3.3 Algoritmos de alocação

Antes de buscar, `alloc` filtra os blocos livres com seus índices na lista `self.blocks`. Como a lista já é mantida em ordem crescente de endereço, a busca respeita a ordem de endereços automaticamente:

- **First Fit:** percorre os buracos do começo ao fim e para no primeiro que tiver `hole.size >= size`.
- **Best Fit:** passa por todos os buracos livres procurando o menor que comporte o pedido. A comparação usa `<` estrito, então se dois buracos tiverem o mesmo tamanho, vence o que apareceu primeiro (menor endereço inicial).
- **Worst Fit:** também passa por todos os buracos livres, mas procurando o maior que caiba o pedido. Usa `>` estrito para manter o mesmo critério de desempate pelo menor endereço.
- **Next Fit:** procura o primeiro buraco livre cujo fim seja estritamente maior que o ponteiro (`hole.end > self.next_fit_ptr`). Isso faz com que um buraco que contenha o ponteiro seja analisado por inteiro. Se nenhum buraco tiver `end > next_fit_ptr`, a busca começa do índice `0`. A lista de buracos candidatos é rotacionada (`holes[start_pos:] + holes[:start_pos]`), simulando a volta circular para o início da memória. Quando a alocação dá certo, o bloco entra no início do buraco escolhido e `next_fit_ptr` passa para `allocated_block.end`.

Quando o algoritmo é `first`, `best` ou `worst`, decidimos não mexer no `next_fit_ptr`. Da mesma forma, liberações (`freeid` e `freeaddr`) e alocações que falham não alteram o ponteiro.

Se nenhum buraco tiver tamanho suficiente, `alloc` não altera a lista de blocos nem incrementa `next_id`. Ele devolve um `StepResult` com `event.error` preenchido no formato exato pedido na especificação:

```text
Erro: sem espaço contíguo para <N> bytes (livre total: X, maior buraco: Y)
```

Quando a alocação funciona, o novo bloco é colocado exatamente em `chosen_hole.start`. Se `chosen_hole.size > size`, a sobra vira um novo `Block` livre logo depois (`chosen_hole.start + size`), substituindo o buraco original na lista.

### 3.4 Liberação e coalescência

Tanto `free_id` quanto `free_addr` procuram apenas entre blocos que estão alocados (`not b.free`). Se o `id` não existir ou o endereço não for o início exato de um bloco alocado, a memória não muda e o método retorna um `StepResult` com a mensagem de erro em `event.error`.

Quando o bloco é encontrado no índice `idx`, o método interno `_free_at_index` marca `free = True` e `id = None`. Em seguida, olha apenas os vizinhos imediatos `idx - 1` e `idx + 1`: se um deles (ou os dois) também estiver livre, os blocos adjacentes são fundidos em um único `Block` livre começando no menor `start` e com `size` igual à soma dos tamanhos. Não é preciso percorrer a lista inteira procurando outros buracos, pois a invariante garante que antes da liberação não havia buracos colados.

Se houve fusão, o bloco coalescido também vai em `event.affected_blocks` com a flag `"coalesced": True`, para a CLI avisar na saída e o navegador destacar a união dos buracos.

### 3.5 Compactação de memória (`defrag`)

O método `defrag(option)` pega todos os blocos alocados mantendo a ordem relativa e os ids originais, monta o novo layout dependendo da opção e zera `next_fit_ptr = 0`. Um bloco só conta como movido se o endereço inicial dele mudou (`old_start != new_start`), e `displaced_bytes` soma o `size` apenas desses blocos.

- **INIT (`_layout_init`):** coloca os blocos alocados colados no final da memória (preenchendo de trás para frente a partir de `total_size`) e deixa todo o espaço livre em um único buraco começando em `0`.
- **END (`_layout_end`):** coloca todos os blocos alocados colados a partir do endereço `0` e deixa o buraco único no final da memória.
- **OPT (`_layout_opt`):** avalia todas as divisões possíveis em um corte `k` (com `k` indo de `0` até `n`, onde `n` é a quantidade de blocos alocados). Para cada `k`, os `k` primeiros blocos ficam colados no início (usando soma de prefixos `prefix[i]`) e os `n - k` blocos restantes ficam colados no fim (`total - (used - prefix[i])`), sobrando um único buraco livre entre os dois grupos. O custo de cada corte é a soma dos tamanhos dos blocos cujo novo endereço difere do endereço atual. Como o laço percorre `k` em ordem crescente e atualiza a melhor opção com `cost <= best_cost`, qualquer empate fica com o maior `k`, conforme pede o enunciado.

A complexidade do `OPT` é `O(n^2)` no número de blocos alocados (são `n + 1` cortes testados, olhando `n` blocos em cada corte). Para o tamanho das simulações da disciplina, isso roda instantaneamente e deixa o código fácil de conferir.

### 3.6 Padrões de projeto utilizados

Sem complicar demais o código, três ideias de padrões de projeto aparecem na estrutura:

- **Memento / Snapshot:** cada comando produz um `Snapshot` completo e independente do estado da memória. Isso simplificou muito o botão **Voltar** e o **Reiniciar** na interface visual: em vez de escrever lógica reversa para desfazer divisões de bloco, coalescências e compactações, o frontend só muda o índice da lista de snapshots.
- **Strategy (via enum `FitAlg`):** a escolha do buraco varia de acordo com o algoritmo passado no `alloc`, enquanto a parte de alocar no início do buraco, gerar a sobra e montar o evento é única e reaproveitada por todos.
- **Command / Runner (`core/runner.py`):** cada linha de texto é convertida numa chamada padronizada para o `MemoryManager`. Assim, o mesmo arquivo `.cmd` serve de entrada tanto para a CLI quanto para o servidor da interface web.

### 3.7 Decisões da CLI e da simulação visual

Na **CLI (`cli/main.py`)**:
- O `show` imprime exatamente o formato do exemplo do enunciado: cabeçalho, separador de `total_size + 2` hífens, linha de ocupação (`#` para ocupado e `.` para livre), linha de identificadores (um caractere por byte), lista `Blocos ativos` e o bloco `== Estatísticas ==`.
- Como a linha de identificadores usa um caractere por byte, se o `id` passar de 9 (por exemplo `id=12`), ela mostra apenas o último dígito (`2`) para não quebrar o alinhamento do mapa. O id completo sempre aparece logo abaixo em `Blocos ativos`.
- Erros de sintaxe, argumentos errados ou erros de simulação imprimem mensagem em português sem derrubar a sessão interativa nem abortar o restante do roteiro.
- No modo roteiro, comentários com `#` e linhas em branco são ignorados, e a palavra `EOF` encerra a leitura. Diferente da web, na CLI os comandos `show` e `stats` do roteiro são executados normalmente.

Na **interface visual (`server.py` + `web/`)**:
- O servidor recebe o conteúdo do arquivo `.cmd` via `POST /api/simulate`, chama `build_simulation_trace` (que ignora linhas em branco, `#`, `show` e `stats`) e retorna o JSON com todos os passos pré-calculados.
- Antes do passo 1 (ou ao clicar em **Reiniciar**), a interface fica no `Passo 0 de N`, exatamente antes do primeiro comando.
- Na barra de memória, cada segmento tem largura proporcional (`size / total_size * 100%`) e cada `id` recebe uma cor fixa de uma paleta de 12 cores (`(id - 1) % 12`), mantendo a mesma cor do bloco mesmo depois de um `defrag`. Buracos livres aparecem com fundo claro hachurado.
- Acima da barra fica o marcador do `next_fit_ptr` com uma linha vertical descendo sobre a memória. Abaixo da régua de endereços há uma faixa extra que mostra, conforme o tipo do comando, a ordem dos buracos examinados e qual foi escolhido no `alloc`, o bloco liberado e a coalescência no `freeid`/`freeaddr`, ou os blocos deslocados no `defrag`.
- A reprodução automática usa `setInterval` com o intervalo em segundos escolhido pelo usuário (aceitando decimais como `0.5` ou `0,5`), para sozinha ao chegar no último passo e é pausada automaticamente se o usuário clicar em Avançar, Voltar, Reiniciar ou selecionar um passo na lista lateral.

---

## 4. Como Executar o Programa

### 4.1 Pré-requisitos

- Python 3.10 ou superior.
- Um navegador moderno (Chrome, Chromium, Firefox ou Edge) para abrir a interface visual.

Não há dependências externas em Python nem em JavaScript.

### 4.2 Criando e ativando o ambiente virtual (`.venv`)

Na raiz do repositório (`sim-memoria-so/`), você pode usar o script pronto no Linux/macOS:

```bash
./scripts/setup_venv.sh
```

Esse script cria (ou reaproveita) a pasta `.venv`, valida a sintaxe dos arquivos Python com `compileall` e já roda toda a suíte de testes.

Se preferir criar manualmente (ou estiver no Windows):

```bash
python3 -m venv .venv

# Linux / macOS:
source .venv/bin/activate

# Windows (PowerShell):
.venv\Scripts\Activate.ps1
```

Com a `.venv` ativada, basta rodar `python` nos comandos abaixo (ou usar `.venv/bin/python` direto, sem ativar).

### 4.3 Rodando os testes automatizados

Na raiz do projeto:

```bash
python -m unittest discover -s tests -v
```

Os testes verificam os exemplos do enunciado (Next Fit em 32 bytes, `show` em 64 bytes e `defrag` INIT/END/OPT), comportamento em falhas de alocação/liberação, coalescência e execução de roteiros na CLI.

### 4.4 Executando a CLI

**Modo interativo:**

```bash
python -m cli.main
```

Também funciona com `python -m cli`. O programa abre o prompt `> `, onde você pode digitar os comandos um por um. Digite `help` para listar os comandos e `exit` (ou `quit` / `sair`) para fechar.

**Executando um roteiro `.cmd`:**

```bash
python -m cli.main scripts/exemplo_nextfit.cmd
```

Outros roteiros prontos na pasta `scripts/`:

```bash
python -m cli.main scripts/exemplo_geral.cmd
python -m cli.main scripts/exemplo_defrag.cmd
```

Por padrão, a CLI imprime `> <comando>` antes da saída de cada linha do roteiro. Se quiser esconder o eco dos comandos, passe `--no-echo`:

```bash
python -m cli.main --no-echo scripts/exemplo_geral.cmd
```

#### Comandos aceitos

| Comando | O que faz |
| :--- | :--- |
| `init <tamanho>` | Inicializa ou reinicia a memória com `<tamanho>` bytes livres, zera o ponteiro do Next Fit e volta `next_id` para `1`. |
| `alloc <tam> <alg>` | Aloca `<tam>` bytes usando `first`, `best`, `worst` ou `next`. |
| `freeid <id>` | Libera o bloco com aquele `id` e une buracos adjacentes. |
| `freeaddr <end>` | Libera o bloco alocado que começa exatamente no endereço `<end>` e une buracos adjacentes. |
| `show` | Imprime o mapa de duas linhas (`#`/`.` e ids), a lista de blocos ativos e as estatísticas. |
| `stats` | Imprime apenas as estatísticas de uso e fragmentação. |
| `defrag <modo>` | Compacta a memória com `init`, `end` ou `opt`, exibe blocos movidos, bytes deslocados e o mapa atualizado. |
| `help` | Mostra a lista de comandos (modo interativo). |
| `exit` / `quit` / `sair` | Encerra a CLI. |

#### Exemplo de saída na CLI

```text
> init 64
Memória inicializada com 64 bytes.
> alloc 10 first
Alocado [id=1] @0 +10B (first).
> alloc 8 first
Alocado [id=2] @10 +8B (first).
> freeid 2
Liberado [id=2] @10 +8B. Buracos unidos em @10 +54B.
> alloc 6 best
Alocado [id=3] @10 +6B (best).
> show
Mapa de Memória (64 bytes)
------------------------------------------------------------------
[################................................................]
[1111111111333333................................................]
------------------------------------------------------------------

Blocos ativos: [id=1] @0 +10B (usado=10B) | [id=3] @10 +6B (usado=6B)
== Estatísticas ==
Tamanho total: 64 bytes
Ocupado: 16 bytes | Livre: 48 bytes
Buracos (fragmentação externa): 1
Maior buraco livre: 48 bytes
Uso efetivo: 25.00%
```

### 4.5 Executando a simulação visual passo a passo

1. Na raiz do repositório, inicie o servidor local:

   ```bash
   python server.py
   ```

   O terminal vai mostrar: `Simulador Visual rodando em: http://127.0.0.1:8000`.

2. Abra o endereço `http://127.0.0.1:8000` no navegador.

3. Para carregar um roteiro:
   - Clique em **Carregar Roteiro (.cmd / .txt)** no canto superior direito e escolha qualquer arquivo de comandos (por exemplo, `scripts/exemplo_nextfit.cmd`, `scripts/exemplo_geral.cmd` ou `scripts/exemplo_defrag.cmd`).
   - Se quiser só testar rápido sem abrir arquivo, clique no botão **Exemplo Next Fit**, que carrega `web/sample_trace.json`.

4. Use os controles na tela para navegar pela simulação:
   - **Avançar** (ou seta direita): executa o próximo comando.
   - **Voltar** (ou seta esquerda): restaura o estado anterior exato.
   - **Reproduzir / Pausar** (ou tecla Espaço): avança automaticamente usando o tempo definido em **Intervalo (s)**.
   - **Reiniciar** (ou tecla `R`): volta ao estado anterior ao primeiro comando (`Passo 0 de N`).
   - Também dá para clicar em qualquer passo na lista **Roteiro Carregado** à direita para pular direto para ele.

Para encerrar o servidor quando terminar, basta pressionar `Ctrl + C` no terminal.
