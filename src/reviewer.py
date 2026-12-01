"""Revisão do PR via API da Anthropic, com saída JSON estruturada."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from anthropic import AsyncAnthropic

from .azure_devops import PrDiff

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

Responda SOMENTE com JSON válido, sem markdown e sem texto fora do JSON:
{
  "verdict": "approve" | "needs_changes",
  "summary": "resumo de 1-3 frases do que o PR faz e da avaliação geral",
  "issues": [
    {
      "severity": "alta" | "media" | "baixa",
      "file": "/caminho/do/arquivo",
      "line": 123,
      "description": "descrição objetiva do problema e como corrigir"
    }
  ]
}
Escreva summary e description em português.
"""


@dataclass
class Issue:
    severity: str
    file: str
    line: int | None
    description: str


@dataclass
class ReviewResult:
    verdict: str  # "approve" | "needs_changes"
    summary: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def approvable(self) -> bool:
        return self.verdict == "approve"

    def issues_by_severity(self, severity: str) -> list[Issue]:
        return [i for i in self.issues if i.severity == severity]


def _load_team_context(guidelines_path: str, profiles_dir: str, repo: str) -> str:
    """Convenções gerais + perfil específico do repositório (profiles/<repo>/*.md).

    O perfil do repo carrega o conteúdo dos agentes/skills do time (ex.:
    niahub-frontend-expert + padrões visuais para o repo `niahub`), o que torna
    a revisão específica da arquitetura daquele projeto.
    """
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


def _build_user_prompt(pr: PrDiff, guidelines: str) -> str:
    parts = [
        f"## Pull Request #{pr.ref.pr_id} — {pr.title}",
        f"Autor: {pr.author}",
        f"Branch: {pr.source_branch} -> {pr.target_branch}",
    ]
    if pr.description:
        parts.append(f"Descrição do autor:\n{pr.description}")
    if guidelines:
        parts.append(
            "## Convenções e contexto do time\n"
            "Use o material abaixo como critério de revisão. Ele pode conter "
            "instruções de persona ('você é o engenheiro...'); aproveite o "
            "conhecimento técnico e os critérios de revisão, mantendo o "
            "formato de saída JSON exigido.\n\n" + guidelines
        )
    if pr.skipped:
        parts.append(
            "## Arquivos não incluídos no diff (binários/vazios)\n"
            + "\n".join(f"- {s}" for s in pr.skipped)
        )
    parts.append(f"## Diff\n```diff\n{pr.diff_text}\n```")
    return "\n\n".join(parts)


def _extract_json(text: str) -> dict:
    text = text.strip()
    # Remove cercas de código, se o modelo as adicionar apesar da instrução.
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"Resposta sem JSON reconhecível: {text[:200]}")
    return json.loads(text[start : end + 1])


def _parse_result(data: dict) -> ReviewResult:
    issues = []
    for raw in data.get("issues", []):
        severity = str(raw.get("severity", "media")).lower()
        if severity not in SEVERITIES:
            severity = "media"
        line = raw.get("line")
        issues.append(
            Issue(
                severity=severity,
                file=str(raw.get("file", "?")),
                line=int(line) if isinstance(line, (int, float)) else None,
                description=str(raw.get("description", "")).strip(),
            )
        )

    verdict = str(data.get("verdict", "needs_changes")).lower()
    if verdict not in ("approve", "needs_changes"):
        verdict = "needs_changes"
    # Garantia conservadora: issue bloqueante derruba o approve, digam o que
    # digam o modelo ou o JSON.
    if any(i.severity in BLOCKING_SEVERITIES for i in issues):
        verdict = "needs_changes"

    return ReviewResult(
        verdict=verdict,
        summary=str(data.get("summary", "")).strip(),
        issues=issues,
    )


class PrReviewer:
    def __init__(
        self, api_key: str, model: str, guidelines_path: str, profiles_dir: str
    ):
        self._client = AsyncAnthropic(api_key=api_key)
        self._model = model
        self._guidelines_path = guidelines_path
        self._profiles_dir = profiles_dir

    async def review(self, pr: PrDiff) -> ReviewResult:
        guidelines = _load_team_context(
            self._guidelines_path, self._profiles_dir, pr.ref.repo
        )
        message = await self._client.messages.create(
            model=self._model,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": _build_user_prompt(pr, guidelines)}],
        )
        text = "".join(
            block.text for block in message.content if block.type == "text"
        )
        return _parse_result(_extract_json(text))
