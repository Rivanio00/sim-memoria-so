# Teste 5: Estresse geral (alocacao, fragmentacao, falha e recuperacao)
init 128
alloc 16 first
alloc 24 first
alloc 8 first
alloc 32 first
alloc 12 first
alloc 20 first
alloc 16 first
show

# Abre tres buracos: 24 (ID 2), 32 (ID 4) e 20 (ID 6)
freeid 2
freeid 4
freeid 6
show

# Reutilizacao mista
alloc 18 best
alloc 10 worst
alloc 24 first
show
stats

# Deve falhar (nao ha bloco contiguo de 30)
alloc 30 first

# Coalescencia em cascata: libera vizinhos para formar um buraco de 40
freeid 3
freeid 9
show

# Agora a alocacao grande deve passar
alloc 35 best
show
stats
EOF