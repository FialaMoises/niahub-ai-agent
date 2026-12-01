# niahub-agent-pr

Bot do Discord que pré-revisa Pull Requests do **Azure DevOps** usando a API da
Anthropic (Claude). O dev roda `/review <link-do-pr>`, o bot monta o diff,
revisa, e responde com os problemas por severidade — ou, se o PR estiver
aprovável, pinga o líder para a revisão final.

> A revisão é uma **pré-análise**: ela filtra o grosso, mas não substitui a
> aprovação humana. O veredito é conservador — qualquer issue de severidade
> alta ou média bloqueia o "aprovável".

## Fluxo

```
dev ──/review <link>──▶ bot ──▶ API Azure DevOps (diff do PR)
                          │
                          ▼
                     API Anthropic (revisão, JSON estruturado)
                          │
                          ▼
            embed no Discord (issues por severidade)
                          │
              se aprovável ▼
            ping no líder com resumo do PR
```

## Setup

### 1. Bot no Discord

1. Crie uma aplicação em <https://discord.com/developers/applications>.
2. Em **Bot**, copie o token (`DISCORD_TOKEN`).
3. Em **OAuth2 → URL Generator**, marque os escopos `bot` e
   `applications.commands`, e a permissão **Send Messages**. Abra a URL gerada
   e adicione o bot ao seu servidor.
4. Copie o ID do servidor (`DISCORD_GUILD_ID`) — com ele, os slash commands
   aparecem na hora; sem ele, o sync global pode levar ~1h.
5. `LEAD_USER_ID` (ou `LEAD_ROLE_ID`): quem será mencionado quando um PR
   passar na pré-análise. Ative o "Modo desenvolvedor" no Discord para copiar
   IDs com o botão direito.

### 2. PAT no Azure DevOps

1. Azure DevOps → **User settings → Personal access tokens → New Token**.
2. Escopo mínimo: **Code → Read**. Defina uma expiração razoável.
3. Guarde como `AZURE_DEVOPS_PAT`. **Nunca** commite o token.

### 3. Chave da Anthropic

Crie uma API key em <https://console.anthropic.com> (`ANTHROPIC_API_KEY`).

### 4. Rodar

```bash
cp .env.example .env   # preencha os valores
pip install -r requirements.txt
python -m src.main
```

Com Docker:

```bash
docker build -t niahub-agent-pr .
docker run --env-file .env niahub-agent-pr
```

O bot usa apenas conexões de saída (gateway do Discord + APIs), então roda em
qualquer lugar — sem precisar de endpoint HTTP público nesta fase.

## Convenções do time e perfis por repositório

Duas camadas de contexto entram no prompt da revisão:

1. **`REVIEW_GUIDELINES.md`** — regras gerais, valem para qualquer repo.
2. **`profiles/<nome-do-repo>/*.md`** — perfil específico do repositório do PR
   (nome em minúsculas, igual ao da URL). Os arquivos são concatenados em
   ordem alfabética.

Perfis já incluídos (copiados dos agentes/skills do workspace TJMT):

- `profiles/niahub/` — agente `niahub-frontend-expert` + skill
  `niahub-padroes-front` (padrões visuais). PRs do front Angular.
- `profiles/niahub-api/` — agente `niahub-api-expert`. PRs do backend FastAPI.

> Esses arquivos são **cópias**: quando os agentes/skills originais mudarem no
> workspace, atualize as cópias aqui.

## Configuração

| Variável | Descrição | Padrão |
| --- | --- | --- |
| `DISCORD_TOKEN` | Token do bot | obrigatório |
| `DISCORD_GUILD_ID` | Servidor para sync instantâneo dos commands | — |
| `LEAD_USER_ID` / `LEAD_ROLE_ID` | Quem é pingado quando o PR está aprovável | — |
| `AZURE_DEVOPS_PAT` | PAT com escopo Code (Read) | obrigatório |
| `ANTHROPIC_API_KEY` | Chave da API da Anthropic | obrigatório |
| `ANTHROPIC_MODEL` | Modelo usado na revisão | `claude-sonnet-5-5` |
| `MAX_FILES` | Máx. de arquivos no PR antes de recusar a revisão | `40` |
| `MAX_DIFF_CHARS` | Máx. de caracteres de diff | `150000` |
| `GUIDELINES_PATH` | Caminho das convenções do time | `REVIEW_GUIDELINES.md` |

## Estrutura

```
src/
├── main.py          # bot Discord + slash command /review
├── config.py        # variáveis de ambiente
├── azure_devops.py  # parse da URL, API do Azure DevOps, montagem do diff
├── reviewer.py      # prompt, chamada à Anthropic, parse do JSON
└── formatter.py     # embeds do Discord
```

## Próximos passos (fase 2)

- **Service Hook** do Azure DevOps ("Pull request created/updated") → endpoint
  FastAPI → revisão automática sem o dev colar link.
- Postar as issues como **threads de comentário no próprio PR**
  (`.../pullRequests/{id}/threads`, exige PAT com Code Read & Write).
- Persistir histórico de revisões (quantos PRs aprovados de primeira, etc.).
