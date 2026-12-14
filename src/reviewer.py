"""Revisão do PR via API da Anthropic, com saída JSON estruturada.

PRs de tamanho normal são revisados numa única chamada, com todo o conteúdo no
mesmo contexto (o ideal para a qualidade). PRs acima de `single_pass_chars`
são revisados em partes — lotes de arquivos, sempre com o mesmo contexto do
time — e os achados são consolidados num único resultado. Nenhum PR fica sem
revisão por tamanho.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from anthropic import AsyncAnthropic

from .azure_devops import FileDiff, PrDiff

log = logging.getLogger("niahub-agent-pr.reviewer")

MAX_ATTEMPTS = 2  # 1 tentativa + 1 retry quando a resposta vem incompleta

SEVERITIES = ("alta", "media", "baixa")
BLOCKING_SEVERITIES = {"alta", "media"}

SYSTEM_PROMPT = """\
Você é um revisor de código sênior, criterioso e objetivo, revisando um Pull Request.

Avalie o diff procurando, nesta ordem de importância:
1. Bugs, erros de lógica e comportamentos incorretos introduzidos pela mudança.
2. Problemas de segurança (injeção, segredos no código, validação ausente, permissões).
3. Problemas de corretude sutis: condições de corrida, tratamento de erro ausente,
   casos de borda, uso incorreto de APIs.
4. Violações claras das convenções do time (quando fornecidas).
5. Legibilidade e manutenção — apenas quando o problema for relevante; não aponte
   preferências pessoais de estilo.

Severidades:
- "alta": bug, falha de segurança ou perda de dados provável — bloqueia aprovação.
- "media": problema real que deve ser corrigido antes do merge — bloqueia aprovação.
- "baixa": sugestão de melhoria; não bloqueia.

Regras do veredito:
- "approve" SOMENTE se não houver nenhuma issue de severidade alta ou media.
- Na dúvida entre severidades, escolha a mais alta. Na dúvida sobre o veredito,
  use "needs_changes".
- Não invente problemas para preencher a lista: um PR limpo tem lista vazia.
- Julgue apenas o que está no diff; não especule sobre código que não vê, mas
  aponte quando a mudança claramente exigir alteração em código não incluído.
- Quando houver correção concreta, inclua "suggestion": um trecho curto de
  código corrigido ou um passo objetivo. Omita o campo quando não tiver
  sugestão útil — nunca escreva sugestões vagas.

Responda SOMENTE com JSON válido, sem markdown e sem texto fora do JSON:
{
  "verdict": "approve" | "needs_changes",
  "summary": "resumo de 1-3 frases do que o PR faz e da avaliação geral",
  "issues": [
    {
      "severity": "alta" | "media" | "baixa",
      "file": "/caminho/do/arquivo",
      "line": 123,
      "description": "descrição objetiva do problema",
      "suggestion": "correção concreta (opcional)"
    }
  ]
}
Escreva summary, description e suggestion em português.
"""

INCREMENTAL_SYSTEM_PROMPT = """\
Você é um revisor de código sênior fazendo a RE-REVISÃO INCREMENTAL de um Pull
Request que você já revisou antes. Você recebe: as issues da revisão anterior
(numeradas) e o diff APENAS do que mudou desde aquela revisão.

Tarefas:
1. Para cada issue anterior, decida: "resolved" (as mudanças a corrigiram) ou
   "open" (persiste). Issue em arquivo que não aparece no diff continua "open",
   a menos que a mudança em outro arquivo claramente a resolva.
2. Avalie as mudanças novas com o mesmo rigor de sempre (bugs, segurança,
   corretude, convenções do time) e liste os problemas NOVOS que elas
   introduzirem. Severidades: "alta" e "media" bloqueiam aprovação; "baixa" é
   sugestão. Não invente problemas; inclua "suggestion" concreta quando houver.

Responda SOMENTE com JSON válido, sem markdown e sem texto fora do JSON:
{
  "summary": "1-3 frases: o que mudou e o estado atual do PR",
  "previous_issues": [{"id": 1, "status": "resolved" | "open"}],
  "new_issues": [
    {"severity": "alta" | "media" | "baixa", "file": "/caminho", "line": 123,
     "description": "...", "suggestion": "... (opcional)"}
  ]
}
Escreva tudo em português.
"""


@dataclass
class Issue:
    severity: str
    file: str
    line: int | None
    description: str
    suggestion: str | None = None


@dataclass
class ReviewResult:
    verdict: str  # "approve" | "approve_with_notes" | "needs_changes"
    summary: str
    issues: list[Issue] = field(default_factory=list)
    parts: int = 1  # em quantas partes a revisão foi feita
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    incremental: bool = False
    resolved_count: int = 0
    new_count: int = 0

    @property
    def pending_count(self) -> int:
        return len(self.issues) - self.new_count

    @property
    def approvable(self) -> bool:
        """Aprovável = sem issues bloqueantes (com ou sem ressalvas leves)."""
        return self.verdict in ("approve", "approve_with_notes")

    def issues_by_severity(self, severity: str) -> list[Issue]:
        return [i for i in self.issues if i.severity == severity]


def _load_team_context(guidelines_path: str, profiles_dir: str, repo: str) -> str:
    """Convenções gerais + perfil específico do repositório (profiles/<repo>/*.md)."""
    parts: list[str] = []

    general = Path(guidelines_path)
    if general.is_file():
        parts.append(general.read_text(encoding="utf-8").strip())

    repo_dir = Path(profiles_dir) / repo.lower()
    if repo_dir.is_dir():
        for file in sorted(repo_dir.glob("*.md")):
            content = file.read_text(encoding="utf-8").strip()
            parts.append(f"### Perfil do repositório ({file.name})\n{content}")

    return "\n\n".join(parts)


def _build_full_files_section(files: list[FileDiff], char_budget: int) -> str:
    """Conteúdo completo (pós-mudança) dos arquivos, dentro do orçamento."""
    if char_budget <= 0:
        return ""
    included: list[str] = []
    omitted: list[str] = []
    used = 0
    for f in files:
        if not f.new_text:
            continue  # arquivo deletado — o diff basta
        if used + len(f.new_text) <= char_budget:
            included.append(f"### {f.path}\n```\n{f.new_text}\n```")
            used += len(f.new_text)
        else:
            omitted.append(f.path)
    if not included:
        return ""
    section = (
        "## Conteúdo completo dos arquivos alterados (versão do PR)\n"
        "Use para entender o contexto em volta das mudanças; o que mudou "
        "está no diff.\n\n" + "\n\n".join(included)
    )
    if omitted:
        section += (
            "\n\nArquivos sem conteúdo completo por limite de tamanho "
            "(avalie-os apenas pelo diff): " + ", ".join(omitted)
        )
    return section


def _build_user_prompt(
    pr: PrDiff,
    files: list[FileDiff],
    full_files_chars: int,
    part: int | None = None,
    total_parts: int | None = None,
) -> str:
    parts = [
        f"## Pull Request #{pr.ref.pr_id} — {pr.title}",
        f"Autor: {pr.author}",
        f"Branch: {pr.source_branch} -> {pr.target_branch}",
    ]
    if pr.description:
        parts.append(f"Descrição do autor:\n{pr.description}")
    if part and total_parts and total_parts > 1:
        parts.append(
            f"ATENÇÃO: este PR é grande e está sendo revisado em {total_parts} "
            f"partes. Esta é a parte {part}/{total_parts}, contendo "
            f"{len(files)} de {len(pr.files)} arquivos alterados. Avalie "
            "normalmente apenas os arquivos desta parte."
        )
    if pr.skipped:
        parts.append(
            "## Arquivos não incluídos no diff (binários/vazios)\n"
            + "\n".join(f"- {s}" for s in pr.skipped)
        )
    full_files = _build_full_files_section(files, full_files_chars)
    if full_files:
        parts.append(full_files)
    diff_text = "\n".join(f.diff for f in files)
    parts.append(f"## Diff\n```diff\n{diff_text}\n```")
    return "\n\n".join(parts)


def _repair_truncated_json(text: str) -> dict:
    """Tenta recuperar um JSON cortado no meio (resposta truncada do modelo)."""
    # 1) tentar fechar a estrutura com sufixos comuns
    for suffix in ('"}', '"}]}', '"}]', '}]', '}]}', ']}', '}'):
        try:
            return json.loads(text + suffix)
        except json.JSONDecodeError:
            continue
    # 2) cortar na última issue completa e fechar a lista e o objeto
    idx = text.rfind("}")
    while idx > 0:
        for suffix in ("]}", "}]}"):
            try:
                return json.loads(text[: idx + 1] + suffix)
            except json.JSONDecodeError:
                continue
        idx = text.rfind("}", 0, idx)
    raise ValueError("JSON truncado e irrecuperável")


def _extract_json(text: str) -> dict:
    text = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    start = text.find("{")
    if start == -1:
        log.error("Resposta sem JSON. Início do texto: %r", text[:800])
        raise ValueError("Resposta sem JSON reconhecível")
    end = text.rfind("}")
    candidate = text[start : end + 1] if end > start else text[start:]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        try:
            repaired = _repair_truncated_json(text[start:].rstrip())
            log.warning("JSON truncado recuperado parcialmente")
            return repaired
        except ValueError:
            log.error("JSON inválido. Início: %r … fim: %r", text[:400], text[-400:])
            raise


def _derive_verdict(model_verdict: str, issues: list[Issue]) -> str:
    """Regra conservadora, aplicada em código além do prompt."""
    if any(i.severity in BLOCKING_SEVERITIES for i in issues):
        return "needs_changes"
    if model_verdict == "approve":
        return "approve_with_notes" if issues else "approve"
    return "needs_changes"


def _parse_issues(raw_list) -> list[Issue]:
    issues = []
    for raw in raw_list or []:
        if not isinstance(raw, dict):
            continue
        severity = str(raw.get("severity", "media")).lower()
        if severity not in SEVERITIES:
            severity = "media"
        line = raw.get("line")
        suggestion = str(raw.get("suggestion") or "").strip() or None
        issues.append(
            Issue(
                severity=severity,
                file=str(raw.get("file", "?")),
                line=int(line) if isinstance(line, (int, float)) else None,
                description=str(raw.get("description", "")).strip(),
                suggestion=suggestion,
            )
        )
    return issues


def _parse_result(data: dict) -> ReviewResult:
    issues = _parse_issues(data.get("issues"))

    model_verdict = str(data.get("verdict", "needs_changes")).lower()
    if model_verdict not in ("approve", "needs_changes"):
        model_verdict = "needs_changes"

    return ReviewResult(
        verdict=_derive_verdict(model_verdict, issues),
        summary=str(data.get("summary", "")).strip(),
        issues=issues,
    )


def _pack_batches(files: list[FileDiff], chunk_chars: int) -> list[list[FileDiff]]:
    """Agrupa arquivos em lotes de até chunk_chars de diff (ordem preservada)."""
    batches: list[list[FileDiff]] = []
    current: list[FileDiff] = []
    used = 0
    for f in files:
        size = len(f.diff)
        if current and used + size > chunk_chars:
            batches.append(current)
            current, used = [], 0
        current.append(f)
        used += size
    if current:
        batches.append(current)
    return batches


class _UsageTotals:
    """Soma o usage de várias chamadas (retries) para o custo sair correto."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_creation_input_tokens = 0
        self.cache_read_input_tokens = 0

    def add(self, usage) -> None:
        if not usage:
            return
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        ):
            setattr(
                self, name, getattr(self, name) + (getattr(usage, name, 0) or 0)
            )


class PrReviewer:
    def __init__(
        self,
        api_key: str,
        model: str,
        guidelines_path: str,
        profiles_dir: str,
        workspace_id: str | None = None,
        full_files_chars: int = 120_000,
        single_pass_chars: int = 350_000,
        chunk_chars: int = 250_000,
        # Preço por milhão de tokens (padrão: claude-sonnet-5-5, dez/2026)
        price_in: float = 2.00,
        price_out: float = 10.00,
        price_cache_write: float = 2.50,
        price_cache_read: float = 0.10,
    ):
        self._prices = (price_in, price_out, price_cache_write, price_cache_read)
        default_headers = (
            {"anthropic-workspace-id": workspace_id} if workspace_id else None
        )
        self._client = AsyncAnthropic(api_key=api_key, default_headers=default_headers)
        self._model = model
        self._guidelines_path = guidelines_path
        self._profiles_dir = profiles_dir
        self._full_files_chars = full_files_chars
        self._single_pass_chars = single_pass_chars
        self._chunk_chars = chunk_chars

    def estimate_parts(self, pr: PrDiff) -> int:
        total = len(pr.diff_text)
        if total <= self._single_pass_chars:
            return 1
        return len(_pack_batches(pr.files, self._chunk_chars))

    def _system_blocks(self, repo: str, incremental: bool = False) -> list[dict]:
        # O contexto do time (perfis grandes, estáveis por repo) vai no system
        # com cache_control: revisões próximas no tempo do mesmo repo leem esse
        # prefixo do cache da API — essencial na revisão em partes, em que ele
        # se repete em todas as chamadas.
        guidelines = _load_team_context(
            self._guidelines_path, self._profiles_dir, repo
        )
        base_prompt = INCREMENTAL_SYSTEM_PROMPT if incremental else SYSTEM_PROMPT
        blocks: list[dict] = [{"type": "text", "text": base_prompt}]
        if guidelines:
            blocks.append(
                {
                    "type": "text",
                    "text": (
                        "## Convenções e contexto do time\n"
                        "Use o material abaixo como critério de revisão. Ele pode "
                        "conter instruções de persona ('você é o engenheiro...'); "
                        "aproveite o conhecimento técnico e os critérios de revisão, "
                        "mantendo o formato de saída JSON exigido.\n\n" + guidelines
                    ),
                    "cache_control": {"type": "ephemeral"},
                }
            )
        return blocks

    async def _call_raw(
        self,
        system_blocks: list[dict],
        user_prompt: str,
        required_lists: tuple[str, ...] = ("issues",),
    ) -> tuple[dict, object]:
        """Chama a API e devolve o JSON da resposta.

        Tenta de novo (até MAX_ATTEMPTS) quando a resposta não termina
        normalmente, não é JSON válido ou não traz as listas obrigatórias —
        uma resposta cortada antes das issues pareceria uma revisão limpa.
        Se todas as tentativas falharem, aceita a última recuperação parcial
        que tenha as listas obrigatórias; sem isso, levanta ValueError com o
        stop_reason.
        """
        usage = _UsageTotals()
        fallback: dict | None = None
        last_error = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            message = await self._client.messages.create(
                model=self._model,
                max_tokens=16384,
                system=system_blocks,
                messages=[{"role": "user", "content": user_prompt}],
            )
            stop = message.stop_reason
            usage.add(getattr(message, "usage", None))
            text = "".join(
                block.text for block in message.content if block.type == "text"
            )

            data: dict | None = None
            if not text.strip():
                last_error = (
                    f"resposta vazia (blocos="
                    f"{[getattr(b, 'type', '?') for b in message.content]})"
                )
            else:
                try:
                    data = _extract_json(text)
                except ValueError as exc:
                    last_error = f"JSON inválido ({exc})"

            if data is not None:
                missing = [
                    k for k in required_lists if not isinstance(data.get(k), list)
                ]
                if missing:
                    last_error = f"JSON sem a(s) lista(s) {missing}"
                    data = None
                elif stop == "end_turn":
                    return data, usage
                else:
                    # JSON utilizável, mas a resposta foi interrompida:
                    # pode faltar conteúdo. Guarda e tenta uma resposta completa.
                    fallback = data
                    last_error = "resposta interrompida (JSON recuperado parcialmente)"

            log.warning(
                "Tentativa %d/%d falhou: %s. stop_reason=%s, output_tokens=%s",
                attempt,
                MAX_ATTEMPTS,
                last_error,
                stop,
                getattr(getattr(message, "usage", None), "output_tokens", "?"),
            )

        if fallback is not None:
            log.warning("Usando JSON recuperado parcialmente da resposta interrompida")
            return fallback, usage
        raise ValueError(
            f"Falha após {MAX_ATTEMPTS} tentativas: {last_error} "
            f"(stop_reason={stop})"
        )

    def _attach_usage(self, result: ReviewResult, usage) -> None:
        if usage:
            result.input_tokens = usage.input_tokens or 0
            result.output_tokens = usage.output_tokens or 0
            result.cache_write_tokens = (
                getattr(usage, "cache_creation_input_tokens", 0) or 0
            )
            result.cache_read_tokens = (
                getattr(usage, "cache_read_input_tokens", 0) or 0
            )
        result.cost_usd = self._cost(result)

    async def _call(self, system_blocks: list[dict], user_prompt: str) -> ReviewResult:
        data, usage = await self._call_raw(system_blocks, user_prompt)
        result = _parse_result(data)
        self._attach_usage(result, usage)
        return result

    async def review_incremental(
        self, pr: PrDiff, previous: list[dict]
    ) -> ReviewResult:
        """Re-revisão: avalia só o delta e o destino das issues anteriores."""
        system_blocks = self._system_blocks(pr.ref.repo, incremental=True)

        numbered = []
        for n, raw in enumerate(previous, start=1):
            loc = str(raw.get("file", "?")) + (
                f":{raw['line']}" if raw.get("line") else ""
            )
            numbered.append(
                f"{n}. [{raw.get('severity', 'media')}] `{loc}` — "
                f"{raw.get('description', '')}"
            )

        parts = [
            f"## Pull Request #{pr.ref.pr_id} — {pr.title}",
            f"Autor: {pr.author}",
            f"Branch: {pr.source_branch} -> {pr.target_branch}",
            "## Issues da revisão anterior\n"
            + ("\n".join(numbered) if numbered else "(nenhuma issue aberta)"),
        ]
        full_files = _build_full_files_section(pr.files, self._full_files_chars)
        if full_files:
            parts.append(full_files)
        diff_text = "\n".join(f.diff for f in pr.files)
        parts.append(
            "## Diff do que mudou desde a revisão anterior\n"
            f"```diff\n{diff_text}\n```"
        )

        data, usage = await self._call_raw(
            system_blocks, "\n\n".join(parts), required_lists=("new_issues",)
        )

        statuses = {}
        for entry in data.get("previous_issues") or []:
            if isinstance(entry, dict):
                try:
                    statuses[int(entry.get("id", 0))] = str(
                        entry.get("status", "open")
                    ).lower()
                except (TypeError, ValueError):
                    continue

        remaining: list[Issue] = []
        resolved = 0
        for n, raw in enumerate(previous, start=1):
            if statuses.get(n) == "resolved":
                resolved += 1
                continue
            remaining.extend(_parse_issues([raw]))

        new_issues = _parse_issues(data.get("new_issues"))
        issues = remaining + new_issues

        result = ReviewResult(
            verdict=_derive_verdict("approve", issues),
            summary=str(data.get("summary", "")).strip(),
            issues=issues,
            incremental=True,
            resolved_count=resolved,
            new_count=len(new_issues),
        )
        self._attach_usage(result, usage)
        return result

    def _cost(self, r: ReviewResult) -> float:
        pin, pout, pcw, pcr = self._prices
        return (
            r.input_tokens * pin
            + r.output_tokens * pout
            + r.cache_write_tokens * pcw
            + r.cache_read_tokens * pcr
        ) / 1_000_000

    async def review(self, pr: PrDiff) -> ReviewResult:
        system_blocks = self._system_blocks(pr.ref.repo)

        # Caminho normal: tudo numa única chamada, no mesmo contexto.
        if len(pr.diff_text) <= self._single_pass_chars:
            prompt = _build_user_prompt(pr, pr.files, self._full_files_chars)
            return await self._call(system_blocks, prompt)

        # PR gigante: revisão em partes, consolidada ao final.
        batches = _pack_batches(pr.files, self._chunk_chars)
        all_issues: list[Issue] = []
        summaries: list[str] = []
        totals = [0, 0, 0, 0]  # in, out, cache_write, cache_read
        for i, batch in enumerate(batches, start=1):
            prompt = _build_user_prompt(
                pr,
                batch,
                self._full_files_chars,
                part=i,
                total_parts=len(batches),
            )
            partial = await self._call(system_blocks, prompt)
            all_issues.extend(partial.issues)
            if partial.summary:
                summaries.append(partial.summary)
            totals[0] += partial.input_tokens
            totals[1] += partial.output_tokens
            totals[2] += partial.cache_write_tokens
            totals[3] += partial.cache_read_tokens

        # Dedupe de issues repetidas entre partes.
        seen: set[tuple] = set()
        issues: list[Issue] = []
        for issue in all_issues:
            key = (issue.file, issue.line, issue.severity, issue.description)
            if key not in seen:
                seen.add(key)
                issues.append(issue)

        summary = (
            f"PR grande — revisado em {len(batches)} partes "
            f"({len(pr.files)} arquivos). " + " ".join(summaries)
        )
        if len(summary) > 1500:
            summary = summary[:1499] + "…"

        merged = ReviewResult(
            verdict=_derive_verdict("approve", issues),
            summary=summary,
            issues=issues,
            parts=len(batches),
            input_tokens=totals[0],
            output_tokens=totals[1],
            cache_write_tokens=totals[2],
            cache_read_tokens=totals[3],
        )
        merged.cost_usd = self._cost(merged)
        return merged
