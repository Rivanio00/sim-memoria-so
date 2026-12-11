# Roteiro demonstrativo com arena real de 64 MiB (67.108.864 bytes)
# Execute comparando:
#   python -m cli.main --backing standard scripts/exemplo_hugepages.cmd
#   python -m cli.main --backing thp      scripts/exemplo_hugepages.cmd
#   python -m cli.main --backing hugetlb  scripts/exemplo_hugepages.cmd

init 67108864
alloc 16777216 first
alloc 16777216 first
alloc 12582912 first
freeid 2
alloc 8388608 best
backing
defrag opt
backing
EOF
