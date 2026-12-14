# Guia do niahub-agent-pr — criar, configurar e desenvolver

Bot do Discord que pré-revisa Pull Requests do **Azure DevOps** (Services ou
Server on-premises) usando a API da Anthropic (Claude). O dev roda
`/review <link>`, o bot monta o diff, revisa com o contexto do time e responde
numa thread por PR — com veredito, issues por severidade, sugestões de
correção, custo e relatório para download. Se aprovável, pinga o líder.

> A revisão é uma **pré-análise**: filtra o grosso antes da revisão humana,
> mas não substitui a aprovação do líder.

---

## 1. Arquitetura

```
dev ──/review <link>──▶ bot Discord (discord.py)
                           │
                           ▼
              API Azure DevOps (PAT) ── monta o diff
              · 1ª revisão: diff completo do PR
              · re-review: só o delta desde a última revisão
                           │
                           ▼
              API Anthropic (Claude) ── JSON estruturado
              system: critérios + perfil do repo (com prompt caching)
                           │
                           ▼
       thread do PR no Discord: embed + botões
       (📨 Avisar o líder · 📄 Baixar relatório)
                           │
             se aprovável ─▶ ping no líder
```

Estrutura do código:

```
src/
├── main.py          # bot Discord, /review, threads, fila, cache, botões
├── config.py        # todas as variáveis de ambiente
├── azure_devops.py  # parse da URL do PR, API (iterations/changes), diff
├── reviewer.py      # prompts, chamada à Anthropic, revisão em partes,
│                    # revisão incremental, custo
├── formatter.py     # embeds do Discord
└── report.py        # relatório .md + estado por PR (pr-<id>-state.json)
profiles/            # contexto de revisão por repositório (NÃO versionado)
reports/             # relatórios e estado gerados (NÃO versionado)
REVIEW_GUIDELINES.md # regras gerais do time, injetadas em toda revisão
```

---

## 2. Pré-requisitos

- Python 3.12+ (testado em 3.14) e `pip`
- Acesso de rede a: servidor Azure DevOps (VPN, se on-premises),
  `api.anthropic.com` e ao gateway do Discord
- Conta no Discord, no Azure DevOps e no Console da Anthropic

---

## 3. Criar o bot no Discord

1. <https://discord.com/developers/applications> → **New Application** → dê um
   nome (ex.: `niahub-agent-pr`).
2. Menu **Bot** → **Reset Token** → copie o token (**aparece uma única vez**)
   → vai no `.env` como `DISCORD_TOKEN`. Não precisa de intents privilegiados.
3. Menu **OAuth2 → URL Generator**:
   - Scopes: ☑ `bot` ☑ `applications.commands`
   - Bot Permissions: ☑ **Send Messages** ☑ **Create Public Threads**
     ☑ **Send Messages in Threads** ☑ **Attach Files**
   - Abra a URL gerada, escolha o servidor e autorize.
4. No app do Discord: **Configurações → Avançado → Modo de desenvolvedor: ON**.
   - Botão direito no servidor → *Copiar ID* → `DISCORD_GUILD_ID`
     (sem ele o slash command demora ~1h para aparecer; com ele é instantâneo).
   - Botão direito no usuário do líder → *Copiar ID* → `LEAD_USER_ID`
     (ou use `LEAD_ROLE_ID` para um cargo).

## 4. Credenciais do Azure DevOps e da Anthropic

**PAT (Azure DevOps)** — crie **no servidor que vocês usam** (contas do
`dev.azure.com` e de um servidor on-premises são separadas):
avatar → **Personal access tokens** → New Token → escopo **Code → Read**.
Vai cru no `.env` (`AZURE_DEVOPS_PAT`), sem base64.

**Chave da Anthropic** — <https://console.anthropic.com> → API Keys →
Create Key. **Importante:** vincule a chave a um *workspace* na criação.
Chave de organização sem workspace causa o erro
`anthropic-workspace-id header required` — nesse caso, crie outra chave ou
preencha `ANTHROPIC_WORKSPACE_ID` no `.env`. A conta precisa de créditos de
API (separado da assinatura do Claude.ai).

---

## 5. Configuração (`.env`)

```ini
# Discord
DISCORD_TOKEN=...
DISCORD_GUILD_ID=...
LEAD_USER_ID=...            # ou LEAD_ROLE_ID

# Azure DevOps
AZURE_DEVOPS_PAT=...
# AZURE_API_VERSION=6.0     # só se o servidor recusar a 7.1
# AZURE_VERIFY_SSL=false    # só se o servidor tiver certificado de CA própria

# Anthropic
ANTHROPIC_API_KEY=sk-ant-...
# ANTHROPIC_WORKSPACE_ID=wrkspc_...   # só para chave de organização
ANTHROPIC_MODEL=claude-sonnet-5-5
```

Opcionais (com os padrões):

| Variável | Padrão | O que controla |
| --- | --- | --- |
| `FULL_FILES_CHARS` | 120000 | orçamento p/ enviar arquivos alterados inteiros como contexto (0 desliga) |
| `SINGLE_PASS_CHARS` | 350000 | diff até este tamanho vai inteiro numa chamada |
| `CHUNK_CHARS` | 250000 | acima disso, revisão em partes deste tamanho |
| `GUIDELINES_PATH` | REVIEW_GUIDELINES.md | regras gerais do time |
| `PROFILES_DIR` | profiles | perfis por repositório |
| `REPORTS_DIR` | reports | relatórios e estado por PR |
| `PRICE_IN_MTOK` etc. | preços do Sonnet 5.5 | tabela de custo exibida no embed |

**Nenhum PR é recusado por tamanho** — os limites só decidem entre revisão
única e revisão em partes consolidada.

---

## 6. Rodar

```bash
cp .env.example .env    # preencha
pip install -r requirements.txt
python -m src.main
```

Esperado: `Slash commands sincronizados no guild ...` e `Conectado como ...`.
O terminal precisa ficar aberto (o bot é um processo contínuo).

Docker: `docker build -t niahub-agent-pr . && docker run --env-file .env niahub-agent-pr`
(o build copia `profiles/` do contexto local — trate a imagem como
confidencial, igual ao `.env`).

---

## 7. Uso

- `/review <link>` — aceita `dev.azure.com/...` e servidor próprio
  (`https://<servidor>/<coleção>/<projeto>/_git/<repo>/pullrequest/<id>`).
- `/review <link> avisar_lider:False` — revisa sem o ping automático.
- **Vereditos:** ✅ sem bloqueios · 🟡 aprovável com ressalvas (só issues
  baixas) · 🔎 precisa de ajustes. Issue **alta/média sempre bloqueia**, por
  regra no código, não só no prompt.
- **Thread por PR:** criada em toda revisão; re-reviews caem na mesma thread.
- **Botões:** 📨 Avisar o líder (ping manual, qualquer veredito) ·
  📄 Baixar relatório (.md completo, sem os cortes do embed; resposta
  visível só para quem clicou).
- **Re-review:** sem commits novos → resultado reaproveitado (custo zero);
  com correções → **revisão incremental** (só o delta), com contadores
  `✅ resolvidas · ⏳ pendentes · 🆕 novas`. Para forçar revisão completa,
  apague `reports/pr-<id>-state.json`.
- **Custo:** cada embed mostra o custo real da análise (tokens × tabela).

---

## 8. Desenvolvimento

### Perfis por repositório (o coração da qualidade)

`profiles/<nome-do-repo>/*.md` (nome em minúsculas, igual ao da URL) entra no
prompt de todo PR daquele repo, em ordem alfabética. É onde vivem os critérios
específicos (arquitetura, convenções, armadilhas). No TJMT: cópias dos agentes
de `TJMT/.claude/agents` e da skill `niahub-padroes-front`.

- **Novo repositório** = criar a pasta e colocar os `.md`. Nada de código.
- São **cópias**: quando os originais mudarem, atualize-as.
- Material interno — por isso `profiles/` está no `.gitignore`. Quem clonar o
  repo recebe só o `profiles/README.md` e revisões genéricas até popular.

### Prompts e veredito

- `reviewer.py` → `SYSTEM_PROMPT` (revisão completa) e
  `INCREMENTAL_SYSTEM_PROMPT` (re-review). Ajustes de crité­rio/severidade
  são feitos aí.
- O contexto do time vai no bloco `system` com `cache_control` (prompt
  caching): revisões próximas no tempo do mesmo repo pagam fração do prefixo.
- A saída é JSON; o parse tolera cerca de código e **repara JSON truncado**.
- `_derive_verdict()` aplica a regra conservadora em código — mantenha assim.

### Pontos de extensão típicos

| Quero... | Mexer em |
| --- | --- |
| Mudar critérios/severidades | `reviewer.py` (prompts) |
| Mudar o visual no Discord | `formatter.py` |
| Novo botão/comando | `main.py` (views e `@bot.tree.command`) |
| Outro formato de relatório | `report.py` |
| Outro provedor git | novo cliente nos moldes de `azure_devops.py` |

### Teste manual após mudanças

`python -m py_compile src/*.py`, suba o bot e rode `/review` num PR pequeno
conhecido; depois um re-review. Lembre: o Python só carrega código novo após
reiniciar o processo.

---

## 9. Solução de problemas

| Sintoma | Causa / correção |
| --- | --- |
| `/review` não aparece | `DISCORD_GUILD_ID` vazio/errado, ou bot convidado sem `applications.commands` |
| `LoginFailure` ao subir | `DISCORD_TOKEN` inválido (resetou e não atualizou o `.env`?) |
| "Acesso negado no Azure DevOps" | PAT errado/expirado, sem escopo Code Read, criado em outro servidor, ou VPN desligada |
| Erro de certificado SSL | servidor interno com CA própria → `AZURE_VERIFY_SSL=false` |
| Erro de api-version | servidor antigo → `AZURE_API_VERSION=6.0` |
| `anthropic-workspace-id header required` | chave sem workspace → crie chave vinculada a workspace ou preencha `ANTHROPIC_WORKSPACE_ID` |
| "A revisão falhou (API da Anthropic)" | chave errada ou conta sem créditos |
| Resultado sem thread | bot sem permissão **Create Public Threads** no canal |
| `ConnectionResetError WinError 10054` no terminal | ruído do asyncio no Windows ao fechar conexões ociosas — inofensivo; o discord.py reconecta sozinho |
| "Já existe uma revisão em andamento" | proteção contra `/review` duplicado — aguarde o resultado |

---

## 10. Roadmap (fase 2)

- **Service Hook** ("PR created/updated") → endpoint FastAPI → revisão
  automática sem colar link. Exige endpoint HTTP alcançável pelo servidor.
- **Comentários no próprio PR** (threads da API, PAT Code Read & Write).
- **Checagem de build**: só pingar o líder se o pipeline do PR estiver verde.
- **Histórico em SQLite**: métricas (PRs revisados, % aprovados de primeira,
  custo mensal por repo).
- **`/review deep`**: Claude Code rodando num clone do repo (vê impacto
  cruzado, roda testes) para PRs críticos.

---

_Guia gerado em 04/12/2026 — reflete o estado atual do código._
