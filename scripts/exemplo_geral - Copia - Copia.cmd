# Teste 4: Casos de borda e validacoes
init 32

# Alocacao de 100% da memoria e liberacao total
alloc 32 first
show
freeid 1

# Encaixe exato sem sobra (nao deve criar bloco livre de tamanho 0)
alloc 16 first
alloc 16 first
freeid 2
alloc 16 best
show

# Tentativas invalidas / limites (devem ser tratadas sem quebrar a simulacao)
alloc 1 first
alloc 40 first
alloc 0 first
freeid 99
freeid 2
show
stats
EOF