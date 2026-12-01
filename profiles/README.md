# Perfis por repositório

Coloque aqui, **apenas localmente** (este diretório está no `.gitignore`), os
arquivos de contexto de revisão de cada repositório:

```
profiles/
├── <nome-do-repo>/        # nome em minúsculas, igual ao da URL do PR
│   ├── 01-agente.md       # concatenados em ordem alfabética no prompt
│   └── 02-padroes.md
```

Exemplo no ambiente TJMT: `profiles/niahub/` (agente do front + padrões
visuais) e `profiles/niahub-api/` (agente do backend), copiados de
`TJMT/.claude/agents` e `TJMT/.claude/skills`.

Esses arquivos descrevem arquitetura interna dos projetos e por isso **não
devem ser commitados** em repositórios pessoais ou públicos.
